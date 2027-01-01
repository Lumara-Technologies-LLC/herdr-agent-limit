from __future__ import annotations

import contextlib
import fcntl
import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterator

from . import PLUGIN_ID
from .agents import normalize_agent_id

VALID_COUNT_MODES = ("open", "active")
VALID_ENFORCE_MODES = ("stop", "warn")


def _normalize_per_agent_max(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    result: dict[str, int] = {}
    for key, val in raw.items():
        norm_key = normalize_agent_id(str(key))
        if not norm_key:
            continue
        try:
            cap = max(0, int(val))
        except (TypeError, ValueError):
            continue
        result[norm_key] = cap
    return result


@dataclass
class LimitConfig:
    enabled: bool = True
    max_agents: int = 3
    count_mode: str = "open"
    enforce_mode: str = "stop"
    notify: bool = True
    show_pane_notice: bool = True
    exempt_agents: list[str] = field(default_factory=list)
    exempt_child_subagents: bool = True
    per_agent_max: dict[str, int] = field(default_factory=dict)

    def normalized(self) -> LimitConfig:
        count_mode = self.count_mode if self.count_mode in VALID_COUNT_MODES else "open"
        enforce_mode = (
            self.enforce_mode if self.enforce_mode in VALID_ENFORCE_MODES else "stop"
        )
        max_agents = max(0, int(self.max_agents))
        exempt: list[str] = []
        seen: set[str] = set()
        for a in self.exempt_agents or []:
            norm_a = normalize_agent_id(str(a))
            if norm_a and norm_a not in seen:
                seen.add(norm_a)
                exempt.append(norm_a)
        per_agent = _normalize_per_agent_max(self.per_agent_max)
        return LimitConfig(
            enabled=bool(self.enabled),
            max_agents=max_agents,
            count_mode=count_mode,
            enforce_mode=enforce_mode,
            notify=bool(self.notify),
            show_pane_notice=bool(self.show_pane_notice),
            exempt_agents=exempt,
            exempt_child_subagents=bool(self.exempt_child_subagents),
            per_agent_max=per_agent,
        )


def config_dir() -> Path:
    override = os.environ.get("HERDR_AGENT_LIMIT_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    env_dir = os.environ.get("HERDR_PLUGIN_CONFIG_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".config" / "herdr" / "plugins" / "config" / PLUGIN_ID


def state_dir() -> Path:
    override = os.environ.get("HERDR_AGENT_LIMIT_STATE_DIR")
    if override:
        return Path(override).expanduser()
    env_dir = os.environ.get("HERDR_PLUGIN_STATE_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    return config_dir()


def config_path() -> Path:
    return config_dir() / "config.json"


def state_path() -> Path:
    return state_dir() / "state.json"


def lock_path() -> Path:
    return state_dir() / "agent-limit.lock"


def tabbar_path() -> Path:
    return config_dir() / "tabbar.txt"


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


@contextlib.contextmanager
def state_lock() -> Iterator[None]:
    path = lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def load_config(persist_default: bool = True) -> LimitConfig:
    path = config_path()
    if not path.exists():
        cfg = LimitConfig()
        if persist_default:
            with contextlib.suppress(OSError):
                save_config(cfg)
        return cfg
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return LimitConfig()
        return LimitConfig(
            enabled=raw.get("enabled", True),
            max_agents=raw.get("max_agents", 3),
            count_mode=raw.get("count_mode", "open"),
            enforce_mode=raw.get("enforce_mode", "stop"),
            notify=raw.get("notify", True),
            show_pane_notice=raw.get("show_pane_notice", True),
            exempt_agents=raw.get("exempt_agents", []),
            exempt_child_subagents=raw.get("exempt_child_subagents", True),
            per_agent_max=raw.get("per_agent_max", {}),
        ).normalized()
    except (OSError, ValueError, TypeError):
        return LimitConfig()


def save_config(cfg: LimitConfig) -> LimitConfig:
    norm = cfg.normalized()
    _atomic_write_text(config_path(), json.dumps(asdict(norm), indent=2) + "\n")
    return norm


def load_state() -> dict[str, Any]:
    path = state_path()
    default: dict[str, Any] = {
        "known_panes": {},
        "active_panes": {},
        "recently_stopped": {},
    }
    if not path.exists():
        return default
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return default
        for key in default:
            if not isinstance(raw.get(key), dict):
                raw[key] = {}
        return raw
    except (OSError, ValueError):
        return default


def save_state(state: dict[str, Any]) -> None:
    _atomic_write_text(state_path(), json.dumps(state, indent=2) + "\n")


def format_badge(cfg: LimitConfig, counted: int) -> str:
    if not cfg.enabled:
        return "Agents OFF"
    if cfg.max_agents <= 0:
        return f"Agents {counted}/inf"
    suffix = " FULL" if counted >= cfg.max_agents else ""
    return f"Agents {counted}/{cfg.max_agents}{suffix}"


def write_tabbar_badge(cfg: LimitConfig, counted: int) -> str:
    text = format_badge(cfg, counted)
    with contextlib.suppress(OSError):
        _atomic_write_text(tabbar_path(), text + "\n")
    return text

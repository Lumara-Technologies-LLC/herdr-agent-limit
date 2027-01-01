from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from typing import Any

from . import __version__
from .agents import AGENT_ALIASES, AGENT_LABELS, agent_label, normalize_agent_id
from .config import (
    LimitConfig,
    format_badge,
    load_config,
    load_state,
    save_state,
    state_lock,
    write_tabbar_badge,
)
from .herdr_cli import HerdrClient, HerdrError

ACTIVE_STATUSES = frozenset({"working", "blocked"})
SHELL_NAMES = frozenset({"zsh", "bash", "sh", "fish", "dash", "tcsh", "csh", "ksh", "nu"})
RECENT_STOP_COOLDOWN_S = 3.0
MAX_PPID_DEPTH = 64

__all__ = [
    "AGENT_ALIASES",
    "AGENT_LABELS",
    "ACTIVE_STATUSES",
    "normalize_agent_id",
    "agent_label",
    "parse_event_payload",
    "agent_kind",
    "is_exempt",
    "is_pane_child",
    "is_child_subagent",
    "exempt_reason",
    "matches_count_mode",
    "count_matching_agents",
    "check_limits",
    "format_elapsed",
    "format_agent_summary",
    "build_status_payload",
    "stop_pane_agent",
    "write_tty_notice",
    "refresh_badge",
    "handle_event",
]


def parse_event_payload(raw_override: str | None = None) -> dict[str, Any]:
    raw = raw_override if raw_override is not None else os.environ.get("HERDR_PLUGIN_EVENT_JSON", "").strip()
    if not raw and raw_override is None and not sys.stdin.isatty():
        with contextlib.suppress(OSError):
            raw = sys.stdin.read().strip()

    payload: dict[str, Any] = {}
    if raw:
        with contextlib.suppress(ValueError):
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                # Herdr sends EventEnvelope: {"event": "...", "data": {...}}
                if isinstance(parsed.get("data"), dict):
                    payload = dict(parsed["data"])
                    if "event" in parsed and "event" not in payload:
                        payload["event"] = parsed["event"]
                else:
                    payload = parsed

    if "pane_id" not in payload and os.environ.get("HERDR_PANE_ID"):
        payload["pane_id"] = os.environ["HERDR_PANE_ID"]
    if "workspace_id" not in payload and os.environ.get("HERDR_WORKSPACE_ID"):
        payload["workspace_id"] = os.environ["HERDR_WORKSPACE_ID"]
    return payload


def agent_raw_kind(agent_info: dict[str, Any]) -> str:
    return str(agent_info.get("agent") or agent_info.get("display_agent") or "agent").strip()


def agent_kind(agent_info: dict[str, Any]) -> str:
    norm = normalize_agent_id(agent_raw_kind(agent_info))
    return norm or "agent"


def _parse_since_ts(raw_since: Any, fallback: float) -> float:
    if raw_since is None or isinstance(raw_since, bool):
        return fallback
    try:
        val = float(raw_since)
    except (TypeError, ValueError):
        return fallback
    if val <= 0:
        return fallback
    if val > 1e12:
        val /= 1000.0
    return val


def format_elapsed(seconds: float) -> str:
    secs = max(0, int(seconds))
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m"
    if secs < 86400:
        hours = secs // 3600
        mins = (secs % 3600) // 60
        return f"{hours}h{mins}m"
    days = secs // 86400
    hours = (secs % 86400) // 3600
    return f"{days}d{hours}h"


def _extract_session_id(*sources: dict[str, Any] | None) -> str | None:
    for src in sources:
        if not isinstance(src, dict):
            continue
        for key in ("agent_session_id", "session_id"):
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _extract_fg_pids(proc_info: dict[str, Any]) -> list[int]:
    if not isinstance(proc_info, dict):
        return []
    shell_pid = proc_info.get("shell_pid")
    my_pid = os.getpid()
    pids: list[int] = []
    for proc in proc_info.get("foreground_processes") or []:
        if not isinstance(proc, dict):
            continue
        pid = proc.get("pid")
        name = str(proc.get("name") or "").strip().lower()
        if not isinstance(pid, int) or pid <= 1:
            continue
        if pid in (shell_pid, my_pid):
            continue
        if name in SHELL_NAMES:
            continue
        if pid not in pids:
            pids.append(pid)
    return pids


def _snapshot_ppid_map() -> dict[int, int]:
    try:
        proc = subprocess.run(
            ["ps", "-eo", "pid=,ppid="],
            capture_output=True,
            text=True,
            timeout=1.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if proc.returncode != 0:
        return {}
    ppid_map: dict[int, int] = {}
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
        except ValueError:
            continue
        if pid > 0:
            ppid_map[pid] = ppid
    return ppid_map


def _check_explicit_subagent_metadata(
    event_payload: dict[str, Any] | None,
    agent_info: dict[str, Any] | None,
    known_panes: dict[str, Any],
    pane_id: str,
) -> tuple[bool, str | None]:
    sources = [s for s in (event_payload, agent_info) if isinstance(s, dict)]
    parent_pane_id: str | None = None
    for src in sources:
        raw_parent = src.get("parent_pane_id")
        if isinstance(raw_parent, str) and raw_parent.strip():
            cand = raw_parent.strip()
            if cand != pane_id:
                parent_pane_id = cand
                if cand in known_panes:
                    return True, cand
                break

    for src in sources:
        if src.get("is_subagent") is True or src.get("subagent") is True:
            return True, parent_pane_id or "metadata"

    for src in sources:
        sub_type = src.get("subagent_type")
        if isinstance(sub_type, str) and sub_type.strip():
            return True, parent_pane_id or f"subagent:{sub_type.strip()}"

    for src in sources:
        parent_session = src.get("parent_session_id")
        if isinstance(parent_session, str) and parent_session.strip():
            target = parent_session.strip()
            for other_id, entry in known_panes.items():
                if other_id == pane_id or not isinstance(entry, dict):
                    continue
                if entry.get("session_id") == target:
                    return True, other_id
            return True, f"session:{target}"

    return False, None


def is_child_subagent(
    event_payload: dict[str, Any] | None,
    proc_info: dict[str, Any] | None,
    known_panes: dict[str, Any],
    ppid_map: dict[int, int] | None,
    *,
    agent_info: dict[str, Any] | None = None,
    pane_id: str = "",
) -> tuple[bool, str | None]:
    cur_pane_id = pane_id
    if not cur_pane_id and isinstance(event_payload, dict):
        cur_pane_id = str(event_payload.get("pane_id") or "")
    if not cur_pane_id and isinstance(agent_info, dict):
        cur_pane_id = str(agent_info.get("pane_id") or "")

    explicit, explicit_parent = _check_explicit_subagent_metadata(
        event_payload,
        agent_info,
        known_panes,
        cur_pane_id,
    )
    if explicit:
        return True, explicit_parent

    candidate_pids = _extract_fg_pids(proc_info or {})
    if not candidate_pids or not ppid_map:
        return False, None

    ancestor_pid_to_pane: dict[int, str] = {}
    known_shell_pids: set[int] = set()
    for other_id, entry in known_panes.items():
        if other_id == cur_pane_id or not isinstance(entry, dict):
            continue
        sh_pid = entry.get("shell_pid")
        if isinstance(sh_pid, int) and sh_pid > 1:
            known_shell_pids.add(sh_pid)
        for p in entry.get("pids") or []:
            if isinstance(p, int) and p > 1 and p != sh_pid:
                ancestor_pid_to_pane[p] = other_id

    if not ancestor_pid_to_pane:
        return False, None

    for pid in candidate_pids:
        cur = pid
        visited: set[int] = {cur}
        for _ in range(MAX_PPID_DEPTH):
            ppid = ppid_map.get(cur)
            if ppid is None or ppid <= 1 or ppid in visited:
                break
            if ppid in known_shell_pids:
                break
            if ppid in ancestor_pid_to_pane:
                return True, ancestor_pid_to_pane[ppid]
            visited.add(ppid)
            cur = ppid

    return False, None


def is_pane_child(agent_info: dict[str, Any], state: dict[str, Any] | None = None) -> tuple[bool, str | None]:
    pane_id = str(agent_info.get("pane_id") or "")
    known_panes = (state or {}).get("known_panes", {}) if isinstance(state, dict) else {}
    entry = known_panes.get(pane_id) if isinstance(known_panes, dict) else None
    if isinstance(entry, dict) and entry.get("is_child") is True:
        parent = entry.get("parent_pane_id")
        return True, str(parent) if parent else None
    explicit, parent = _check_explicit_subagent_metadata(None, agent_info, known_panes, pane_id)
    if explicit:
        return True, parent
    return False, None


def is_exempt(agent_info: dict[str, Any], cfg: LimitConfig) -> bool:
    if not cfg.exempt_agents:
        return False
    exempt_set = {normalize_agent_id(a) for a in cfg.exempt_agents if normalize_agent_id(a)}
    names = {
        normalize_agent_id(str(agent_info.get("agent") or "")),
        normalize_agent_id(str(agent_info.get("display_agent") or "")),
    }
    names.discard("")
    return bool(names & exempt_set)


def exempt_reason(
    agent_info: dict[str, Any],
    cfg: LimitConfig,
    state: dict[str, Any] | None = None,
) -> str | None:
    if is_exempt(agent_info, cfg):
        return "exempt_agent"
    if cfg.exempt_child_subagents:
        child, _ = is_pane_child(agent_info, state)
        if child:
            return "child_subagent"
    return None


def matches_count_mode(
    agent_info: dict[str, Any],
    cfg: LimitConfig,
    state: dict[str, Any] | None = None,
) -> bool:
    if exempt_reason(agent_info, cfg, state) is not None:
        return False
    if cfg.count_mode == "active":
        return str(agent_info.get("agent_status") or "").lower() in ACTIVE_STATUSES
    return True


def count_matching_agents(
    agents: list[dict[str, Any]],
    cfg: LimitConfig,
    state: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    return [a for a in agents if matches_count_mode(a, cfg, state)]


def _has_any_limit(cfg: LimitConfig) -> bool:
    if cfg.max_agents > 0:
        return True
    return any(int(v) > 0 for v in (cfg.per_agent_max or {}).values())


def check_limits(
    event_agent_info: dict[str, Any],
    other_agents: list[dict[str, Any]],
    cfg: LimitConfig,
    state: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    norm_kind = agent_kind(event_agent_info)
    other_counted = [a for a in other_agents if matches_count_mode(a, cfg, state)]
    if cfg.max_agents > 0 and len(other_counted) >= cfg.max_agents:
        return {
            "scope": "global",
            "limit": cfg.max_agents,
            "count": len(other_counted),
            "agent": norm_kind,
            "offenders": other_counted,
        }
    agent_cap = int((cfg.per_agent_max or {}).get(norm_kind, 0))
    if agent_cap > 0:
        other_same = [a for a in other_counted if agent_kind(a) == norm_kind]
        if len(other_same) >= agent_cap:
            return {
                "scope": "per_agent",
                "limit": agent_cap,
                "count": len(other_same),
                "agent": norm_kind,
                "offenders": other_same,
            }
    return None


def format_agent_summary(agents: list[dict[str, Any]], workspaces: dict[str, str], limit: int = 4) -> str:
    items: list[str] = []
    for a in agents[:limit]:
        kind = agent_kind(a)
        ws_id = str(a.get("workspace_id") or "")
        ws = workspaces.get(ws_id, ws_id)
        pane_id = str(a.get("pane_id") or "")
        label = f"{kind} ({ws or pane_id})" if ws else f"{kind} ({pane_id})"
        items.append(label)
    extra = len(agents) - len(items)
    summary = ", ".join(items)
    if extra > 0:
        summary += f" +{extra} more"
    return summary


def build_status_payload(
    client: HerdrClient,
    cfg: LimitConfig | None = None,
    state: dict[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    cfg = cfg if cfg is not None else load_config()
    state = state if state is not None else load_state()
    ts_now = time.time() if now is None else now
    agents = client.list_agents()
    workspaces = client.list_workspaces()
    known_panes = state.get("known_panes", {}) if isinstance(state, dict) else {}

    rows: list[dict[str, Any]] = []
    per_agent_counts: dict[str, int] = {}
    counted = 0

    for a in agents:
        pane_id = str(a.get("pane_id") or "")
        ws_id = str(a.get("workspace_id") or "")
        ws_label = workspaces.get(ws_id, ws_id)
        raw_agent = agent_raw_kind(a)
        norm_agent = normalize_agent_id(raw_agent) or "agent"
        label = agent_label(raw_agent)
        status = str(a.get("agent_status") or "unknown").lower()

        known = known_panes.get(pane_id) if isinstance(known_panes.get(pane_id), dict) else {}
        raw_since = known.get("status_since")
        if raw_since is None:
            raw_since = a.get("since")
        status_since = _parse_since_ts(raw_since, ts_now)
        elapsed_seconds = max(0, int(ts_now - status_since))
        elapsed_label = format_elapsed(elapsed_seconds)

        reason = exempt_reason(a, cfg, state)
        child_flag, parent_pane_id = is_pane_child(a, state)
        is_counted = matches_count_mode(a, cfg, state)
        if is_counted:
            counted += 1
            per_agent_counts[norm_agent] = per_agent_counts.get(norm_agent, 0) + 1

        rows.append(
            {
                "pane_id": pane_id,
                "workspace_id": ws_id,
                "workspace": ws_label,
                "agent": norm_agent,
                "raw_agent": raw_agent,
                "label": label,
                "status": status,
                "status_since": status_since,
                "elapsed_seconds": elapsed_seconds,
                "elapsed_label": elapsed_label,
                "counted": is_counted,
                "exempt_reason": reason,
                "is_child": child_flag,
                "parent_pane_id": parent_pane_id,
                "cwd": a.get("foreground_cwd") or a.get("cwd") or "",
            }
        )

    active_per_agent_caps = {k: int(v) for k, v in cfg.per_agent_max.items() if int(v) > 0}
    at_limit = bool(cfg.enabled and cfg.max_agents > 0 and counted >= cfg.max_agents)
    at_per_agent_limits = sorted(
        k
        for k, cap in active_per_agent_caps.items()
        if cfg.enabled and per_agent_counts.get(k, 0) >= cap
    )

    return {
        "version": __version__,
        "enabled": cfg.enabled,
        "count_mode": cfg.count_mode,
        "enforce_mode": cfg.enforce_mode,
        "max_agents": cfg.max_agents,
        "per_agent_max": active_per_agent_caps,
        "exempt_agents": list(cfg.exempt_agents),
        "exempt_child_subagents": cfg.exempt_child_subagents,
        "counted": counted,
        "total": len(agents),
        "per_agent_counts": dict(sorted(per_agent_counts.items())),
        "at_limit": at_limit,
        "at_per_agent_limits": at_per_agent_limits,
        "badge": format_badge(cfg, counted),
        "agents": rows,
    }


def _pid_alive(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        proc = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=1.0,
            check=False,
        )
        stat = proc.stdout.strip()
        if not stat or stat.startswith("Z"):
            return False
    except (OSError, subprocess.SubprocessError):
        pass
    return True


def _any_alive(pids: list[int]) -> bool:
    return any(_pid_alive(p) for p in pids)


def _signal_targets(fg_pgid: int | None, pids: list[int], sig: int) -> bool:
    sent = False
    if fg_pgid is not None and fg_pgid > 1:
        try:
            os.killpg(fg_pgid, sig)
            sent = True
        except (ProcessLookupError, PermissionError, OSError):
            pass
    if not sent:
        for pid in pids:
            if pid <= 1:
                continue
            try:
                os.kill(pid, sig)
                sent = True
            except (ProcessLookupError, PermissionError, OSError):
                pass
    return sent


def write_tty_notice(tty_path: str | None, lines: list[str]) -> None:
    if not tty_path:
        return
    if not tty_path.startswith("/dev/"):
        if "/" in tty_path:
            return
        tty_path = f"/dev/{tty_path}"
    banner = "\r\n" + "\r\n".join(lines) + "\r\n"
    try:
        fd = os.open(tty_path, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            os.write(fd, banner.encode("utf-8", errors="replace"))
        finally:
            os.close(fd)
    except OSError:
        pass


def stop_pane_agent(
    client: HerdrClient,
    pane_id: str,
    notice_lines: list[str],
    show_pane_notice: bool = True,
    process_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    info = process_info if process_info is not None else {}
    if not info:
        with contextlib.suppress(HerdrError):
            info = client.pane_process_info(pane_id)

    shell_pid = info.get("shell_pid")
    fg_pgid = info.get("foreground_process_group_id")
    tty_path = info.get("tty")

    my_pgrp = os.getpgrp()
    target_pids = _extract_fg_pids(info)
    fg_procs = info.get("foreground_processes") or []

    safe_pgid: int | None = None
    if (
        isinstance(fg_pgid, int)
        and fg_pgid > 1
        and fg_pgid != shell_pid
        and fg_pgid != my_pgrp
        and (target_pids or not fg_procs)
    ):
        safe_pgid = fg_pgid

    stopped = False
    if safe_pgid is not None or target_pids:
        sent = _signal_targets(safe_pgid, target_pids, signal.SIGTERM)
        if sent:
            deadline = time.monotonic() + 0.8
            while time.monotonic() < deadline and _any_alive(target_pids):
                time.sleep(0.08)

        if target_pids and _any_alive(target_pids):
            with contextlib.suppress(HerdrError):
                client.send_keys(pane_id, ["ctrl+c", "ctrl+c"])
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline and _any_alive(target_pids):
                time.sleep(0.08)

        if target_pids and _any_alive(target_pids):
            _signal_targets(safe_pgid, target_pids, signal.SIGKILL)
            deadline = time.monotonic() + 0.3
            while time.monotonic() < deadline and _any_alive(target_pids):
                time.sleep(0.05)

        stopped = not (target_pids and _any_alive(target_pids))
    else:
        # Fallback if process-info had no foreground process list yet
        with contextlib.suppress(HerdrError):
            client.send_keys(pane_id, ["ctrl+c", "ctrl+c"])
            stopped = True

    if show_pane_notice:
        write_tty_notice(tty_path, notice_lines)

    return {
        "stopped": stopped,
        "fg_pgid": safe_pgid,
        "pids": target_pids,
        "tty": tty_path,
    }


def _upsert_known_pane(
    state: dict[str, Any],
    pane_id: str,
    agent_raw: str,
    now: float,
    *,
    status: str | None = None,
    since: Any = None,
    proc_info: dict[str, Any] | None = None,
    is_child: bool | None = None,
    parent_pane_id: str | None = None,
    session_id: str | None = None,
    preserve_status_since: bool = True,
) -> dict[str, Any]:
    if not pane_id:
        return {}
    existing = state["known_panes"].get(pane_id)
    entry: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}
    entry.setdefault("first_seen", now)
    norm_agent = normalize_agent_id(agent_raw) or "agent"
    entry["agent"] = norm_agent
    entry["raw_agent"] = str(agent_raw).strip() or norm_agent

    new_status = status.strip().lower() if isinstance(status, str) and status.strip() else None
    if new_status is not None:
        prev_status = entry.get("last_status")
        if not preserve_status_since or prev_status != new_status or "status_since" not in entry:
            entry["last_status"] = new_status
            entry["status_since"] = _parse_since_ts(since, now)
    elif "status_since" not in entry:
        entry["last_status"] = str(entry.get("last_status") or "unknown").lower()
        entry["status_since"] = _parse_since_ts(since, now)

    if isinstance(proc_info, dict) and proc_info:
        sh_pid = proc_info.get("shell_pid")
        if isinstance(sh_pid, int) and sh_pid > 1:
            entry["shell_pid"] = sh_pid
        fg_pids = _extract_fg_pids(proc_info)
        if fg_pids:
            entry["pids"] = fg_pids

    if is_child is not None:
        entry["is_child"] = bool(is_child)
        entry["parent_pane_id"] = parent_pane_id
    else:
        entry.setdefault("is_child", False)
        entry.setdefault("parent_pane_id", None)

    if session_id:
        entry["session_id"] = session_id

    state["known_panes"][pane_id] = entry
    return entry


def _prune_state(state: dict[str, Any], live_agents: list[dict[str, Any]], now: float) -> None:
    live_ids = {str(a.get("pane_id")) for a in live_agents if a.get("pane_id")}
    active_ids = {
        str(a.get("pane_id"))
        for a in live_agents
        if a.get("pane_id") and str(a.get("agent_status") or "").lower() in ACTIVE_STATUSES
    }
    state["known_panes"] = {k: v for k, v in state["known_panes"].items() if k in live_ids}
    state["active_panes"] = {k: v for k, v in state["active_panes"].items() if k in active_ids}
    state["recently_stopped"] = {
        k: v
        for k, v in state["recently_stopped"].items()
        if isinstance(v, dict) and (now - float(v.get("ts", 0))) < RECENT_STOP_COOLDOWN_S * 2
    }


def _is_duplicate_stop(
    state: dict[str, Any],
    pane_id: str,
    fg_pgid: int | None,
    pids: list[int],
    now: float,
) -> bool:
    prev = state["recently_stopped"].get(pane_id)
    if not isinstance(prev, dict):
        return False
    if (now - float(prev.get("ts", 0))) > RECENT_STOP_COOLDOWN_S:
        return False
    prev_pids = set(prev.get("pids") or [])
    prev_pgid = prev.get("fg_pgid")
    if pids and prev_pids and (set(pids) & prev_pids):
        return True
    if fg_pgid is not None and prev_pgid is not None and fg_pgid == prev_pgid:
        return True
    return False


def _record_agent_panes(
    state: dict[str, Any],
    agents: list[dict[str, Any]],
    now: float,
    client: HerdrClient | None = None,
    capture_proc_info: bool = False,
) -> None:
    for a in agents:
        pane_id = str(a.get("pane_id") or "")
        if not pane_id:
            continue
        raw = agent_raw_kind(a)
        status = str(a.get("agent_status") or "unknown").lower()
        proc_info: dict[str, Any] | None = None
        if capture_proc_info and client is not None:
            with contextlib.suppress(HerdrError):
                proc_info = client.pane_process_info(pane_id)
        _upsert_known_pane(
            state,
            pane_id,
            raw,
            now,
            status=status,
            since=a.get("since"),
            proc_info=proc_info,
            session_id=_extract_session_id(a),
            preserve_status_since=True,
        )
        if status in ACTIVE_STATUSES:
            state["active_panes"].setdefault(pane_id, {"agent": normalize_agent_id(raw) or "agent", "first_active": now})


def _enforce_open_detection(
    client: HerdrClient,
    cfg: LimitConfig,
    state: dict[str, Any],
    live_agents: list[dict[str, Any]],
    pane_id: str,
    detected_agent: str,
    now: float,
    event_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    already_known = pane_id in state["known_panes"]
    event_agent_info = next(
        (a for a in live_agents if str(a.get("pane_id")) == pane_id),
        {"pane_id": pane_id, "agent": detected_agent, "agent_status": "unknown"},
    )
    status = str(event_agent_info.get("agent_status") or "unknown").lower()
    since = event_agent_info.get("since")
    if since is None and isinstance(event_payload, dict):
        since = event_payload.get("since")
    session_id = _extract_session_id(event_payload, event_agent_info)

    if (
        not cfg.enabled
        or not _has_any_limit(cfg)
        or already_known
        or is_exempt(event_agent_info, cfg)
    ):
        if pane_id:
            early_proc_info: dict[str, Any] = {}
            if not already_known and cfg.exempt_child_subagents:
                with contextlib.suppress(HerdrError):
                    early_proc_info = client.pane_process_info(pane_id)
            _upsert_known_pane(
                state,
                pane_id,
                str(detected_agent),
                now,
                status=status,
                since=since,
                proc_info=early_proc_info,
                session_id=session_id,
                preserve_status_since=already_known,
            )
        save_state(state)
        counted = len(count_matching_agents(live_agents, cfg, state))
        write_tabbar_badge(cfg, counted)
        return {"action": "allowed", "pane_id": pane_id, "count": counted}

    proc_info: dict[str, Any] = {}
    if pane_id and cfg.exempt_child_subagents:
        with contextlib.suppress(HerdrError):
            proc_info = client.pane_process_info(pane_id)
        ppid_map = _snapshot_ppid_map() if _extract_fg_pids(proc_info) else {}
        child_flag, parent_id = is_child_subagent(
            event_payload,
            proc_info,
            state["known_panes"],
            ppid_map,
            agent_info=event_agent_info,
            pane_id=pane_id,
        )
        if child_flag:
            _upsert_known_pane(
                state,
                pane_id,
                str(detected_agent),
                now,
                status=status,
                since=since,
                proc_info=proc_info,
                is_child=True,
                parent_pane_id=parent_id,
                session_id=session_id,
                preserve_status_since=False,
            )
            save_state(state)
            counted = len(count_matching_agents(live_agents, cfg, state))
            write_tabbar_badge(cfg, counted)
            return {
                "action": "allowed",
                "exempt_reason": "child_subagent",
                "parent_pane_id": parent_id,
                "pane_id": pane_id,
                "count": counted,
            }

    other_agents = [a for a in live_agents if str(a.get("pane_id")) != pane_id]
    breach: dict[str, Any] | None = None
    if cfg.count_mode == "open":
        breach = check_limits(event_agent_info, other_agents, cfg, state)
    elif cfg.count_mode == "active" and status in ACTIVE_STATUSES:
        breach = check_limits(event_agent_info, other_agents, cfg, state)

    if breach is None:
        if pane_id and not proc_info:
            with contextlib.suppress(HerdrError):
                proc_info = client.pane_process_info(pane_id)
        _upsert_known_pane(
            state,
            pane_id,
            str(detected_agent),
            now,
            status=status,
            since=since,
            proc_info=proc_info,
            is_child=False,
            parent_pane_id=None,
            session_id=session_id,
            preserve_status_since=False,
        )
        if status in ACTIVE_STATUSES:
            state["active_panes"][pane_id] = {
                "agent": normalize_agent_id(detected_agent) or "agent",
                "first_active": now,
            }
        save_state(state)
        other_counted = [a for a in other_agents if matches_count_mode(a, cfg, state)]
        counted = len(other_counted) + (1 if matches_count_mode(event_agent_info, cfg, state) else 0)
        write_tabbar_badge(cfg, counted)
        return {"action": "allowed", "pane_id": pane_id, "count": counted}

    if not proc_info:
        with contextlib.suppress(HerdrError):
            proc_info = client.pane_process_info(pane_id)

    fg_pgid = proc_info.get("foreground_process_group_id")
    fg_pids = _extract_fg_pids(proc_info)

    if _is_duplicate_stop(state, pane_id, fg_pgid, fg_pids, now):
        save_state(state)
        return {"action": "deduped", "pane_id": pane_id}

    workspaces = client.list_workspaces()
    scope = str(breach["scope"])
    limit_val = int(breach["limit"])
    count_now = int(breach["count"])
    offenders = list(breach["offenders"])
    norm_agent = str(breach["agent"])
    display_label = agent_label(detected_agent)
    active_summary = format_agent_summary(offenders, workspaces)
    global_count_now = len([a for a in other_agents if matches_count_mode(a, cfg, state)])

    if cfg.enforce_mode == "stop":
        if scope == "per_agent":
            notice_head = f"[agent-limit] Blocked {display_label}: per-agent limit reached ({count_now}/{limit_val})."
            notify_title = f"Per-agent limit reached for {display_label} ({count_now}/{limit_val})"
        else:
            notice_head = f"[agent-limit] Blocked {display_label}: {count_now}/{limit_val} agents already running."
            notify_title = f"Agent limit reached ({count_now}/{limit_val})"
        notice = [
            f"\033[1;31m{notice_head}\033[0m",
            f"\033[33mFinish one first: {active_summary}\033[0m",
            "\033[2mTip: open Agent Limit manager to raise the cap or jump to an agent.\033[0m",
        ]
        stop_res = stop_pane_agent(
            client,
            pane_id,
            notice_lines=notice,
            show_pane_notice=cfg.show_pane_notice,
            process_info=proc_info,
        )
        state["recently_stopped"][pane_id] = {
            "ts": now,
            "fg_pgid": stop_res.get("fg_pgid"),
            "pids": stop_res.get("pids") or fg_pids,
        }
        state["known_panes"].pop(pane_id, None)
        state["active_panes"].pop(pane_id, None)
        save_state(state)
        write_tabbar_badge(cfg, global_count_now)

        if cfg.notify:
            with contextlib.suppress(HerdrError):
                client.notify(
                    notify_title,
                    body=f"Stopped {display_label} in {pane_id}. Finish one of: {active_summary}",
                    sound="request",
                )
        result: dict[str, Any] = {
            "action": "stopped",
            "pane_id": pane_id,
            "agent": norm_agent,
            "raw_agent": detected_agent,
            "scope": scope,
            "count": count_now,
            "max_agents": limit_val,
        }
        return result

    _upsert_known_pane(
        state,
        pane_id,
        str(detected_agent),
        now,
        status=status,
        since=since,
        proc_info=proc_info,
        is_child=False,
        parent_pane_id=None,
        session_id=session_id,
        preserve_status_since=False,
    )
    save_state(state)
    total_now = count_now + 1
    global_total_now = global_count_now + (1 if matches_count_mode(event_agent_info, cfg, state) else 0)
    write_tabbar_badge(cfg, global_total_now)
    if scope == "per_agent":
        warn_line = f"[agent-limit] Warning: {display_label} per-agent limit exceeded ({total_now}/{limit_val})."
        notify_title = f"Per-agent limit exceeded for {display_label} ({total_now}/{limit_val})"
    else:
        warn_line = f"[agent-limit] Warning: {total_now}/{limit_val} agents running ({display_label})."
        notify_title = f"Agent limit exceeded ({total_now}/{limit_val})"
    if cfg.show_pane_notice:
        write_tty_notice(
            proc_info.get("tty"),
            [f"\033[1;33m{warn_line}\033[0m"],
        )
    if cfg.notify:
        with contextlib.suppress(HerdrError):
            client.notify(
                notify_title,
                body=f"Started {display_label} in {pane_id} (warn-only mode). Running: {active_summary}",
                sound="none",
            )
    return {
        "action": "warned",
        "pane_id": pane_id,
        "agent": norm_agent,
        "raw_agent": detected_agent,
        "scope": scope,
        "count": total_now,
        "max_agents": limit_val,
    }


def refresh_badge(client: HerdrClient, cfg: LimitConfig | None = None) -> tuple[str, list[dict[str, Any]]]:
    cfg = cfg or load_config()
    state = load_state()
    try:
        agents = client.list_agents()
    except HerdrError:
        agents = []
    counted = len(count_matching_agents(agents, cfg, state))
    badge = write_tabbar_badge(cfg, counted)
    return badge, agents


def handle_event(event_name: str, payload: dict[str, Any], client: HerdrClient | None = None) -> dict[str, Any]:
    client = client or HerdrClient()
    now = time.time()

    with state_lock():
        cfg = load_config()
        state = load_state()

        try:
            live_agents = client.list_agents()
        except HerdrError as exc:
            return {"action": "error", "error": str(exc)}

        if event_name == "startup":
            # Seed all restored/existing agents so restarts never kill saved sessions.
            state["known_panes"] = {}
            state["active_panes"] = {}
            state["recently_stopped"] = {}
            _record_agent_panes(
                state,
                live_agents,
                now,
                client=client,
                capture_proc_info=cfg.exempt_child_subagents,
            )
            if cfg.exempt_child_subagents:
                ppid_map = _snapshot_ppid_map()
                for pane_id, entry in list(state["known_panes"].items()):
                    if not isinstance(entry, dict):
                        continue
                    fg_pids = entry.get("pids") or []
                    if not fg_pids:
                        continue
                    proc_info = {
                        "shell_pid": entry.get("shell_pid"),
                        "foreground_processes": [{"pid": p, "name": ""} for p in fg_pids],
                    }
                    agent_info = next(
                        (a for a in live_agents if str(a.get("pane_id")) == pane_id),
                        {"pane_id": pane_id, "agent": entry.get("raw_agent") or entry.get("agent")},
                    )
                    child_flag, parent_id = is_child_subagent(
                        None,
                        proc_info,
                        state["known_panes"],
                        ppid_map,
                        agent_info=agent_info,
                        pane_id=pane_id,
                    )
                    if child_flag:
                        _upsert_known_pane(
                            state,
                            pane_id,
                            str(entry.get("raw_agent") or entry.get("agent") or "agent"),
                            now,
                            status=entry.get("last_status"),
                            since=entry.get("status_since"),
                            proc_info=proc_info,
                            is_child=True,
                            parent_pane_id=parent_id,
                            session_id=entry.get("session_id"),
                            preserve_status_since=True,
                        )
            save_state(state)
            counted = len(count_matching_agents(live_agents, cfg, state))
            write_tabbar_badge(cfg, counted)
            return {"action": "seeded", "count": counted}

        if event_name in ("pane.closed", "pane.exited", "workspace.closed"):
            pane_id = str(payload.get("pane_id") or "")
            if pane_id:
                state["known_panes"].pop(pane_id, None)
                state["active_panes"].pop(pane_id, None)
                state["recently_stopped"].pop(pane_id, None)
            _prune_state(state, live_agents, now)
            save_state(state)
            counted = len(count_matching_agents(live_agents, cfg, state))
            write_tabbar_badge(cfg, counted)
            return {"action": "cleaned", "count": counted}

        if event_name == "pane.agent_detected":
            pane_id = str(payload.get("pane_id") or "")
            released = bool(payload.get("released", False))
            detected_agent = payload.get("agent")

            if released or not detected_agent:
                if pane_id:
                    state["known_panes"].pop(pane_id, None)
                    state["active_panes"].pop(pane_id, None)
                _prune_state(state, live_agents, now)
                save_state(state)
                counted = len(count_matching_agents(live_agents, cfg, state))
                write_tabbar_badge(cfg, counted)
                return {"action": "released", "pane_id": pane_id, "count": counted}

            _prune_state(state, live_agents, now)
            return _enforce_open_detection(
                client=client,
                cfg=cfg,
                state=state,
                live_agents=live_agents,
                pane_id=pane_id,
                detected_agent=str(detected_agent),
                now=now,
                event_payload=payload,
            )

        if event_name == "pane.agent_status_changed":
            pane_id = str(payload.get("pane_id") or "")
            new_status = str(payload.get("agent_status") or "").lower()
            raw_agent = payload.get("agent") or payload.get("display_agent")
            detected_agent = str(raw_agent or "agent")
            event_since = payload.get("since")
            session_id = _extract_session_id(payload)

            _prune_state(state, live_agents, now)

            # Always track status_since transitions on known panes, even in open mode.
            if pane_id and pane_id in state["known_panes"]:
                existing = state["known_panes"][pane_id]
                prev_status = existing.get("last_status") if isinstance(existing, dict) else None
                if new_status and (new_status != prev_status or "status_since" not in existing):
                    existing["last_status"] = new_status
                    existing["status_since"] = _parse_since_ts(event_since, now)
                if raw_agent:
                    existing["agent"] = normalize_agent_id(str(raw_agent)) or "agent"
                    existing["raw_agent"] = str(raw_agent)
                if session_id:
                    existing["session_id"] = session_id

            if not cfg.enabled or not _has_any_limit(cfg):
                save_state(state)
                counted = len(count_matching_agents(live_agents, cfg, state))
                write_tabbar_badge(cfg, counted)
                return {"action": "noop", "count": counted}

            if cfg.count_mode == "open":
                # Catch agents registered via pane.report_agent (integrations) even if
                # pane.agent_detected wasn't emitted first.
                if pane_id and raw_agent and pane_id not in state["known_panes"]:
                    return _enforce_open_detection(
                        client=client,
                        cfg=cfg,
                        state=state,
                        live_agents=live_agents,
                        pane_id=pane_id,
                        detected_agent=detected_agent,
                        now=now,
                        event_payload=payload,
                    )
                save_state(state)
                counted = len(count_matching_agents(live_agents, cfg, state))
                write_tabbar_badge(cfg, counted)
                return {"action": "noop", "count": counted}

            if new_status not in ACTIVE_STATUSES:
                state["active_panes"].pop(pane_id, None)
                save_state(state)
                counted = len(count_matching_agents(live_agents, cfg, state))
                write_tabbar_badge(cfg, counted)
                return {"action": "settled", "pane_id": pane_id, "count": counted}

            already_active = pane_id in state["active_panes"]
            event_agent_info = next(
                (a for a in live_agents if str(a.get("pane_id")) == pane_id),
                {"pane_id": pane_id, "agent": detected_agent, "agent_status": new_status},
            )
            active_proc_info: dict[str, Any] | None = None
            if pane_id and pane_id not in state["known_panes"]:
                if cfg.exempt_child_subagents:
                    active_proc_info = {}
                    with contextlib.suppress(HerdrError):
                        active_proc_info = client.pane_process_info(pane_id)
                _upsert_known_pane(
                    state,
                    pane_id,
                    detected_agent,
                    now,
                    status=new_status,
                    since=event_since if event_since is not None else event_agent_info.get("since"),
                    proc_info=active_proc_info,
                    session_id=session_id or _extract_session_id(event_agent_info),
                    preserve_status_since=False,
                )

            if already_active or is_exempt(event_agent_info, cfg):
                state["active_panes"][pane_id] = {
                    "agent": normalize_agent_id(detected_agent) or "agent",
                    "first_active": now,
                }
                save_state(state)
                counted = len(count_matching_agents(live_agents, cfg, state))
                write_tabbar_badge(cfg, counted)
                return {"action": "allowed", "pane_id": pane_id, "count": counted}

            if cfg.exempt_child_subagents:
                child_already, parent_already = is_pane_child(event_agent_info, state)
                if not child_already:
                    if active_proc_info is None:
                        proc_info = {}
                        with contextlib.suppress(HerdrError):
                            proc_info = client.pane_process_info(pane_id)
                    else:
                        proc_info = active_proc_info
                    ppid_map = _snapshot_ppid_map() if _extract_fg_pids(proc_info) else {}
                    child_already, parent_already = is_child_subagent(
                        payload,
                        proc_info,
                        state["known_panes"],
                        ppid_map,
                        agent_info=event_agent_info,
                        pane_id=pane_id,
                    )
                    if child_already:
                        _upsert_known_pane(
                            state,
                            pane_id,
                            detected_agent,
                            now,
                            status=new_status,
                            since=event_since,
                            proc_info=proc_info,
                            is_child=True,
                            parent_pane_id=parent_already,
                            session_id=session_id,
                            preserve_status_since=True,
                        )
                if child_already:
                    save_state(state)
                    counted = len(count_matching_agents(live_agents, cfg, state))
                    write_tabbar_badge(cfg, counted)
                    return {
                        "action": "allowed",
                        "exempt_reason": "child_subagent",
                        "parent_pane_id": parent_already,
                        "pane_id": pane_id,
                        "count": counted,
                    }

            other_agents = [a for a in live_agents if str(a.get("pane_id")) != pane_id]
            breach = check_limits(event_agent_info, other_agents, cfg, state)
            if breach is None:
                state["active_panes"][pane_id] = {
                    "agent": normalize_agent_id(detected_agent) or "agent",
                    "first_active": now,
                }
                save_state(state)
                other_active = [a for a in other_agents if matches_count_mode(a, cfg, state)]
                counted = len(other_active) + 1
                write_tabbar_badge(cfg, counted)
                return {"action": "allowed", "pane_id": pane_id, "count": counted}

            # Over active-agent limit! In active mode, interrupt the turn cleanly rather than killing the session.
            workspaces = client.list_workspaces()
            scope = str(breach["scope"])
            limit_val = int(breach["limit"])
            count_now = int(breach["count"])
            offenders = list(breach["offenders"])
            norm_agent = str(breach["agent"])
            display_label = agent_label(detected_agent)
            active_summary = format_agent_summary(offenders, workspaces)
            global_count_now = len([a for a in other_agents if matches_count_mode(a, cfg, state)])

            if cfg.enforce_mode == "stop":
                with contextlib.suppress(HerdrError):
                    client.send_keys(pane_id, ["esc", "ctrl+c"])
                state["active_panes"].pop(pane_id, None)
                save_state(state)
                write_tabbar_badge(cfg, global_count_now)
                if cfg.notify:
                    if scope == "per_agent":
                        title = f"Per-agent active limit reached for {display_label} ({count_now}/{limit_val})"
                    else:
                        title = f"Active agent limit reached ({count_now}/{limit_val})"
                    with contextlib.suppress(HerdrError):
                        client.notify(
                            title,
                            body=f"Interrupted {display_label} in {pane_id}. Working: {active_summary}",
                            sound="request",
                        )
                return {
                    "action": "interrupted",
                    "pane_id": pane_id,
                    "agent": norm_agent,
                    "raw_agent": detected_agent,
                    "scope": scope,
                    "count": count_now,
                    "max_agents": limit_val,
                }

            state["active_panes"][pane_id] = {"agent": norm_agent, "first_active": now}
            save_state(state)
            write_tabbar_badge(cfg, global_count_now + 1)
            if cfg.notify:
                if scope == "per_agent":
                    title = f"Per-agent active limit exceeded for {display_label} ({count_now + 1}/{limit_val})"
                else:
                    title = f"Active agent limit exceeded ({count_now + 1}/{limit_val})"
                with contextlib.suppress(HerdrError):
                    client.notify(
                        title,
                        body=f"{display_label} in {pane_id} started working (warn-only).",
                        sound="none",
                    )
            return {
                "action": "warned",
                "pane_id": pane_id,
                "agent": norm_agent,
                "raw_agent": detected_agent,
                "scope": scope,
                "count": count_now + 1,
                "max_agents": limit_val,
            }

        # Unknown event: just refresh badge
        counted = len(count_matching_agents(live_agents, cfg, state))
        write_tabbar_badge(cfg, counted)
        return {"action": "ignored", "badge": format_badge(cfg, counted)}

# herdr-agent-limit

`herdr-agent-limit` (v0.2.0) is a pure-stdlib Herdr plugin that caps concurrent AI coding agents using PID-ancestry and metadata-based subagent exemption, independent per-agent caps, and live status timers. It ships an interactive curses popup manager, tab-bar badge output, and a read-only CLI status command with `--json` support.

## Safety Rails

1. Never kill a login shell PID or already-seeded sessions on `startup` or when lowering `max_agents`; `stop_pane_agent()` must exclude `shell_pid`, shell names, and the plugin's own process group, and `startup` must seed all live panes without terminating them.
2. Keep Python 3.9+ standard-library-only compatibility across all runtime and test modules; use `from __future__ import annotations` and add zero third-party dependencies.
3. Preserve zero-write behavior in `bin/agent_limit.py status` and `status --json` (`load_config(persist_default=False)`, no `save_state()`, and no `tabbar.txt` writes), even before first startup.
4. Never commit personal hostnames, private mesh IPs, local home paths, emojis, em dashes, or AI attribution in code, docs, commits, or PR text.

## Key Files

| Path | Role |
| --- | --- |
| `herdr-plugin.toml` | Herdr plugin manifest (v0.2.0): event hooks, `manager` popup (`width = 84`, `height = 22`), and actions |
| `bin/agent_limit.py` | CLI entry point for `event`, `tui`, `open-manager`, `toggle`, `adjust`, `set`, `status`, `notify-status`, and `badge` |
| `agent_limit/agents.py` | Agent alias normalization (`AGENT_ALIASES`, `normalize_agent_id()`) and UI display labels (`AGENT_LABELS`, `agent_label()`) |
| `agent_limit/config.py` | `LimitConfig` dataclass, atomic JSON config/state persistence, `state_lock()`, and tab-bar badge formatting |
| `agent_limit/enforcer.py` | Event handling, startup seeding, subagent detection (`is_child_subagent()`), limit precedence (`check_limits()`), process stopping, and `build_status_payload()` |
| `agent_limit/tui.py` | Interactive curses popup manager with elapsed timers, `[sub]` markers, per-agent cap display, and `[c]` subagent toggle |
| `tests/test_enforcer.py` | Unit test suite covering startup seeding, PID-ancestry exemption, metadata guards, per-agent precedence, timers, and CLI contracts |

## Build and Test Commands

```bash
/usr/bin/python3 -m py_compile agent_limit/*.py bin/agent_limit.py tests/test_enforcer.py
python3 -m unittest discover -s tests -v
python3 bin/agent_limit.py status --json
```

## Repo Conventions

- Normalize agent IDs with `normalize_agent_id()` before matching `exempt_agents`, `per_agent_max`, summaries, or counts; retain `raw_agent` in `status --json`.
- Evaluate `per_agent_max` breaches before global `max_agents` breaches in `check_limits()` when `agent_cap > 0` so overlapping breaches report `scope: "per_agent"`.
- In `is_child_subagent()`, treat any non-self `parent_pane_id` from `event_payload` or `agent_info` as child-subagent evidence, even if that parent pane is not yet in `known_panes`.
- Run tests against isolated temp config/state dirs (`HERDR_AGENT_LIMIT_CONFIG_DIR`, `HERDR_AGENT_LIMIT_STATE_DIR`) and a fake Herdr CLI (`HERDR_BIN_PATH`).
- Keep docs and CLI flags synchronized with `herdr-plugin.toml`, `agent_limit/__init__.py`, and `bin/agent_limit.py`.

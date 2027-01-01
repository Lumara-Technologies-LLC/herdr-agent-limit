from __future__ import annotations

import contextlib
import curses
import os
import time
from typing import Any

from .agents import agent_label
from .config import (
    LimitConfig,
    load_config,
    load_state,
    save_config,
    write_tabbar_badge,
)
from .enforcer import (
    _parse_since_ts,
    agent_raw_kind,
    count_matching_agents,
    format_elapsed,
    is_pane_child,
    matches_count_mode,
)
from .herdr_cli import HerdrClient, HerdrError


STATUS_GLYPHS = {
    "working": "*",
    "blocked": "!",
    "done": "v",
    "idle": "o",
    "unknown": "?",
}


def _short_cwd(path: str | None, max_len: int = 24) -> str:
    if not path:
        return ""
    home = os.path.expanduser("~")
    if path.startswith(home):
        path = "~" + path[len(home) :]
    if len(path) <= max_len:
        return path
    return "..." + path[-(max_len - 3) :]


def _format_per_agent_caps(cfg: LimitConfig) -> str:
    items = [f"{agent_label(k)}={v}" for k, v in sorted(cfg.per_agent_max.items()) if int(v) > 0]
    return ", ".join(items) if items else "none"


def _init_colors() -> None:
    if not curses.has_colors():
        return
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(1, curses.COLOR_CYAN, -1)     # title / accent
    curses.init_pair(2, curses.COLOR_GREEN, -1)    # ok / enabled
    curses.init_pair(3, curses.COLOR_YELLOW, -1)   # at limit / blocked
    curses.init_pair(4, curses.COLOR_RED, -1)      # over limit / off
    curses.init_pair(5, curses.COLOR_MAGENTA, -1)  # selected / highlight
    curses.init_pair(6, curses.COLOR_WHITE, -1)    # muted / default


def _safe_addstr(win: Any, y: int, x: int, text: str, attr: int = 0) -> None:
    h, w = win.getmaxyx()
    if y < 0 or y >= h or x >= w:
        return
    avail = max(0, w - x - 1)
    if avail <= 0:
        return
    with contextlib.suppress(curses.error):
        win.addnstr(y, x, text, avail, attr)


def run_tui(client: HerdrClient | None = None) -> int:
    client = client or HerdrClient()

    def _main(stdscr: Any) -> int:
        with contextlib.suppress(curses.error):
            curses.curs_set(0)
        stdscr.keypad(True)
        stdscr.timeout(1500)
        _init_colors()

        cfg = load_config()
        state: dict[str, Any] = load_state()
        agents: list[dict[str, Any]] = []
        workspaces: dict[str, str] = {}
        selected = 0
        message = ""
        message_ts = 0.0

        def reload_live() -> None:
            nonlocal agents, workspaces, selected, state, message, message_ts
            state = load_state()
            try:
                agents = client.list_agents()
                workspaces = client.list_workspaces()
            except HerdrError as exc:
                message = f"Herdr error: {exc}"
                message_ts = time.monotonic()
            if agents:
                selected = max(0, min(selected, len(agents) - 1))
            else:
                selected = 0
            counted = len(count_matching_agents(agents, cfg, state))
            write_tabbar_badge(cfg, counted)

        def persist(msg: str) -> None:
            nonlocal cfg, message, message_ts
            cfg = save_config(cfg)
            counted = len(count_matching_agents(agents, cfg, state))
            write_tabbar_badge(cfg, counted)
            message = msg
            message_ts = time.monotonic()

        reload_live()

        while True:
            stdscr.erase()
            h, w = stdscr.getmaxyx()
            now = time.time()
            known_panes = state.get("known_panes", {}) if isinstance(state, dict) else {}
            counted_agents = count_matching_agents(agents, cfg, state)
            counted = len(counted_agents)

            # Header
            status_tag = "[ON]" if cfg.enabled else "[OFF]"
            status_attr = curses.color_pair(2) | curses.A_BOLD if cfg.enabled else curses.color_pair(4) | curses.A_BOLD
            _safe_addstr(stdscr, 1, 2, "HERDR AGENT LIMIT", curses.color_pair(1) | curses.A_BOLD)
            _safe_addstr(stdscr, 1, 21, status_tag, status_attr)

            # Live usage meter
            limit_str = "Unlimited" if cfg.max_agents <= 0 else str(cfg.max_agents)
            if not cfg.enabled:
                meter_attr = curses.color_pair(6) | curses.A_DIM
            elif cfg.max_agents > 0 and counted > cfg.max_agents:
                meter_attr = curses.color_pair(4) | curses.A_BOLD
            elif cfg.max_agents > 0 and counted == cfg.max_agents:
                meter_attr = curses.color_pair(3) | curses.A_BOLD
            else:
                meter_attr = curses.color_pair(2) | curses.A_BOLD

            usage_label = f"Running: {counted} / {limit_str}"
            if cfg.max_agents > 0 and counted >= cfg.max_agents and cfg.enabled:
                usage_label += "  (LIMIT REACHED)"
            _safe_addstr(stdscr, 3, 2, usage_label, meter_attr)

            # Settings summary
            count_desc = "All open agents (must exit to free slot)" if cfg.count_mode == "open" else "Working/blocked only"
            enforce_desc = "Auto-stop new over-limit agents" if cfg.enforce_mode == "stop" else "Warn only (toast)"
            sub_desc = "exempt" if cfg.exempt_child_subagents else "counted"
            caps_desc = _format_per_agent_caps(cfg)
            _safe_addstr(stdscr, 4, 2, f"Count mode  [m]: {count_desc}", curses.color_pair(6))
            _safe_addstr(stdscr, 5, 2, f"Enforcement [e]: {enforce_desc}", curses.color_pair(6))
            _safe_addstr(stdscr, 6, 2, f"Subagents   [c]: {sub_desc}  |  Per-agent caps: {caps_desc}", curses.color_pair(6))
            _safe_addstr(stdscr, 7, 2, "-" * max(10, w - 4), curses.A_DIM)

            # Active agents table
            _safe_addstr(stdscr, 8, 2, f"Open Agents ({len(agents)} total, {counted} counted):", curses.A_BOLD)
            list_top = 9
            list_bottom = max(list_top + 1, h - 5)
            visible_rows = max(1, list_bottom - list_top)

            if not agents:
                _safe_addstr(stdscr, list_top + 1, 4, "No agents currently running.", curses.A_DIM)
            else:
                scroll_offset = 0
                if selected >= visible_rows:
                    scroll_offset = selected - visible_rows + 1
                for idx in range(scroll_offset, min(len(agents), scroll_offset + visible_rows)):
                    row_y = list_top + (idx - scroll_offset)
                    a = agents[idx]
                    label = agent_label(agent_raw_kind(a))[:11]
                    st = str(a.get("agent_status") or "unknown").lower()
                    glyph = STATUS_GLYPHS.get(st, "?")
                    ws_id = str(a.get("workspace_id") or "")
                    ws_label = workspaces.get(ws_id, ws_id)[:12]
                    pane_id = str(a.get("pane_id") or "")
                    known = known_panes.get(pane_id) if isinstance(known_panes.get(pane_id), dict) else {}
                    raw_since = known.get("status_since")
                    if raw_since is None:
                        raw_since = a.get("since")
                    elapsed = format_elapsed(now - _parse_since_ts(raw_since, now))
                    is_child, _ = is_pane_child(a, state)
                    sub_badge = "[sub] " if is_child else ""
                    cwd_budget = max(8, w - 65 - len(sub_badge))
                    cwd = _short_cwd(a.get("foreground_cwd") or a.get("cwd"), max_len=cwd_budget)
                    in_cap = matches_count_mode(a, cfg, state)
                    mark = "*" if in_cap else " "
                    line = (
                        f"{mark} [{glyph} {st:<7} {elapsed:>5}] {label:<11} "
                        f"{ws_label:<12} {pane_id:<7} {sub_badge}{cwd}"
                    )
                    if idx == selected:
                        _safe_addstr(stdscr, row_y, 2, f"> {line}", curses.A_REVERSE | curses.color_pair(5))
                    else:
                        attr = curses.color_pair(3) if st == "blocked" else curses.color_pair(6)
                        if not in_cap:
                            attr |= curses.A_DIM
                        _safe_addstr(stdscr, row_y, 2, f"  {line}", attr)

            # Footer controls & transient status message
            _safe_addstr(stdscr, h - 4, 2, "-" * max(10, w - 4), curses.A_DIM)
            if message and (time.monotonic() - message_ts) < 4.0:
                _safe_addstr(stdscr, h - 3, 2, message, curses.color_pair(1))
            else:
                _safe_addstr(
                    stdscr,
                    h - 3,
                    2,
                    "[+/-] Limit  [1-9] Set  [0] Unlimited  [Space] On/Off",
                    curses.A_DIM,
                )
            _safe_addstr(
                stdscr,
                h - 2,
                2,
                "[m] Count  [e] Enforce  [c] Subagents  [Enter] Jump  [r] Refresh  [q] Close",
                curses.A_DIM,
            )

            stdscr.refresh()
            key = stdscr.getch()
            if key == -1:
                reload_live()
                continue

            if key in (ord("q"), ord("Q"), 27):
                return 0
            if key in (ord("r"), ord("R")):
                reload_live()
                message = "Refreshed."
                message_ts = time.monotonic()
            elif key in (ord("+"), ord("="), curses.KEY_RIGHT):
                cfg = LimitConfig(**{**cfg.__dict__, "max_agents": cfg.max_agents + 1})
                persist(f"Limit set to {cfg.max_agents}")
            elif key in (ord("-"), ord("_"), curses.KEY_LEFT):
                new_val = max(1, cfg.max_agents - 1) if cfg.max_agents > 1 else 1
                cfg = LimitConfig(**{**cfg.__dict__, "max_agents": new_val})
                persist(f"Limit set to {cfg.max_agents}")
            elif ord("1") <= key <= ord("9"):
                val = key - ord("0")
                cfg = LimitConfig(**{**cfg.__dict__, "max_agents": val, "enabled": True})
                persist(f"Limit set to {val}")
            elif key == ord("0"):
                cfg = LimitConfig(**{**cfg.__dict__, "max_agents": 0})
                persist("Limit set to Unlimited (0)")
            elif key in (ord(" "), ord("t"), ord("T")):
                cfg = LimitConfig(**{**cfg.__dict__, "enabled": not cfg.enabled})
                persist("Agent Limit ENABLED" if cfg.enabled else "Agent Limit PAUSED")
            elif key in (ord("m"), ord("M")):
                nxt = "active" if cfg.count_mode == "open" else "open"
                cfg = LimitConfig(**{**cfg.__dict__, "count_mode": nxt})
                persist(f"Count mode: {'all open agents' if nxt == 'open' else 'working/blocked only'}")
            elif key in (ord("e"), ord("E")):
                nxt = "warn" if cfg.enforce_mode == "stop" else "stop"
                cfg = LimitConfig(**{**cfg.__dict__, "enforce_mode": nxt})
                persist(f"Enforcement: {'auto-stop' if nxt == 'stop' else 'warn only'}")
            elif key in (ord("c"), ord("C")):
                nxt_sub = not cfg.exempt_child_subagents
                cfg = LimitConfig(**{**cfg.__dict__, "exempt_child_subagents": nxt_sub})
                persist(f"Subagents: {'exempt' if nxt_sub else 'counted'}")
            elif key in (curses.KEY_UP, ord("k")):
                if agents:
                    selected = max(0, selected - 1)
            elif key in (curses.KEY_DOWN, ord("j")):
                if agents:
                    selected = min(len(agents) - 1, selected + 1)
            elif key in (curses.KEY_ENTER, 10, 13):
                if agents and 0 <= selected < len(agents):
                    target = str(agents[selected].get("pane_id") or "")
                    if target:
                        try:
                            client.focus_agent(target)
                            return 0
                        except HerdrError as exc:
                            message = f"Could not focus {target}: {exc}"
                            message_ts = time.monotonic()

    return curses.wrapper(_main)

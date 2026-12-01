from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from typing import Any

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


def agent_kind(agent_info: dict[str, Any]) -> str:
    return str(agent_info.get("agent") or agent_info.get("display_agent") or "agent").strip()


def is_exempt(agent_info: dict[str, Any], cfg: LimitConfig) -> bool:
    if not cfg.exempt_agents:
        return False
    names = {
        str(agent_info.get("agent") or "").strip().lower(),
        str(agent_info.get("display_agent") or "").strip().lower(),
    }
    return bool(names & set(cfg.exempt_agents))


def matches_count_mode(agent_info: dict[str, Any], cfg: LimitConfig) -> bool:
    if is_exempt(agent_info, cfg):
        return False
    if cfg.count_mode == "active":
        return str(agent_info.get("agent_status") or "").lower() in ACTIVE_STATUSES
    return True


def count_matching_agents(agents: list[dict[str, Any]], cfg: LimitConfig) -> list[dict[str, Any]]:
    return [a for a in agents if matches_count_mode(a, cfg)]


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
    fg_procs = info.get("foreground_processes") or []

    my_pid = os.getpid()
    my_pgrp = os.getpgrp()

    target_pids: list[int] = []
    for proc in fg_procs:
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
        target_pids.append(pid)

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


def _record_agent_panes(state: dict[str, Any], agents: list[dict[str, Any]], now: float) -> None:
    for a in agents:
        pid = str(a.get("pane_id") or "")
        if not pid:
            continue
        state["known_panes"].setdefault(pid, {"agent": agent_kind(a), "first_seen": now})
        if str(a.get("agent_status") or "").lower() in ACTIVE_STATUSES:
            state["active_panes"].setdefault(pid, {"agent": agent_kind(a), "first_active": now})


def _enforce_open_detection(
    client: HerdrClient,
    cfg: LimitConfig,
    state: dict[str, Any],
    live_agents: list[dict[str, Any]],
    pane_id: str,
    detected_agent: str,
    now: float,
) -> dict[str, Any]:
    already_known = pane_id in state["known_panes"]
    event_agent_info = next(
        (a for a in live_agents if str(a.get("pane_id")) == pane_id),
        {"pane_id": pane_id, "agent": detected_agent, "agent_status": "unknown"},
    )
    if (
        not cfg.enabled
        or cfg.max_agents <= 0
        or already_known
        or is_exempt(event_agent_info, cfg)
    ):
        if pane_id:
            state["known_panes"][pane_id] = {"agent": str(detected_agent), "first_seen": now}
        save_state(state)
        counted = len(count_matching_agents(live_agents, cfg))
        write_tabbar_badge(cfg, counted)
        return {"action": "allowed", "pane_id": pane_id, "count": counted}

    # Count all OTHER matching live agents (race-free regardless of whether pane_id is in list yet)
    other_counted = [
        a
        for a in live_agents
        if str(a.get("pane_id")) != pane_id and matches_count_mode(a, cfg)
    ]

    should_enforce = cfg.count_mode == "open" and len(other_counted) >= cfg.max_agents
    if not should_enforce and cfg.count_mode == "active":
        status = str(event_agent_info.get("agent_status") or "").lower()
        should_enforce = status in ACTIVE_STATUSES and len(other_counted) >= cfg.max_agents

    if not should_enforce:
        state["known_panes"][pane_id] = {"agent": str(detected_agent), "first_seen": now}
        if str(event_agent_info.get("agent_status") or "").lower() in ACTIVE_STATUSES:
            state["active_panes"][pane_id] = {"agent": str(detected_agent), "first_active": now}
        save_state(state)
        counted = len(other_counted) + (1 if matches_count_mode(event_agent_info, cfg) else 0)
        write_tabbar_badge(cfg, counted)
        return {"action": "allowed", "pane_id": pane_id, "count": counted}

    proc_info: dict[str, Any] = {}
    with contextlib.suppress(HerdrError):
        proc_info = client.pane_process_info(pane_id)

    fg_pgid = proc_info.get("foreground_process_group_id")
    shell_pid = proc_info.get("shell_pid")
    fg_pids = [
        p["pid"]
        for p in (proc_info.get("foreground_processes") or [])
        if isinstance(p, dict)
        and isinstance(p.get("pid"), int)
        and p["pid"] != shell_pid
        and str(p.get("name") or "").lower() not in SHELL_NAMES
    ]

    if _is_duplicate_stop(state, pane_id, fg_pgid, fg_pids, now):
        save_state(state)
        return {"action": "deduped", "pane_id": pane_id}

    workspaces = client.list_workspaces()
    active_summary = format_agent_summary(other_counted, workspaces)
    count_now = len(other_counted)

    if cfg.enforce_mode == "stop":
        notice = [
            f"\033[1;31m[agent-limit] Blocked {detected_agent}: {count_now}/{cfg.max_agents} agents already running.\033[0m",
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
        write_tabbar_badge(cfg, count_now)

        if cfg.notify:
            with contextlib.suppress(HerdrError):
                client.notify(
                    f"Agent limit reached ({count_now}/{cfg.max_agents})",
                    body=f"Stopped {detected_agent} in {pane_id}. Finish one of: {active_summary}",
                    sound="request",
                )
        return {
            "action": "stopped",
            "pane_id": pane_id,
            "agent": detected_agent,
            "count": count_now,
            "max_agents": cfg.max_agents,
        }

    state["known_panes"][pane_id] = {"agent": str(detected_agent), "first_seen": now}
    save_state(state)
    total_now = count_now + 1
    write_tabbar_badge(cfg, total_now)
    if cfg.show_pane_notice:
        write_tty_notice(
            proc_info.get("tty"),
            [
                f"\033[1;33m[agent-limit] Warning: {total_now}/{cfg.max_agents} agents running ({detected_agent}).\033[0m",
            ],
        )
    if cfg.notify:
        with contextlib.suppress(HerdrError):
            client.notify(
                f"Agent limit exceeded ({total_now}/{cfg.max_agents})",
                body=f"Started {detected_agent} in {pane_id} (warn-only mode). Running: {active_summary}",
                sound="none",
            )
    return {
        "action": "warned",
        "pane_id": pane_id,
        "agent": detected_agent,
        "count": total_now,
        "max_agents": cfg.max_agents,
    }


def refresh_badge(client: HerdrClient, cfg: LimitConfig | None = None) -> tuple[str, list[dict[str, Any]]]:
    cfg = cfg or load_config()
    try:
        agents = client.list_agents()
    except HerdrError:
        agents = []
    counted = len(count_matching_agents(agents, cfg))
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
            _record_agent_panes(state, live_agents, now)
            save_state(state)
            counted = len(count_matching_agents(live_agents, cfg))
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
            counted = len(count_matching_agents(live_agents, cfg))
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
                counted = len(count_matching_agents(live_agents, cfg))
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
            )

        if event_name == "pane.agent_status_changed":
            pane_id = str(payload.get("pane_id") or "")
            new_status = str(payload.get("agent_status") or "").lower()
            raw_agent = payload.get("agent") or payload.get("display_agent")
            detected_agent = str(raw_agent or "agent")

            _prune_state(state, live_agents, now)

            if not cfg.enabled or cfg.max_agents <= 0:
                save_state(state)
                counted = len(count_matching_agents(live_agents, cfg))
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
                    )
                save_state(state)
                counted = len(count_matching_agents(live_agents, cfg))
                write_tabbar_badge(cfg, counted)
                return {"action": "noop", "count": counted}

            if new_status not in ACTIVE_STATUSES:
                state["active_panes"].pop(pane_id, None)
                save_state(state)
                counted = len(count_matching_agents(live_agents, cfg))
                write_tabbar_badge(cfg, counted)
                return {"action": "settled", "pane_id": pane_id, "count": counted}

            already_active = pane_id in state["active_panes"]
            event_agent_info = next(
                (a for a in live_agents if str(a.get("pane_id")) == pane_id),
                {"pane_id": pane_id, "agent": detected_agent, "agent_status": new_status},
            )
            if already_active or is_exempt(event_agent_info, cfg):
                state["active_panes"][pane_id] = {"agent": detected_agent, "first_active": now}
                save_state(state)
                counted = len(count_matching_agents(live_agents, cfg))
                write_tabbar_badge(cfg, counted)
                return {"action": "allowed", "pane_id": pane_id, "count": counted}

            other_active = [
                a
                for a in live_agents
                if str(a.get("pane_id")) != pane_id and matches_count_mode(a, cfg)
            ]
            if len(other_active) < cfg.max_agents:
                state["active_panes"][pane_id] = {"agent": detected_agent, "first_active": now}
                save_state(state)
                counted = len(other_active) + 1
                write_tabbar_badge(cfg, counted)
                return {"action": "allowed", "pane_id": pane_id, "count": counted}

            # Over active-agent limit! In active mode, interrupt the turn cleanly rather than killing the session.
            workspaces = client.list_workspaces()
            active_summary = format_agent_summary(other_active, workspaces)
            count_now = len(other_active)

            if cfg.enforce_mode == "stop":
                with contextlib.suppress(HerdrError):
                    client.send_keys(pane_id, ["esc", "ctrl+c"])
                state["active_panes"].pop(pane_id, None)
                save_state(state)
                write_tabbar_badge(cfg, count_now)
                if cfg.notify:
                    with contextlib.suppress(HerdrError):
                        client.notify(
                            f"Active agent limit reached ({count_now}/{cfg.max_agents})",
                            body=f"Interrupted {detected_agent} in {pane_id}. Working: {active_summary}",
                            sound="request",
                        )
                return {
                    "action": "interrupted",
                    "pane_id": pane_id,
                    "agent": detected_agent,
                    "count": count_now,
                    "max_agents": cfg.max_agents,
                }

            state["active_panes"][pane_id] = {"agent": detected_agent, "first_active": now}
            save_state(state)
            write_tabbar_badge(cfg, count_now + 1)
            if cfg.notify:
                with contextlib.suppress(HerdrError):
                    client.notify(
                        f"Active agent limit exceeded ({count_now + 1}/{cfg.max_agents})",
                        body=f"{detected_agent} in {pane_id} started working (warn-only).",
                        sound="none",
                    )
            return {"action": "warned", "pane_id": pane_id, "count": count_now + 1}

        # Unknown event: just refresh badge
        counted = len(count_matching_agents(live_agents, cfg))
        write_tabbar_badge(cfg, counted)
        return {"action": "ignored", "badge": format_badge(cfg, counted)}

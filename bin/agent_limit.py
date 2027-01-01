#!/usr/bin/env python3
from __future__ import annotations

import argparse
import contextlib
import json
import sys
from pathlib import Path

# Allow running directly as `python3 bin/agent_limit.py` from any cwd.
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_limit.agents import normalize_agent_id  # noqa: E402
from agent_limit.config import (  # noqa: E402
    LimitConfig,
    format_badge,
    load_config,
    load_state,
    save_config,
    state_lock,
    tabbar_path,
    write_tabbar_badge,
)
from agent_limit.enforcer import (  # noqa: E402
    build_status_payload,
    count_matching_agents,
    format_agent_summary,
    handle_event,
    parse_event_payload,
    refresh_badge,
)
from agent_limit.herdr_cli import HerdrClient, HerdrError  # noqa: E402
from agent_limit.tui import run_tui  # noqa: E402


def _parse_per_agent_spec(raw: str) -> tuple[str, int]:
    if "=" not in raw:
        raise ValueError(f"invalid --per-agent value '{raw}', expected <agent>=<int>")
    agent_part, val_part = raw.split("=", 1)
    norm_agent = normalize_agent_id(agent_part)
    if not norm_agent:
        raise ValueError(f"invalid agent name in --per-agent '{raw}'")
    try:
        cap = int(val_part.strip())
    except ValueError as exc:
        raise ValueError(f"invalid integer cap in --per-agent '{raw}'") from exc
    if cap < 0:
        raise ValueError(f"per-agent cap must be >= 0 in '{raw}'")
    return norm_agent, cap


def cmd_event(args: argparse.Namespace) -> int:
    payload = parse_event_payload()
    result = handle_event(args.name, payload)
    if args.json:
        print(json.dumps(result))
    return 0


def cmd_tui(_args: argparse.Namespace) -> int:
    return run_tui()


def cmd_open_manager(_args: argparse.Namespace) -> int:
    client = HerdrClient()
    client.open_manager_pane()
    return 0


def cmd_toggle(_args: argparse.Namespace) -> int:
    client = HerdrClient()
    with state_lock():
        cfg = load_config()
        cfg = save_config(LimitConfig(**{**cfg.__dict__, "enabled": not cfg.enabled}))
        badge, _ = refresh_badge(client, cfg)
    status = f"Enabled (max {cfg.max_agents})" if cfg.enabled else "Paused"
    with contextlib.suppress(HerdrError):
        client.notify(f"Agent Limit: {status}", body=f"Status: {badge}", sound="none")
    print(badge)
    return 0


def cmd_adjust(args: argparse.Namespace) -> int:
    client = HerdrClient()
    raw = args.delta.strip()
    with state_lock():
        cfg = load_config()
        if raw.startswith("+"):
            new_max = max(1, cfg.max_agents + int(raw[1:]))
        elif raw.startswith("-"):
            new_max = max(1, cfg.max_agents - int(raw[1:]))
        else:
            new_max = max(0, int(raw))
        cfg = save_config(LimitConfig(**{**cfg.__dict__, "max_agents": new_max, "enabled": True}))
        badge, _ = refresh_badge(client, cfg)
    label = "Unlimited" if new_max == 0 else str(new_max)
    with contextlib.suppress(HerdrError):
        client.notify(f"Agent Limit: max {label}", body=f"Status: {badge}", sound="none")
    print(badge)
    return 0


def cmd_set(args: argparse.Namespace) -> int:
    client = HerdrClient()
    per_agent_updates: list[tuple[str, int]] = []
    for spec in args.per_agent or []:
        try:
            per_agent_updates.append(_parse_per_agent_spec(spec))
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    with state_lock():
        cfg = load_config()
        updates = dict(cfg.__dict__)
        updates["per_agent_max"] = dict(cfg.per_agent_max)
        if args.max_agents is not None:
            updates["max_agents"] = max(0, args.max_agents)
        if args.count_mode is not None:
            updates["count_mode"] = args.count_mode
        if args.enforce_mode is not None:
            updates["enforce_mode"] = args.enforce_mode
        if args.enabled is not None:
            updates["enabled"] = args.enabled == "on"
        for norm_agent, cap in per_agent_updates:
            if cap == 0:
                updates["per_agent_max"].pop(norm_agent, None)
            else:
                updates["per_agent_max"][norm_agent] = cap
        cfg = save_config(LimitConfig(**updates))
        badge, _ = refresh_badge(client, cfg)
    print(json.dumps({"config": cfg.__dict__, "badge": badge}, indent=2))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    client = HerdrClient()
    cfg = load_config(persist_default=False)
    state = load_state()
    try:
        payload = build_status_payload(client, cfg=cfg, state=state)
    except HerdrError as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(payload, indent=2))
        return 0

    limit_str = "unlimited" if payload["max_agents"] <= 0 else str(payload["max_agents"])
    caps_str = ", ".join(f"{k}={v}" for k, v in sorted(payload["per_agent_max"].items())) or "none"
    print(
        f"{payload['badge']} | mode={payload['count_mode']}/{payload['enforce_mode']} "
        f"| max={limit_str} | per_agent={caps_str} "
        f"| subagents={'exempt' if payload['exempt_child_subagents'] else 'counted'}"
    )
    agents = payload["agents"]
    if not agents:
        print("No agents currently running.")
        return 0
    for row in agents:
        mark = "*" if row["counted"] else " "
        tag = " [sub]" if row["is_child"] else (" [exempt]" if row["exempt_reason"] else "")
        print(
            f"{mark} [{row['status']:<7} {row['elapsed_label']:>5}] "
            f"{row['label']:<11} {row['workspace']:<12} {row['pane_id']:<7}{tag} {row['cwd']}"
        )
    return 0


def cmd_notify_status(_args: argparse.Namespace) -> int:
    client = HerdrClient()
    cfg = load_config()
    state = load_state()
    badge, agents = refresh_badge(client, cfg)
    counted = count_matching_agents(agents, cfg, state)
    workspaces = client.list_workspaces()
    if counted:
        summary = format_agent_summary(counted, workspaces, limit=6)
        body = f"Mode: {cfg.count_mode}/{cfg.enforce_mode}. Counted: {summary}"
    else:
        body = f"Mode: {cfg.count_mode}/{cfg.enforce_mode}. No agents running."
    with contextlib.suppress(HerdrError):
        client.notify(badge, body=body, sound="none")
    print(f"{badge} - {body}")
    return 0


def cmd_badge(args: argparse.Namespace) -> int:
    if not args.live:
        path = tabbar_path()
        if path.exists():
            text = path.read_text(encoding="utf-8").strip()
            if text:
                print(text)
                return 0
    cfg = load_config()
    state = load_state()
    client = HerdrClient()
    try:
        agents = client.list_agents()
        counted = len(count_matching_agents(agents, cfg, state))
        print(write_tabbar_badge(cfg, counted))
    except HerdrError:
        print(format_badge(cfg, 0))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent_limit", description="Herdr Agent Limit plugin")
    sub = parser.add_subparsers(dest="command", required=True)

    p_ev = sub.add_parser("event", help="Handle a Herdr plugin lifecycle event")
    p_ev.add_argument("name")
    p_ev.add_argument("--json", action="store_true")
    p_ev.set_defaults(func=cmd_event)

    p_tui = sub.add_parser("tui", help="Launch interactive popup manager")
    p_tui.set_defaults(func=cmd_tui)

    p_open = sub.add_parser("open-manager", help="Open manager popup via Herdr CLI")
    p_open.set_defaults(func=cmd_open_manager)

    p_tog = sub.add_parser("toggle", help="Toggle enforcement on/off")
    p_tog.set_defaults(func=cmd_toggle)

    p_adj = sub.add_parser("adjust", help="Adjust max agents (+1, -1, or absolute int)")
    p_adj.add_argument("delta")
    p_adj.set_defaults(func=cmd_adjust)

    p_set = sub.add_parser("set", help="Set plugin configuration fields")
    p_set.add_argument("--max", dest="max_agents", type=int)
    p_set.add_argument("--count-mode", choices=["open", "active"])
    p_set.add_argument("--enforce-mode", choices=["stop", "warn"])
    p_set.add_argument("--enabled", choices=["on", "off"])
    p_set.add_argument(
        "--per-agent",
        action="append",
        metavar="AGENT=INT",
        help="Set per-agent cap (repeatable; 0 removes/sets unlimited)",
    )
    p_set.set_defaults(func=cmd_set)

    p_status = sub.add_parser("status", help="Show read-only agent limit status")
    p_status.add_argument("--json", action="store_true", help="Output structured JSON")
    p_status.set_defaults(func=cmd_status)

    p_st = sub.add_parser("notify-status", help="Show status notification")
    p_st.set_defaults(func=cmd_notify_status)

    p_badge = sub.add_parser("badge", help="Print compact tab-bar badge")
    p_badge.add_argument("--live", action="store_true", help="Query Herdr directly instead of cache")
    p_badge.set_defaults(func=cmd_badge)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())

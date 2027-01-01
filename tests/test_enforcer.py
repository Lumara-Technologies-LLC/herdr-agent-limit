from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_limit import __version__  # noqa: E402
from agent_limit.agents import agent_label, normalize_agent_id  # noqa: E402
from agent_limit.config import LimitConfig, load_config, load_state, save_config, save_state, tabbar_path  # noqa: E402
from agent_limit.enforcer import (  # noqa: E402
    format_elapsed,
    handle_event,
    is_child_subagent,
    parse_event_payload,
)


class FakeHerdrClient:
    def __init__(self) -> None:
        self.agents: list[dict[str, Any]] = []
        self.workspaces: dict[str, str] = {"w1": "main", "w2": "api"}
        self.process_infos: dict[str, dict[str, Any]] = {}
        self.sent_keys: list[tuple[str, list[str]]] = []
        self.notifications: list[tuple[str, str, str]] = []

    def list_agents(self) -> list[dict[str, Any]]:
        return list(self.agents)

    def list_workspaces(self) -> dict[str, str]:
        return dict(self.workspaces)

    def pane_process_info(self, pane_id: str) -> dict[str, Any]:
        return dict(self.process_infos.get(pane_id, {}))

    def send_keys(self, pane_id: str, keys: list[str]) -> None:
        self.sent_keys.append((pane_id, list(keys)))

    def notify(self, title: str, body: str = "", sound: str = "none") -> None:
        self.notifications.append((title, body, sound))


def _write_fake_herdr(directory: Path, agents: list[dict[str, Any]], workspaces: list[dict[str, Any]]) -> Path:
    script = directory / "fake-herdr"
    body = textwrap.dedent(
        f"""\
        #!{sys.executable}
        import json, sys
        args = sys.argv[1:]
        if args == ["agent", "list"]:
            print(json.dumps({{"result": {{"agents": {agents!r}}}}}))
        elif args == ["workspace", "list"]:
            print(json.dumps({{"result": {{"workspaces": {workspaces!r}}}}}))
        else:
            print(json.dumps({{"result": {{}}}}))
        """
    )
    script.write_text(body, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


class EnforcerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.prev_cfg = os.environ.get("HERDR_AGENT_LIMIT_CONFIG_DIR")
        self.prev_state = os.environ.get("HERDR_AGENT_LIMIT_STATE_DIR")
        os.environ["HERDR_AGENT_LIMIT_CONFIG_DIR"] = self._tmp.name
        os.environ["HERDR_AGENT_LIMIT_STATE_DIR"] = self._tmp.name
        self.client = FakeHerdrClient()

    def tearDown(self) -> None:
        if self.prev_cfg is None:
            os.environ.pop("HERDR_AGENT_LIMIT_CONFIG_DIR", None)
        else:
            os.environ["HERDR_AGENT_LIMIT_CONFIG_DIR"] = self.prev_cfg
        if self.prev_state is None:
            os.environ.pop("HERDR_AGENT_LIMIT_STATE_DIR", None)
        else:
            os.environ["HERDR_AGENT_LIMIT_STATE_DIR"] = self.prev_state
        self._tmp.cleanup()

    def test_startup_seeds_existing_without_killing(self) -> None:
        save_config(LimitConfig(enabled=True, max_agents=1, count_mode="open", enforce_mode="stop"))
        self.client.agents = [
            {"pane_id": "w1:p1", "workspace_id": "w1", "agent": "claude", "agent_status": "idle"},
            {"pane_id": "w1:p2", "workspace_id": "w1", "agent": "codex", "agent_status": "working"},
        ]
        res = handle_event("startup", {}, client=self.client)
        self.assertEqual(res["action"], "seeded")
        self.assertEqual(res["count"], 2)
        self.assertEqual(self.client.notifications, [])
        self.assertEqual(tabbar_path().read_text(encoding="utf-8").strip(), "Agents 2/1 FULL")

        # Subsequent re-detection for already-known restored pane is allowed
        res2 = handle_event(
            "pane.agent_detected",
            {"pane_id": "w1:p2", "agent": "codex", "released": False},
            client=self.client,
        )
        self.assertEqual(res2["action"], "allowed")

    def test_over_limit_stops_real_process_and_allows_after_release(self) -> None:
        save_config(LimitConfig(enabled=True, max_agents=2, count_mode="open", enforce_mode="stop"))
        self.client.agents = [
            {"pane_id": "w1:p1", "workspace_id": "w1", "agent": "claude", "agent_status": "idle"},
            {"pane_id": "w2:p1", "workspace_id": "w2", "agent": "codex", "agent_status": "working"},
        ]
        handle_event("startup", {}, client=self.client)

        # Spawn a real isolated child process in its own process group simulating a 3rd agent
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            start_new_session=True,
        )
        try:
            pgid = os.getpgid(proc.pid)
            self.client.agents.append(
                {"pane_id": "w1:p3", "workspace_id": "w1", "agent": "agy", "agent_status": "idle"}
            )
            self.client.process_infos["w1:p3"] = {
                "pane_id": "w1:p3",
                "shell_pid": 999999,
                "foreground_process_group_id": pgid,
                "tty": None,
                "foreground_processes": [{"pid": proc.pid, "name": "agy"}],
            }

            res = handle_event(
                "pane.agent_detected",
                {"pane_id": "w1:p3", "agent": "agy", "released": False},
                client=self.client,
            )
            self.assertEqual(res["action"], "stopped")
            self.assertEqual(res["count"], 2)
            proc.wait(timeout=3)
            self.assertIsNotNone(proc.returncode)
            self.assertEqual(len(self.client.notifications), 1)
            self.assertIn("2/2", self.client.notifications[0][0])
            self.assertIn("claude (main)", self.client.notifications[0][1])

            # Duplicate event for same PID is deduped
            res_dup = handle_event(
                "pane.agent_detected",
                {"pane_id": "w1:p3", "agent": "agy", "released": False},
                client=self.client,
            )
            self.assertEqual(res_dup["action"], "deduped")
            self.assertEqual(len(self.client.notifications), 1)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)

        # Now user finishes w2:p1 (released) and removes it from live list
        self.client.agents = [
            {"pane_id": "w1:p1", "workspace_id": "w1", "agent": "claude", "agent_status": "idle"},
        ]
        rel = handle_event(
            "pane.agent_detected",
            {"pane_id": "w2:p1", "agent": "codex", "released": True},
            client=self.client,
        )
        self.assertEqual(rel["action"], "released")
        self.assertEqual(tabbar_path().read_text(encoding="utf-8").strip(), "Agents 1/2")

        # Starting a new agent in w1:p3 is now allowed!
        self.client.agents.append(
            {"pane_id": "w1:p3", "workspace_id": "w1", "agent": "agy", "agent_status": "idle"}
        )
        ok = handle_event(
            "pane.agent_detected",
            {"pane_id": "w1:p3", "agent": "agy", "released": False},
            client=self.client,
        )
        self.assertEqual(ok["action"], "allowed")
        self.assertIn("w1:p3", load_state()["known_panes"])
        self.assertEqual(tabbar_path().read_text(encoding="utf-8").strip(), "Agents 2/2 FULL")

    def test_retry_with_new_pid_in_same_pane_still_blocked(self) -> None:
        save_config(LimitConfig(enabled=True, max_agents=1, count_mode="open", enforce_mode="stop"))
        self.client.agents = [
            {"pane_id": "w1:p1", "workspace_id": "w1", "agent": "claude", "agent_status": "idle"},
        ]
        handle_event("startup", {}, client=self.client)

        for _ in range(2):
            proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                start_new_session=True,
            )
            try:
                pgid = os.getpgid(proc.pid)
                self.client.process_infos["w1:p2"] = {
                    "pane_id": "w1:p2",
                    "shell_pid": 999999,
                    "foreground_process_group_id": pgid,
                    "tty": None,
                    "foreground_processes": [{"pid": proc.pid, "name": "codex"}],
                }
                res = handle_event(
                    "pane.agent_detected",
                    {"pane_id": "w1:p2", "agent": "codex", "released": False},
                    client=self.client,
                )
                self.assertEqual(res["action"], "stopped")
                proc.wait(timeout=3)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=2)

        self.assertEqual(len(self.client.notifications), 2)

    def test_warn_mode_does_not_stop(self) -> None:
        save_config(LimitConfig(enabled=True, max_agents=1, count_mode="open", enforce_mode="warn"))
        self.client.agents = [
            {"pane_id": "w1:p1", "workspace_id": "w1", "agent": "claude", "agent_status": "idle"},
        ]
        handle_event("startup", {}, client=self.client)
        self.client.agents.append(
            {"pane_id": "w1:p2", "workspace_id": "w1", "agent": "codex", "agent_status": "idle"}
        )
        res = handle_event(
            "pane.agent_detected",
            {"pane_id": "w1:p2", "agent": "codex", "released": False},
            client=self.client,
        )
        self.assertEqual(res["action"], "warned")
        self.assertEqual(len(self.client.notifications), 1)
        self.assertEqual(self.client.sent_keys, [])

    def test_active_mode_only_counts_working_and_interrupts_turn(self) -> None:
        save_config(LimitConfig(enabled=True, max_agents=1, count_mode="active", enforce_mode="stop"))
        self.client.agents = [
            {"pane_id": "w1:p1", "workspace_id": "w1", "agent": "claude", "agent_status": "working"},
            {"pane_id": "w1:p2", "workspace_id": "w1", "agent": "codex", "agent_status": "idle"},
        ]
        handle_event("startup", {}, client=self.client)

        # Opening a 3rd idle agent is allowed in active mode
        self.client.agents.append(
            {"pane_id": "w1:p3", "workspace_id": "w1", "agent": "agy", "agent_status": "idle"}
        )
        res_open = handle_event(
            "pane.agent_detected",
            {"pane_id": "w1:p3", "agent": "agy", "released": False},
            client=self.client,
        )
        self.assertEqual(res_open["action"], "allowed")

        # When w1:p2 tries to start working while w1:p1 is working, interrupt its turn
        self.client.agents[1]["agent_status"] = "working"
        res_work = handle_event(
            "pane.agent_status_changed",
            {"pane_id": "w1:p2", "agent": "codex", "agent_status": "working"},
            client=self.client,
        )
        self.assertEqual(res_work["action"], "interrupted")
        self.assertEqual(self.client.sent_keys, [("w1:p2", ["esc", "ctrl+c"])])

    def test_disabled_or_unlimited_or_exempt(self) -> None:
        save_config(LimitConfig(enabled=False, max_agents=1))
        self.client.agents = [
            {"pane_id": "w1:p1", "workspace_id": "w1", "agent": "claude", "agent_status": "idle"},
        ]
        handle_event("startup", {}, client=self.client)
        res = handle_event(
            "pane.agent_detected",
            {"pane_id": "w1:p2", "agent": "codex", "released": False},
            client=self.client,
        )
        self.assertEqual(res["action"], "allowed")
        self.assertEqual(tabbar_path().read_text(encoding="utf-8").strip(), "Agents OFF")

        save_config(LimitConfig(enabled=True, max_agents=1, exempt_agents=["hermes"]))
        res_ex = handle_event(
            "pane.agent_detected",
            {"pane_id": "w1:p3", "agent": "hermes", "released": False},
            client=self.client,
        )
        self.assertEqual(res_ex["action"], "allowed")

    def test_event_envelope_unwrapping(self) -> None:
        raw = '{"event": "pane.agent_detected", "data": {"type": "pane_agent_detected", "pane_id": "w1:p9", "agent": "codex", "released": false}}'
        parsed = parse_event_payload(raw_override=raw)
        self.assertEqual(parsed["pane_id"], "w1:p9")
        self.assertEqual(parsed["agent"], "codex")
        self.assertFalse(parsed["released"])

    def test_normalization_and_labels(self) -> None:
        self.assertEqual(normalize_agent_id("antigravity-cli"), "agy")
        self.assertEqual(normalize_agent_id("antigravity_cli"), "agy")
        self.assertEqual(normalize_agent_id("AGY"), "agy")
        self.assertEqual(normalize_agent_id("grok-cli"), "grok")
        self.assertEqual(normalize_agent_id("grok"), "grok")
        self.assertEqual(agent_label("antigravity-cli"), "Antigravity")
        self.assertEqual(agent_label("agy"), "Antigravity")
        self.assertEqual(agent_label("grok"), "Grok")

        # antigravity-cli in exempt_agents exempts agy emitted by Herdr hook
        save_config(LimitConfig(enabled=True, max_agents=1, exempt_agents=["antigravity-cli"]))
        self.client.agents = [
            {"pane_id": "w1:p1", "workspace_id": "w1", "agent": "claude", "agent_status": "idle"},
        ]
        handle_event("startup", {}, client=self.client)
        self.client.agents.append(
            {"pane_id": "w1:p2", "workspace_id": "w1", "agent": "agy", "agent_status": "idle"}
        )
        res = handle_event(
            "pane.agent_detected",
            {"pane_id": "w1:p2", "agent": "agy", "released": False},
            client=self.client,
        )
        self.assertEqual(res["action"], "allowed")
        self.assertEqual(tabbar_path().read_text(encoding="utf-8").strip(), "Agents 1/1 FULL")

    def test_child_subagent_pid_ancestry_exemption_and_toggle(self) -> None:
        # Spawn a real parent process that spawns a real child process, printing the child PID.
        parent_code = textwrap.dedent(
            """
            import subprocess, sys, time
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            print(child.pid, flush=True)
            try:
                child.wait(timeout=30)
            finally:
                if child.poll() is None:
                    child.kill()
            """
        )
        parent = subprocess.Popen(
            [sys.executable, "-c", parent_code],
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        child_pid = 0
        try:
            assert parent.stdout is not None
            child_pid = int(parent.stdout.readline().strip())
            self.assertGreater(child_pid, 1)

            save_config(
                LimitConfig(
                    enabled=True,
                    max_agents=1,
                    count_mode="open",
                    enforce_mode="stop",
                    exempt_child_subagents=True,
                )
            )
            self.client.agents = [
                {"pane_id": "w1:p1", "workspace_id": "w1", "agent": "claude", "agent_status": "working"},
            ]
            self.client.process_infos["w1:p1"] = {
                "pane_id": "w1:p1",
                "shell_pid": 999998,
                "foreground_process_group_id": os.getpgid(parent.pid),
                "tty": None,
                "foreground_processes": [{"pid": parent.pid, "name": "claude"}],
            }
            handle_event("startup", {}, client=self.client)

            # Register real child process as w1:p2 while max_agents=1
            self.client.agents.append(
                {"pane_id": "w1:p2", "workspace_id": "w1", "agent": "agy", "agent_status": "working"}
            )
            self.client.process_infos["w1:p2"] = {
                "pane_id": "w1:p2",
                "shell_pid": 999997,
                "foreground_process_group_id": None,
                "tty": None,
                "foreground_processes": [{"pid": child_pid, "name": "agy"}],
            }
            res = handle_event(
                "pane.agent_detected",
                {"pane_id": "w1:p2", "agent": "agy", "released": False},
                client=self.client,
            )
            self.assertEqual(res["action"], "allowed")
            self.assertEqual(res["exempt_reason"], "child_subagent")
            self.assertEqual(res["parent_pane_id"], "w1:p1")
            self.assertEqual(res["count"], 1)
            self.assertEqual(tabbar_path().read_text(encoding="utf-8").strip(), "Agents 1/1 FULL")
            self.assertTrue(load_state()["known_panes"]["w1:p2"]["is_child"])

            # Disabling exempt_child_subagents enforces the cap on a fresh detection
            save_config(
                LimitConfig(
                    enabled=True,
                    max_agents=1,
                    count_mode="open",
                    enforce_mode="warn",
                    exempt_child_subagents=False,
                )
            )
            st = load_state()
            st["known_panes"].pop("w1:p2", None)
            save_state(st)
            res_enforced = handle_event(
                "pane.agent_detected",
                {"pane_id": "w1:p2", "agent": "agy", "released": False},
                client=self.client,
            )
            self.assertEqual(res_enforced["action"], "warned")
            self.assertEqual(res_enforced["count"], 2)
        finally:
            if child_pid > 1:
                try:
                    os.kill(child_pid, 9)
                except OSError:
                    pass
            if parent.stdout is not None:
                parent.stdout.close()
            if parent.poll() is None:
                parent.kill()
                parent.wait(timeout=2)

    def test_explicit_subagent_metadata_and_ppid_cycle_guard(self) -> None:
        save_config(LimitConfig(enabled=True, max_agents=1, count_mode="open", enforce_mode="stop"))
        self.client.agents = [
            {
                "pane_id": "w1:p1",
                "workspace_id": "w1",
                "agent": "claude",
                "agent_status": "working",
                "agent_session_id": "sess-parent-1",
            },
        ]
        handle_event("startup", {}, client=self.client)

        cases = [
            ("w1:p2", {"pane_id": "w1:p2", "agent": "agy", "parent_pane_id": "w1:p1"}, "w1:p1"),
            ("w1:p3", {"pane_id": "w1:p3", "agent": "grok", "is_subagent": True}, "metadata"),
            ("w1:p4", {"pane_id": "w1:p4", "agent": "codex", "parent_session_id": "sess-parent-1"}, "w1:p1"),
        ]
        for pane_id, payload, expected_parent in cases:
            self.client.agents.append(
                {"pane_id": pane_id, "workspace_id": "w1", "agent": payload["agent"], "agent_status": "working"}
            )
            res = handle_event("pane.agent_detected", payload, client=self.client)
            self.assertEqual(res["action"], "allowed")
            self.assertEqual(res["exempt_reason"], "child_subagent")
            self.assertEqual(res["parent_pane_id"], expected_parent)
            self.assertEqual(res["count"], 1)

        # Cycle guard: 100 -> 200 -> 100 must terminate cleanly and return (False, None)
        cyclic_map = {100: 200, 200: 100}
        known = {"w1:p1": {"pids": [999]}}
        child, parent = is_child_subagent(
            {"pane_id": "w1:p9"},
            {"shell_pid": 1, "foreground_processes": [{"pid": 100, "name": "agy"}]},
            known,
            cyclic_map,
        )
        self.assertFalse(child)
        self.assertIsNone(parent)

    def test_per_agent_max_with_global_cap_and_unlimited_global(self) -> None:
        # Case 1: global max_agents=3, per_agent_max={"antigravity-cli": 1} -> normalizes to agy
        save_config(
            LimitConfig(
                enabled=True,
                max_agents=3,
                count_mode="open",
                enforce_mode="stop",
                per_agent_max={"antigravity-cli": 1},
            )
        )
        self.client.agents = [
            {"pane_id": "w1:p1", "workspace_id": "w1", "agent": "agy", "agent_status": "idle"},
        ]
        handle_event("startup", {}, client=self.client)

        # Second agy is stopped by per-agent cap even though global is 1/3
        self.client.agents.append(
            {"pane_id": "w1:p2", "workspace_id": "w1", "agent": "agy", "agent_status": "idle"}
        )
        self.client.process_infos["w1:p2"] = {
            "pane_id": "w1:p2",
            "shell_pid": 999999,
            "foreground_process_group_id": None,
            "tty": None,
            "foreground_processes": [],
        }
        res_agy = handle_event(
            "pane.agent_detected",
            {"pane_id": "w1:p2", "agent": "agy", "released": False},
            client=self.client,
        )
        self.assertEqual(res_agy["action"], "stopped")
        self.assertEqual(res_agy["scope"], "per_agent")
        self.assertEqual(res_agy["agent"], "agy")
        self.assertIn("Per-agent limit reached for Antigravity (1/1)", self.client.notifications[0][0])

        # Grok is still allowed under global 1/3
        self.client.agents = [
            {"pane_id": "w1:p1", "workspace_id": "w1", "agent": "agy", "agent_status": "idle"},
            {"pane_id": "w1:p3", "workspace_id": "w1", "agent": "grok", "agent_status": "idle"},
        ]
        res_grok = handle_event(
            "pane.agent_detected",
            {"pane_id": "w1:p3", "agent": "grok", "released": False},
            client=self.client,
        )
        self.assertEqual(res_grok["action"], "allowed")

        # Case 2: global max_agents=0 (unlimited), per_agent_max={"grok": 1} still enforced
        save_config(
            LimitConfig(
                enabled=True,
                max_agents=0,
                count_mode="open",
                enforce_mode="warn",
                per_agent_max={"grok": 1},
            )
        )
        self.client.agents.append(
            {"pane_id": "w1:p4", "workspace_id": "w1", "agent": "grok", "agent_status": "idle"}
        )
        res_grok2 = handle_event(
            "pane.agent_detected",
            {"pane_id": "w1:p4", "agent": "grok", "released": False},
            client=self.client,
        )
        self.assertEqual(res_grok2["action"], "warned")
        self.assertEqual(res_grok2["scope"], "per_agent")
        self.assertIn("Per-agent limit exceeded for Grok (2/1)", self.client.notifications[-1][0])

    def test_status_since_transitions_and_format_elapsed(self) -> None:
        self.assertEqual(format_elapsed(0), "0s")
        self.assertEqual(format_elapsed(59), "59s")
        self.assertEqual(format_elapsed(60), "1m")
        self.assertEqual(format_elapsed(3599), "59m")
        self.assertEqual(format_elapsed(3600), "1h0m")
        self.assertEqual(format_elapsed(4320), "1h12m")
        self.assertEqual(format_elapsed(90000), "1d1h")

        # Startup seeds ms timestamps normalized to seconds
        save_config(LimitConfig(enabled=True, max_agents=3, count_mode="open", enforce_mode="stop"))
        since_s = 1798800000.0
        since_ms = since_s * 1000.0
        self.client.agents = [
            {
                "pane_id": "w1:p1",
                "workspace_id": "w1",
                "agent": "agy",
                "agent_status": "working",
                "since": since_ms,
            },
        ]
        handle_event("startup", {}, client=self.client)
        entry = load_state()["known_panes"]["w1:p1"]
        self.assertAlmostEqual(entry["status_since"], since_s, places=2)
        self.assertEqual(entry["last_status"], "working")

        # Same status does NOT reset status_since in open mode
        handle_event(
            "pane.agent_status_changed",
            {"pane_id": "w1:p1", "agent": "agy", "agent_status": "working"},
            client=self.client,
        )
        self.assertAlmostEqual(load_state()["known_panes"]["w1:p1"]["status_since"], since_s, places=2)

        # Transition working -> idle updates status_since even in open mode
        before = time.time()
        self.client.agents[0]["agent_status"] = "idle"
        handle_event(
            "pane.agent_status_changed",
            {"pane_id": "w1:p1", "agent": "agy", "agent_status": "idle"},
            client=self.client,
        )
        updated = load_state()["known_panes"]["w1:p1"]
        self.assertEqual(updated["last_status"], "idle")
        self.assertGreaterEqual(updated["status_since"], before - 0.1)

        # Transition idle -> working in active mode also updates status_since
        save_config(LimitConfig(enabled=True, max_agents=3, count_mode="active", enforce_mode="stop"))
        new_since = 1798801234.0
        self.client.agents[0]["agent_status"] = "working"
        handle_event(
            "pane.agent_status_changed",
            {"pane_id": "w1:p1", "agent": "agy", "agent_status": "working", "since": new_since},
            client=self.client,
        )
        updated2 = load_state()["known_panes"]["w1:p1"]
        self.assertEqual(updated2["last_status"], "working")
        self.assertAlmostEqual(updated2["status_since"], new_since, places=2)

    def test_status_json_and_set_per_agent_cli(self) -> None:
        now = time.time()
        agents = [
            {
                "pane_id": "w1:p1",
                "workspace_id": "w1",
                "agent": "antigravity-cli",
                "agent_status": "working",
                "cwd": "/tmp/repo",
                "since": now - 245,
            },
            {
                "pane_id": "w1:p2",
                "workspace_id": "w1",
                "agent": "grok",
                "agent_status": "idle",
                "cwd": "/tmp/grok",
                "since": now - 30,
            },
        ]
        workspaces = [{"workspace_id": "w1", "label": "main"}]
        fake_herdr = _write_fake_herdr(Path(self._tmp.name), agents, workspaces)
        env = dict(os.environ)
        env["HERDR_BIN_PATH"] = str(fake_herdr)
        env["HERDR_AGENT_LIMIT_CONFIG_DIR"] = self._tmp.name
        env["HERDR_AGENT_LIMIT_STATE_DIR"] = self._tmp.name

        # Configure via CLI `set --per-agent`
        p_set = subprocess.run(
            [
                sys.executable,
                str(ROOT / "bin" / "agent_limit.py"),
                "set",
                "--max",
                "2",
                "--per-agent",
                "antigravity-cli=1",
                "--per-agent",
                "grok=2",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        set_data = json.loads(p_set.stdout)
        self.assertEqual(set_data["config"]["per_agent_max"], {"agy": 1, "grok": 2})

        # Remove tabbar.txt to verify `status --json` is read-only
        tb = tabbar_path()
        if tb.exists():
            tb.unlink()

        # Mark w1:p2 as child subagent in state
        save_state(
            {
                "known_panes": {
                    "w1:p1": {"agent": "agy", "first_seen": now - 300, "last_status": "working", "status_since": now - 245},
                    "w1:p2": {"agent": "grok", "first_seen": now - 60, "last_status": "idle", "status_since": now - 30, "is_child": True, "parent_pane_id": "w1:p1"},
                },
                "active_panes": {},
                "recently_stopped": {},
            }
        )

        p_status = subprocess.run(
            [sys.executable, str(ROOT / "bin" / "agent_limit.py"), "status", "--json"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertFalse(tb.exists(), "status --json must be read-only")
        data = json.loads(p_status.stdout)
        self.assertEqual(data["version"], __version__)
        self.assertEqual(__version__, "0.2.0")
        self.assertEqual(data["max_agents"], 2)
        self.assertEqual(data["per_agent_max"], {"agy": 1, "grok": 2})
        self.assertEqual(data["counted"], 1)
        self.assertEqual(data["total"], 2)
        self.assertEqual(data["per_agent_counts"], {"agy": 1})
        self.assertFalse(data["at_limit"])
        self.assertEqual(data["at_per_agent_limits"], ["agy"])
        self.assertEqual(data["badge"], "Agents 1/2")
        self.assertEqual(len(data["agents"]), 2)

        row1, row2 = data["agents"]
        self.assertEqual(row1["agent"], "agy")
        self.assertEqual(row1["raw_agent"], "antigravity-cli")
        self.assertEqual(row1["label"], "Antigravity")
        self.assertTrue(row1["counted"])
        self.assertIsNone(row1["exempt_reason"])
        self.assertFalse(row1["is_child"])
        self.assertGreaterEqual(row1["elapsed_seconds"], 244)
        self.assertEqual(row1["elapsed_label"], "4m")

        self.assertEqual(row2["agent"], "grok")
        self.assertEqual(row2["label"], "Grok")
        self.assertFalse(row2["counted"])
        self.assertEqual(row2["exempt_reason"], "child_subagent")
        self.assertTrue(row2["is_child"])
        self.assertEqual(row2["parent_pane_id"], "w1:p1")

        # Human-readable status
        p_hr = subprocess.run(
            [sys.executable, str(ROOT / "bin" / "agent_limit.py"), "status"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("Agents 1/2", p_hr.stdout)
        self.assertIn("Antigravity", p_hr.stdout)
        self.assertIn("[sub]", p_hr.stdout)

        # Removing a per-agent cap with =0
        subprocess.run(
            [sys.executable, str(ROOT / "bin" / "agent_limit.py"), "set", "--per-agent", "grok=0"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(load_config().per_agent_max, {"agy": 1})

    def test_early_allow_and_exempt_active_capture_parent_pids(self) -> None:
        # Early-allow branch in open detection (paused / disabled) still records parent PIDs
        save_config(LimitConfig(enabled=False, max_agents=1, count_mode="open", exempt_child_subagents=True))
        self.client.agents = [
            {"pane_id": "w1:p1", "workspace_id": "w1", "agent": "claude", "agent_status": "working"},
        ]
        self.client.process_infos["w1:p1"] = {
            "pane_id": "w1:p1",
            "shell_pid": 888001,
            "foreground_processes": [{"pid": 888101, "name": "claude"}],
        }
        res_paused = handle_event(
            "pane.agent_detected",
            {"pane_id": "w1:p1", "agent": "claude", "released": False},
            client=self.client,
        )
        self.assertEqual(res_paused["action"], "allowed")
        entry_paused = load_state()["known_panes"]["w1:p1"]
        self.assertEqual(entry_paused["shell_pid"], 888001)
        self.assertEqual(entry_paused["pids"], [888101])

        # Exempt agent in active mode still records parent PIDs on status change
        save_config(
            LimitConfig(
                enabled=True,
                max_agents=1,
                count_mode="active",
                exempt_agents=["hermes"],
                exempt_child_subagents=True,
            )
        )
        self.client.agents.append(
            {"pane_id": "w1:p2", "workspace_id": "w1", "agent": "hermes", "agent_status": "working"}
        )
        self.client.process_infos["w1:p2"] = {
            "pane_id": "w1:p2",
            "shell_pid": 888002,
            "foreground_processes": [{"pid": 888102, "name": "hermes"}],
        }
        res_exempt = handle_event(
            "pane.agent_status_changed",
            {"pane_id": "w1:p2", "agent": "hermes", "agent_status": "working"},
            client=self.client,
        )
        self.assertEqual(res_exempt["action"], "allowed")
        entry_exempt = load_state()["known_panes"]["w1:p2"]
        self.assertEqual(entry_exempt["shell_pid"], 888002)
        self.assertEqual(entry_exempt["pids"], [888102])

    def test_status_json_zero_write_before_first_startup(self) -> None:
        fresh_dir = Path(self._tmp.name) / "fresh_config"
        fresh_dir.mkdir()
        fake_herdr = _write_fake_herdr(
            Path(self._tmp.name),
            [{"pane_id": "w1:p1", "workspace_id": "w1", "agent": "agy", "agent_status": "idle"}],
            [{"workspace_id": "w1", "label": "main"}],
        )
        env = dict(os.environ)
        env["HERDR_BIN_PATH"] = str(fake_herdr)
        env["HERDR_AGENT_LIMIT_CONFIG_DIR"] = str(fresh_dir)
        env["HERDR_AGENT_LIMIT_STATE_DIR"] = str(fresh_dir)

        proc = subprocess.run(
            [sys.executable, str(ROOT / "bin" / "agent_limit.py"), "status", "--json"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        data = json.loads(proc.stdout)
        self.assertEqual(data["version"], __version__)
        self.assertEqual(data["counted"], 1)
        self.assertEqual(list(fresh_dir.iterdir()), [])

    def test_startup_seeds_and_exempts_restored_child_subagents(self) -> None:
        parent_code = textwrap.dedent(
            """
            import subprocess, sys, time
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            print(child.pid, flush=True)
            try:
                child.wait(timeout=30)
            finally:
                if child.poll() is None:
                    child.kill()
            """
        )
        parent = subprocess.Popen(
            [sys.executable, "-c", parent_code],
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        child_pid = 0
        try:
            assert parent.stdout is not None
            child_pid = int(parent.stdout.readline().strip())
            self.assertGreater(child_pid, 1)

            save_config(
                LimitConfig(
                    enabled=True,
                    max_agents=1,
                    count_mode="open",
                    enforce_mode="stop",
                    exempt_child_subagents=True,
                )
            )
            self.client.agents = [
                {"pane_id": "w1:p1", "workspace_id": "w1", "agent": "claude", "agent_status": "working"},
                {"pane_id": "w1:p2", "workspace_id": "w1", "agent": "agy", "agent_status": "working"},
            ]
            self.client.process_infos["w1:p1"] = {
                "pane_id": "w1:p1",
                "shell_pid": 999990,
                "foreground_processes": [{"pid": parent.pid, "name": "claude"}],
            }
            self.client.process_infos["w1:p2"] = {
                "pane_id": "w1:p2",
                "shell_pid": 999991,
                "foreground_processes": [{"pid": child_pid, "name": "agy"}],
            }
            res = handle_event("startup", {}, client=self.client)
            self.assertEqual(res["action"], "seeded")
            self.assertEqual(res["count"], 1)
            known = load_state()["known_panes"]
            self.assertFalse(known["w1:p1"]["is_child"])
            self.assertTrue(known["w1:p2"]["is_child"])
            self.assertEqual(known["w1:p2"]["parent_pane_id"], "w1:p1")
            self.assertEqual(tabbar_path().read_text(encoding="utf-8").strip(), "Agents 1/1 FULL")
        finally:
            if child_pid > 1:
                try:
                    os.kill(child_pid, 9)
                except OSError:
                    pass
            if parent.stdout is not None:
                parent.stdout.close()
            if parent.poll() is None:
                parent.kill()
                parent.wait(timeout=2)

    def test_untracked_non_self_parent_pane_id_exempts_subagent(self) -> None:
        known: dict[str, Any] = {}
        # Unknown parent_pane_id in event_payload is still child evidence
        child, parent = is_child_subagent(
            {"pane_id": "w1:p5", "parent_pane_id": "w1:p_unseen"},
            None,
            known,
            {},
        )
        self.assertTrue(child)
        self.assertEqual(parent, "w1:p_unseen")

        # Unknown parent_pane_id in agent_info (even when event_payload points to self)
        child2, parent2 = is_child_subagent(
            {"pane_id": "w1:p5", "parent_pane_id": "w1:p5"},
            None,
            known,
            {},
            agent_info={"pane_id": "w1:p5", "parent_pane_id": "w1:p_other"},
        )
        self.assertTrue(child2)
        self.assertEqual(parent2, "w1:p_other")

        # Self-reference alone must NOT exempt the pane
        child3, parent3 = is_child_subagent(
            {"pane_id": "w1:p5", "parent_pane_id": "w1:p5"},
            None,
            known,
            {},
        )
        self.assertFalse(child3)
        self.assertIsNone(parent3)

    def test_per_agent_precedence_over_global_limit(self) -> None:
        save_config(
            LimitConfig(
                enabled=True,
                max_agents=1,
                count_mode="open",
                enforce_mode="stop",
                per_agent_max={"agy": 1},
            )
        )
        self.client.agents = [
            {"pane_id": "w1:p1", "workspace_id": "w1", "agent": "agy", "agent_status": "idle"},
        ]
        handle_event("startup", {}, client=self.client)

        self.client.agents.append(
            {"pane_id": "w1:p2", "workspace_id": "w1", "agent": "agy", "agent_status": "idle"}
        )
        self.client.process_infos["w1:p2"] = {
            "pane_id": "w1:p2",
            "shell_pid": 999999,
            "foreground_process_group_id": None,
            "tty": None,
            "foreground_processes": [],
        }
        res = handle_event(
            "pane.agent_detected",
            {"pane_id": "w1:p2", "agent": "agy", "released": False},
            client=self.client,
        )
        self.assertEqual(res["action"], "stopped")
        self.assertEqual(res["scope"], "per_agent")
        self.assertEqual(res["agent"], "agy")
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["max_agents"], 1)
        self.assertIn("Per-agent limit reached for Antigravity (1/1)", self.client.notifications[0][0])


if __name__ == "__main__":
    unittest.main()

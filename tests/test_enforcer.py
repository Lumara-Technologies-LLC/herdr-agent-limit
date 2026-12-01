from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_limit.config import LimitConfig, load_state, save_config, tabbar_path  # noqa: E402
from agent_limit.enforcer import handle_event, parse_event_payload  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()

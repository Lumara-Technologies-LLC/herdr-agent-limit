from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Any

from . import PLUGIN_ID


class HerdrError(RuntimeError):
    """Raised when a Herdr CLI command fails."""


class HerdrClient:
    def __init__(self, bin_path: str | None = None, timeout: float = 10.0) -> None:
        self.bin_path = bin_path or os.environ.get("HERDR_BIN_PATH") or shutil.which("herdr") or "herdr"
        self.timeout = timeout

    def _run(self, args: list[str], expect_json: bool = True) -> Any:
        cmd = [self.bin_path, *args]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise HerdrError(f"failed to run {' '.join(cmd)}: {exc}") from exc

        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            raise HerdrError(f"herdr {' '.join(args)} exited {proc.returncode}: {err}")

        if not expect_json:
            return proc.stdout

        out = proc.stdout.strip()
        if not out:
            return {}
        try:
            return json.loads(out)
        except ValueError as exc:
            raise HerdrError(f"invalid JSON from herdr {' '.join(args)}: {exc}") from exc

    def list_agents(self) -> list[dict[str, Any]]:
        data = self._run(["agent", "list"])
        result = data.get("result", {}) if isinstance(data, dict) else {}
        agents = result.get("agents", [])
        return agents if isinstance(agents, list) else []

    def list_workspaces(self) -> dict[str, str]:
        try:
            data = self._run(["workspace", "list"])
        except HerdrError:
            return {}
        result = data.get("result", {}) if isinstance(data, dict) else {}
        workspaces = result.get("workspaces", [])
        labels: dict[str, str] = {}
        if isinstance(workspaces, list):
            for ws in workspaces:
                if not isinstance(ws, dict):
                    continue
                ws_id = ws.get("workspace_id") or ws.get("id")
                label = ws.get("label") or ws.get("name") or ws_id
                if ws_id:
                    labels[str(ws_id)] = str(label)
        return labels

    def pane_process_info(self, pane_id: str) -> dict[str, Any]:
        data = self._run(["pane", "process-info", "--pane", pane_id])
        result = data.get("result", {}) if isinstance(data, dict) else {}
        info = result.get("process_info", {})
        return info if isinstance(info, dict) else {}

    def send_keys(self, pane_id: str, keys: list[str]) -> None:
        self._run(["pane", "send-keys", pane_id, *keys], expect_json=False)

    def focus_agent(self, target: str) -> None:
        self._run(["agent", "focus", target], expect_json=False)

    def notify(self, title: str, body: str = "", sound: str = "none") -> None:
        args = ["notification", "show", "--sound", sound]
        if body:
            args.extend(["--body", body])
        args.append(title)
        self._run(args, expect_json=False)

    def open_manager_pane(self) -> None:
        self._run(
            [
                "plugin",
                "pane",
                "open",
                "--plugin",
                PLUGIN_ID,
                "--entrypoint",
                "manager",
                "--focus",
            ],
            expect_json=False,
        )

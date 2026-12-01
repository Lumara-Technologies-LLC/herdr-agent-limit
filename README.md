# herdr-agent-limit

A pure [Herdr](https://herdr.dev) plugin that caps how many AI coding agents you can run at once. When you reach your limit, any newly launched agent is automatically stopped (leaving your shell pane intact) with an inline terminal notice and a Herdr notification listing which active agents to finish first.

Zero external dependencies (Python 3.9+ standard library only) and zero shell config edits.

## Features

- **Configurable WIP limit (`max_agents`)**: defaults to `3` concurrent open agents (`0` = unlimited).
- **Safe auto-stop enforcement**: hooks Herdr's `pane.agent_detected` and `pane.agent_status_changed` events and uses `herdr pane process-info` to terminate only the newly launched foreground agent process group, never your login shell or already-running agents.
- **Restart safe**: seeds restored sessions on `startup` so Herdr restarts or lowering your limit never kill already-open agents.
- **Interactive popup manager**: adjust your cap (`+`/`-`, `1-9`, `0`), pause or resume (`Space`), toggle between counting **all open agents** vs **working/blocked only** (`m`), toggle **auto-stop** vs **warn only** (`e`), and press `Enter` on any active agent to jump straight to it and wrap it up.
- **Tab bar badge**: writes a live one-line status file (`Agents 2/3`, `Agents 3/3 FULL`, or `Agents OFF`) for Herdr's `tab_bar_right`.

## Requirements

- Herdr `>= 0.9.0`
- Python `>= 3.9` (standard library only)
- macOS or Linux

## Installation

Install directly from GitHub via Herdr:

```bash
herdr plugin install Lumara-Technologies-LLC/herdr-agent-limit
```

Or link a local checkout for development:

```bash
git clone https://github.com/Lumara-Technologies-LLC/herdr-agent-limit.git
herdr plugin link /absolute/path/to/herdr-agent-limit
```

Verify installation:

```bash
herdr plugin list
```

## Keybinding and Tab Bar Setup

Add a keybinding and optional tab-bar badge to `~/.config/herdr/config.toml`:

```toml
[[keys.command]]
key = "prefix+shift+l"
type = "plugin_action"
command = "lumara.agent-limit.manager"
description = "Open Agent Limit manager"

[ui]
tab_bar_right_separator = " | "
tab_bar_right = [
  { type = "zoom" },
  { type = "command", command = "cat \"$HOME/.config/herdr/plugins/config/lumara.agent-limit/tabbar.txt\" 2>/dev/null || echo 'Agents'", interval_seconds = 2, timeout_seconds = 2 },
]
```

Reload config in a running session with `herdr server reload-config` (or `prefix+shift+r`).

## Popup Manager Controls

Open the popup with `prefix+shift+l` (default `Ctrl+B` then `Shift+L`) or via Quick Actions:

| Key | Action |
| --- | --- |
| `1` - `9` | Set max concurrent agents directly |
| `+` / `-` or `Right` / `Left` | Increase or decrease limit by 1 |
| `0` | Set limit to unlimited |
| `Space` or `t` | Pause or resume enforcement |
| `m` | Toggle count mode: `open` (all open agents) vs `active` (working/blocked only) |
| `e` | Toggle enforcement mode: `stop` (auto-stop) vs `warn` (notification only) |
| `Up` / `Down` or `k` / `j` | Select a running agent |
| `Enter` | Focus the selected agent and close the popup |
| `r` | Refresh live agent list |
| `q` or `Esc` | Close popup |

## Plugin Actions

Invoke from Herdr Quick Actions, keybindings, or the CLI:

- `herdr plugin action invoke manager --plugin lumara.agent-limit`: open popup manager
- `herdr plugin action invoke toggle --plugin lumara.agent-limit`: pause or resume enforcement
- `herdr plugin action invoke increase --plugin lumara.agent-limit`: raise limit by 1
- `herdr plugin action invoke decrease --plugin lumara.agent-limit`: lower limit by 1
- `herdr plugin action invoke status --plugin lumara.agent-limit`: show a notification with current usage

## Configuration

Stored in Herdr's plugin config directory (`herdr plugin config-dir lumara.agent-limit`), typically `~/.config/herdr/plugins/config/lumara.agent-limit/config.json`:

```json
{
  "enabled": true,
  "max_agents": 3,
  "count_mode": "open",
  "enforce_mode": "stop",
  "notify": true,
  "show_pane_notice": true,
  "exempt_agents": []
}
```

| Field | Default | Description |
| --- | --- | --- |
| `enabled` | `true` | Master on/off switch |
| `max_agents` | `3` | Maximum concurrent agents (`0` = unlimited) |
| `count_mode` | `"open"` | `"open"` counts every open agent until exited/closed; `"active"` counts only `working` and `blocked` agents |
| `enforce_mode` | `"stop"` | `"stop"` terminates newly launched over-limit agents (or interrupts turns in `active` mode); `"warn"` notifies only |
| `notify` | `true` | Send Herdr notifications when blocking or warning |
| `show_pane_notice` | `true` | Write an inline notice directly to the blocked pane TTY |
| `exempt_agents` | `[]` | List of agent kind names (lowercase, e.g. `["hermes"]`) excluded from counting and blocking |

## Development and Testing

Run the unit test suite:

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT License. Copyright (c) 2026 [Lumara Technologies LLC](https://lumaratechnologies.com).

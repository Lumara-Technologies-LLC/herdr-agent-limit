from __future__ import annotations

AGENT_ALIASES: dict[str, str] = {
    "antigravity-cli": "agy",
    "antigravity_cli": "agy",
    "antigravity": "agy",
    "agy": "agy",
    "grok-cli": "grok",
    "grok": "grok",
    "claude-code": "claude",
    "claude_code": "claude",
    "claude": "claude",
    "codex-cli": "codex",
    "codex": "codex",
    "opencode": "opencode",
    "omp": "omp",
    "hermes": "hermes",
    "pi": "pi",
}

AGENT_LABELS: dict[str, str] = {
    "agy": "Antigravity",
    "grok": "Grok",
    "claude": "Claude",
    "codex": "Codex",
    "opencode": "OpenCode",
    "omp": "omp",
    "hermes": "Hermes",
    "pi": "Pi",
}


def normalize_agent_id(raw: str | None) -> str:
    if raw is None:
        return ""
    cleaned = str(raw).strip().lower()
    if not cleaned:
        return ""
    return AGENT_ALIASES.get(cleaned, cleaned)


def agent_label(raw: str | None) -> str:
    if raw is None:
        return "Agent"
    text = str(raw).strip()
    if not text:
        return "Agent"
    norm = normalize_agent_id(text)
    return AGENT_LABELS.get(norm, text)

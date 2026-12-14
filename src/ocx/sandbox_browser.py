"""Browser MCP routing and launch guidance for sandboxed executors."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
import re
import tomllib

SANDBOX_BROWSER_NOTE_MARKER = "<!-- pitloop:sandbox-browser-note -->"


def effective_executor_mcp_allowlist(
    allowlist: Sequence[str], browser_mcp_server: str | None = None,
) -> tuple[str, ...]:
    """Preserve a browser route without creating a previously absent allowlist."""
    names = tuple(dict.fromkeys(name.strip() for name in allowlist if isinstance(name, str) and name.strip()))
    browser = (browser_mcp_server or "").strip()
    return (*names, browser) if names and browser and browser not in names else names


def codex_browser_mcp_configured(
    server_name: str, *, codex_config_path: Path | None = None,
) -> bool:
    """Check for an enabled server table; unreadable or malformed config fails closed."""
    if not server_name:
        return False
    # Delayed import: adapters also use these pure routing helpers.
    from .adapters import codex_config_toml_path

    path = codex_config_path if codex_config_path is not None else codex_config_toml_path()
    try:
        data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        return False
    servers = data.get("mcp_servers")
    server = servers.get(server_name) if isinstance(servers, dict) else None
    return isinstance(server, dict) and server.get("enabled") is not False


def render_sandbox_browser_note(
    *, browser_mcp_server: str = "", browser_mcp_available: bool | None = None,
) -> str:
    """Give restricted workers a browser route and a single-attempt stop rule."""
    route = (
        f"Use the {browser_mcp_server} MCP tool for browser navigation, console errors, and screenshots."
        if browser_mcp_server and browser_mcp_available is not False else
        "Use a configured browser MCP tool if available in this session; otherwise stop and report the sandbox limit to the planner."
    )
    return "\n".join((
        SANDBOX_BROWSER_NOTE_MARKER,
        "Shell commands inside this sandbox cannot launch local GUI browsers (Chromium, Chrome, WebKit, Firefox, Playwright CLI).",
        route,
        "Stop rule: make at most one local browser launch attempt on Mach or window-server startup failures:",
        "Permission denied (1100), _RegisterApplication / SIGABRT, or immediate browser has been closed.",
        "Do not retry other browser engines or channels. Switch to the browser MCP tool or report the sandbox limit to the planner.",
    ))


def attach_sandbox_browser_note(
    prompt_text: str, *, restricted: bool, browser_mcp_server: str = "",
    browser_mcp_available: bool | None = None,
) -> str:
    """Append guidance once, leaving unrestricted and empty prompts unchanged."""
    if not restricted or not prompt_text.strip() or SANDBOX_BROWSER_NOTE_MARKER in prompt_text:
        return prompt_text
    return prompt_text.rstrip() + "\n\n" + render_sandbox_browser_note(
        browser_mcp_server=browser_mcp_server, browser_mcp_available=browser_mcp_available,
    )


def detect_sandbox_browser_crash(output: str) -> str | None:
    """Classify GUI startup failures, excluding routine test and HTTP failures."""
    text = output.lower()
    if "permission denied (1100)" in text or ("bootstrap_look_up" in text and "1100" in text):
        return "mach_permission_denied_1100"
    if "_registerapplication" in text and any(
        clue in text for clue in ("sigabrt", "abort trap", "window server", "lsopen")
    ):
        return "window_server_register_abort"
    startup_clue = any(clue in text for clue in ("launch", "startup", "crash", "signal", "sigabrt", "sandbox"))
    # A normal action's API/exception label is not evidence of startup failure.
    playwright_context = "playwright" in text and not re.search(r"\b\w+\.\w+\s*:", text)
    if "browser has been closed" in text and (startup_clue or playwright_context):
        return "browser_closed_on_launch"
    return None

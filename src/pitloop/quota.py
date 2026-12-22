"""CodexBar subscription quota adapter for unattended Pitloop loops.

Reads `codexbar usage --json-only`, classifies each provider's usage windows
into a short session window and a weekly window, and answers "may this executor
dispatch another worker round under the configured percentage caps?".

Privacy: CodexBar output can carry account identifiers (`accountEmail`,
`identity`). The parser reads only provider, source, window minutes, used
percent, and reset time. Nothing else is stored, returned, or printed.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import json
import math
import shutil
import subprocess
import time
from typing import Any

SESSION_MAX_WINDOW_MINUTES = 720
WEEKLY_MIN_WINDOW_MINUTES = 1440

# Pitloop executor name -> CodexBar provider name.
EXECUTOR_PROVIDERS: dict[str, str] = {
    "claude": "claude",
    "sonnet": "claude",
    "opus": "claude",
    "haiku": "claude",
    "codex": "codex",
    "gpt": "codex",
    "openai": "codex",
    "agy": "antigravity",
    "antigravity": "antigravity",
    "gemini": "gemini",
}

_WINDOW_KEYS = ("primary", "secondary", "tertiary")


def executor_provider(executor: str) -> str | None:
    """Map an executor alias to its CodexBar provider (None when unmapped)."""
    return EXECUTOR_PROVIDERS.get(str(executor or "").strip().lower())


@dataclass(frozen=True)
class ProviderQuota:
    provider: str
    source: str
    session_pct: float | None = None
    session_resets_at: str | None = None
    weekly_pct: float | None = None
    weekly_resets_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        # Explicit field list: never add identity fields here.
        return {
            "provider": self.provider,
            "source": self.source,
            "session_pct": self.session_pct,
            "session_resets_at": self.session_resets_at,
            "weekly_pct": self.weekly_pct,
            "weekly_resets_at": self.weekly_resets_at,
        }


def _as_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _classify_windows(usage: Any) -> dict[str, tuple[float, str | None]]:
    """Return the highest-usage window per class: {"session": (pct, resets), "weekly": ...}."""
    best: dict[str, tuple[float, str | None]] = {}
    if not isinstance(usage, dict):
        return best
    for key in _WINDOW_KEYS:
        window = usage.get(key)
        if not isinstance(window, dict):
            continue
        minutes = _as_number(window.get("windowMinutes"))
        pct = _as_number(window.get("usedPercent"))
        if minutes is None or pct is None:
            continue
        if minutes <= SESSION_MAX_WINDOW_MINUTES:
            kind = "session"
        elif minutes >= WEEKLY_MIN_WINDOW_MINUTES:
            kind = "weekly"
        else:
            continue
        resets = window.get("resetsAt")
        resets_at = resets if isinstance(resets, str) and resets.strip() else None
        if kind not in best or pct > best[kind][0]:
            best[kind] = (pct, resets_at)
    return best


def _merge_quota(old: ProviderQuota | None, new: ProviderQuota) -> ProviderQuota:
    """Combine duplicate provider rows conservatively (highest usage wins)."""
    if old is None:
        return new

    def _pick(
        a: tuple[float | None, str | None], b: tuple[float | None, str | None]
    ) -> tuple[float | None, str | None]:
        if a[0] is None:
            return b
        if b[0] is None:
            return a
        return b if b[0] > a[0] else a

    session = _pick((old.session_pct, old.session_resets_at), (new.session_pct, new.session_resets_at))
    weekly = _pick((old.weekly_pct, old.weekly_resets_at), (new.weekly_pct, new.weekly_resets_at))
    return ProviderQuota(
        provider=old.provider,
        source=old.source or new.source,
        session_pct=session[0],
        session_resets_at=session[1],
        weekly_pct=weekly[0],
        weekly_resets_at=weekly[1],
    )


def parse_codexbar_payload(raw_json: str) -> dict[str, ProviderQuota]:
    """Parse CodexBar JSON (a list or one object) into quotas keyed by provider.

    Raises ValueError on invalid JSON. Identity fields are never read.
    """
    try:
        data = json.loads(raw_json)
    except (TypeError, json.JSONDecodeError) as error:
        raise ValueError("invalid codexbar json") from error
    items = data if isinstance(data, list) else [data]
    quotas: dict[str, ProviderQuota] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        provider = str(item.get("provider") or "").strip().lower()
        if not provider:
            continue
        windows = _classify_windows(item.get("usage"))
        session = windows.get("session")
        weekly = windows.get("weekly")
        source = item.get("source")
        quota = ProviderQuota(
            provider=provider,
            source=source if isinstance(source, str) else "",
            session_pct=session[0] if session else None,
            session_resets_at=session[1] if session else None,
            weekly_pct=weekly[0] if weekly else None,
            weekly_resets_at=weekly[1] if weekly else None,
        )
        quotas[provider] = _merge_quota(quotas.get(provider), quota)
    return quotas


def fetch_codexbar_quotas(
    *,
    providers: Sequence[str] | None = None,
    runner: Callable[..., Any] = subprocess.run,
    codexbar_bin: str | None = None,
    timeout_sec: float = 15.0,
) -> tuple[dict[str, ProviderQuota], str | None]:
    """Run codexbar and return (quotas, error). Errors never include CodexBar output."""
    binary = codexbar_bin or shutil.which("codexbar")
    if not binary:
        return {}, "codexbar_not_installed"
    wanted = [str(p).strip().lower() for p in (providers or ()) if str(p).strip()]
    command = [binary, "usage", "--json-only"]
    if len(wanted) == 1:
        command += ["--provider", wanted[0]]
    try:
        result = runner(
            command,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {}, "codexbar_timeout"
    except OSError:
        return {}, "codexbar_not_runnable"
    if getattr(result, "returncode", 1) != 0:
        return {}, f"codexbar_exit_{getattr(result, 'returncode', 'unknown')}"
    try:
        quotas = parse_codexbar_payload(str(getattr(result, "stdout", "") or ""))
    except ValueError:
        return {}, "codexbar_invalid_json"
    if wanted:
        quotas = {name: q for name, q in quotas.items() if name in wanted}
    return quotas, None


class QuotaEvaluator:
    """Check executors against percentage caps using cached CodexBar readings."""

    def __init__(
        self,
        *,
        fetch_fn: Callable[[], tuple[dict[str, ProviderQuota], str | None]] | None = None,
        clock: Callable[[], float] = time.monotonic,
        cache_ttl_sec: float = 60.0,
        runner: Callable[..., Any] = subprocess.run,
        codexbar_bin: str | None = None,
    ) -> None:
        self._fetch_fn = fetch_fn or (
            lambda: fetch_codexbar_quotas(runner=runner, codexbar_bin=codexbar_bin)
        )
        self._clock = clock
        self.cache_ttl_sec = float(cache_ttl_sec)
        self._cached: tuple[dict[str, ProviderQuota], str | None] | None = None
        self._cached_at = 0.0

    def _readings(self) -> tuple[dict[str, ProviderQuota], str | None]:
        now = float(self._clock())
        if self._cached is not None and 0.0 <= now - self._cached_at < self.cache_ttl_sec:
            return self._cached
        quotas, error = self._fetch_fn()
        if error is None:
            # Failures are never cached: the next check retries codexbar.
            self._cached = (quotas, error)
            self._cached_at = now
        else:
            self._cached = None
        return quotas, error

    def check_executor(
        self,
        executor: str,
        *,
        max_session_pct: float | None,
        max_weekly_pct: float | None,
    ) -> tuple[bool, str, str | None]:
        """Return (allowed, reason, reset_iso). Fails closed when caps are on but unreadable."""
        if max_session_pct is None and max_weekly_pct is None:
            return True, "quota_caps_disabled", None
        provider = executor_provider(executor)
        if provider is None:
            name = str(executor or "").strip().lower() or "unknown"
            return False, f"quota_unreadable:{name}", None
        quotas, error = self._readings()
        reading = quotas.get(provider) if error is None else None
        if reading is None:
            return False, f"quota_unreadable:{provider}", None
        if max_session_pct is not None and reading.session_pct is None:
            return False, f"quota_unreadable:{provider}", None
        if max_weekly_pct is not None and reading.weekly_pct is None:
            return False, f"quota_unreadable:{provider}", None
        if (
            reading.session_pct is not None
            and max_session_pct is not None
            and reading.session_pct >= max_session_pct
        ):
            return (
                False,
                f"session_quota_cap:{provider}:{reading.session_pct:.1f}%>={max_session_pct:g}%",
                reading.session_resets_at,
            )
        if (
            reading.weekly_pct is not None
            and max_weekly_pct is not None
            and reading.weekly_pct >= max_weekly_pct
        ):
            return (
                False,
                f"weekly_quota_cap:{provider}:{reading.weekly_pct:.1f}%>={max_weekly_pct:g}%",
                reading.weekly_resets_at,
            )
        return True, "ok", None

"""Portable, stdlib-only cross-harness read-only delegation runner.

Resolves a DelegationPlan from routing_policy, builds safe non-interactive
read-only CLI argv for canonical harnesses, persists full output to disk,
and compacts verbose outputs to preserve caller context budgets.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import hashlib
import inspect
import math
import os
from pathlib import Path
import subprocess
import tempfile
import time
from typing import Any

from .critic import _AGY_READONLY_SETTINGS, _is_model_not_found_error
from .harnesses import infer_harness_from_model, resolve_harness_spec, resolve_model_for_harness
from .routing_policy import DelegationPlan, resolve_delegation

SUPPORTED_DELEGATION_HARNESSES: tuple[str, ...] = ("claude", "codex", "gemini", "agy")


class DelegationRunError(RuntimeError):
    """Raised when a delegation command cannot be constructed or fails to run."""


@dataclass(frozen=True)
class DelegationRunResult:
    plan: DelegationPlan
    command: tuple[str, ...]
    dry_run: bool
    exit_code: int
    summary: str
    output_path: str | None
    full_chars: int
    summary_chars: int
    est_tokens_saved: int
    duration_ms: int
    notes: tuple[dict[str, str], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["plan"] = self.plan.to_dict()
        payload["command"] = list(self.command)
        payload["banner"] = format_delegate_banner(self)
        return payload


def _banner_value(value: object) -> str:
    """Escape line breaks and control characters so a banner value stays on one line."""
    out: list[str] = []
    for ch in str(value):
        code = ord(ch)
        if code < 0x20 or 0x7F <= code <= 0x9F or code in (0x2028, 0x2029):
            out.append(f"\\x{code:02x}" if code <= 0xFF else f"\\u{code:04x}")
        else:
            out.append(ch)
    return "".join(out)


def format_delegate_banner(result: DelegationRunResult) -> str:
    """Return one visible line naming the worker that handled a delegation."""
    plan = result.plan
    parts = [
        "[pitloop:delegate]",
        f"task_class={_banner_value(plan.task_class)}",
        f"harness={_banner_value(plan.harness)}",
        f"model={_banner_value(plan.model)}",
        f"profile={_banner_value(plan.profile)}",
        f"effort={_banner_value(plan.effort)}",
    ]
    if result.dry_run:
        parts.append("dry-run")
    else:
        parts.append(f"duration_ms={result.duration_ms}")
        if result.output_path:
            parts.append(f"output_path={_banner_value(result.output_path)}")
    return " ".join(parts)


def build_delegate_command(
    plan: DelegationPlan,
    prompt: str,
    *,
    cwd: Path | None = None,
) -> list[str]:
    """Build safe, read-only, non-interactive argv for a canonical harness."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt must be a non-empty string")

    model_args = [] if not plan.model or not plan.model.strip() or plan.model.strip().lower() == "auto" else ["--model", plan.model]
    harness = (plan.harness or "").strip().lower()
    if harness == "claude":
        return [
            "claude",
            "-p",
            *model_args,
            "--effort",
            plan.effort,
            "--permission-mode",
            "plan",
            "--strict-mcp-config",
            "--",
            prompt,
        ]
    if harness == "codex":
        argv = [
            "codex",
            "exec",
            *model_args,
            "-c",
            f'model_reasoning_effort="{plan.effort}"',
            "--sandbox",
            "read-only",
        ]
        if cwd is not None and str(cwd):
            argv.extend(["-C", str(cwd)])
        argv.extend(["--", prompt])
        return argv
    if harness == "gemini":
        return [
            "gemini",
            "--approval-mode",
            "plan",
            *(["-m", plan.model] if model_args else []),
            f"--prompt={prompt}",
        ]
    if harness == "agy":
        return [
            "agy",
            "--mode",
            "plan",
            *model_args,
            "--effort",
            plan.effort,
            "--settings",
            _AGY_READONLY_SETTINGS,
            f"--prompt={prompt}",
        ]
    raise DelegationRunError(
        f"Unsupported delegation harness: {plan.harness!r} "
        f"(supported: {', '.join(SUPPORTED_DELEGATION_HARNESSES)})"
    )


def _clean_stderr_snippet(stderr: str, *, max_chars: int = 300) -> str:
    cleaned = " ".join(stderr.strip().split())
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 3].rstrip() + "..."


def _render_head_tail(head: list[str], tail_rev: list[str], omitted: int) -> str:
    parts: list[str] = []
    if head:
        parts.append("\n".join(head))
    if omitted > 0:
        parts.append(f"... ({omitted} lines omitted) ...")
    if tail_rev:
        parts.append("\n".join(reversed(tail_rev)))
    return "\n".join(parts)


def _compact_output(
    full_output: str,
    output_path: Path,
    *,
    max_inline_chars: int,
) -> str:
    pointer = f"[Full output saved to {output_path}]"
    text = full_output.strip()
    if not text:
        return pointer

    body_budget = max_inline_chars - len(pointer) - 1
    if body_budget <= 0:
        return pointer

    lines = text.splitlines()
    if len(lines) > 1:
        head: list[str] = []
        tail_rev: list[str] = []
        lo = 0
        hi = len(lines) - 1
        head_open = True
        tail_open = True

        while lo <= hi and (head_open or tail_open):
            progressed = False
            if head_open and lo <= hi:
                cand_head = [*head, lines[lo]]
                cand_omitted = hi - lo
                if len(_render_head_tail(cand_head, tail_rev, cand_omitted)) <= body_budget:
                    head = cand_head
                    lo += 1
                    progressed = True
                else:
                    head_open = False
            if tail_open and lo <= hi:
                cand_tail = [*tail_rev, lines[hi]]
                cand_omitted = hi - lo
                if len(_render_head_tail(head, cand_tail, cand_omitted)) <= body_budget:
                    tail_rev = cand_tail
                    hi -= 1
                    progressed = True
                else:
                    tail_open = False
            if not progressed:
                break

        if head or tail_rev:
            omitted = max(0, hi - lo + 1)
            body = _render_head_tail(head, tail_rev, omitted)
            return f"{body}\n{pointer}"

    marker = "\n... (truncated) ...\n"
    if body_budget > len(marker) + 2:
        avail = body_budget - len(marker)
        head_len = avail // 2
        tail_len = avail - head_len
        body = text[:head_len].rstrip() + marker + text[-tail_len:].lstrip()
        return f"{body}\n{pointer}"
    if body_budget > 4:
        return f"{text[: body_budget - 3].rstrip()}...\n{pointer}"
    return pointer


def build_delegate_env(base_env: Mapping[str, str] | None = None, *, cwd: Path | None = None) -> dict[str, str]:
    """Build a fresh worker environment without parent task or session identity."""
    from .workspace_profiles import worker_profile_env

    source = os.environ if base_env is None else base_env
    worker = {key: value for key, value in source.items() if not key.startswith("OCX_")
              and key not in ("HERDR_PANE_ID", "HERDR_SESSION", "CLAUDE_PROJECT_DIR")}
    worker.update(worker_profile_env(source))
    worker.update(OCX_ROLE="delegate", PITLOOP_WORKER_PURPOSE="delegate")
    return worker


def run_delegation(
    task_class: str,
    prompt: str,
    *,
    harness: str | None = None,
    model: str | None = None,
    cwd: Path | None = None,
    files: int | None = None,
    max_loc: int | None = None,
    allowed_families: Sequence[str] = (),
    custom_harnesses: Mapping[str, Any] | None = None,
    output_dir: Path | None = None,
    max_inline_chars: int = 1800,
    timeout_sec: float = 120.0,
    dry_run: bool = False,
    runner: Callable[..., Any] | None = None,
) -> DelegationRunResult:
    """Resolve policy, execute a read-only delegation worker, and compact verbose output."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt must be a non-empty string")
    if type(max_inline_chars) is not int or max_inline_chars < 1:
        raise ValueError("max_inline_chars must be a positive integer")
    if (
        isinstance(timeout_sec, bool)
        or not isinstance(timeout_sec, (int, float))
        or not math.isfinite(timeout_sec)
        or timeout_sec <= 0
    ):
        raise ValueError("timeout_sec must be a positive finite number")

    model = model.strip() if model and model.strip().lower() != "auto" else None
    model = model or None
    inferred_harness = infer_harness_from_model(model)
    effective_harness = harness or inferred_harness or "claude"
    if model is not None:
        target_spec, _ = resolve_harness_spec(effective_harness, custom=custom_harnesses)
        if inferred_harness is not None:
            model_spec, _ = resolve_harness_spec(inferred_harness, custom=custom_harnesses)
            if target_spec.family != model_spec.family:
                raise ValueError(
                    f"Explicit model {model!r} does not match harness {effective_harness!r}"
                )
        allowed = {family.strip().lower() for family in allowed_families if family.strip()}
        if allowed and target_spec.family not in allowed:
            raise ValueError(
                f"Explicit model {model!r} requires family {target_spec.family!r}, "
                "which is not in allowed_subagent_families; refusing harness rerouting"
            )
    plan = resolve_delegation(
        task_class,
        harness=effective_harness,
        files=files,
        max_loc=max_loc,
        allowed_families=allowed_families,
        custom_harnesses=custom_harnesses,
    )
    if model is not None:
        plan = replace(plan, model=resolve_model_for_harness(effective_harness, model, custom=custom_harnesses))
    argv = build_delegate_command(plan, prompt, cwd=cwd)

    if dry_run:
        return DelegationRunResult(
            plan=plan,
            command=tuple(argv),
            dry_run=True,
            exit_code=0,
            summary="",
            output_path=None,
            full_chars=0,
            summary_chars=0,
            est_tokens_saved=0,
            duration_ms=0,
        )

    exec_runner = subprocess.run if runner is None else runner
    worker_env = build_delegate_env(cwd=cwd)
    runner_kwargs: dict[str, Any] = {"env": worker_env}
    if runner is not None:
        parameters = inspect.signature(runner).parameters
        if "env" not in parameters and not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
            runner_kwargs = {}
    started = time.perf_counter()
    notes = ()
    try:
        completed = exec_runner(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            cwd=str(cwd) if cwd else None,
            **runner_kwargs,
        )
        if (completed.returncode != 0 and plan.model and plan.model.strip() and plan.model.strip().lower() != "auto"
                and _is_model_not_found_error(f"{completed.stderr or ''}\n{completed.stdout or ''}")):
            requested_model = plan.model
            plan = replace(plan, model="auto")
            argv = build_delegate_command(plan, prompt, cwd=cwd)
            completed = exec_runner(argv, capture_output=True, text=True, timeout=timeout_sec,
                                    cwd=str(cwd) if cwd else None, **runner_kwargs)
            if completed.returncode == 0:
                notes = ({"category": "model_fallback", "detail": f"Model {requested_model!r} failed; fell back to harness default."},)
    except FileNotFoundError as exc:
        raise DelegationRunError(
            f"Delegation binary not found ({argv[0]}): {exc}"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise DelegationRunError(
            f"Delegation worker {plan.harness!r} timed out after {timeout_sec:g}s"
        ) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise DelegationRunError(
            f"Delegation worker {plan.harness!r} failed to execute: {exc}"
        ) from exc

    duration_ms = max(0, int((time.perf_counter() - started) * 1000))
    exit_code = int(completed.returncode)
    if exit_code != 0:
        stderr_raw = getattr(completed, "stderr", "") or ""
        if isinstance(stderr_raw, bytes):
            stderr_raw = stderr_raw.decode("utf-8", errors="replace")
        snippet = _clean_stderr_snippet(stderr_raw)
        detail = f": {snippet}" if snippet else ""
        raise DelegationRunError(
            f"Delegation worker {plan.harness!r} exited with status {exit_code}{detail}"
        )

    stdout_raw = getattr(completed, "stdout", "") or ""
    if isinstance(stdout_raw, bytes):
        stdout_raw = stdout_raw.decode("utf-8", errors="replace")
    full_output = stdout_raw

    target_dir = (
        Path(output_dir)
        if output_dir is not None
        else (Path(tempfile.gettempdir()) / "ocx-delegations")
    )
    target_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    hash_input = f"{plan.task_class}:{plan.harness}:{prompt}:{time.time_ns()}".encode("utf-8")
    short_hash = hashlib.sha256(hash_input).hexdigest()[:8]
    artifact_path = target_dir / f"delegate-{plan.task_class}-{ts}-{short_hash}.md"
    artifact_path.write_text(full_output, encoding="utf-8")

    if len(full_output) <= max_inline_chars:
        summary = full_output.strip()
        est_tokens_saved = 0
    else:
        summary = _compact_output(
            full_output,
            artifact_path,
            max_inline_chars=max_inline_chars,
        )
        est_tokens_saved = max(0, (len(full_output) - len(summary)) // 4)

    return DelegationRunResult(
        plan=plan,
        command=tuple(argv),
        dry_run=False,
        exit_code=exit_code,
        summary=summary,
        output_path=str(artifact_path),
        full_chars=len(full_output),
        summary_chars=len(summary),
        est_tokens_saved=est_tokens_saved,
        duration_ms=duration_ms,
        notes=notes,
    )

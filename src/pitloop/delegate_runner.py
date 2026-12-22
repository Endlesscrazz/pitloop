"""Portable, stdlib-only cross-harness read-only delegation runner.

Resolves a DelegationPlan from routing_policy, builds safe non-interactive
read-only CLI argv for canonical harnesses, persists full output to disk,
and compacts verbose outputs to preserve caller context budgets.

Background mode (16-C, CP05-CP07): `submit_background_delegation` stores a durable job through
`DelegationJobs` and starts a detached worker (`python -m pitloop.delegate_runner`). The worker
claims the job, runs the same read-only `run_delegation`, and publishes a fenced result. The
synchronous `run_delegation` path is unchanged.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import hashlib
import inspect
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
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

    from .adapters import _TASK_OWNED_SETTINGS
    from .config import SETTINGS, worker_setting_env

    source = os.environ if base_env is None else base_env
    # One value per setting under both names (a conflicting pair raises here, before any launch).
    resolved = worker_setting_env(source)
    task_owned = {prefix + suffix for suffix in _TASK_OWNED_SETTINGS for prefix in ("PITLOOP_", "OCX_")}
    # Dropped: the parent's task identity under either name, the mirror marker (rebuilt below),
    # every unregistered OCX_* name, and the parent's pane and session identity.
    worker = {
        key: value for key, value in resolved.items()
        if key not in task_owned and key != "PITLOOP_SETTINGS_MIRRORED"
        and not (key.startswith("OCX_") and key[len("OCX_"):] not in SETTINGS)
        and key not in ("HERDR_PANE_ID", "HERDR_SESSION", "CLAUDE_PROJECT_DIR")
    }
    worker.update(worker_profile_env(source))
    worker.update(PITLOOP_ROLE="delegate", OCX_ROLE="delegate", PITLOOP_WORKER_PURPOSE="delegate")
    return worker_setting_env(worker)  # lists the names filled in for legacy readers in the mirror marker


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


# --------------------------------------------------------------------------- background jobs

BACKGROUND_WORKER_MODULE = "pitloop.delegate_runner"
# The worker's claim outlives the harness timeout, so a live worker is never declared timed out.
BACKGROUND_EXECUTION_TTL_SEC = 3600.0
BACKGROUND_MAX_TIMEOUT_SEC = 3000.0
_JOB_FENCE_FIELDS = ("owner_session", "owner_generation", "attempt_id", "contract_fingerprint")


def background_job_payload(
    task_class: str,
    prompt: str,
    *,
    harness: str,
    model: str | None = None,
    cwd: Path | str | None = None,
    files: int | None = None,
    timeout_sec: float = 120.0,
) -> dict[str, Any]:
    """Return the JSON payload a background worker needs to rerun this read-only delegation."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt must be a non-empty string")
    if (isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float))
            or not math.isfinite(timeout_sec) or not 0 < timeout_sec <= BACKGROUND_MAX_TIMEOUT_SEC):
        raise ValueError(f"timeout_sec must be a positive number up to {BACKGROUND_MAX_TIMEOUT_SEC:g}")
    return {
        "task_class": task_class, "prompt": prompt, "harness": harness, "model": model or None,
        "cwd": None if cwd is None else str(cwd), "files": files, "timeout_sec": float(timeout_sec),
    }


def run_job_payload(
    payload: Mapping[str, Any],
    *,
    config: Any = None,
    runner: Callable[..., Any] | None = None,
    output_dir: Path | None = None,
) -> DelegationRunResult:
    """Run one stored background payload through the same read-only `run_delegation`."""
    from .config import load_config

    cfg = load_config() if config is None else config
    cwd = payload.get("cwd")
    return run_delegation(
        payload["task_class"],
        payload["prompt"],
        harness=payload.get("harness"),
        model=payload.get("model"),
        cwd=Path(cwd) if cwd else None,
        files=payload.get("files"),
        allowed_families=cfg.allowed_subagent_families,
        custom_harnesses=cfg.harnesses,
        output_dir=output_dir,
        timeout_sec=float(payload.get("timeout_sec") or 120.0),
        runner=runner,
    )


def submit_background_delegation(
    jobs: Any,
    *,
    project: str,
    request_key: str,
    payload: dict[str, Any],
    owner_session: str,
    owner_generation: int = 1,
    task_id: str = "",
    attempt_id: int = 1,
    contract_fingerprint: str = "",
    input_revision: str = "",
    launcher: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Accept one background job through `DelegationJobs.submit_job` and start a worker when it is ready.

    New intake is refused by the shared service while `background_delegation_enabled` is off
    (`ValueError("background_delegation_disabled")`); a repeated `request_key` returns the stored
    job, also during drain. Returns at once: the caller never waits for the worker.
    """
    job = jobs.submit_job(
        project=project, request_key=request_key, payload=payload, owner_session=owner_session,
        owner_generation=owner_generation, task_id=task_id, attempt_id=attempt_id,
        contract_fingerprint=contract_fingerprint, input_revision=input_revision,
    )
    job["worker_launched"] = False
    # Also on a repeat (`created=False`): a job left queued by a failed launch or a crash gets a
    # worker now. A spare worker is harmless: only `claim_job` starts a job, atomically, once.
    if job.get("state") == "queued" and job.get("reason") is None and launcher is not None:
        try:
            launcher(job["job_id"])
            job["worker_launched"] = True
        except (OSError, subprocess.SubprocessError) as exc:
            # The job stays queued and durable; the next worker or a reconcile can still run it.
            job["worker_launch_error"] = f"{type(exc).__name__}: {exc}"
    return job


def ready_job_ids(jobs: Any) -> list[str]:
    """Return the queued jobs of the profile that a worker could claim now, oldest first."""
    with jobs._read() as cursor:  # read-only snapshot through the shared store
        queued = [row["job_id"] for row in cursor.execute(
            "SELECT job_id FROM delegation_jobs WHERE profile=? AND state='queued' ORDER BY created_at, rowid",
            (jobs.profile,),
        ).fetchall()]
    return [job_id for job_id in queued if jobs.get_status(job_id)["reason"] is None]


def launch_ready_jobs(jobs: Any, launcher: Callable[[str], Any]) -> tuple[list[str], list[dict[str, str]]]:
    """Start one worker per ready queued job; return (launched job IDs, launch errors).

    Recovers jobs that were stored but never got a worker (a failed launch, or a crash between the
    durable submit and the launch). Execution ownership stays with `claim_job`: a worker that
    loses the race finds nothing ready and exits. Disabled intake leaves every job queued.
    """
    launched: list[str] = []
    errors: list[dict[str, str]] = []
    for job_id in ready_job_ids(jobs):
        try:
            launcher(job_id)
            launched.append(job_id)
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append({"job_id": job_id, "error": f"{type(exc).__name__}: {exc}"})
    return launched, errors


def worker_group_alive(pid: int) -> bool:
    """True while a background worker or any process left in its process group may still run.

    `spawn_background_worker` starts each worker in its own session, so the worker PID recorded at
    claim time is also the process-group ID of the harness it runs. A killed supervisor therefore
    proves nothing: its slot is held until the whole group, harness included, has ended. A PID that
    leads no group (an in-process worker) falls back to the plain PID check.
    """
    if type(pid) is not int or pid < 1:
        return False
    try:
        os.killpg(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        pass  # no such group: check the PID itself
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _run_claimed_job(jobs: Any, claimed: Mapping[str, Any], *, config: Any, runner: Callable[..., Any] | None,
                     output_dir: Path | None) -> dict[str, Any]:
    error: str | None = None
    body: dict[str, Any] | None = None
    try:
        result = run_job_payload(claimed["payload"], config=config, runner=runner, output_dir=output_dir)
        body = {
            "summary": result.summary, "output_path": result.output_path, "banner": format_delegate_banner(result),
            "task_class": result.plan.task_class, "harness": result.plan.harness, "model": result.plan.model,
            "profile": result.plan.profile, "effort": result.plan.effort, "notes": list(result.notes),
            "est_tokens_saved": result.est_tokens_saved, "duration_ms": result.duration_ms,
        }
    except Exception as exc:  # every failure is published as the job result; the worker never dies silently
        error = f"{type(exc).__name__}: {exc}"
    recorded = jobs.record_result(
        claimed["job_id"], **{name: claimed[name] for name in _JOB_FENCE_FIELDS},
        claim_token=claimed["claim_token"], state="failed" if error else "succeeded", result=body, error=error,
    )
    return {"job_id": claimed["job_id"], "state": "failed" if error else "succeeded",
            "accepted": recorded["accepted"], "reason": recorded["reason"], "error": error}


def run_background_jobs(
    jobs: Any,
    *,
    job_id: str | None = None,
    worker_pid: int | None = None,
    config: Any = None,
    runner: Callable[..., Any] | None = None,
    output_dir: Path | None = None,
    max_jobs: int | None = None,
    execution_ttl: float = BACKGROUND_EXECUTION_TTL_SEC,
) -> list[dict[str, Any]]:
    """Claim and run ready jobs until none is ready; return one outcome per job run.

    `job_id` is tried first; then any ready job of the profile, so work queued behind a slot
    limit drains. Each result is published with the claim token and owner fence from the claim,
    so a stale or superseded worker can never change a job (see `DelegationJobs.record_result`).
    """
    pid = os.getpid() if worker_pid is None else worker_pid
    outcomes: list[dict[str, Any]] = []
    target = job_id
    while max_jobs is None or len(outcomes) < max_jobs:
        claimed = jobs.claim_job(job_id=target, worker_pid=pid, execution_ttl=execution_ttl)
        if claimed is None:
            if target is None:
                break
            target = None
            continue
        target = None
        outcomes.append(_run_claimed_job(jobs, claimed, config=config, runner=runner, output_dir=output_dir))
    return outcomes


def spawn_background_worker(
    *,
    db_path: Path | str,
    profile: str,
    job_id: str | None = None,
    config_path: Path | str | None = None,
    python: str | None = None,
    popen: Callable[..., Any] | None = None,
) -> int:
    """Start a detached worker process for one job and return its PID.

    The worker gets no protocol stream (stdin and stdout are /dev/null) and its own session, so it
    survives the MCP server and cannot write into the server's JSON-RPC channel.
    """
    from .workspace_profiles import worker_profile_env

    argv = [python or sys.executable, "-m", BACKGROUND_WORKER_MODULE, "--db", str(db_path), "--profile", profile]
    if job_id is not None:
        argv += ["--job-id", job_id]
    if config_path is not None:
        argv += ["--config-path", str(config_path)]
    env = {**os.environ, **worker_profile_env()}
    process = (popen or subprocess.Popen)(
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, env=env, start_new_session=True, close_fds=True,
    )
    if hasattr(process, "wait"):  # reap the child when it ends, so it never lingers as a zombie
        threading.Thread(target=process.wait, name=f"reap-delegate-{process.pid}", daemon=True).start()
    return int(process.pid)


def main(argv: list[str] | None = None) -> int:
    """Internal background worker entry point: `python -m pitloop.delegate_runner --db PATH --profile NAME`."""
    from .config import load_config
    from .delegate_jobs import DelegationJobs
    from .workspace_profiles import activate_workspace_profile, resolve_workspace_profile

    parser = argparse.ArgumentParser(prog="python -m pitloop.delegate_runner",
                                     description="Run ready background delegation jobs (internal worker).")
    parser.add_argument("--db", required=True, type=lambda value: Path(value).expanduser())
    parser.add_argument("--profile", required=True, help="Workspace profile name; empty for none")
    parser.add_argument("--job-id", default=None)
    parser.add_argument("--config-path", type=lambda value: Path(value).expanduser(), default=None)
    arguments = parser.parse_args(argv)
    profile = resolve_workspace_profile(explicit=arguments.profile) if arguments.profile else None
    with activate_workspace_profile(profile):
        config = load_config(arguments.config_path) if arguments.config_path is not None else None
        jobs = DelegationJobs(arguments.db, profile=arguments.profile, config=config)
        outcomes = run_background_jobs(jobs, job_id=arguments.job_id, config=config)
    print(json.dumps({"worker_pid": os.getpid(), "outcomes": outcomes}, sort_keys=True), file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Offline fixture. Real Pitloop state, verification, review policy and merge queue."""
import contextlib
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from unittest.mock import patch

from pitloop import cli, critic
from pitloop.cli import main


def require(condition, detail):
    if not condition:
        raise RuntimeError(detail)


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          text=True, stdout=subprocess.PIPE).stdout.strip()


def pitloop(*args, failure=None):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(list(args))
    output = out.getvalue() + err.getvalue()
    if failure:
        require(code == 1 and failure in output, (args, code, output))
        return output
    require(code == 0, (args, code, output))
    return out.getvalue()


def stub_critic(command, **kwargs):
    verdict = dict(verdict="approve", summary="Stub approval", blockers=[], notes=[],
                   reviewed_files=["value.txt"])
    return subprocess.CompletedProcess(command, 0, json.dumps(verdict), "")


def review(task, **kwargs):
    # Exercise the real provider policy before letting any verdict count.
    # Drop the pre-resolved target: the owner pins the opposite-vendor reviewer there, which
    # would bypass resolving the injected same-vendor claude/sonnet pair this check must refuse.
    negative = {key: value for key, value in kwargs.items()
                if key not in ("critic_target", "critic_target_error")}
    negative.update(reviewer="claude", model="sonnet",
                    custom_harnesses={"aider": {"bundled": True}})
    refused = critic.run_critic_review(
        replace(task, executor="aider", model="sonnet"), runner=stub_critic, **negative)
    require(refused.verdict == "error" and "same-vendor critic refused" in refused.summary
            and refused.author_provider == refused.reviewer_provider == "anthropic", refused)
    return critic.run_critic_review(task, runner=stub_critic, **kwargs)


def install_stubs(root):
    # Only these temporary executables answer the two harness commands.
    for name in ("gemini", "claude"):
        path = root / name
        path.write_text(f"#!{sys.executable} -B\n" + """import sys
from pathlib import Path

if Path(sys.argv[0]).name == "gemini":
    value = 3
elif "expected 2, got 3" in " ".join(sys.argv):
    value = 2
else:
    raise SystemExit("Missing feedback from worker A")
Path("value.txt").write_text(str(value) + chr(10))
""")
        path.chmod(0o700)
    os.environ["PATH"] = str(root) + os.pathsep + os.environ["PATH"]


def run(root):
    repo = root / "demo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    (repo / "value.txt").write_text("1\n")
    git(repo, "add", "value.txt")
    git(repo, "commit", "-m", "Healthy base")
    require(not git(repo, "status", "--porcelain") and int((repo / "value.txt").read_text()) == 1,
            "Bad baseline")
    print("PASS clean baseline value=1")
    grader = root / "grade.py"
    grader.write_text("""from pathlib import Path
value = int(Path('value.txt').read_text())
if value != 2:
    raise SystemExit(f'expected 2, got {value}')
""")
    cut = pitloop("cut", "change", "--repo", str(repo), "--tier", "2", "--executor", "gemini",
                  "--model", "flash", "--goal", "Set value to 2", "--allow", "value.txt",
                  "--acceptance", shlex.join([sys.executable, "-B", str(grader)]), "--json")
    worker = Path(json.loads(cut)["task"]["worktree"])
    install_stubs(root)

    def commit(message):
        git(worker, "commit", "-am", message)
        return git(worker, "rev-parse", "HEAD")

    launch = ("run", "change", "--backend", "subprocess", "--wait", "--json")
    pitloop(*launch, "--executor", "gemini", "--model", "flash")
    commit("Stub worker A")
    feedback = pitloop("verify", "change", "--json", failure="expected 2, got 3")
    print("FAIL stub worker A (gemini): expected 2, got 3 (positive but wrong)")
    prompt = root / "feedback.txt"
    prompt.write_text(feedback)
    pitloop(*launch, "--executor", "claude", "--model", "sonnet", "--prompt-file", str(prompt),
            "--inline-prompt")
    first = commit("Stub worker B uses feedback")
    print("Stub worker B (claude) received the failure and wrote 2")
    queue = ("queue", "wave/demo", "--repo", str(repo), "--tasks", "change", "--json")

    def check(head):
        pitloop("verify", "change", "--json")
        with patch.object(cli, "run_critic_review", review):
            receipt = pitloop("review", "change", "--reviewer", "codex", "--full-diff", "--json")
        result = json.loads(receipt)
        identity = result["review_identity"]
        require(result["passed"] and result["head_sha"] == head and identity["enforce_opposite_vendor"]
                and (identity["author_provider"], identity["reviewer_provider"]) == ("anthropic", "openai"),
                result)
        print("REFUSED Aider + Sonnet and Claude share anthropic")
        print(f"Stub author harness={identity['author_harness']} model_provider={identity['author_provider']} "
              f"critic harness={identity['reviewer_harness']} model_provider={identity['reviewer_provider']} "
              f"approved {head}")

    check(first)
    (worker / "value.txt").write_text("2")
    second = commit("Normalize formatting after review")
    require(first != second, "Branch did not move")
    pitloop(*queue, failure="verification_head_mismatch")
    require(not git(repo, "branch", "--list", "wave/demo"), "Stale merge")
    print("REFUSED stale review after branch advance")
    check(second)
    wave = json.loads(pitloop(*queue))
    git(repo, "merge-base", "--is-ancestor", second, "wave/demo")
    require(git(repo, "show", "wave/demo:value.txt") == "2"
            and git(repo, "show", "main:value.txt") == "1", "Incorrect integration")
    print("PASS wave/demo=2 main=1")
    # The queue owns a separate integration checkout. Release it before task cleanup.
    git(repo, "worktree", "remove", wave["worktree_path"])
    pitloop("clean", "change", "--into", "wave/demo")
    require(git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
            and not worker.exists(), "Worker checkout remains")
    print("PASS clean: zero worker worktrees")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        with patch.dict(os.environ, {
            "PATH": os.environ["PATH"], "HOME": str(root), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z",
            "GIT_AUTHOR_NAME": "Demo", "GIT_COMMITTER_NAME": "Demo",
            "GIT_AUTHOR_EMAIL": "demo@example.invalid", "GIT_COMMITTER_EMAIL": "demo@example.invalid",
            "OCX_DISABLE_PLANNER_NOTIFY": "1", "OCX_DB_PATH": str(root / "demo.db"),
            "OCX_STATE_PATH": str(root / "state.json"),
        }, clear=True), contextlib.chdir(root):
            run(root)

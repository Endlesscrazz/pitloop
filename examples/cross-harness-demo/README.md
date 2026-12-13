# Offline cross-harness demo

From the repository root with Git and Python 3.11+ run

```sh
PYTHONPATH=src python3 -B examples/cross-harness-demo/demo.py
```

For a preview wheel, run `python -B demo.py` with the wheel's environment active.
The script uses an isolated temporary home and repository. Run it again to start from a clean base.

Pitloop launches temporary Gemini and Claude stubs through its subprocess backend. The critic uses a Codex stub.
No model runs. The grader sits outside the worktree. Worker A writes 3 and fails.
Worker B reads the failure and writes 2. Pitloop checks provider independence and binds approval to that commit.
A formatting commit keeps the value at 2 but invalidates the approval. Only fresh receipts allow the queue to merge.
The script removes the integration checkout, then runs `pitloop clean` for the worker.
Only the main checkout remains until the temporary directory closes.

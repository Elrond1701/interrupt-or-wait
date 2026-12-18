"""Per-step code snapshots: full diff against the base commit, including files the agent created (HARNESS.md 5)."""

import re
import time

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
RETRIES = 3
RETRY_SECONDS = 2.0

# A throwaway index (inside .git, so concurrent runs on one machine don't collide) picks up new files
# without touching the agent's own index or `git status`. It is rebuilt from the base tree each time
# instead of copied from the agent's index: a copied stat cache misses same-size edits made within the
# same second (e.g. `a - b` -> `a + b`), so every file is re-hashed. Slower on big repos, never wrong.
SNAPSHOT_COMMAND = (
    'idx="$(git rev-parse --git-dir)/harness_snapshot_index" && rm -f "$idx" '
    '&& GIT_INDEX_FILE="$idx" git read-tree {base} '
    '&& GIT_INDEX_FILE="$idx" git add -A '
    '&& GIT_INDEX_FILE="$idx" git diff --cached --no-color {binary} {base}'
)
MAX_SNAPSHOT_CHARS = 5_000_000
"""Binary file contents are kept (`git diff --binary`, so `git apply` can rebuild the exact working tree). A step
whose diff exceeds this is retaken without them (binary_omitted=True): every snapshot holds the full diff, so one
large binary file would otherwise be copied into each later snapshot of the run."""


def diffstat(diff: str) -> dict:
    files, added, removed = [], 0, 0
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            files.append(line.split(" b/", 1)[-1])
        elif line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return {"files": files, "added": added, "removed": removed}


class Snapshotter:
    """Runs git through the agent's environment. Output goes to the trajectory only; the model never sees it."""

    def __init__(self, env, *, base_sha: str | None = None):
        """`base_sha` continues a run whose base is already known (a resumed fork arm: the agent may have committed)."""
        self.env = env
        if base_sha:
            self.base_sha = base_sha
            return
        out = self._run("git rev-parse HEAD")
        sha = out["output"].strip()
        if out["returncode"] == 0 and re.fullmatch(r"[0-9a-f]{40}", sha):
            self.base_sha = sha
        elif out["returncode"] != -1 and "not a git repository" in out["output"].lower():
            self.base_sha = EMPTY_TREE  # no repo at all (toy tasks): every file the agent writes is new
        else:
            # A repo whose HEAD could not be read (timeout, overloaded container, git refusing the repo). Falling back
            # to the empty tree here would make every snapshot a diff of the whole repo, and the first one that works
            # would count as the first edit, so the run stops as an infrastructure error and is rerun instead.
            raise RuntimeError(f"snapshot base: git rev-parse HEAD failed (returncode {out['returncode']}): "
                               f"{(out['output'] or out.get('exception_info', ''))[-300:]}")

    def _run(self, command: str) -> dict:
        """Execute, retrying a command that did not run at all (returncode -1: timeout or exec error)."""
        for attempt in range(RETRIES):
            out = self.env.execute({"command": command})
            if out["returncode"] != -1:
                break
            time.sleep(RETRY_SECONDS * (attempt + 1))
        return out

    def _diff(self, binary: bool) -> dict:
        command = SNAPSHOT_COMMAND.replace("{base}", self.base_sha).replace("{binary}", "--binary" if binary else "")
        return self._run(command)

    def take(self, step: int) -> dict:
        start = time.perf_counter()
        out = self._diff(binary=True)
        binary_omitted = out["returncode"] == 0 and len(out["output"]) > MAX_SNAPSHOT_CHARS
        if binary_omitted:
            out = self._diff(binary=False)
        diff = out["output"] if out["returncode"] == 0 else ""
        return {
            "step": step,
            "t": time.time(),
            "seconds": round(time.perf_counter() - start, 4),
            "returncode": out["returncode"],
            "binary_omitted": binary_omitted,
            "diffstat": diffstat(diff),
            "diff": diff,
        }

"""Per-step code snapshots: full diff against the base commit, including files the agent created (HARNESS.md 5)."""

import time

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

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

    def __init__(self, env):
        self.env = env
        out = env.execute({"command": "git rev-parse HEAD"})
        self.base_sha = out["output"].strip() if out["returncode"] == 0 else EMPTY_TREE

    def _diff(self, binary: bool) -> dict:
        command = SNAPSHOT_COMMAND.replace("{base}", self.base_sha).replace("{binary}", "--binary" if binary else "")
        return self.env.execute({"command": command})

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

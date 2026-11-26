#!/usr/bin/env bash
# Run on the host, never inside the read-only bot container.
set -euo pipefail
if [[ $# -ne 1 ]]; then
  echo 'Usage: scripts/update-context.sh /absolute/path/to/private-clone' >&2
  exit 2
fi
context_dir=$1
[[ "$context_dir" = /* ]] || { echo 'Use an absolute clone path' >&2; exit 2; }
[[ -d "$context_dir/.git" ]] || { echo 'Expected a regular clone, not a worktree' >&2; exit 2; }
[[ -z "$(git -C "$context_dir" status --porcelain)" ]] || { echo 'Context clone is dirty' >&2; exit 1; }
# No reset, no branch switch, no merge commits. Upstream is selected by the operator.
git -C "$context_dir" pull --ff-only
git -C "$context_dir" rev-parse HEAD

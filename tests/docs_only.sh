#!/usr/bin/env bash
set -euo pipefail
# Never inherit a hook's index, repository, worktree or Git configuration.
git() { env -i PATH="$PATH" GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 git "$@"; }
classifier="$PWD/scripts/docs-only.sh"
repo=$(mktemp -d)
trap 'rm -rf -- "$repo"' EXIT
cd "$repo"
git init -q
git config user.name test
git config user.email test@example.invalid
git config diff.renames true
mkdir -p tests prompts docs/examples
echo test >tests/live_use.py
echo prompt >prompts/task.md
echo guide >docs/guide.md
git add .
git commit -qm base
base=$(git rev-parse HEAD)
check() {
  actual=$(env -i PATH="$PATH" GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 bash "$classifier" "$base")
  [[ "$actual" == "$1" ]] || { echo "expected $1, got $actual" >&2; exit 1; }
}
check false
git mv docs/guide.md docs/new.md
git commit -qm 'rename documentation'
check true
git mv tests/live_use.py docs/examples/live_use.py
git commit -qm 'move test into docs'
check false
git switch -q --detach "$base"
git mv prompts/task.md docs/task.md
git commit -qm 'move prompt into docs'
check false

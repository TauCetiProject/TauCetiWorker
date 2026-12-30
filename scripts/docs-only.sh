#!/usr/bin/env bash
# Classify both sides of moves, including code or tests moved into docs/.
set -euo pipefail
git diff --no-renames --name-only -z "$1" HEAD | {
  changed=false
  docs_only=true
  while IFS= read -r -d '' path; do
    printf 'changed: %q\n' "$path" >&2
    changed=true
    case "$path" in
      prompts/*|tests/*) docs_only=false ;;
      docs/*|*.md) ;;
      *) docs_only=false ;;
    esac
  done
  if "$changed"; then echo "$docs_only"; else echo false; fi
}

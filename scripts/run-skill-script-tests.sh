#!/usr/bin/env bash
#
# Runs every `test_*.py` file under .agents/skills/**/scripts/ with the
# stdlib `unittest` runner (no pip install -- these scripts and their tests
# are stdlib-only by convention). Run by CI
# (.github/workflows/skill-script-tests.yml) on every PR so a regression in
# a skill's script logic (e.g. ericrulez-status-sync's exact-key gate, or
# unslop's mechanical_audit) is caught here instead of on a live run against
# production Jira/GitLab or a real doc.
#
# New skill scripts automatically get picked up the moment a sibling
# test_*.py file exists next to them -- nothing to register here.
#
# Usage: scripts/run-skill-script-tests.sh
# Exit 0 = every discovered test file passed. Exit 1 = at least one failed.

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

test_files=()
while IFS= read -r test_file; do
  test_files+=("$test_file")
done < <(find "$REPO_DIR/.agents/skills" -path "*/scripts/test_*.py" | sort)

if [[ "${#test_files[@]}" -eq 0 ]]; then
  echo "No test_*.py files found under .agents/skills/**/scripts/ -- nothing to run."
  exit 0
fi

fail=0
for test_file in "${test_files[@]}"; do
  echo "--- ${test_file#"$REPO_DIR/"} ---"
  if ! python3 "$test_file" -v; then
    fail=1
  fi
  echo
done

if [[ "$fail" == 1 ]]; then
  echo "One or more skill script test suites failed."
  exit 1
fi

echo "OK: ${#test_files[@]} skill script test suite(s) passed."

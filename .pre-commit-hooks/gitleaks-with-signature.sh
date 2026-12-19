#!/bin/bash

set -e

GL_PASSED="$(git rev-parse --absolute-git-dir)/.gitleaks_passed"
rm -f "$GL_PASSED"

# Exit when gitleaks is not installed
if ! command -v gitleaks &> /dev/null; then
    echo "Warning: gitleaks is not installed. Skipping..." >&2
    sleep 10
    exit 0
fi

# Install a copy so the shared hook survives removal of this worktree
repo_root=$(git rev-parse --show-toplevel)
hooks_dir=$(git rev-parse --git-path hooks)

if [[ ! -e "$hooks_dir/commit-msg" && ! -L "$hooks_dir/commit-msg" ]]; then
    mkdir -p "$hooks_dir"
    cp "$repo_root/.pre-commit-hooks/append-gitleaks-signature.sh" "$hooks_dir/commit-msg"
fi

# Run gitleaks to detect hardcoded secrets
gitleaks git --pre-commit --redact --staged --no-banner --no-color --log-level error --verbose

# Signal success so the commit-msg hook generates the signature
gitleaks version > "$GL_PASSED"

exit 0

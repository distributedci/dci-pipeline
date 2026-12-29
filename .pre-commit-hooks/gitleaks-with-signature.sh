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

# Install the commit-msg hook as a copy, unlike tools/dci-install-git-hooks
# which symlinks its hooks: the hooks directory is shared between worktrees
# and a symlink would dangle once this worktree is removed, while a copy
# keeps working. --git-path hooks honors a configured core.hooksPath, so the
# copy lands where git looks for hooks.
repo_root=$(git rev-parse --show-toplevel)
hooks_dir=$(git rev-parse --git-path hooks)
commit_msg="$hooks_dir/commit-msg"
source_commit_msg="$repo_root/.pre-commit-hooks/append-gitleaks-signature.sh"

# Replace a broken symlink left by an older install pointing into a
# removed worktree
if [[ -L "$commit_msg" && ! -e "$commit_msg" ]]; then
    rm -f "$commit_msg"
fi

if [[ ! -e "$commit_msg" ]]; then
    if [[ ! -f "$source_commit_msg" ]]; then
        # Only warn when this file is vendored without its companion, so a
        # missing commit-msg hook does not block the commit
        echo "Warning: $source_commit_msg not found, commit messages will not be signed" >&2
    else
        mkdir -p "$hooks_dir"
        cp "$source_commit_msg" "$commit_msg"
    fi
fi

# Run gitleaks to detect hardcoded secrets
gitleaks git --pre-commit --redact --staged --no-banner --no-color --log-level error --verbose

# Signal success so the commit-msg hook generates the signature
gitleaks version > "$GL_PASSED"

exit 0

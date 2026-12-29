#!/usr/bin/env bash
# Only read the two public repositories. Keep the candidate in this runner.
set -euo pipefail
git init -q candidate
cd candidate
git remote add origin https://github.com/GoPoux4/AzurLaneAutoScript.git
git remote add upstream https://github.com/LmeSzinc/AzurLaneAutoScript.git
git fetch -q --no-tags --filter=blob:none origin refs/heads/custom:refs/remotes/origin/custom
# Fetch new blobs from upstream now. The fork may not have them yet.
git fetch -q --no-tags upstream refs/heads/master:refs/remotes/upstream/master
base=$(git rev-parse refs/remotes/origin/custom)
upstream=$(git rev-parse refs/remotes/upstream/master)
printf 'custom `%s` / upstream master `%s`\n' "$base" "$upstream" >> "$GITHUB_STEP_SUMMARY"

# Require the original four customizations to remain in the branch history.
if ! git merge-base --is-ancestor dd40e7962608e9404c99a79aa73fdd3f7db4561f "$base"; then
    echo "::error::The custom branch no longer contains the original custom commits."
    exit 1
fi

if git merge-base --is-ancestor "$upstream" "$base"; then
    echo "Already up to date." >> "$GITHUB_STEP_SUMMARY"
    # Manual and setup runs still exercise the tests and authenticated dry run.
    if [[ "$GITHUB_EVENT_NAME" == schedule ]]; then
        exit 0
    fi
    changed=false
    tree=$(git rev-parse "$base^{tree}")
    candidate=$base
else
    changed=true
    if ! tree=$(git merge-tree --write-tree "$base" "$upstream"); then
        printf '%s\n' "$tree"
        echo "::error::Merge failed. Resolve conflicts manually on custom."
        exit 1
    fi
    if ! git diff --quiet --no-renames "$base" "$tree" -- .github/workflows; then
        echo "::error::Review upstream workflow changes manually before merging."
        exit 1
    fi
    candidate=$(git -c user.name='github-actions[bot]' \
        -c user.email='41898282+github-actions[bot]@users.noreply.github.com' \
        commit-tree "$tree" -p "$base" -p "$upstream" \
        -m "Merge LmeSzinc/AzurLaneAutoScript master (${upstream:0:9}) into custom")
fi

{
    echo "base=$base"
    echo "upstream=$upstream"
    echo "changed=$changed"
    echo "tree=$tree"
    echo "candidate=$candidate"
} >> "$GITHUB_OUTPUT"

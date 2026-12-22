#!/bin/sh
# Commit a patch to the branch $BRANCH and open or update its pull request.
#
#   BRANCH=mainline-update GH_TOKEN=... sh scripts/open_update_pr.sh update.patch summary.md
#
# Used by .github/workflows/mainline.yml in a checkout of main.  The branch is written
# anew from main each time, unless it has a commit of somebody else.
set -eu

patch=$1
summary=$2
bot='github-actions[bot]'
: "${BRANCH:?}"
case $BRANCH in main|master) echo "refusing to write to $BRANCH" >&2; exit 1;; esac

if git fetch -q origin "+refs/heads/$BRANCH:refs/remotes/origin/$BRANCH" 2>/dev/null; then
    others=$(git log --format=%an "origin/main..origin/$BRANCH" | grep -vxF "$bot" || true)
    if [ -n "$others" ]; then
        echo "::error::$BRANCH has commits of $(echo "$others" | sort -u | tr '\n' ' '); merge or delete it first"
        exit 1
    fi
fi

git checkout -q -B "$BRANCH"
git apply --index --binary "$patch"
pin=$(sed -n 's/^MAINLINE_COMMIT = "\([0-9a-f]*\)" *#* *\(.*\)$/\2/p' scripts/mainline_tree.py)
if git diff --cached --quiet -- scripts/mainline_tree.py; then
    title="meta-socc: update the recipe"
else
    title="Update the mainline data to Linux ${pin:-newer commit}"
fi
git -c user.name="$bot" -c user.email='41898282+github-actions[bot]@users.noreply.github.com' \
    commit -q -m "$title"
git push -q --force origin "HEAD:refs/heads/$BRANCH"

number=$(gh pr list --head "$BRANCH" --state open --json number --jq '.[0].number // empty')
if [ -n "$number" ]; then
    gh pr edit "$number" --title "$title" --body-file "$summary"
elif ! gh pr create --base main --head "$BRANCH" --title "$title" --body-file "$summary"; then
    echo "::error::The branch $BRANCH is pushed, but no pull request could be opened. Allow it in" \
        "Settings > Actions > General > Allow GitHub Actions to create and approve pull requests," \
        "or open it by hand."
    exit 1
fi

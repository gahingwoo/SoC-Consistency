#!/bin/sh
# Commit a patch and push it to main.
#
#   sh scripts/push_update.sh update.patch [link to the run that made it]
#
# Used by .github/workflows/mainline.yml in a fresh checkout of main, after all tests
# passed.  Never forces: if somebody pushed since the checkout, the push is refused.
set -eu

patch=$1
link=${2:-}
bot='github-actions[bot]'

if ! git apply --3way --binary "$patch"; then
    echo "::error::main has changed since the data was generated, and the patch conflicts with it; run the workflow again"
    exit 1
fi
pin=$(sed -n 's/^MAINLINE_COMMIT = "\([0-9a-f]*\)" *#* *\(.*\)$/\2/p' scripts/mainline_tree.py)
if git diff --cached --quiet -- scripts/mainline_tree.py; then
    title="meta-socc: update the recipe"
else
    title="Update the mainline data to Linux ${pin:-newer commit}"
fi
git -c user.name="$bot" -c user.email='41898282+github-actions[bot]@users.noreply.github.com' \
    commit -q -m "$title" ${link:+-m "What changed: $link"}
git push -q origin HEAD:refs/heads/main

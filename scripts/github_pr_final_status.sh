#!/bin/bash
# Posts the final commit status for a build whose preamble
# (github_pr_webhook.sh) ran with PR_STATUS_FILE set.
# Usage: github_pr_final_status.sh success|failure
# Bind GITHUB_STATUS_USER/GITHUB_STATUS_TOKEN right around the call: an App
# token bound at build start has expired by the end of a long build.
# Always exits 0; a failed POST must not change the build result.
set -uo pipefail

state=$1
if [ ! -s "${PR_STATUS_FILE:-}" ]; then
    echo "No PR status file; the preamble posted no pending status, nothing to finish"
    exit 0
fi

case "$state" in
    success) outcome=succeeded ;;
    *) outcome=failed ;;
esac
repo=$(jq -r .repo "$PR_STATUS_FILE")
sha=$(jq -r .sha "$PR_STATUS_FILE")
body=$(jq --arg state "$state" --arg outcome "$outcome" --arg url "${BUILD_URL:-}" \
    '{state: $state, target_url: $url, description: "\(.label) \($outcome)", context: .context}' \
    "$PR_STATUS_FILE")

echo "Setting GitHub status $(jq -c .context <<< "$body") to '$state' for ${repo}@${sha}"
out=$(mktemp)
for attempt in 1 2 3 4 5; do
    code=$(curl -s -o "$out" -w '%{http_code}' --max-time 60 \
        -u "${GITHUB_STATUS_USER}:${GITHUB_STATUS_TOKEN}" -X POST \
        -H "Accept: application/vnd.github+json" \
        "https://api.github.com/repos/${repo}/statuses/${sha}" -d "$body") || code=""
    if [ "$code" = "201" ]; then
        rm -f "$out"
        exit 0
    fi
    echo "status POST returned ${code:-no response}, attempt ${attempt}/5"
    cat "$out"
    [ "$attempt" -lt 5 ] && sleep $((attempt * 5))
done
rm -f "$out"
echo "ERROR: could not post the final status"
exit 0

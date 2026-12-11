# Preamble for pull-request jobs started by pr-job-trigger, concatenated after
# build_utils.sh.  The trigger has authorized the event and posts the commit
# status, so the job binds no credentials.  ghprbActualCommit is the PR head
# the status goes on: stop if the workspace is on a different one.  The
# workspace is on the PR's merge ref, whose second parent is the head; read
# the raw object because a shallow clone hides the parents.
if [ -z "${ghprbPullId:-}" ]; then
    echo "ERROR: no PR number (ghprbPullId)"
    exit 1
fi
checked_out=$(git cat-file commit HEAD | sed -n '/^$/q; s/^parent //p' | sed -n 2p)
if [ -n "${ghprbActualCommit:-}" ] && [ "$checked_out" != "$ghprbActualCommit" ]; then
    echo "ERROR: the merge ref of PR ${ghprbPullId} is for ${checked_out:-an unknown commit}, not ${ghprbActualCommit}."
    echo "The PR was pushed after this build was triggered, or it has conflicts."
    exit 1
fi
# Manual builds of this job get no ghprbActualCommit.
ghprbActualCommit="${ghprbActualCommit:-$checked_out}"
export ghprbPullId ghprbActualCommit

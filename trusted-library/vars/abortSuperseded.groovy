// Abort superseded builds on behalf of sandboxed pipelines.
//
// Trusted library: this runs outside the Groovy sandbox with full access to
// the controller, and any pipeline can call any method here with any
// arguments.  Read ../README.md before changing it.

import hudson.AbortException
import hudson.model.Job
import hudson.model.ParametersAction
import hudson.model.Result
import jenkins.model.Jenkins
import org.jenkinsci.plugins.workflow.cps.CpsThread

// Abort the running builds of a PR that a run of args.checks on args.sha
// supersedes: any build of the PR on another head, or a same-head build
// whose CHECKS are all in args.checks.  A same-head build doing anything
// the new run won't redo survives.  An empty sha supersedes every build.
//
// args: pr, sha, checks (space-separated) and job (default: the calling
// job, where only builds older than the caller are considered).
// Returns the aborted build numbers.
def prBuilds(Map args) {
  def res = abortPrBuilds(args.job as String, args.pr as String,
                          args.sha as String, args.checks as String)
  res.log.each { echo("${it}") }
  return res.aborted
}

// Abort the running builds of args.job, older than build args.olderThan,
// that are building another commit of args.branch.  Only builds of
// ceph-ci.git count: builds of ceph.git use the same branch names.  Looks
// at the newest args.searchDepth builds.
// Returns the aborted build numbers.
def devBuilds(Map args) {
  return abortDevBuilds(args.job as String, args.branch as String,
                        args.sha1 as String, args.olderThan as int,
                        (args.searchDepth ?: 200) as int)
}

// The name of the job to abort builds of: jobName if the calling job may
// do that, the calling job itself if jobName is null.
@NonCPS
def allowedTarget(String jobName) {
  // Job whose builds may be aborted -> jobs that may ask for it.  A job
  // may also abort older builds of itself.
  def allowedCallers = [
    "ceph-pr-pipeline":  ["ceph-pr-pipeline-trigger"],
    "ceph-dev-pipeline": ["ceph-trigger-build"],
  ]
  // From the execution, not from a script variable a caller could set.
  def caller = CpsThread.current().getExecution().getOwner().getExecutable()
      .getParent().getFullName()
  if (jobName == null || jobName == caller) {
    return caller
  }
  if (!(allowedCallers[jobName] ?: []).contains(caller)) {
    throw new AbortException("${caller} may not abort builds of ${jobName}")
  }
  return jobName
}

@NonCPS
def abortPrBuilds(String jobName, String pr, String sha, String checks) {
  def me = CpsThread.current().getExecution().getOwner().getExecutable()
  def job = Jenkins.get().getItemByFullName(allowedTarget(jobName), Job.class)
  def own = (job == me.getParent())
  def wanted = (checks ?: "").tokenize(" ")
  def res = [aborted: [], log: []]
  if (job == null || pr == null) {
    return res
  }
  for (def b : job.getBuilds()) {
    if (!b.isBuilding() || (own && b.getNumber() >= me.getNumber())) {
      continue
    }
    def params = b.getAction(ParametersAction.class)
    def param = { name -> params?.getParameter(name)?.getValue()?.toString() }
    if (param("ghprbPullId") != pr) {
      continue
    }
    def name = "${job.getFullName()} build #${b.getNumber()}"
    def b_checks = (param("CHECKS") ?: "").tokenize(" ")
    if (sha && param("HEAD_SHA") == sha && !wanted.containsAll(b_checks)) {
      res.log << "Keeping ${name}: same head, checks " +
                 "[${b_checks.join(' ')}] not fully covered by " +
                 "[${wanted.join(' ')}]"
      continue
    }
    // Jenkins can list a killed build as building with no executor left
    def exec = b.getExecutor()
    if (exec == null) {
      res.log << "Skipping ${name}: marked as building but has no executor"
      continue
    }
    res.log << "Aborting superseded ${name}"
    exec.interrupt(Result.ABORTED)
    res.aborted << b.getNumber()
  }
  return res
}

@NonCPS
def abortDevBuilds(String jobName, String branch, String sha1, int olderThan, int searchDepth) {
  if (jobName == null) {
    throw new AbortException("devBuilds needs a job")
  }
  def job = Jenkins.get().getItemByFullName(allowedTarget(jobName), Job.class)
  def aborted = []
  if (job == null || branch == null) {
    return aborted
  }
  def searched = 0
  for (def b : job.getBuilds()) {
    if (++searched > searchDepth) {
      break
    }
    if (b.getNumber() >= olderThan || !b.isBuilding()) {
      continue
    }
    def params = b.getAction(ParametersAction.class)
    def param = { name -> params?.getParameter(name)?.getValue()?.toString() }
    if (param("BRANCH") != branch || param("SHA1") == sha1) {
      continue
    }
    def repo = param("CEPH_REPO")
    if (repo && !repo.endsWith("/ceph-ci")) {
      continue
    }
    def exec = b.getExecutor()
    if (exec == null) {
      continue
    }
    exec.interrupt(Result.ABORTED)
    aborted << b.getNumber()
  }
  return aborted
}

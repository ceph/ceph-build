# Trusted pipeline library

jenkins.ceph.com loads `vars/` from this directory as the global trusted
pipeline library `ceph-build-trusted`.  It does the one thing the Groovy
sandbox does not let a pipeline do: abort superseded builds of another job.
Without it, that needs script approvals (`Jenkins.get()`, `getRawBuild`,
`Executor.interrupt`, ...) that are global, so every sandboxed pipeline on
the controller gets them.

```groovy
library("ceph-build-trusted")
abortSuperseded.prBuilds(job: "ceph-pr-pipeline", pr: "123", sha: sha, checks: "signed api")
abortSuperseded.devBuilds(job: "ceph-dev-pipeline", branch: "wip-foo", sha1: sha, olderThan: 42)
```

Which job may abort builds of which job is the `allowedCallers` table in
`vars/abortSuperseded.groovy`.  A copy of a job under another name is
refused until it is added there.

## Rules for code in this directory

It runs outside the sandbox, as SYSTEM, on the controller.  Any pipeline on
the controller can load the library and call every method in it, helpers
included, with any arguments.  So:

- Find the calling build with `CpsThread.current()`, which no caller can
  influence, not through `currentBuild`, `env` or `params`.
- Keep policy in local variables.  A caller can assign to a field of the
  library (`abortSuperseded.someField = ...`).
- Take and return only strings, numbers and lists of them.  Never return a
  `Run`, `Job` or anything else from the Jenkins model, and never act on
  one passed in.
- Add nothing here that a sandboxed pipeline can do itself.

## Controller setup

The library is a global setting of the controller, not part of any job, so
jenkins-job-builder cannot create it.  jenkins.ceph.com sets it with
Configuration as Code:

```yaml
unclassified:
  globalLibraries:
    libraries:
    - name: "ceph-build-trusted"
      defaultVersion: "main"
      implicit: false
      allowVersionOverride: false
      includeInChangesets: false
      cachingConfiguration:
        refreshTimeMinutes: 60
      retriever:
        modernSCM:
          libraryPath: "trusted-library/"
          scm:
            gitSource:
              remote: "https://github.com/ceph/ceph-build"
              traits:
              - "gitBranchDiscovery"
```

- Jenkins fetches the library from `main` itself when a pipeline loads it.
  Merging here is the deploy.
- `allowVersionOverride` must stay false.  With it on, any pipeline can
  load this library from any branch and run it unsandboxed.
- The cache keeps the git checkout out of most build logs and build pages.
  A merged change is picked up within the hour; clearing the cache on the
  library's entry applies it at once.
- A pipeline that cannot load the library logs a warning and carries on
  without aborting anything.

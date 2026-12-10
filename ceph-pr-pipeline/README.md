# ceph-pr-pipeline

One pipeline for all ceph.git PR checks, replacing the GitHub Pull Request
Builder plugin and six freestyle jobs.  ceph.git is cloned once and built once
(x86_64, with tests); the test legs run on separate builders from the shared
build tree.  The GitHub status contexts are unchanged, so branch protection
rules don't change.

| Status context | Replaces | How it runs now |
| --- | --- | --- |
| `Signed-off-by` | [ceph-pr-commits](../ceph-pr-commits/) | GitHub API only, no clone, seconds |
| `Unmodified Submodules` | [ceph-pr-submodules](../ceph-pr-submodules/) | GitHub API only, no clone, seconds |
| `make check` | [ceph-pull-requests](../attic/ceph-pull-requests/) | shared build → ctest on its own builder |
| `ceph API tests` | [ceph-pr-api](../attic/ceph-pr-api/) | shared build → API tests on its own builder |
| `ceph windows tests` | [ceph-windows-pull-requests](../attic/ceph-windows-pull-requests/) | parallel leg, containerized builds + one Windows VM (see below) |
| `make check (arm64)` | [ceph-pull-requests-arm64](../attic/ceph-pull-requests-arm64/) | parallel leg, build+test on one arm64 node |

## Flow

```
webhook (pull_request / issue_comment)
  └─ ceph-pr-pipeline-trigger         gating, cancellation, label handling
       └─ ceph-pr-pipeline
            prepare                   resolve PR, classify files, post pending statuses
            ├─ Signed-off-by          GitHub API
            ├─ Unmodified Submodules  GitHub API
            ├─ ceph windows tests     (noble+libvirt) container builds + Windows VM
            ├─ build and test (arm64) (arm64)  restore-or-build + tests
            └─ build and test
                 build ceph           (huge)  ONE clone, bwc -e buildtests, tree + image → S3
                 ├─ make check        tree + image ← S3, bwc -e tests
                 ├─ ceph API tests A  tree + image ← S3, run-backend-api-tests <modules> (in container)
                 └─ ceph API tests B  tree + image ← S3, run-backend-api-tests <modules> (in container)
```

- **Cache:** build trees are zstd-tarred to the Sepia LRC's RGW (the doli
  cluster) as `pr-builds/<PR>/<head sha>-<base sha>.<arch>.tar.zst` — the
  tree is a product of the PR merged onto its target branch, so the key is
  exactly those two inputs and the cache invalidates itself when either
  side moves.  Re-runs with both unchanged skip compilation
  (`FORCE_BUILD=true` overrides).
- **Image travels with the tree:** the bwc build image the tree was
  compiled in is `podman save`d next to it (`….<arch>.image.tar.zst`,
  ~1.7G compressed) and `podman load`ed by the test legs before bwc runs.
  bwc's own cache check only compares a hash of the image's *sources*, and
  every builder used to build its own copy, so identically-tagged images
  differed across the fleet (2026-10-16: 2371 cached PR images in six
  distinct sizes, a tree built against `/opt/ceph` boost landing in a copy
  without it).  The arm64 leg builds and tests on one node and needs none
  of this.  A tree cached before this existed has no image object and the
  test legs fall back to the builder's own image, with a note in the log.
- **API test shards:** the dashboard suite is ~90 min of serial tests, so
  it runs as two shards on two builders under the one `ceph API tests`
  status.  Shard B is the fixed list in the Jenkinsfile (`api_shard_b`:
  modules that touch mgr/cluster-wide state) plus `test_module_selftest`
  last; shard A is every other `qa/tasks/mgr/dashboard/test_*.py` in the
  tree, so new modules need no change here.  Each shard's vstart logs are
  archived under `api-logs-<shard>/`.
- **Statuses:** each leg posts its own context via the GitHub API.  Pending
  is posted from `prepare` before legs wait for executors; canceled/failed
  runs finalize any still-pending contexts.  Docs/container/gha-only PRs
  (plus src/script-only for make check and the API tests, and qa-only for
  windows/arm64) report success without building.  qa-only PRs still run
  make check (run-tox-qa lints qa/) and the API tests (which execute
  qa/tasks/mgr).
- **Checkout:** each leg checks out the PR head and **merges it locally**
  onto the target-branch head pinned once in prepare -- GitHub's
  `refs/pull/N/merge` is refreshed lazily and can silently point at a stale
  base, so nothing relies on it.  A per-builder ceph.git mirror (heads only,
  auto-created on first use, refreshed each run; location overridable via
  `CEPH_REFERENCE_REPO`) keeps the full-history clones down to seconds.

## The windows leg

Historically ([ceph-windows-pull-requests](../attic/ceph-windows-pull-requests/))
this check provisioned three VMs per run: an Ubuntu VM to cross-compile
Ceph for Windows in, a second Ubuntu VM to build and host a vstart cluster,
and a Windows VM to run the tests — 114–177 minutes, most of it VM
provisioning and two from-scratch builds.  Now only the Windows client is a
VM (it loads the wnbd/Dokan kernel drivers; nothing but a real Windows
kernel can); both builds run in containers on the builder host with
persistent caches.  Measured: 79 min on a node with cold caches, ~60 warm.

Steps, in order (all scripts in [scripts/ceph-windows](../scripts/ceph-windows/)):

1. **Checkout**: ceph-build, plus the PR merged locally onto the pinned
   target-branch head, then submodules.
2. **Cross-compile** (`win32_build_container`): runs the PR's own
   `win32_build.sh` in a podman container built from
   `win32-build.containerfile` (just the mingw toolchain packages; podman's
   layer cache makes the image build a no-op after each builder's first
   run).  Produces
   `$WORKSPACE/ceph.zip`; the build tree is then removed so `do_cmake.sh`
   can run later.  Two per-builder caches under `~/.cache/ceph-win32-build/`:
   - `deps/<sha>`: the compiled mingw deps (mingw-llvm, boost, openssl,
     ...), keyed by the sha of the branch's `win32_deps_build.sh` +
     `mingw_conf.sh` + the containerfile, so a deps change in any branch
     just builds a new entry (flock-guarded); `win32_build.sh` skips the
     whole deps build when the cache's `completed` marker exists.
   - `ccache`: compiler cache for the tree itself.  Mount paths are fixed
     (`/workspace`, `/depscache`) so object paths stay stable across builds
     and nodes.  `MINGW_LLVM_DIR` must be exported into the container:
     `mingw_conf.sh` defaults it relative to the ceph tree, not `DEPS_DIR`.
3. **`setup_libvirt`**: ensures the libvirt default NAT network (virbr0,
   192.168.122.1) and the ssh helpers.
4. **`setup_libvirt_windows_vm`**: boots the pristine Windows Server 2019
   image as a QEMU/KVM guest on that network.
5. **`setup_ceph_vstart_container`**: compiles the PR's own source into
   the Ceph cluster the Windows client is tested against, and starts it.
   Nothing prebuilt is downloaded and no release is involved: bwc starts
   a container that has Ceph's build dependencies installed, mounts the
   same `$WORKSPACE/ceph` checkout (the PR merged onto its target
   branch) inside it, and runs `do_cmake.sh && ninja vstart` on it —
   `CMAKE_BUILD_TYPE=Release` just means an optimized compile of the
   PR's code.  Because both the client zip and the cluster come from
   this one checkout, a PR that changes mon/osd/mds behavior is tested
   on both sides of the wire, exactly like the VM flow was.  ccache is
   what makes the compile fast: a per-builder stash of object files from
   previous runs, so source files the PR didn't change are cache hits
   and only the PR's actual changes recompile (~5 min typical; ~10 min
   on a builder compiling for the first time).  vstart.sh then launches
   the daemons (mon/mgr/osd/mds) inside a second, long-lived container
   named `ceph_build`.  That container shares the host's network
   (`--net=host`) and the daemons bind 192.168.122.1 — the builder's own
   address on the libvirt NAT bridge — which is an address the Windows
   VM can reach, so the client talks to the cluster like it would any
   remote one.  The leg waits (bounded) for a READY marker the vstart
   script drops once pools are set up, and fails immediately if the
   cluster container dies instead.  Two vstart behaviors worth knowing:
   - vstart writes `mds root ino uid/gid = $(id -u/-g)` into the MDS conf,
     and the Windows client mounts with `client_mount_uid/gid = 1000` and
     `client_permissions = true` — the cluster must be started by uid 1000
     (as the VM's ubuntu user silently always did) or every cephfs write
     from the client gets EACCES.
   - vstart writes outside its data dir: `logrotate.conf`/`.state` in the
     build dir and `vstart_environment.sh` next to itself in src.  The
     vstart user owns the build dir wholesale plus that one src file; the
     host-side conf/keyring/log extraction goes through `podman cp`/`podman
     exec` because those files are subuid-owned on the host.
6. **`run_tests`**: uploads `ceph.zip` + conf/keyring to the Windows VM,
   runs `run_tests.ps1` and the qa/workunits/windows suite.  With
   `VSTART_CONTAINER` set, its cluster-side diagnostics use `podman exec`
   and local log copies; unset, the old ssh-into-the-VM behavior is
   unchanged (the old freestyle job shares this script).
7. **Cleanup** (post): remove both containers, destroy the VM, wipe the
   workspace.

The leg needs `installed-os-noble` builders: the container builds need a
modern podman, and on jammy `setup_container_runtime.sh` can only provide
docker.  The `ceph-windows-container-build` job runs step 2 standalone for
validation or one-off manual windows builds.

## Gating

- PR author with write/admin on ceph/ceph (the same check as ceph.git's
  `author-ci-perms.yml` workflow, which labels/comments on such PRs): CI
  runs automatically.
- Otherwise: all applicable contexts wait as pending until a Ceph developer
  adds the `ci-approved` label (which also clears `needs-ci-approval`).  **Every push removes the label**, cancels running
  builds, and resets statuses — it must be re-added for the new code.
- Comment phrases (org members always, others only while labeled):
  `jenkins retest ...` re-runs everything; `jenkins test <check>` runs one of
  `make check`, `make check arm64`, `api`, `windows`, `signed`, `submodules`.
  Bare `jenkins test` runs nothing.  `jenkins test make check ppc64le` is
  handled by the standalone `ceph-pull-requests-ppc64le` freestyle job (fed
  by the same webhook), not by this pipeline.

## Credentials and PR code

Every build and test leg runs the PR's code on the builder itself (`bwc`
executes the PR's `src/script/build-with-container.py`), so no credential is
bound for a whole stage:

- `github-app-ceph-jenkins`: only on `built-in`, the controller, where no
  PR code runs: the prepare stage, the Signed-off-by and submodule checks,
  and every status POST.  A builder keeps whatever an earlier PR's build
  left on it, so a token bound there is exposed even before this build's
  PR code has run.
- `doli-lrc-pr-builds-ro` (read-only): around cache lookups and downloads.
  Until that credential exists the pipeline warns and reads with the
  read-write key.
- `doli-lrc-pr-builds` (read-write): around the two cache uploads only, on
  the x86_64 and arm64 build nodes.  Still on a builder: moving it off
  would need presigned multipart uploads minted on the controller.
- Docker Hub: no login.  `scripts/docker_mirror.sh` points podman at the
  `mirror-docker` proxy cache on quay-int for `docker.io` images.
- `ceph_win_ci_private_key`: only while the Windows client VM is started,
  before the PR's code runs on that node.  `setup_build_ssh_key` then
  authorizes a key generated for the build on the VM, and the rest of the
  leg uses that.

## Rollout

1. Credentials: `pr-check-trigger-token`, `github-app-ceph-jenkins` (GitHub
   App `ceph-jenkins-ci`, installed on the ceph org with commit statuses,
   pull requests and issues write and contents/metadata read; both the
   trigger and the pipeline bind it as a username/password credential and
   get a one-hour installation token, so the pipeline binds it around each
   API call rather than once per run), `doli-lrc-pr-builds` (RGW keys for
   the `ceph-pr-builds` user on the doli LRC), `doli-lrc-pr-builds-ro`
   (keys that can only read the `ceph-pr-builds` bucket), `ceph_win_ci_private_key`.
   See "Credentials and PR code" below for where each one is bound.
2. Deploy both jobs with JJB, and set up the `ceph-build-trusted` pipeline
   library once (`trusted-library/README.md`).  The jobs use it to abort
   superseded builds; they need no script approvals.
3. Test side by side: run `ceph-pr-pipeline` manually with a PR number and
   `STATUS_PREFIX=pipeline/` so required contexts are untouched.
4. Add the webhook:
   `https://jenkins.ceph.com/generic-webhook-trigger/invoke?token=<pr-check-trigger-token value>`
   for `pull_request` + `issue_comment`, content type `application/json`.
5. Flip: disable the GHPRB triggers on the six old jobs, drop `STATUS_PREFIX`.
6. The cache lives in the dedicated `ceph-pr-builds` bucket on the doli
   LRC's RGW (any `doli0N.front.sepia.ceph.com:8080` endpoint; the legs
   pick the first one that answers).  The bucket-wide 21-day expiry
   lifecycle rule and a 20T quota on the `ceph-pr-builds` RGW user live
   server-side.  The per-builder ceph.git mirrors
   create themselves on first use.

## Known gaps

- API tests now run inside the build container (was: bare noble host);
  validate on a real PR before the flip.
- The two API test shards change which modules run after which.  One
  hidden dependency is already known and handled (`test_module_selftest`
  needs a filesystem to exist, see `api_shard_b` in the Jenkinsfile);
  run `jenkins test api` a few times on a scratch PR before relying on
  the split, and move a module across if another turns up.
- Dashboard-frontend cobertura publishing is not wired up yet.
- A hard kill (double abort) skips `post{}`, so statuses stay pending.
- `build-with-container.py` names its container `ceph_build`: one leg per
  builder at a time (true today with single-executor builders).

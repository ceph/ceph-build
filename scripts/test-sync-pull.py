#!/usr/bin/env python3
"""Tests for sync-pull.py; no network or rsync/ssh needed (both are faked).

    ./test-sync-pull.py [-v]
"""

import contextlib
import importlib.util
import io
import json
import socket
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("sync_pull", HERE / "sync-pull.py")
sp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sp)

PROJECT, RELEASE, SHA1 = "ceph", "squid", "a" * 40
VERSION = "19.2.3-1-gabcdef"
CHACRA = f"https://chacra.ceph.com/repos/{PROJECT}/{RELEASE}/{SHA1}"
SHAMAN = f"https://shaman.ceph.com/api/repos/{PROJECT}/{RELEASE}/{SHA1}"

TABLE = """\
Platforms
---------

+---------------+-------+-------+
| Distribution  | Arch  | Squid |
+---------------+-------+-------+
| Debian 12     | x86   | C     |
+---------------+-------+-------+
| Ubuntu 22.04  | x86   | A     |
+---------------+-------+-------+
| CentOS 9      | x86   | A     |
+---------------+-------+-------+
| Rocky 10      | x86   | Ae    |
+---------------+-------+-------+

Container Hosts
---------------
"""
# Resulting targets for TABLE
DEBS = ["debian/bookworm", "ubuntu/jammy"]
ELS = ["centos/9", "rocky/10"]


BUILDS = f"https://shaman.ceph.com/api/builds/{PROJECT}/{RELEASE}/{SHA1}/"
ARCHS = ["x86_64", "arm64"]
# target -> (distro_version, distro_codename) as shaman reports them
SHAMAN_NAMES = {"debian/bookworm": (None, "bookworm"), "debian/trixie": (None, "trixie"),
                "ubuntu/jammy": ("22.04", "jammy"), "ubuntu/noble": ("24.04", "noble"),
                "centos/9": ("9", None), "rocky/10": ("10", None)}


def build(target, arch, state="completed", flavor="default", started="2026-12-18 17:00:00.000000"):
    version, codename = SHAMAN_NAMES[target]
    return {"distro": target.split("/")[0], "distro_version": version, "distro_codename": codename,
            "distro_arch": arch, "flavor": flavor, "status": state, "started": started}


def builds(targets=None, archs=ARCHS):
    return [build(t, a) for t in (DEBS + ELS if targets is None else targets) for a in archs]


def pool_url(combo, project=PROJECT):
    return (f"https://chacra.ceph.com/r/{project}/{RELEASE}/{SHA1}/{combo}"
            "/flavors/default/pool/main/c/ceph/")


def status(version=VERSION, **kw):
    d = {"needs_update": False, "is_updating": False, "archs": ["source", "arm64", "x86_64"],
         "extra": {"version": version}}
    d.update(kw)
    return json.dumps(d)


class FakeResp:
    def __init__(self, body):
        self.body = body.encode()

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Net:
    """Fake urlopen. Maps url -> body str | int (HTTP error) | Exception instance.
    Unknown URLs raise an AssertionError so tests notice unexpected queries."""

    def __init__(self, routes):
        self.routes = dict(routes)
        self.requested = []

    def __call__(self, url, timeout=None):
        self.requested.append(url)
        if url not in self.routes:
            raise AssertionError(f"unexpected request: {url}")
        r = self.routes[url]
        if isinstance(r, int):
            raise urllib.error.HTTPError(url, r, "err", {}, None)
        if isinstance(r, Exception):
            raise r
        return FakeResp(r)


def good_routes(debs=DEBS, els=ELS, project=PROJECT):
    routes = {sp.OS_RECOMMENDATIONS_URL: TABLE,
              BUILDS.replace(f"/{PROJECT}/", f"/{project}/"): json.dumps(builds(debs + els))}
    for i, d in enumerate(debs):
        routes[pool_url(d, project)] = "\n".join(f"pkg{n}.deb" for n in range(3 + i))
    for el in els:
        routes[f"{CHACRA}/{el}"] = status()
        routes[f"{SHAMAN}/{el}/flavors/default/"] = json.dumps([{"status": "ready"}])
    if project == PROJECT:
        for d in debs:
            routes[f"{CHACRA}/{d}"] = status()
    return routes


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name)
        # Force the table to come from the (faked) network, not a local path.
        p = mock.patch.object(sp.os.path, "exists", return_value=False)
        p.start()
        self.addCleanup(p.stop)
        self.rsyncs = []
        self.runs = []

    def run_main(self, routes, argv=(), project=PROJECT, release=RELEASE):
        """Run main(); return (rc, stdout, stderr, net)."""
        net = Net(routes)

        def fake_run(cmd, quiet=False):
            self.runs.append(cmd)
            return ""

        def fake_rsync(src, dest):
            self.rsyncs.append((src, str(dest)))
            return 0

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sp.urllib.request, "urlopen", net), \
                mock.patch.object(sp, "run", fake_run), \
                mock.patch.object(sp, "rsync", fake_rsync), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = sp.main(["--output-dir", str(self.out), *argv, project, release, SHA1])
        return rc, out.getvalue(), err.getvalue(), net

    def assertFails(self, routes, *needles, argv=(), project=PROJECT, release=RELEASE):
        rc, out, err, net = self.run_main(routes, argv, project, release)
        self.assertEqual(rc, 1, f"expected failure; stdout:\n{out}\nstderr:\n{err}")
        for n in needles:
            self.assertIn(n, err)
        self.assertEqual(self.rsyncs, [], "nothing may be synced after a query failure")
        self.assertEqual(list(self.out.iterdir()), [], "no directories may be created on failure")
        return err


class HappyPath(Base):
    def test_success(self):
        rc, out, err, net = self.run_main(good_routes())
        self.assertEqual(rc, 0, err)
        self.assertIn("SUMMARY", out)
        dest = self.out / PROJECT / f"{RELEASE}-{VERSION}"
        self.assertTrue((dest / "centos/9").is_dir())
        self.assertTrue((dest / "rocky/10").is_dir())
        self.assertEqual(len(self.rsyncs), 3)
        # ubuntu/jammy has the most packages, so it goes to debian/jessie
        self.assertIn("ubuntu/jammy/flavors/default/", self.rsyncs[0][0])
        self.assertTrue(self.rsyncs[0][1].endswith("debian/jessie"))
        self.assertIn("tarballs: skipped (test mode)", out)
        self.assertEqual(self.runs, [])

    def test_non_ceph_skips_deb(self):
        routes = good_routes(project="other")
        routes = {k.replace("/ceph/", "/other/") if "/repos/" in k else k: v for k, v in routes.items()}
        # DEB is not synced for other projects, so its builds must not be required either.
        routes[BUILDS.replace("/ceph/", "/other/")] = json.dumps(builds(ELS))
        routes = {k: v for k, v in routes.items() if "/pool/" not in k}
        routes.update({f"https://chacra.ceph.com/repos/other/{RELEASE}/{SHA1}/{el}": status() for el in ELS})
        routes.update({f"https://shaman.ceph.com/api/repos/other/{RELEASE}/{SHA1}/{el}/flavors/default/":
                       json.dumps([{"status": "ready"}]) for el in ELS})
        rc, out, err, net = self.run_main(routes, project="other")
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(self.rsyncs), 2)
        self.assertFalse(any("/pool/" in u for u in net.requested))

    def test_real_run_calls_get_tarballs(self):
        # Default output dir means non-test mode; run() is faked so nothing is touched.
        net = Net(good_routes())
        with mock.patch.object(sp.urllib.request, "urlopen", net), \
                mock.patch.object(sp, "run", lambda cmd, quiet=False: self.runs.append(cmd) or ""), \
                mock.patch.object(sp, "rsync", lambda s, d: 0), \
                mock.patch.object(sp, "REPO_ROOT", self.out), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = sp.main(["--output-dir", str(self.out), PROJECT, RELEASE, SHA1])
        # --output-dir equal to REPO_ROOT => not test mode
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.runs), 1)
        self.assertIn("get-tarballs.sh", self.runs[0][-1])
        self.assertIn(VERSION, self.runs[0][-1])


class ChacraDebFailures(Base):
    def test_pool_404(self):
        r = good_routes()
        r[pool_url("debian/bookworm")] = 404
        self.assertFails(r, "NO MATCHING BUILD", "debian/bookworm", "404")

    def test_pool_500(self):
        r = good_routes()
        r[pool_url("ubuntu/jammy")] = 500
        err = self.assertFails(r, "FAILED", "HTTP 500")
        self.assertNotIn("NO MATCHING", err)

    def test_pool_unreachable(self):
        r = good_routes()
        r[pool_url("ubuntu/jammy")] = urllib.error.URLError("connection refused")
        self.assertFails(r, "FAILED", "could not reach", "connection refused")

    def test_pool_timeout(self):
        r = good_routes()
        r[pool_url("ubuntu/jammy")] = socket.timeout("timed out")
        self.assertFails(r, "FAILED", "timed out")

    def test_pool_empty_listing(self):
        r = good_routes()
        r[pool_url("debian/bookworm")] = ""
        self.assertFails(r, "NO MATCHING BUILD", "empty package listing")


class PickDebCombo(Base):
    """pick_deb_combo itself must reject updating repos, whichever combo they are."""

    def pick(self, routes):
        with mock.patch.object(sp.urllib.request, "urlopen", Net(routes)), \
                contextlib.redirect_stdout(io.StringIO()):
            return sp.pick_deb_combo(PROJECT, RELEASE, SHA1, {d: ARCHS for d in DEBS})

    def test_picks_largest_and_returns_versions(self):
        self.assertEqual(self.pick(good_routes()),
                         ("ubuntu/jammy", {"debian/bookworm": VERSION, "ubuntu/jammy": VERSION}))

    def test_updating_combo_with_most_packages(self):
        r = good_routes()
        r[f"{CHACRA}/ubuntu/jammy"] = status(is_updating=True)
        with self.assertRaisesRegex(sp.RepoError, "ubuntu/jammy is INCOMPLETE"):
            self.pick(r)

    def test_updating_combo_with_fewer_packages(self):
        # The real (largest) combo being incomplete is the case that matters, but
        # a smaller one still being built must not be silently skipped either.
        r = good_routes()
        r[f"{CHACRA}/debian/bookworm"] = status(needs_update=True)
        with self.assertRaisesRegex(sp.RepoError, "debian/bookworm is INCOMPLETE"):
            self.pick(r)

    def test_combo_missing_arch(self):
        r = good_routes()
        r[f"{CHACRA}/ubuntu/jammy"] = status(archs=["x86_64"])
        with self.assertRaisesRegex(sp.RepoError, "ubuntu/jammy is INCOMPLETE: missing arch arm64"):
            self.pick(r)

    def test_updating_combo_that_would_otherwise_win(self):
        # Make bookworm the biggest pool, and have it be mid-update (pool may be partial).
        r = good_routes()
        r[pool_url("debian/bookworm")] = "\n".join(f"p{n}.deb" for n in range(50))
        r[f"{CHACRA}/debian/bookworm"] = status(needs_update=True)
        with self.assertRaisesRegex(sp.RepoError, "debian/bookworm is INCOMPLETE"):
            self.pick(r)


class ChacraStatusFailures(Base):
    URL = f"{CHACRA}/centos/9"

    def test_404(self):
        r = good_routes()
        r[self.URL] = 404
        self.assertFails(r, "NO MATCHING BUILD", "centos/9")

    def test_503(self):
        r = good_routes()
        r[self.URL] = 503
        self.assertFails(r, "FAILED", "HTTP 503")

    def test_unreachable(self):
        r = good_routes()
        r[self.URL] = ConnectionResetError("reset")
        self.assertFails(r, "FAILED", "could not reach")

    def test_not_json(self):
        r = good_routes()
        r[self.URL] = "<html>oops</html>"
        self.assertFails(r, "non-JSON")

    def test_json_not_object(self):
        r = good_routes()
        r[self.URL] = "[1, 2]"
        self.assertFails(r, "non-JSON")

    def test_needs_update(self):
        r = good_routes()
        r[self.URL] = status(needs_update=True)
        self.assertFails(r, "INCOMPLETE", "needs_update=True")

    def test_is_updating(self):
        r = good_routes()
        r[self.URL] = status(is_updating=True)
        self.assertFails(r, "INCOMPLETE", "is_updating=True")

    def test_no_extra(self):
        r = good_routes()
        r[self.URL] = json.dumps({"needs_update": False, "is_updating": False})
        self.assertFails(r, "no 'extra' section")

    def test_extra_not_dict(self):
        r = good_routes()
        r[self.URL] = json.dumps({"extra": "nope"})
        self.assertFails(r, "unexpected 'extra'", "str")

    def test_no_version(self):
        r = good_routes()
        r[self.URL] = json.dumps({"extra": {}})
        self.assertFails(r, "no 'version'")

    def test_version_empty(self):
        r = good_routes()
        r[self.URL] = status(version="")
        self.assertFails(r, "non-empty string")

    def test_version_not_string(self):
        r = good_routes()
        r[self.URL] = json.dumps({"extra": {"version": 19}})
        self.assertFails(r, "non-empty string")

    def test_missing_arm64(self):
        r = good_routes()
        r[self.URL] = status(archs=["source", "x86_64"])
        self.assertFails(r, "centos/9 is INCOMPLETE", "missing arch arm64", "has: source, x86_64")

    def test_missing_x86_64(self):
        r = good_routes()
        r[self.URL] = status(archs=["source", "arm64"])
        self.assertFails(r, "INCOMPLETE", "missing arch x86_64")

    def test_only_source(self):
        r = good_routes()
        r[self.URL] = status(archs=["source"])
        self.assertFails(r, "INCOMPLETE", "missing arch x86_64, arm64")

    def test_no_archs_field(self):
        r = good_routes()
        r[self.URL] = json.dumps({"needs_update": False, "is_updating": False, "extra": {"version": VERSION}})
        self.assertFails(r, "no 'archs' list")

    def test_archs_not_list(self):
        r = good_routes()
        r[self.URL] = status(archs="x86_64 arm64")
        self.assertFails(r, "no 'archs' list")

    def test_deb_missing_arch(self):
        # Even a DEB combo that loses the "most packages" contest must have every arch.
        r = good_routes()
        r[f"{CHACRA}/debian/bookworm"] = status(archs=["x86_64"])
        self.assertFails(r, "debian/bookworm is INCOMPLETE", "missing arch arm64")

    def test_archs_option_narrows_requirement(self):
        r = good_routes()
        for target in DEBS + ELS:
            r[f"{CHACRA}/{target}"] = status(archs=["source", "x86_64"])
        rc, out, err, _ = self.run_main(r, argv=["--archs", "x86_64"])
        self.assertEqual(rc, 0, err)

    def test_archs_option_adds_requirement(self):
        # Shaman says riscv64 was built, but the chacra repos don't have it.
        r = good_routes()
        r[BUILDS] = json.dumps(builds(archs=["x86_64", "riscv64"]))
        self.assertFails(r, "INCOMPLETE", "missing arch riscv64", argv=["--archs", "x86_64,riscv64"])

    def test_deb_endpoint_failure(self):
        r = good_routes()
        r[f"{CHACRA}/ubuntu/jammy"] = 404
        self.assertFails(r, "NO MATCHING BUILD", "ubuntu/jammy")

    def test_highest_deb_needs_update(self):
        r = good_routes()
        r[f"{CHACRA}/ubuntu/jammy"] = status(needs_update=True)  # jammy has the most packages
        self.assertFails(r, "INCOMPLETE", "ubuntu/jammy", "needs_update=True")

    def test_highest_deb_is_updating(self):
        r = good_routes()
        r[f"{CHACRA}/ubuntu/jammy"] = status(is_updating=True)
        self.assertFails(r, "INCOMPLETE", "ubuntu/jammy", "is_updating=True")

    def test_other_deb_updating(self):
        # A combo that lost the "most packages" contest (possibly because it is
        # still being built) must not slip through unchecked.
        r = good_routes()
        r[f"{CHACRA}/debian/bookworm"] = status(needs_update=True)
        self.assertFails(r, "INCOMPLETE", "debian/bookworm")

    def test_versions_disagree(self):
        r = good_routes()
        r[f"{CHACRA}/rocky/10"] = status(version="19.2.2-9-gdeadbeef")
        self.assertFails(r, "disagree", VERSION, "19.2.2-9-gdeadbeef")


class ShamanFailures(Base):
    URL = f"{SHAMAN}/centos/9/flavors/default/"

    def test_404(self):
        r = good_routes()
        r[self.URL] = 404
        self.assertFails(r, "shaman", "NO MATCHING BUILD", "centos/9")

    def test_500(self):
        r = good_routes()
        r[self.URL] = 500
        self.assertFails(r, "shaman query FAILED", "HTTP 500")

    def test_unreachable(self):
        r = good_routes()
        r[self.URL] = urllib.error.URLError("dns failure")
        self.assertFails(r, "shaman query FAILED", "dns failure")

    def test_not_json(self):
        r = good_routes()
        r[self.URL] = "garbage"
        self.assertFails(r, "non-JSON-list")

    def test_json_not_list(self):
        r = good_routes()
        r[self.URL] = json.dumps({"status": "ready"})
        self.assertFails(r, "non-JSON-list")

    def test_empty_list(self):
        r = good_routes()
        r[self.URL] = "[]"
        self.assertFails(r, "NO MATCHING BUILD", "empty result")

    def test_list_of_non_dicts(self):
        r = good_routes()
        r[self.URL] = json.dumps(["ready"])
        self.assertFails(r, "NO MATCHING BUILD")

    def test_not_ready(self):
        r = good_routes()
        r[self.URL] = json.dumps([{"status": "building"}])
        self.assertFails(r, "INCOMPLETE", "building")

    def test_missing_status(self):
        r = good_routes()
        r[self.URL] = json.dumps([{}])
        self.assertFails(r, "INCOMPLETE", "unknown")

    def test_two_entries(self):
        r = good_routes()
        r[self.URL] = json.dumps([{"status": "ready"}, {"status": "ready"}])
        self.assertFails(r, "INCOMPLETE", "exactly one")

    def test_second_el_checked(self):
        r = good_routes()
        r[f"{SHAMAN}/rocky/10/flavors/default/"] = json.dumps([{"status": "failed"}])
        self.assertFails(r, "rocky/10", "failed")


class ShamanBuilds(Base):
    """Shaman's per-arch build records are the authority on whether every arch finished."""

    def fails(self, records, *needles, **kw):
        r = good_routes()
        r[BUILDS] = records if isinstance(records, (int, Exception, str)) else json.dumps(records)
        return self.assertFails(r, *needles, **kw)

    def replace(self, target, arch, *new):
        return [b for b in builds() if (b["distro"], b["distro_arch"]) != (target.split("/")[0], arch)
                or target.split("/")[1] not in (b["distro_version"], b["distro_codename"])] + list(new)

    def test_404(self):
        self.fails(404, "shaman has NO MATCHING BUILD", "404")

    def test_500(self):
        self.fails(500, "shaman query FAILED", "HTTP 500")

    def test_unreachable(self):
        self.fails(socket.timeout("timed out"), "shaman query FAILED", "could not reach")

    def test_not_json(self):
        self.fails("<html>", "non-JSON-list")

    def test_json_not_list(self):
        self.fails({"status": "completed"}, "non-JSON-list")

    def test_empty_list(self):
        # What shaman really returns for an unknown sha1.
        self.fails([], "NO MATCHING BUILD", "no default-flavor builds")

    def test_only_other_flavors(self):
        self.fails([build(t, a, flavor="debug") for t in DEBS + ELS for a in ARCHS],
                   "NO MATCHING BUILD", "no default-flavor builds")

    def test_arch_never_built(self):
        self.fails(self.replace("centos/9", "arm64"), "INCOMPLETE", "centos/9 arm64: no build")

    def test_arch_still_building(self):
        self.fails(self.replace("rocky/10", "arm64", build("rocky/10", "arm64", "started")),
                   "INCOMPLETE", "rocky/10 arm64: started")

    def test_arch_failed(self):
        self.fails(self.replace("centos/9", "x86_64", build("centos/9", "x86_64", "failed")),
                   "INCOMPLETE", "centos/9 x86_64: failed")

    def test_missing_status(self):
        b = build("centos/9", "arm64")
        del b["status"]
        self.fails(self.replace("centos/9", "arm64", b), "centos/9 arm64: unknown")

    def test_deb_matched_by_codename(self):
        # Debian has no distro_version in shaman; Ubuntu's is a number. Both must match by codename.
        self.fails(self.replace("debian/bookworm", "arm64", build("debian/bookworm", "arm64", "started")),
                   "debian/bookworm arm64: started")
        self.fails(self.replace("ubuntu/jammy", "arm64"), "ubuntu/jammy arm64: no build")

    def test_losing_deb_combo_still_required(self):
        self.fails(self.replace("debian/bookworm", "x86_64"), "debian/bookworm x86_64: no build")

    def test_all_problems_reported(self):
        recs = self.replace("centos/9", "arm64")
        recs = [b for b in recs if not (b["distro"] == "rocky" and b["distro_arch"] == "arm64")]
        recs.append(build("rocky/10", "arm64", "failed"))
        self.fails(recs, "centos/9 arm64: no build", "rocky/10 arm64: failed")

    def test_debug_flavor_does_not_count(self):
        self.fails(self.replace("centos/9", "arm64", build("centos/9", "arm64", flavor="debug")),
                   "centos/9 arm64: no build")

    def test_failed_debug_flavor_ignored(self):
        r = good_routes()
        r[BUILDS] = json.dumps(builds() + [build("centos/9", "x86_64", "failed", flavor="debug")])
        self.assertEqual(self.run_main(r)[0], 0)

    def test_rebuild_latest_wins(self):
        old_fail = build("centos/9", "arm64", "failed", started="2026-12-17 09:00:00.000000")
        r = good_routes()
        r[BUILDS] = json.dumps([old_fail] + builds())
        self.assertEqual(self.run_main(r)[0], 0)

    def test_rebuild_latest_failed(self):
        new_fail = build("centos/9", "arm64", "failed", started="2026-12-19 09:00:00.000000")
        self.fails(builds() + [new_fail], "centos/9 arm64: failed")

    def test_archs_option(self):
        # x86_64-only build: fine with --archs x86_64, incomplete by default.
        r = good_routes()
        r[BUILDS] = json.dumps(builds(archs=["x86_64"]))
        self.assertFails(dict(r), "INCOMPLETE", "centos/9 arm64: no build")
        for target in DEBS + ELS:
            r[f"{CHACRA}/{target}"] = status(archs=["source", "x86_64"])
        self.assertEqual(self.run_main(r, argv=["--archs", "x86_64"])[0], 0)

    def test_checked_before_chacra(self):
        r = good_routes()
        r[BUILDS] = json.dumps(self.replace("centos/9", "arm64"))
        _, _, _, net = self.run_main(r)
        self.assertEqual([u for u in net.requested if "chacra" in u], [])


class ExpectedBuilds(Base):
    """--builds names the expected distro/version/arch builds exactly (a non-full matrix)."""

    # arm64 is built for EL only; debian/bookworm isn't expected at all.
    SPEC = "ubuntu/jammy/x86_64,centos/9/x86_64,centos/9/arm64,rocky/10/x86_64,rocky/10/arm64"

    def routes(self):
        """What a finished build of exactly SPEC looks like; no platform table, no bookworm."""
        r = good_routes()
        del r[sp.OS_RECOMMENDATIONS_URL], r[f"{CHACRA}/debian/bookworm"], r[pool_url("debian/bookworm")]
        r[BUILDS] = json.dumps([build("ubuntu/jammy", "x86_64")] + builds(ELS))
        r[f"{CHACRA}/ubuntu/jammy"] = status(archs=["x86_64"])
        return r

    def usage_error(self, *argv):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
            sp.main([*argv, PROJECT, RELEASE, SHA1])
        self.assertEqual(cm.exception.code, 2)
        return err.getvalue()

    def test_partial_matrix_succeeds(self):
        rc, out, err, net = self.run_main(self.routes(), argv=["--builds", self.SPEC])
        self.assertEqual(rc, 0, err)
        self.assertNotIn(sp.OS_RECOMMENDATIONS_URL, net.requested)
        self.assertFalse(any("bookworm" in u for u in net.requested))
        self.assertIn("ubuntu/jammy (x86_64); centos/9 (x86_64, arm64); rocky/10 (x86_64, arm64)", out)
        self.assertEqual(len(self.rsyncs), 3)

    def test_same_build_fails_as_full_matrix(self):
        # Without --builds the whole matrix is assumed, so the same build is incomplete.
        r = self.routes()
        r[sp.OS_RECOMMENDATIONS_URL] = TABLE
        self.assertFails(r, "INCOMPLETE", "ubuntu/jammy arm64: no build", "debian/bookworm x86_64: no build")

    def test_repeated_option(self):
        argv = [a for spec in self.SPEC.split(",") for a in ("--builds", spec)]
        self.assertEqual(self.run_main(self.routes(), argv=argv)[0], 0)

    def test_expected_build_missing_in_shaman(self):
        r = self.routes()
        r[BUILDS] = json.dumps([b for b in json.loads(r[BUILDS])
                                if (b["distro"], b["distro_arch"]) != ("rocky", "arm64")])
        self.assertFails(r, "INCOMPLETE", "rocky/10 arm64: no build", argv=["--builds", self.SPEC])

    def test_expected_arch_missing_in_chacra(self):
        r = self.routes()
        r[f"{CHACRA}/rocky/10"] = status(archs=["source", "x86_64"])
        self.assertFails(r, "rocky/10 is INCOMPLETE", "missing arch arm64", "want: x86_64, arm64",
                         argv=["--builds", self.SPEC])

    def test_per_distro_archs_used_for_chacra(self):
        # jammy is x86_64-only in chacra, which is fine because only x86_64 is expected for it.
        r = self.routes()
        self.assertEqual(json.loads(r[f"{CHACRA}/ubuntu/jammy"])["archs"], ["x86_64"])
        self.assertEqual(self.run_main(r, argv=["--builds", self.SPEC])[0], 0)

    def test_el_only(self):
        r = {k: v for k, v in self.routes().items() if "jammy" not in k}
        rc, out, err, net = self.run_main(r, argv=["--builds", "centos/9/x86_64,centos/9/arm64,rocky/10/x86_64,rocky/10/arm64"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(self.rsyncs), 2)

    def test_parse_builds(self):
        self.assertEqual(sp.parse_builds(["debian/bookworm/x86_64, centos/9/arm64", "centos/9/x86_64,"]),
                         ({"debian/bookworm": ["x86_64"]}, {"centos/9": ["arm64", "x86_64"]}))

    def test_malformed(self):
        for bad in ("centos/9", "centos/9/arm64/extra", "centos//arm64", "x86_64"):
            self.assertIn("DISTRO/VERSION/ARCH", self.usage_error("--builds", bad))

    def test_unknown_distro(self):
        self.assertIn("unknown distro 'fedora'", self.usage_error("--builds", "fedora/41/x86_64"))

    def test_duplicate(self):
        self.assertIn("more than once", self.usage_error("--builds", "centos/9/arm64,centos/9/arm64"))

    def test_empty(self):
        self.assertIn("no builds named", self.usage_error("--builds", ","))

    def test_conflicts_with_archs(self):
        self.assertIn("can't be combined", self.usage_error("--builds", self.SPEC, "--archs", "x86_64"))

    def test_conflicts_with_default_platforms(self):
        self.assertIn("can't be combined", self.usage_error("--builds", self.SPEC, "--use-default-platforms"))

    def test_deb_rejected_for_other_project(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            sp.main(["--builds", self.SPEC, "other", RELEASE, SHA1])
        self.assertIn("only synced for ceph", err.getvalue())


class PlatformTable(Base):
    def test_fetch_http_error(self):
        r = good_routes()
        r[sp.OS_RECOMMENDATIONS_URL] = 404
        self.assertFails(r, "platform table", "HTTP 404", "--use-default-platforms")

    def test_fetch_unreachable(self):
        r = good_routes()
        r[sp.OS_RECOMMENDATIONS_URL] = urllib.error.URLError("no route")
        self.assertFails(r, "platform table", "cannot reach")

    def test_no_platforms_section(self):
        r = good_routes()
        r[sp.OS_RECOMMENDATIONS_URL] = "nothing here\n"
        self.assertFails(r, "no 'Platforms' section")

    def test_no_header(self):
        r = good_routes()
        r[sp.OS_RECOMMENDATIONS_URL] = "Platforms\n---------\n\ntext\n"
        self.assertFails(r, "no table")

    def test_header_no_rows(self):
        r = good_routes()
        r[sp.OS_RECOMMENDATIONS_URL] = "Platforms\n| Distribution | Arch | Squid |\n"
        self.assertFails(r, "no distro rows")

    def test_unknown_release(self):
        r = good_routes()
        self.assertFails(r, "no column for release 'tentacle'", "squid", release="tentacle")

    def test_unknown_code(self):
        r = good_routes()
        r[sp.OS_RECOMMENDATIONS_URL] = TABLE.replace("| A     |", "| Z     |", 1)
        self.assertFails(r, "unexpected code 'Z'")

    def test_unknown_distro(self):
        r = good_routes()
        r[sp.OS_RECOMMENDATIONS_URL] = TABLE.replace("Debian 12 ", "Debian 99 ")
        self.assertFails(r, "no chacra path known for 'Debian 99'")

    def test_no_built_distros(self):
        r = good_routes()
        r[sp.OS_RECOMMENDATIONS_URL] = TABLE.replace("| C     |", "| D     |").replace(
            "| A     |", "| D     |").replace("| Ae    |", "| D     |")
        self.assertFails(r, "no built distros")

    def test_client_only_distro_ignored(self):
        text = TABLE.replace("| Rocky 10 ", "| Rocky 11 ").replace("| Ae    |", "| D     |")
        deb, el = self._targets(text)
        self.assertEqual(el, ["centos/9"])

    def _targets(self, text):
        with mock.patch.object(sp, "load_platform_table", return_value=text):
            return sp.table_targets(RELEASE)

    def test_table_targets(self):
        self.assertEqual(self._targets(TABLE), (DEBS, ELS))

    def test_default_fallback(self):
        r = good_routes(debs=sp.DEFAULT_DEB_COMBOS, els=sp.DEFAULT_EL_VERSIONS)
        r[sp.OS_RECOMMENDATIONS_URL] = 500
        rc, out, err, net = self.run_main(r, argv=["--use-default-platforms"])
        self.assertEqual(rc, 0, err)
        self.assertIn("Warning", out)
        self.assertIn("built-in defaults", out)

    def test_nothing_to_query(self):
        # Non-ceph project whose table lists only DEBs: nothing to query
        r = {sp.OS_RECOMMENDATIONS_URL: TABLE.replace("| A     |", "| D     |").replace(
            "| Ae    |", "| D     |")}
        self.assertFails(r, "nothing to query", project="other")

    def test_local_file(self):
        f = Path(self.tmp.name) / "os.rst"
        f.write_text(TABLE)
        with mock.patch.object(sp, "OS_RECOMMENDATIONS_URL", str(f)), \
                mock.patch.object(sp.os.path, "exists", return_value=True):
            self.assertEqual(sp.table_targets(RELEASE), (DEBS, ELS))

    def test_local_file_unreadable(self):
        with mock.patch.object(sp, "OS_RECOMMENDATIONS_URL", "/nonexistent/x.rst"), \
                mock.patch.object(sp.os.path, "exists", return_value=True):
            with self.assertRaises(sp.PlatformTableError):
                sp.load_platform_table()


class Helpers(unittest.TestCase):
    def test_http_get_errors_return_none(self):
        for exc in (urllib.error.URLError("x"), OSError("x"), ValueError("x")):
            with mock.patch.object(sp.urllib.request, "urlopen", side_effect=exc):
                self.assertIsNone(sp.http_get("http://x", 1))

    def test_as_json(self):
        self.assertIsNone(sp.as_json(None))
        self.assertIsNone(sp.as_json("{bad"))
        self.assertEqual(sp.as_json("[1]"), [1])

    def test_human(self):
        self.assertEqual(sp.human(10), "10 B")
        self.assertEqual(sp.human(2048), "2.0 KiB")


if __name__ == "__main__":
    unittest.main()

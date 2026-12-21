#!/usr/bin/env python3
"""Sync one built ceph-build project/release/sha1 from chacra and shaman into /opt/repos.

Python replacement for the bash scripts/sync-pull. Usage:

    sync-pull [--output-dir DIR] [--archs ARCH,...] PROJECT RELEASE SHA1
    sync-pull [--output-dir DIR] --builds DISTRO/VERSION/ARCH,... PROJECT RELEASE SHA1

With --output-dir set to anything but the default (/opt/repos), this is test
mode: the get-tarballs.sh step on download.ceph.com is skipped.

The DEB combos and EL versions to look for come from the "Platforms" table in
ceph's doc/start/os-recommendations.rst, column RELEASE, cells A/Ae/C.
If that table can't be fetched or understood, the script fails, unless
--use-default-platforms is given, in which case the built-in defaults are used.

Each arch is built and pushed to chacra separately, so a repo can look finished
while an arch is still missing. Shaman's per-arch build records are the authority:
every expected build must have a "completed" default-flavor record there. As
corroboration, each chacra repo must also list all of its expected archs. Anything
else is treated as an incomplete build.

By default the expected builds are the full matrix: every distro from the table,
times every one of --archs (default x86_64,arm64). When the matrix isn't full
(an arch built for only some distros), name the expected builds exactly with
--builds, e.g.

    --builds centos/9/x86_64,centos/9/arm64,rocky/10/x86_64,ubuntu/noble/x86_64

That list then replaces both the platform table (which is not fetched) and --archs.

Environment overrides:
    CHACRA_SYNC_HOST          default syncuser@chacra-sync.front.sepia.ceph.com
    CHACRA_SYNC_REPOS         default /data/repos
    OS_RECOMMENDATIONS_URL    URL or local path of the .rst file

Only the standard library is used (Python 3.9 or later).
"""

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

CHACRA_SYNC_HOST = os.environ.get("CHACRA_SYNC_HOST", "syncuser@chacra-sync.front.sepia.ceph.com")
CHACRA_SYNC_REPOS = os.environ.get("CHACRA_SYNC_REPOS", "/data/repos")
OS_RECOMMENDATIONS_URL = os.environ.get(
    "OS_RECOMMENDATIONS_URL",
    "https://raw.githubusercontent.com/ceph/ceph/refs/heads/main/doc/start/os-recommendations.rst",
)
RSYNC_SSH = "ssh -o StrictHostKeyChecking=accept-new"
REPO_ROOT = Path("/opt/repos")

# Used only with --use-default-platforms, when the platform table can't be used.
DEFAULT_DEB_COMBOS = ["debian/trixie", "debian/bookworm", "ubuntu/jammy", "ubuntu/noble"]
DEFAULT_EL_VERSIONS = ["centos/9", "rocky/10"]

# Architectures that must be built for every distro before the build counts as complete
# (each arch is built and uploaded separately): shaman must have a completed build for
# each, and every chacra repo must list each in "archs". Override with --archs.
DEFAULT_ARCHS = ["x86_64", "arm64"]

# How a --builds distro is synced: DEB (best combo -> debian/jessie, ceph only) or EL.
DEB_DISTROS = ("debian", "ubuntu")
EL_DISTROS = ("centos", "rocky")

# Table distro name -> chacra path. Debian and Ubuntu paths need codenames, which the
# table doesn't carry, so they're listed here. Add a row when a new release appears.
DEB_CHACRA_PATHS = {
    "Debian 12": "debian/bookworm",
    "Debian 13": "debian/trixie",
    "Ubuntu 22.04": "ubuntu/jammy",
    "Ubuntu 24.04": "ubuntu/noble",
    "Ubuntu 26.04": "ubuntu/resolute",
}
EL_NAME = re.compile(r"(CentOS|Rocky) (\d+)$")

CHACRA_TIMEOUT = 30
SHAMAN_TIMEOUT = 10



def http_get(url, timeout):
    """Return the response body as text, or None on any HTTP or network error."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # follows redirects, like curl -L
            return resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, OSError, ValueError):
        return None


def as_json(text):
    """Parse JSON, returning None if the text is not JSON."""
    if text is None:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def run(cmd, quiet=False):
    """Run a command, aborting the script if it fails. If quiet, capture stdout and show it only on failure."""
    if not quiet:
        print(" ".join(cmd), flush=True)
    proc = subprocess.run(cmd, stdout=subprocess.PIPE if quiet else None, text=True)
    if proc.returncode:
        if quiet and proc.stdout:
            print(proc.stdout, file=sys.stderr)
        raise subprocess.CalledProcessError(proc.returncode, cmd)
    return proc.stdout


def rsync(src, dest):
    """Quietly rsync src into dest; return the number of files actually transferred."""
    out = run(["rsync", "-La", "--stats", "-e", RSYNC_SSH, "--exclude", "*lockfile*", src, str(dest) + "/"],
              quiet=True)
    m = re.search(r"Number of regular files transferred: ([\d,]+)", out)
    return int(m.group(1).replace(",", "")) if m else 0


def count_packages(root):
    """Return (package count, total bytes) of the .rpm/.deb files under root."""
    pkgs = [f for pattern in ("*.rpm", "*.deb") for f in root.rglob(pattern)]
    return len(pkgs), sum(f.stat().st_size for f in pkgs)


def human(nbytes):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if nbytes < 1024 or unit == "GiB":
            return f"{nbytes:.0f} {unit}" if unit == "B" else f"{nbytes:.1f} {unit}"
        nbytes /= 1024


def sync_target(label, src, dest):
    """Rsync one target, report it immediately, and return its summary line."""
    new = rsync(src, dest)
    count, size = count_packages(dest)
    line = f"{label}: {count} packages ({human(size)}), {new} files updated"
    print(line, flush=True)
    return line


class PlatformTableError(Exception):
    """The platform table could not be fetched, found, or understood."""


KNOWN_CODES = "ACDH"  # A/Ae/C = built; D = client-only, H = container host only (other table)


def parse_platforms(text):
    """Map release codename (e.g. 'squid') -> list of (distro, code) from the first table under Platforms."""
    lines = text.splitlines()
    if "Platforms" not in lines:
        raise PlatformTableError("document has no 'Platforms' section (document format changed?)")
    in_section = False
    header = None  # column index -> release codename
    support = {}
    for line in lines:
        if line == "Platforms":
            in_section = True
            continue
        if line == "Container Hosts":
            break
        if not in_section or not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if cells[0] == "Distribution":  # header row: release names start at column 2
            header = {i: name.split()[0].lower() for i, name in enumerate(cells) if i >= 2 and name}
            continue
        if header is None or not cells[0]:  # continuation lines have an empty first cell
            continue
        for i, codename in header.items():
            code = cells[i] if i < len(cells) else ""
            if code:
                support.setdefault(codename, []).append((cells[0], code))
    if header is None:
        raise PlatformTableError("'Platforms' section has no table with a 'Distribution' header row")
    if not support:
        raise PlatformTableError("'Platforms' table has a header but no distro rows")
    return support


def load_platform_table():
    """Return the .rst text from OS_RECOMMENDATIONS_URL (URL or local path); PlatformTableError on failure."""
    if os.path.exists(OS_RECOMMENDATIONS_URL):
        try:
            return Path(OS_RECOMMENDATIONS_URL).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise PlatformTableError(f"could not read local file {OS_RECOMMENDATIONS_URL}: {exc}")
    try:
        with urllib.request.urlopen(OS_RECOMMENDATIONS_URL, timeout=CHACRA_TIMEOUT) as resp:
            return resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        raise PlatformTableError(f"could not fetch {OS_RECOMMENDATIONS_URL} "
                                 f"returned HTTP {exc.code}")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise PlatformTableError(f"cannot reach {OS_RECOMMENDATIONS_URL}: {exc}")


def table_targets(release):
    """Return (deb_combos, el_versions) for RELEASE from the platform table; PlatformTableError on any problem."""
    support = parse_platforms(load_platform_table())
    rows = support.get(release.lower())
    if rows is None:
        raise PlatformTableError(f"no column for release '{release}' "
                                 f"(columns: {', '.join(sorted(support))})")
    deb, el = [], []
    for distro, code in rows:
        if code[0] not in KNOWN_CODES:
            raise PlatformTableError(f"unexpected code '{code}' for '{distro}' in the {release} column "
                                     f"(known: {', '.join(KNOWN_CODES)})")
        if code[0] not in "AC":
            continue
        if distro in DEB_CHACRA_PATHS:
            deb.append(DEB_CHACRA_PATHS[distro])
            continue
        m = EL_NAME.match(distro)
        if m:
            el.append(f"{m.group(1).lower()}/{m.group(2)}")
            continue
        raise PlatformTableError(f"no chacra path known for '{distro}' (code '{code}', release {release}); "
                                 "add it to DEB_CHACRA_PATHS or EL_NAME")
    if not deb and not el:
        raise PlatformTableError(f"no built distros listed for {release}")
    return deb, el


def targets_for_release(release, use_defaults=False):
    """Return (deb_combos, el_versions) for RELEASE. Table problems are fatal unless use_defaults."""
    try:
        deb, el = table_targets(release)
    except PlatformTableError as exc:
        if not use_defaults:
            raise PlatformTableError(f"{exc} (use --use-default-platforms to fall back to built-in defaults)")
        print(f"Warning: {exc}; using built-in defaults.")
        return DEFAULT_DEB_COMBOS, DEFAULT_EL_VERSIONS
    print(f"Platform table for {release}: DEB {', '.join(deb) or 'none'}; EL {', '.join(el) or 'none'}.")
    return deb, el


def parse_builds(specs):
    """Parse --builds values into ({deb combo: [archs]}, {el version: [archs]}); ValueError if malformed."""
    deb, el = {}, {}
    for spec in (s.strip() for value in specs for s in value.split(",")):
        if not spec:
            continue
        parts = spec.split("/")
        if len(parts) != 3 or not all(parts):
            raise ValueError(f"'{spec}' is not DISTRO/VERSION/ARCH (e.g. centos/9/arm64, ubuntu/noble/x86_64)")
        distro, ver, arch = parts
        if distro in DEB_DISTROS:
            group = deb
        elif distro in EL_DISTROS:
            group = el
        else:
            raise ValueError(f"'{spec}': unknown distro '{distro}' "
                             f"(known: {', '.join(DEB_DISTROS + EL_DISTROS)})")
        archs = group.setdefault(f"{distro}/{ver}", [])
        if arch in archs:
            raise ValueError(f"'{spec}' is listed more than once")
        archs.append(arch)
    if not deb and not el:
        raise ValueError("no builds named")
    return deb, el


class RepoError(Exception):
    """A chacra or shaman query for an expected distro/version did not yield a complete build."""


def fetch(source, what, url, timeout):
    """GET url; raise RepoError distinguishing 'no matching build' (404) from other failures."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise RepoError(f"{source} has NO MATCHING BUILD for {what}: {url} returned 404")
        raise RepoError(f"{source} query FAILED for {what}: {url} returned HTTP {exc.code}")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise RepoError(f"{source} query FAILED for {what}: could not reach {url}: {exc}")


def pick_deb_combo(project, release, sha1, deb):
    """Pick the DEB distro whose chacra pool has the most packages (ceph only).

    DEB maps each expected combo to its expected archs.
    Every expected combo must be a complete chacra repo (not updating, all archs) with packages,
    else RepoError; this is checked before picking, so a combo that is still being
    built can't lose the contest and be silently skipped.
    Returns (best combo, {combo: extra.version}).
    """
    best_count, best, versions = 0, None, {}
    for combo, archs in deb.items():
        repo_url = f"https://chacra.ceph.com/repos/{project}/{release}/{sha1}/{combo}"
        versions[combo] = chacra_status(combo, repo_url, archs)["extra"]["version"]
        url = (f"https://chacra.ceph.com/r/{project}/{release}/{sha1}/{combo}"
               "/flavors/default/pool/main/c/ceph/")
        count = len(fetch("chacra", combo, url, CHACRA_TIMEOUT).splitlines())
        if count == 0:
            raise RepoError(f"chacra has NO MATCHING BUILD for {combo}: empty package listing at {url}")
        if count > best_count:
            best_count, best = count, combo
    print(f"Found the most packages ({best_count}) in {best}.")
    return best, versions


def chacra_status(what, url, archs=DEFAULT_ARCHS):
    """Return the chacra repo status dict; RepoError if missing, unreadable, still updating, or lacking an arch."""
    status = as_json(fetch("chacra", what, url, CHACRA_TIMEOUT))
    if not isinstance(status, dict):
        raise RepoError(f"chacra query FAILED for {what}: non-JSON response from {url}")
    if status.get("needs_update") is True or status.get("is_updating") is True:
        raise RepoError(f"chacra repo for {what} is INCOMPLETE: still updating "
                        f"(needs_update={status.get('needs_update')}, is_updating={status.get('is_updating')}); "
                        "re-run once it finishes")
    extra = status.get("extra")
    if extra is None:
        raise RepoError(f"chacra query FAILED for {what}: response has no 'extra' section ({url})")
    if not isinstance(extra, dict):
        raise RepoError(f"chacra query FAILED for {what}: unexpected 'extra' ({type(extra).__name__}) from {url}")
    if "version" not in extra:
        raise RepoError(f"chacra query FAILED for {what}: 'extra' has no 'version' ({url})")
    if not isinstance(extra["version"], str) or not extra["version"]:
        raise RepoError(f"chacra query FAILED for {what}: extra.version is not a non-empty string ({url})")
    # Each arch uploads separately; the repo is only complete once all of them have landed.
    have = status.get("archs")
    if not isinstance(have, list):
        raise RepoError(f"chacra query FAILED for {what}: response has no 'archs' list ({url})")
    missing = [a for a in archs if a not in have]
    if missing:
        raise RepoError(f"chacra repo for {what} is INCOMPLETE: missing arch {', '.join(missing)} "
                        f"(has: {', '.join(map(str, have)) or 'none'}; want: {', '.join(archs)}); "
                        "re-run once all arches have finished building")
    return status


def check_shaman(project, release, sha1, el):
    """Raise RepoError unless shaman has exactly one complete ("ready") default-flavor repo for EL."""
    url = f"https://shaman.ceph.com/api/repos/{project}/{release}/{sha1}/{el}/flavors/default/"
    data = as_json(fetch("shaman", el, url, SHAMAN_TIMEOUT))
    if not isinstance(data, list):
        raise RepoError(f"shaman query FAILED for {el}: non-JSON-list response from {url}")
    entries = [e for e in data if isinstance(e, dict)]
    if not entries:
        raise RepoError(f"shaman has NO MATCHING BUILD for {el} ({project} {release} {sha1}): "
                        f"empty result from {url}")
    statuses = [e.get("status") or "unknown" for e in entries]
    if statuses != ["ready"]:
        raise RepoError(f"shaman repo for {el} is INCOMPLETE ({project} {release} {sha1}): "
                        f"status {' '.join(statuses)}, expected exactly one 'ready'")


def check_shaman_builds(project, release, sha1, expected):
    """Raise RepoError unless shaman has a completed default-flavor build for every expected build.

    EXPECTED maps each target (distro/codename or distro/version) to its expected archs.

    This is the authority on whether each arch finished building: shaman keeps one record
    per distro/arch/flavor build, with a status the build job itself reports. All problems
    are reported together.
    """
    url = f"https://shaman.ceph.com/api/builds/{project}/{release}/{sha1}/"
    data = as_json(fetch("shaman", "builds", url, SHAMAN_TIMEOUT))
    if not isinstance(data, list):
        raise RepoError(f"shaman query FAILED for builds: non-JSON-list response from {url}")
    builds = [b for b in data if isinstance(b, dict) and b.get("flavor") == "default"]
    if not builds:
        raise RepoError(f"shaman has NO MATCHING BUILD for {project} {release} {sha1}: "
                        f"no default-flavor builds listed at {url}")
    problems = []
    for target, archs in expected.items():
        # TARGET is distro/codename for DEB and distro/version for EL; shaman keeps those in
        # separate fields (and has no version at all for Debian), so accept a match on either.
        distro, _, ver = target.partition("/")
        for arch in archs:
            matches = [b for b in builds
                       if b.get("distro") == distro and b.get("distro_arch") == arch
                       and ver in (b.get("distro_codename"), b.get("distro_version"))]
            if not matches:
                problems.append(f"{target} {arch}: no build")
                continue
            # A rebuild leaves more than one record; only the most recent one counts.
            latest = max(matches, key=lambda b: str(b.get("started") or b.get("modified") or ""))
            state = latest.get("status") or "unknown"
            if state != "completed":
                problems.append(f"{target} {arch}: {state}")
    if problems:
        raise RepoError(f"shaman builds for {project} {release} {sha1} are INCOMPLETE "
                        f"(every expected build must be 'completed'): {'; '.join(problems)}")


def main(argv):
    parser = argparse.ArgumentParser(prog="sync-pull", description="Sync a built project/release/sha1 from chacra and shaman.")
    parser.add_argument("--output-dir", type=Path, metavar="DIR", default=REPO_ROOT,
                        help="sync under DIR (default: %(default)s); any other value is test mode, "
                             "which also skips get-tarballs.sh")
    parser.add_argument("--use-default-platforms", action="store_true",
                        help="if the platform table can't be fetched or parsed, fall back to the built-in "
                             "distro list (with a warning) instead of failing")
    parser.add_argument("--archs", metavar="ARCH[,ARCH...]",
                        help="architectures that must be built for every distro in the platform table: each "
                             f"needs a completed shaman build and must be present in the chacra repo "
                             f"(default: {','.join(DEFAULT_ARCHS)})")
    parser.add_argument("--builds", metavar="DISTRO/VERSION/ARCH[,...]", action="append",
                        help="the exact builds to expect, e.g. centos/9/arm64,ubuntu/noble/x86_64 (VERSION is "
                             "the codename for debian/ubuntu); may be repeated. Use when not every distro is "
                             "built for every arch. Replaces the platform table and --archs")
    parser.add_argument("project")
    parser.add_argument("release")
    parser.add_argument("sha1")
    args = parser.parse_args(argv)
    project, release, sha1 = args.project, args.release, args.sha1
    repo_root = args.output_dir
    test_mode = repo_root != REPO_ROOT
    is_ceph = project == "ceph"

    # deb / el: target -> the archs expected for it. Either named exactly with --builds,
    # or the full matrix of platform-table distros x --archs.
    if args.builds:
        if args.archs is not None or args.use_default_platforms:
            parser.error("--builds names the expected builds exactly; "
                         "it can't be combined with --archs or --use-default-platforms")
        try:
            deb, el = parse_builds(args.builds)
        except ValueError as exc:
            parser.error(f"--builds: {exc}")
        if deb and not is_ceph:
            parser.error(f"--builds: DEB builds ({', '.join(deb)}) are only synced for ceph, not {project}")
        print(f"sync for: {project} {release} {sha1}")
    else:
        archs = [a for a in (args.archs or ",".join(DEFAULT_ARCHS)).split(",") if a]
        if not archs:
            parser.error("--archs must name at least one architecture")
        print(f"sync for: {project} {release} {sha1}")
        try:
            deb_combos, el_versions = targets_for_release(release, args.use_default_platforms)
        except PlatformTableError as exc:
            print(f"ERROR: platform table: {exc}", file=sys.stderr)
            return 1
        deb = {combo: archs for combo in deb_combos} if is_ceph else {}
        el = {version: archs for version in el_versions}
    el_versions = list(el)
    expected = {**deb, **el}
    if expected:
        print("Expected builds: " + "; ".join(f"{t} ({', '.join(a)})" for t, a in expected.items()) + ".")

    # All chacra and shaman queries happen before anything is synced; any problem is fatal.
    try:
        if not expected:
            raise RepoError(f"nothing to query for {project} {release} {sha1}: "
                            "no EL versions, and no DEB combo (DEB is only synced for ceph)")

        # Shaman's per-arch build records decide whether the build is finished at all.
        check_shaman_builds(project, release, sha1, expected)

        highest, versions = None, {}
        if deb:
            highest, versions = pick_deb_combo(project, release, sha1, deb)

        endpoints = [(el, f"https://chacra.ceph.com/repos/{project}/{release}/{sha1}/{el}") for el in el_versions]

        # chacra_status() guarantees each response has a valid extra.version; they must all agree.
        versions.update({what: chacra_status(what, url, el[what])["extra"]["version"] for what, url in endpoints})
        if len(set(versions.values())) != 1:
            detail = ", ".join(f"{what}={v}" for what, v in versions.items())
            raise RepoError(f"chacra repos for {project} {release} {sha1} disagree on extra.version: {detail}")
        version = next(iter(versions.values()))

        for el in el_versions:
            check_shaman(project, release, sha1, el)
    except RepoError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    relver = f"{release}-{version}"
    dest_root = repo_root / project / relver
    for sub in ["debian/jessie", *el_versions]:
        (dest_root / sub).mkdir(parents=True, exist_ok=True)

    base = f"{CHACRA_SYNC_HOST}:{CHACRA_SYNC_REPOS}/{project}/{release}/{sha1}"
    lines = []
    if is_ceph and highest:
        # Trailing slash copies the directory's contents (the bash version used "/*").
        lines.append(sync_target(f"DEB {highest} -> debian/jessie", f"{base}/{highest}/flavors/default/",
                                 dest_root / "debian/jessie"))
    for el in el_versions:
        lines.append(sync_target(f"RPM {el}", f"{base}/{el}/flavors/default/", dest_root / el))

    if is_ceph and test_mode:
        lines.append("tarballs: skipped (test mode)")
    elif is_ceph:
        run(["ssh", "signer@download.ceph.com", f"/home/signer/bin/get-tarballs.sh {release} {sha1} {version}"],
            quiet=True)
        lines.append("tarballs: get-tarballs.sh OK on download.ceph.com")

    print()
    print(f"SUMMARY: {project} {release} {sha1[:12]} (version {version}) synced OK")
    print(f"  destination: {dest_root}")
    for line in lines:
        print(f"  {line}")

    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except subprocess.CalledProcessError as exc:
        print(f"Command failed with exit status {exc.returncode}", file=sys.stderr)
        sys.exit(exc.returncode)

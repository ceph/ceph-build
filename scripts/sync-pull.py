#!/usr/bin/env python3
"""Sync one built ceph-build project/release/sha1 from chacra and shaman into /opt/repos.

Python replacement for the bash scripts/sync-pull. Usage:

    sync-pull PROJECT RELEASE SHA1

The DEB combos and EL versions to look for come from the "Platforms" table in
ceph's doc/start/os-recommendations.rst, column RELEASE, cells A/Ae/C.
If that table can't be read, or has no column for RELEASE, the built-in
defaults are used.

Environment overrides:
    CHACRA_SYNC_HOST          default syncuser@chacra-sync.front.sepia.ceph.com
    CHACRA_SYNC_REPOS         default /data/repos
    OS_RECOMMENDATIONS_URL    URL or local path of the .rst file

Only the standard library is used (Python 3.9 or later).
"""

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
#REPO_ROOT = Path("/opt/repos")
REPO_ROOT = Path("./repos")

# Used only when the platform table is unreadable or has no column for the release.
DEFAULT_DEB_COMBOS = ["debian/trixie", "debian/bookworm", "ubuntu/jammy", "ubuntu/noble"]
DEFAULT_EL_VERSIONS = ["centos/9", "rocky/10"]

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

USAGE = "Usage: sync-pull PROJECT RELEASE SHA1"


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


def run(cmd):
    """Echo and run a command, aborting the script if it fails."""
    print(" ".join(cmd), flush=True)
    subprocess.run(cmd, check=True)


def rsync(src, dest):
    run(["rsync", "-Lavh", "--progress", "-e", RSYNC_SSH, "--exclude", "*lockfile*", src, str(dest) + "/"])


def parse_platforms(text):
    """Map release codename (e.g. 'squid') -> list of (distro, code) from the first table under Platforms."""
    in_section = False
    header = None  # column index -> release codename
    support = {}
    for line in text.splitlines():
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
    return support


def load_platform_table():
    """Return the .rst text from OS_RECOMMENDATIONS_URL (URL or local path), or None."""
    if os.path.exists(OS_RECOMMENDATIONS_URL):
        return Path(OS_RECOMMENDATIONS_URL).read_text(encoding="utf-8")
    return http_get(OS_RECOMMENDATIONS_URL, CHACRA_TIMEOUT)


def targets_for_release(release):
    """Return (deb_combos, el_versions) for RELEASE from the platform table, or the defaults."""
    text = load_platform_table()
    rows = parse_platforms(text).get(release.lower()) if text is not None else None
    if rows is None:
        print(f"No platform table column for {release}; using built-in defaults.")
        return DEFAULT_DEB_COMBOS, DEFAULT_EL_VERSIONS

    deb, el = [], []
    for distro, code in rows:
        if code[0] not in "AC":  # D = client-only, H = container host only (other table)
            continue
        if distro in DEB_CHACRA_PATHS:
            deb.append(DEB_CHACRA_PATHS[distro])
            continue
        m = EL_NAME.match(distro)
        if m:
            el.append(f"{m.group(1).lower()}/{m.group(2)}")
            continue
        print(f"Warning: no chacra path for '{distro}' in the platform table; skipping it.")
    print(f"Platform table for {release}: DEB {', '.join(deb) or 'none'}; EL {', '.join(el) or 'none'}.")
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


def pick_deb_combo(project, release, sha1, deb_combos):
    """Pick the DEB distro whose chacra pool has the most packages (ceph only).

    Every expected combo must have packages in chacra, else RepoError.
    """
    best_count, best = 0, None
    for combo in deb_combos:
        url = (f"https://chacra.ceph.com/r/{project}/{release}/{sha1}/{combo}"
               "/flavors/default/pool/main/c/ceph/")
        count = len(fetch("chacra", combo, url, CHACRA_TIMEOUT).splitlines())
        if count == 0:
            raise RepoError(f"chacra has NO MATCHING BUILD for {combo}: empty package listing at {url}")
        if count > best_count:
            best_count, best = count, combo
    print(f"Found the most packages ({best_count}) in {best}.")
    return best


def chacra_status(what, url):
    """Return the chacra repo status dict; RepoError if missing, unreadable, or still updating."""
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


def main(argv):
    if len(argv) != 3:
        print(USAGE, file=sys.stderr)
        return 2
    project, release, sha1 = argv

    print(f"sync for: {project} {release}")
    print("*" * 44)

    deb_combos, el_versions = targets_for_release(release)

    is_ceph = project == "ceph"

    # All chacra and shaman queries happen before anything is synced; any problem is fatal.
    try:
        highest = pick_deb_combo(project, release, sha1, deb_combos) if is_ceph and deb_combos else None

        endpoints = [(el, f"https://chacra.ceph.com/repos/{project}/{release}/{sha1}/{el}") for el in el_versions]
        if is_ceph and highest:
            endpoints.append((highest, f"https://chacra.ceph.com/repos/{project}/{release}/{sha1}/{highest}"))

        if not endpoints:
            raise RepoError(f"nothing to query in chacra for {project} {release} {sha1}: "
                            "no EL versions, and no DEB combo (DEB is only synced for ceph)")

        # chacra_status() guarantees each response has a valid extra.version; they must all agree.
        versions = {what: chacra_status(what, url)["extra"]["version"] for what, url in endpoints}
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
    dest_root = REPO_ROOT / project / relver
    for sub in ["debian/jessie", *el_versions]:
        (dest_root / sub).mkdir(parents=True, exist_ok=True)

    if is_ceph and highest:
        # Trailing slash copies the directory's contents (the bash version used "/*").
        rsync(f"{CHACRA_SYNC_HOST}:{CHACRA_SYNC_REPOS}/{project}/{release}/{sha1}/{highest}/flavors/default/",
              dest_root / "debian/jessie")

    for el in el_versions:
        print("-" * 44)
        rsync(f"{CHACRA_SYNC_HOST}:{CHACRA_SYNC_REPOS}/{project}/{release}/{sha1}/{el}/flavors/default/",
              dest_root / el)

    if is_ceph:
        run(["ssh", "signer@download.ceph.com",
             f"/home/signer/bin/get-tarballs.sh {release} {sha1} {version}"])

    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except subprocess.CalledProcessError as exc:
        print(f"Command failed with exit status {exc.returncode}", file=sys.stderr)
        sys.exit(exc.returncode)

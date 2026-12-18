#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.9"
# dependencies = []
# ///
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

Only the standard library is used; the uv header is so `uv run --script` works
on a host that has uv. A plain `python3 sync-pull ...` also works.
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


def pick_deb_combo(project, release, sha1, deb_combos):
    """Pick the DEB distro whose chacra pool has the most packages (ceph only)."""
    best_count, best = 0, None
    for combo in deb_combos:
        url = (f"https://chacra.ceph.com/r/{project}/{release}/{sha1}/{combo}"
               "/flavors/default/pool/main/c/ceph/")
        body = http_get(url, CHACRA_TIMEOUT)
        if body is None:
            print(f"{combo} packages not found, skipping")
            continue
        count = len(body.splitlines())
        if count > best_count:
            best_count, best = count, combo
    print(f"Found the most packages ({best_count}) in {best}.")
    return best


def chacra_status(url):
    return as_json(http_get(url, CHACRA_TIMEOUT))


def shaman_statuses(project, release, sha1, el):
    """Return the list of flavor statuses, or None if shaman could not be read."""
    url = f"https://shaman.ceph.com/api/repos/{project}/{release}/{sha1}/{el}/flavors/default/"
    data = as_json(http_get(url, SHAMAN_TIMEOUT))
    if not isinstance(data, list):
        return None
    return [entry["status"] for entry in data if isinstance(entry, dict) and entry.get("status")]


def main(argv):
    if len(argv) != 3:
        print(USAGE, file=sys.stderr)
        return 2
    project, release, sha1 = argv

    print(f"sync for: {project} {release}")
    print("*" * 44)

    deb_combos, el_versions = targets_for_release(release)

    is_ceph = project == "ceph"
    highest = pick_deb_combo(project, release, sha1, deb_combos) if is_ceph and deb_combos else None

    # Check the DEB and RPM chacra endpoints; they report whether a repo is still being built or updated.
    endpoints = [f"https://chacra.ceph.com/repos/{project}/{release}/{sha1}/{el}" for el in el_versions]
    if is_ceph and highest:
        endpoints.append(f"https://chacra.ceph.com/repos/{project}/{release}/{sha1}/{highest}")

    need_rerun = False
    version = None
    for url in endpoints:
        status = chacra_status(url)
        if status is None:
            print(f"Non-JSON response from {url}, skipping")
            continue
        if status.get("needs_update") is True or status.get("is_updating") is True:
            need_rerun = True
        found = (status.get("extra") or {}).get("version")
        if found:
            version = found  # the last JSON response that has a version wins, as in the bash version

    if not version:
        print(f"Could not read extra.version from chacra for {project} {release} {sha1}", file=sys.stderr)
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
        statuses = shaman_statuses(project, release, sha1, el)
        # Mirrors the bash check: ready only when shaman lists exactly one flavor and it is "ready".
        if statuses == ["ready"]:
            rsync(f"{CHACRA_SYNC_HOST}:{CHACRA_SYNC_REPOS}/{project}/{release}/{sha1}/{el}/flavors/default/",
                  dest_root / el)
        else:
            shown = " ".join(statuses) if statuses else "unknown"
            print(f"Shaman repo for {el} is not ready (status: {shown}). Skipping.")

    if is_ceph:
        run(["ssh", "signer@download.ceph.com",
             f"/home/signer/bin/get-tarballs.sh {release} {sha1} {version}"])

    if need_rerun:
        print()
        print("*" * 44)
        print()
        print("At least one of the Chacra repos synced was ")
        print("  still updating before the rsync started.")
        print("       You should re-run this script!")
        print()
        print("*" * 44)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except subprocess.CalledProcessError as exc:
        print(f"Command failed with exit status {exc.returncode}", file=sys.stderr)
        sys.exit(exc.returncode)

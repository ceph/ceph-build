
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:
    yaml = None  # type: ignore


def load_config(path: Path) -> dict[str, Any]:
    if yaml is None:
        raise RuntimeError("PyYAML required: pip install pyyaml")
    with path.open(encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"invalid config: {path}")
    return data


def _norm(s: str) -> str:
    return (s or "").strip().lower()


def resolve_field_id(
    fields_cfg: dict[str, Any],
    key: str,
    issue: dict[str, Any] | None = None,
) -> int | None:
    spec = fields_cfg.get(key) or {}
    fid = spec.get("id")
    if fid is not None:
        return int(fid)
    if issue is None:
        return None
    names = {_norm(n) for n in (spec.get("names") or [])}
    for cf in issue.get("custom_fields") or []:
        cname = _norm(cf.get("name") or "")
        if cname in names and cf.get("id") is not None:
            return int(cf["id"])
    return None


def custom_field_value(issue: dict[str, Any], fields_cfg: dict[str, Any], key: str) -> str:
    """Return string value for a logical field key on an issue."""
    spec = fields_cfg.get(key) or {}
    names = {_norm(n) for n in (spec.get("names") or [])}
    want_id = spec.get("id")
    for cf in issue.get("custom_fields") or []:
        cid = cf.get("id")
        cname = _norm(cf.get("name") or "")
        if want_id is not None and cid == want_id:
            return (cf.get("value") or "").strip()
        if want_id is None and cname in names:
            return (cf.get("value") or "").strip()
    return ""


def custom_field_updates(
    issue: dict[str, Any],
    fields_cfg: dict[str, Any],
    updates: dict[str, str],
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for key, value in updates.items():
        fid = resolve_field_id(fields_cfg, key, issue)
        if fid is None:
            raise KeyError(f"no Redmine field id for config key {key!r}")
        out.append({"id": fid, "value": value})
    return out


def redmine_get(redmine_url: str, api_key: str, path: str) -> dict[str, Any]:
    url = f"{redmine_url.rstrip('/')}{path}"
    req = urllib.request.Request(
        url,
        headers={
            "X-Redmine-API-Key": api_key,
            "Accept": "application/json",
            "User-Agent": "release-tracker-workflow/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.loads(resp.read().decode())


def fetch_issue(redmine_url: str, api_key: str, issue_id: int) -> dict[str, Any]:
    data = redmine_get(
        redmine_url,
        api_key,
        f"/issues/{issue_id}.json?include=custom_fields",
    )
    issue = data.get("issue")
    if not issue:
        raise ValueError(f"issue {issue_id} not found")
    return issue


def redmine_put_issue(
    redmine_url: str,
    api_key: str,
    issue_id: int,
    *,
    custom_fields: list[dict[str, Any]] | None = None,
    notes: str | None = None,
) -> None:
    body: dict[str, Any] = {"issue": {}}
    if custom_fields:
        body["issue"]["custom_fields"] = custom_fields
    if notes:
        body["issue"]["notes"] = notes
    url = f"{redmine_url.rstrip('/')}/issues/{issue_id}.json"
    data = json.dumps(body).encode()
    req = urllib.request.Request(
        url,
        data=data,
        method="PUT",
        headers={
            "X-Redmine-API-Key": api_key,
            "Content-Type": "application/json",
            "User-Agent": "release-tracker-workflow/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            if resp.status not in (200, 204):
                raise RuntimeError(f"unexpected HTTP {resp.status}")
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")
        raise RuntimeError(f"Redmine PUT failed HTTP {e.code}: {detail}") from e
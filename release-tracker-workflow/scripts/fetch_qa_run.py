#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from redmine_custom_fields import (
    custom_field_value,
    fetch_issue,
    load_config,
)

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = SCRIPT_DIR.parent / "config" / "qa_run_field_ids.yaml"
ALLOWED_TRACKERS = frozenset({"QA Run", "Release QA"})


def split_suites(raw: str) -> list[str]:
    parts = re.split(r"[\s,]+", (raw or "").strip())
    return [p for p in parts if p]


def build_plan(issue: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    fields = cfg["fields"]
    defaults = cfg.get("defaults") or {}
    tracker = (issue.get("tracker") or {}).get("name") or ""

    branch = custom_field_value(issue, fields, "qa_runs") or custom_field_value(
        issue, fields, "shaman_build"
    )
    qa_release = custom_field_value(issue, fields, "qa_release")
    git_branch = custom_field_value(issue, fields, "git_branch")
    suites_raw = custom_field_value(issue, fields, "teuthology_suites")
    suites = split_suites(suites_raw) if suites_raw else [defaults.get("suite_name", "smoke")]

    plan = {
        "issue_id": issue["id"],
        "tracker": tracker,
        "subject": issue.get("subject") or "",
        "qa_schedule_status": custom_field_value(issue, fields, "qa_schedule_status"),
        "test_plan_source": custom_field_value(issue, fields, "test_plan_source")
        or defaults.get("test_plan_source", "explicit"),
        "suite_list_url": custom_field_value(issue, fields, "suite_list_url"),
        "integration_branch": branch,
        "ceph_branch": qa_release or branch,
        "git_branch_url": git_branch,
        "ceph_sha1": custom_field_value(issue, fields, "ceph_sha1"),
        "suites": suites,
        "kernel_branch": custom_field_value(issue, fields, "kernel_branch"),
        "suite_machine_type": custom_field_value(issue, fields, "suite_machine_type")
        or defaults.get("suite_machine_type", "trial"),
        "suite_priority": custom_field_value(issue, fields, "suite_priority")
        or str(defaults.get("suite_priority", 75)),
        "suite_force_priority": custom_field_value(issue, fields, "suite_force_priority"),
        "suite_subset": custom_field_value(issue, fields, "suite_subset"),
        "suite_limit": custom_field_value(issue, fields, "suite_limit")
        or str(defaults.get("suite_limit", 1)),
        "wait_for_results": custom_field_value(issue, fields, "wait_for_results"),
        "jenkins_build_url": custom_field_value(issue, fields, "jenkins_build_url"),
        "qa_tags": custom_field_value(issue, fields, "qa_tags"),
        "field_ids": {},
    }
    for key in fields:
        fid = None
        spec = fields[key]
        if spec.get("id") is not None:
            fid = int(spec["id"])
        else:
            for cf in issue.get("custom_fields") or []:
                names = {(n or "").strip().lower() for n in (spec.get("names") or [])}
                if (cf.get("name") or "").strip().lower() in names:
                    fid = int(cf["id"])
                    break
        if fid is not None:
            plan["field_ids"][key] = fid
    return plan


def validate_plan(plan: dict[str, Any]) -> None:
    tracker = (plan.get("tracker") or "").strip()
    if tracker not in ALLOWED_TRACKERS:
        raise ValueError(
            f"tracker {tracker!r} is not allowed (expected one of {sorted(ALLOWED_TRACKERS)})"
        )
    if not (plan.get("integration_branch") or "").strip():
        raise ValueError("ticket missing integration branch (QA Runs or Shaman Build)")
    src = (plan.get("test_plan_source") or "explicit").strip()
    if src == "git-trailers":
        raise ValueError("test_plan_source git-trailers is not supported in this pipeline yet")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--issue-id", type=int, required=True)
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    ap.add_argument("--redmine-url", default=os.environ.get("REDMINE_URL", ""))
    ap.add_argument("--out", type=Path, default=None, help="Write JSON plan (default: stdout)")
    args = ap.parse_args()

    api_key = os.environ.get("REDMINE_API_KEY", "").strip()
    if not api_key:
        print("REDMINE_API_KEY is required", file=sys.stderr)
        return 2

    cfg = load_config(args.config)
    redmine_url = (args.redmine_url or cfg.get("redmine_url") or "").strip()
    if not redmine_url:
        print("redmine URL required (--redmine-url or config redmine_url)", file=sys.stderr)
        return 2

    issue = fetch_issue(redmine_url, api_key, args.issue_id)
    plan = build_plan(issue, cfg)
    try:
        validate_plan(plan)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 1
    text = json.dumps(plan, indent=2, sort_keys=True) + "\n"
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
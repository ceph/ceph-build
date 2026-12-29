#!/usr/bin/env python3

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from redmine_custom_fields import (
    custom_field_updates,
    fetch_issue,
    load_config,
    redmine_put_issue,
)

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = SCRIPT_DIR.parent / "config" / "qa_run_field_ids.yaml"


def resolve_status_value(cfg: dict, status_arg: str) -> str:
    mapping = cfg.get("qa_schedule_status_values") or {}
    key = status_arg.strip().lower()
    if key in mapping:
        return str(mapping[key])
    return status_arg.strip()


def build_field_payload(
    issue: dict,
    fields_cfg: dict,
    *,
    qa_status: str | None,
    jenkins_url: str | None,
) -> list[dict]:
    updates: dict[str, str] = {}
    if qa_status:
        updates["qa_schedule_status"] = qa_status
    if jenkins_url:
        updates["jenkins_build_url"] = jenkins_url
    if not updates:
        return []
    try:
        return custom_field_updates(issue, fields_cfg, updates)
    except KeyError as e:
        print(f"warning: {e}; skipping custom field updates", file=sys.stderr)
        return []


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--issue-id", type=int, required=True)
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    ap.add_argument("--redmine-url", default=os.environ.get("REDMINE_URL", ""))
    ap.add_argument(
        "--qa-status",
        default="",
        help="Logical key (running, complete, failed, ...) or literal list value",
    )
    ap.add_argument("--jenkins-url", default="")
    ap.add_argument("--note-file", type=Path, default=None)
    args = ap.parse_args()

    api_key = os.environ.get("REDMINE_API_KEY", "").strip()
    if not api_key:
        print("REDMINE_API_KEY is required", file=sys.stderr)
        return 2

    cfg = load_config(args.config)
    redmine_url = (args.redmine_url or cfg.get("redmine_url") or "").strip()
    if not redmine_url:
        print("redmine URL required", file=sys.stderr)
        return 2

    note = None
    if args.note_file:
        if not args.note_file.is_file():
            print(f"note file not found: {args.note_file}", file=sys.stderr)
            return 1
        note = args.note_file.read_text(encoding="utf-8")

    qa_status = resolve_status_value(cfg, args.qa_status) if args.qa_status.strip() else None
    jenkins_url = args.jenkins_url.strip() or None
    if not note and not qa_status and not jenkins_url:
        print("nothing to update", file=sys.stderr)
        return 1

    issue = fetch_issue(redmine_url, api_key, args.issue_id)
    fields_cfg = cfg["fields"]
    custom_fields = build_field_payload(
        issue,
        fields_cfg,
        qa_status=qa_status,
        jenkins_url=jenkins_url,
    )
    redmine_put_issue(
        redmine_url,
        api_key,
        args.issue_id,
        custom_fields=custom_fields or None,
        notes=note,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
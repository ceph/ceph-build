#!/usr/bin/env python3

from __future__ import annotations

import unittest
from pathlib import Path

from fetch_qa_run import build_plan, split_suites, validate_plan
from redmine_custom_fields import custom_field_value, load_config, resolve_field_id

CONFIG = Path(__file__).resolve().parent.parent / "config" / "qa_run_field_ids.yaml"

SAMPLE_ISSUE = {
    "id": 75290,
    "subject": "test qa",
    "tracker": {"name": "QA Run"},
    "custom_fields": [
        {"id": 99, "name": "QA Schedule Status", "value": "Ready"},
        {"id": 27, "name": "QA Runs", "value": "wip-test-main"},
        {"id": 28, "name": "QA Release", "value": "main"},
        {"id": 100, "name": "Teuthology Suites", "value": "smoke, rados/verify"},
        {"id": 101, "name": "Kernel Branch", "value": "wip-test-kernel"},
        {"id": 102, "name": "Jenkins Build URL", "value": "https://jenkins.ceph.com/job/x/1/"},
    ],
}


class TestFieldMapping(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.cfg = load_config(CONFIG)
        cls.fields = cls.cfg["fields"]

    def test_split_suites(self) -> None:
        self.assertEqual(split_suites("smoke, rados/verify"), ["smoke", "rados/verify"])

    def test_resolve_by_name(self) -> None:
        fid = resolve_field_id(self.fields, "qa_schedule_status", SAMPLE_ISSUE)
        self.assertEqual(fid, 99)

    def test_resolve_legacy_id(self) -> None:
        fid = resolve_field_id(self.fields, "qa_runs", SAMPLE_ISSUE)
        self.assertEqual(fid, 27)

    def test_custom_field_value(self) -> None:
        self.assertEqual(
            custom_field_value(SAMPLE_ISSUE, self.fields, "kernel_branch"),
            "wip-test-kernel",
        )

    def test_build_plan(self) -> None:
        plan = build_plan(SAMPLE_ISSUE, self.cfg)
        self.assertEqual(plan["issue_id"], 75290)
        self.assertEqual(plan["integration_branch"], "wip-test-main")
        self.assertEqual(plan["ceph_branch"], "main")
        self.assertEqual(plan["suites"], ["smoke", "rados/verify"])
        self.assertEqual(plan["field_ids"]["qa_schedule_status"], 99)
        validate_plan(plan)

    def test_validate_rejects_bad_tracker(self) -> None:
        plan = build_plan(SAMPLE_ISSUE, self.cfg)
        plan["tracker"] = "Bug"
        with self.assertRaises(ValueError):
            validate_plan(plan)


if __name__ == "__main__":
    unittest.main()
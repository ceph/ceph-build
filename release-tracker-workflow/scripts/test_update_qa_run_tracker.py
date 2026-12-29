#!/usr/bin/env python3

from __future__ import annotations

import unittest
from unittest.mock import patch

from update_qa_run_tracker import build_field_payload, resolve_status_value

SAMPLE_ISSUE = {
    "custom_fields": [
        {"id": 99, "name": "QA Schedule Status", "value": "Ready"},
        {"id": 200, "name": "Jenkins Build URL", "value": ""},
    ],
}

FIELDS_CFG = {
    "qa_schedule_status": {"id": None, "names": ["QA Schedule Status"]},
    "jenkins_build_url": {"id": None, "names": ["Jenkins Build URL"]},
}

CFG = {
    "fields": FIELDS_CFG,
    "qa_schedule_status_values": {
        "running": "Running",
        "complete": "Complete",
        "failed": "Failed",
    },
}


class TestUpdateQaRunTracker(unittest.TestCase):
    def test_resolve_status_value(self) -> None:
        self.assertEqual(resolve_status_value(CFG, "running"), "Running")

    def test_build_field_payload(self) -> None:
        cfs = build_field_payload(
            SAMPLE_ISSUE,
            FIELDS_CFG,
            qa_status="Running",
            jenkins_url="https://jenkins.ceph.com/job/x/1/",
        )
        self.assertEqual(len(cfs), 2)
        ids = {c["id"] for c in cfs}
        self.assertIn(99, ids)
        self.assertIn(200, ids)


class TestMain(unittest.TestCase):
    @patch("update_qa_run_tracker.redmine_put_issue")
    @patch("update_qa_run_tracker.fetch_issue")
    @patch("update_qa_run_tracker.load_config")
    def test_main_note_only(self, mock_cfg, mock_fetch, mock_put) -> None:
        mock_cfg.return_value = {
            "redmine_url": "https://tracker.ceph.com",
            "fields": FIELDS_CFG,
            "qa_schedule_status_values": CFG["qa_schedule_status_values"],
        }
        mock_fetch.return_value = SAMPLE_ISSUE
        import tempfile
        from update_qa_run_tracker import main

        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            f.write("hello")
            path = f.name
        with patch.dict("os.environ", {"REDMINE_API_KEY": "x"}):
            with patch(
                "sys.argv",
                ["update_qa_run_tracker.py", "--issue-id", "1", "--note-file", path],
            ):
                self.assertEqual(main(), 0)
        mock_put.assert_called_once()


if __name__ == "__main__":
    unittest.main()
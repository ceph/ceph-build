#!/bin/bash
# Embed format-report.py into the workspace (ceph-build is not checked out on the agent).
# JJB concatenates: this header + format-report.py + footer, then compare runs it.
cat > "${WORKSPACE}/format-report.py" <<'PY'

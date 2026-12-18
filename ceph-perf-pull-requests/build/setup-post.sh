#!/bin/bash
# Continues setup after prepare-workloads.py has been written into $WORKSPACE.
set -euxo pipefail

python3 "${WORKSPACE}/prepare-workloads.py"

if python3 -m venv "${WORKSPACE}/gh-venv"; then
    :
else
    virtualenv -q --python python3 "${WORKSPACE}/gh-venv"
fi
# shellcheck disable=SC1091
. "${WORKSPACE}/gh-venv/bin/activate"
pip install -U pip setuptools wheel
pip install cython
pip install -r "${WORKSPACE}/cbt/requirements.txt" mdutils
python3 -c "import yaml, lxml, matplotlib, mdutils, cython, setuptools"

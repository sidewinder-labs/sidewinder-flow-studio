#!/usr/bin/env bash
# Regenerate locks/requirements.lock: every package the Docker images, the
# desktop app, CI and the official plugin packs install, pinned for Python 3.14
# on Linux, Windows and macOS. The packs are resolved together with the app, so
# no two packs ever pin a library at different versions (packs are built with
# this lock as constraints; app/packs/store.py refuses clashes at install).
#
#   scripts/lock.sh              re-resolve, keeping current pins where still valid
#   scripts/lock.sh --upgrade    move everything to the newest allowed versions
#
# pyproject.toml keeps version ranges (what SFS is compatible with); the lock is
# what ships. Builds install with it as a pip constraints file (-c), so any
# subset of extras gets the same pinned versions. Needs uv (pip install uv).
set -euo pipefail
cd "$(dirname "$0")/.."
uv pip compile --universal --python-version 3.14 --all-extras --quiet \
  --custom-compile-command "scripts/lock.sh" \
  backend/pyproject.toml \
  plugins/sfs-plugin-curvefit/pyproject.toml \
  plugins/sfs-plugin-sklearn/pyproject.toml \
  plugins/sfs-plugin-tm1/pyproject.toml \
  plugins/sfs-plugin-powerbi/pyproject.toml \
  plugins/sfs-plugin-connector-*/pyproject.toml \
  locks/tools.in \
  -o locks/requirements.lock "$@"
echo "locks/requirements.lock: $(grep -cE '^[a-z0-9]' locks/requirements.lock) packages"

# The report viewer is its own image (its own Streamlit; same Python as the app).
uv pip compile --universal --python-version 3.14 --quiet \
  --custom-compile-command "scripts/lock.sh" \
  reports-app/requirements.txt -o reports-app/requirements.lock "$@"
echo "reports-app/requirements.lock: $(grep -cE '^[a-z0-9]' reports-app/requirements.lock) packages"

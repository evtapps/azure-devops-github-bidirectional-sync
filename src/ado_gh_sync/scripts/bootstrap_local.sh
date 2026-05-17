#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/../../.."
export PYTHONPATH=src
python -m ado_gh_sync init-db

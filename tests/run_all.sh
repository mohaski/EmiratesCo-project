#!/usr/bin/env bash
# Every test of the project: client unit tests, server suites, service tests, browser suites.
# Run it before each deploy. No servers needed. What it does and its options: tests/run_all.py.
source "$(dirname "$0")/_testdb.sh"
exec "$PY" "$TESTS/run_all.py" "$@"

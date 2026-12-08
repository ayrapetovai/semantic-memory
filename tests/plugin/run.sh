#!/usr/bin/env bash
# Local gate for the plugin's JS tests (node:test). CI is the guarantee: the
# `plugin` job in .github/workflows/tests.yml runs `node --test tests/plugin`
# on every push/PR. A dev machine may have no JS runtime (the project itself
# never needs one — OpenCode embeds Bun), and a silently skipped gate is how
# the broken fake-clock test survived two weeks (see PLAN.md "Gate fix"):
# run the tests when a runtime is present, say so loudly when it is not.
set -u
cd "$(dirname "$0")/../.." || exit 1
# Explicit test files, not the directory: `node --test <dir>` scans fine on
# node 20 (CI) but treats the dir as a module on node 22+ (verified on
# v20.19.0 / v22.12.0, 2026-12-08); the glob form runs on both.
if command -v node >/dev/null 2>&1; then
  exec node --test tests/plugin/*.test.mjs
elif command -v bun >/dev/null 2>&1; then
  exec bun test tests/plugin
else
  echo "SKIP (no JS runtime; CI enforces): node --test tests/plugin"
  exit 0
fi
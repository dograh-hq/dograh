#!/usr/bin/env bash
# Stage private sources into ignored development paths; Docker uses a named context.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
case "${1:-}" in
  enterprise)
    test -f ee/api/ee/__init__.py || { echo 'Initialize the private ee submodule first.' >&2; exit 1; }
    ln -sfn ../ee/api/ee api/ee
    mkdir -p ui/src/enterprise api/tests/_enterprise
    rsync -a --delete --exclude __pycache__ ee/ui/ee/ ui/src/enterprise/
    rsync -a --delete --exclude __pycache__ ee/tests/ api/tests/_enterprise/
    echo 'export * from "./enterprise/index";' > ui/src/ee.ts
    ;;
  community)
    rm -f api/ee ui/src/ee.ts
    rm -rf ui/src/enterprise api/tests/_enterprise
    ;;
  *) echo 'Usage: scripts/enterprise-dev.sh community|enterprise' >&2; exit 2 ;;
esac

"""Generate the UI's API clients from the code in this checkout.

Run from the repo root with the api environment available, or through
``npm run generate-client`` inside ``ui/``:

    python -m scripts.generate_ui_client

Always writes the Community client (``ui/src/client``). When the private
Enterprise package is staged (``scripts/dev.py setup`` does that for developers
who can read it), also writes the client for the routes it adds
(``ee/ui/ee/client``), which is committed in that repository.

Neither is read from a running server, and each covers a fixed set of routes,
so the result does not depend on how a dev server happens to be configured.
"""

import importlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

UI_ROOT = REPO_ROOT / "ui"
COMMUNITY_OUTPUT = UI_ROOT / "src" / "client"
ENTERPRISE_OUTPUT = REPO_ROOT / "ee" / "ui" / "ee" / "client"
# dev.py stages a copy of the Enterprise UI into the UI source tree.
ENTERPRISE_STAGED_UI = UI_ROOT / "src" / "enterprise"

# Requests must carry the session and base URL the app configured, and
# interceptors are registered on that one instance.
SHARED_CLIENT = """// This file is written by scripts/generate_ui_client.py

// Enterprise routes are called through the app's one configured client.
export { client } from '@/client/client.gen';
"""


def generate_client(spec: dict, output: Path) -> None:
    """Replace ``output`` with a client generated from ``spec``."""
    npx = shutil.which("npx")
    if npx is None:
        raise SystemExit("npx was not found; install Node and the ui/ dependencies")
    # Generate beside the output (so relative imports resolve the same way) and
    # swap only on success: a failed run leaves the existing client in place.
    staging = output.with_name(f"{output.name}.generating")
    shutil.rmtree(staging, ignore_errors=True)
    with tempfile.TemporaryDirectory() as tmp:
        spec_path = Path(tmp) / "openapi.json"
        spec_path.write_text(json.dumps(spec))
        try:
            subprocess.run(
                [npx, "openapi-ts"],
                cwd=UI_ROOT,
                check=True,
                env={
                    **os.environ,
                    "OPENAPI_TS_INPUT": str(spec_path),
                    "OPENAPI_TS_OUTPUT": str(staging),
                },
            )
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
    # A stale file must not survive a route being removed.
    shutil.rmtree(output, ignore_errors=True)
    staging.rename(output)
    print(f"Wrote {len(spec['paths'])} paths to {output.relative_to(REPO_ROOT)}")


def enterprise_spec() -> dict | None:
    """The spec of the routes the Enterprise package adds, if it is staged."""
    if importlib.util.find_spec("api.ee") is None:
        return None
    from fastapi import FastAPI

    from api.app import API_PREFIX

    app = FastAPI(title="Dograh Enterprise API", version="1.0.0")
    for router in importlib.import_module("api.ee").all_routers():
        app.include_router(router, prefix=API_PREFIX)
    return app.openapi()


def main() -> None:
    from scripts.dump_docs_openapi import community_spec

    generate_client(community_spec(), COMMUNITY_OUTPUT)

    spec = enterprise_spec()
    if spec is None:
        print("Enterprise package not staged; generated the Community client only")
        return
    generate_client(spec, ENTERPRISE_OUTPUT)
    (ENTERPRISE_OUTPUT / "client.gen.ts").write_text(SHARED_CLIENT)
    if ENTERPRISE_STAGED_UI.is_dir():
        shutil.rmtree(ENTERPRISE_STAGED_UI / "client", ignore_errors=True)
        shutil.copytree(ENTERPRISE_OUTPUT, ENTERPRISE_STAGED_UI / "client")


if __name__ == "__main__":
    main()

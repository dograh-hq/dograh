"""Dump the FastAPI OpenAPI spec to docs/api-reference/openapi.json.

Run from the repo root with the api environment available:

    python -m scripts.dump_docs_openapi

CI uses this to detect drift: it dumps the spec and asserts the file is
unchanged versus what's checked in.
"""

import json
from pathlib import Path

from loguru import logger

logger.remove()

from fastapi.openapi.utils import get_openapi  # noqa: E402

from api.app import app  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
OUTPUT = REPO_ROOT / "docs" / "api-reference" / "openapi.json"


def community_spec() -> dict:
    """The OpenAPI spec of the Community API.

    Routes registered by the Enterprise package are left out even when a
    developer has it staged, so the result is the same on every machine. Their
    spec and client are generated in the private repository.
    """
    routes = [
        route
        for route in app.routes
        if not getattr(route, "endpoint", None)
        or not route.endpoint.__module__.startswith("api.ee.")
    ]
    return get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=routes,
        servers=app.servers,
    )


def main() -> None:
    spec = community_spec()
    OUTPUT.write_text(json.dumps(spec, separators=(",", ":")))
    print(f"Wrote {len(spec['paths'])} paths to {OUTPUT.relative_to(REPO_ROOT)}")


if __name__ == "__main__":
    main()

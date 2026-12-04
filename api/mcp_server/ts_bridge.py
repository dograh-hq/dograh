"""Python-side bridge to the Node TS validator.

Spawns `node api/mcp_server/ts_validator/src/index.ts` as a short-lived
subprocess per call, streams a JSON request on stdin, reads a JSON
response from stdout. The validator never executes LLM code — it either
emits TypeScript from a workflow JSON (`generate`), parses LLM-authored
TS back into a workflow JSON via AST walking (`parse`), or computes
canvas positions for a node/edge list (`layout`).

The subprocess startup cost is ~100-200ms per call. Fine for MCP tool
rates; if it ever matters, the validator can be promoted to a long-lived
worker over a unix socket without changing this interface.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

from api.services.workflow.dto import EdgeDataDTO
from api.services.workflow.node_specs import all_specs

_VALIDATOR_ENTRY = Path(__file__).resolve().parent / "ts_validator" / "src" / "index.ts"

# `node index.ts` runs TypeScript directly, which Node only does unflagged
# from 22.18. Older versions exit with ERR_UNKNOWN_FILE_EXTENSION.
_NODE_REQUIREMENT = "Node 22.18 or newer is required."

# Node errors that mean this install is broken, and what fixes each.
_SETUP_FIXES = {
    "Cannot find package": "Run `npm ci` in api/mcp_server/ts_validator.",
    "ERR_UNKNOWN_FILE_EXTENSION": _NODE_REQUIREMENT,
}


class TsBridgeError(Exception):
    """The Node subprocess failed before producing a JSON response.

    `str()` is the full detail, for logs. `cause` is a short account of what
    went wrong and, when known, how to fix it, for callers that report the
    failure to whoever is using the builder. It names no server directories.
    """

    def __init__(self, message: str, *, cause: str | None = None) -> None:
        super().__init__(message)
        self.cause = cause or message


def _without_directories(text: str) -> str:
    """Reduce absolute paths to their file name, hiding where the server is installed."""
    return re.sub(r"(?:[A-Za-z]:)?[/\\](?:[^\s/\\:'\"]+[/\\])+", "", text)


def _exit_cause(returncode: int | None, stderr: str) -> str:
    """Node's own error line and version from `stderr`, plus the fix if known."""
    lines = [
        _without_directories(line.strip())
        for line in stderr.splitlines()
        if line.strip()
    ]
    error = next((line for line in lines if re.match(r"\w*Error\b", line)), None)
    if error is None:
        if returncode is not None and returncode < 0:
            how = f"was killed by signal {-returncode}"
        else:
            how = f"exited with code {returncode}"
        # No recognizable error line: report whatever Node did print.
        detail = " ".join(lines)[:300].rstrip(".")
        return f"Node.js {how}: {detail}." if detail else f"Node.js {how}."
    version = next((line for line in lines if re.fullmatch(r"Node\.js v\S+", line)), "")
    cause = f"{error[:300]} ({version})." if version else f"{error[:300]}."
    fix = next((fix for sign, fix in _SETUP_FIXES.items() if sign in error), None)
    return f"{cause} {fix}" if fix else cause


def _specs_payload() -> list[dict[str, Any]]:
    return [s.model_dump(mode="json") for s in all_specs()]


def _edge_field_names() -> list[str]:
    return list(EdgeDataDTO.model_fields.keys())


async def _invoke(request: dict[str, Any]) -> dict[str, Any]:
    try:
        proc = await asyncio.create_subprocess_exec(
            "node",
            str(_VALIDATOR_ENTRY),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        raise TsBridgeError(
            f"Workflow validator could not be started: {exc}",
            cause=(
                f"Node.js (`node`) was not found on the server's PATH. {_NODE_REQUIREMENT}"
                if isinstance(exc, FileNotFoundError)
                else f"Node.js could not be started ({exc})."
            ),
        ) from exc
    stdout, stderr = await proc.communicate(json.dumps(request).encode("utf-8"))
    if proc.returncode != 0 and not stdout:
        detail = stderr.decode("utf-8", errors="replace")
        raise TsBridgeError(
            f"ts_validator exited {proc.returncode}: {detail}",
            cause=_exit_cause(proc.returncode, detail),
        )
    try:
        return json.loads(stdout.decode("utf-8"))
    except json.JSONDecodeError as e:
        raise TsBridgeError(
            f"ts_validator emitted non-JSON: {stdout!r} (stderr: {stderr!r})",
            cause="It returned a response that is not valid JSON.",
        ) from e


async def generate_code(workflow: dict[str, Any], *, workflow_name: str = "") -> str:
    """Emit SDK TypeScript source from a workflow JSON payload.

    Raises `TsBridgeError` if the validator can't produce code (unknown
    node type, dangling edge reference, etc.) — these are bugs at the
    caller layer, not user input, so we fail loudly.
    """
    result = await _invoke(
        {
            "command": "generate",
            "workflow": workflow,
            "specs": _specs_payload(),
            "edgeFieldNames": _edge_field_names(),
            "workflowName": workflow_name,
        }
    )
    if not result.get("ok"):
        errs = result.get("errors") or [{"message": "unknown failure"}]
        raise TsBridgeError(
            "generate_code failed: " + "; ".join(e.get("message", "") for e in errs)
        )
    return result["code"]


async def parse_code(code: str, *, tidy: bool = False) -> dict[str, Any]:
    """Parse LLM-authored TS back into a workflow JSON.

    Set `tidy` only for initial creation to apply the UI's Tidy Up layout.
    Updates leave it off so position reconciliation preserves the canvas.

    Returns the raw validator response — `{"ok": True, "workflow": {...}}`
    on success, `{"ok": False, "stage": "parse" | "validate", "errors": [...]}`
    on author-side failure. Author-side failures are surfaced to the LLM
    verbatim so it can iterate; callers should not re-wrap them.
    """
    return await _invoke(
        {
            "command": "parse",
            "tidy": tidy,
            "code": code,
            "specs": _specs_payload(),
            "edgeFieldNames": _edge_field_names(),
        }
    )


async def layout_nodes(
    nodes: list[dict[str, Any]], edges: list[dict[str, Any]], *, rankdir: str = "TB"
) -> list[dict[str, Any]]:
    """Compute Tidy Up canvas positions for `nodes`.

    Each node needs `id` and `type`; each edge needs `source` and `target`.
    Returns `[{"id", "x", "y"}]` in input order, or `[]` when there are no
    conversation nodes to anchor a layout on, so callers can leave the
    canvas untouched.
    """
    result = await _invoke(
        {"command": "layout", "nodes": nodes, "edges": edges, "rankdir": rankdir}
    )
    if not result.get("ok"):
        errs = result.get("errors") or [{"message": "unknown failure"}]
        raise TsBridgeError(
            "layout_nodes failed: " + "; ".join(e.get("message", "") for e in errs)
        )
    return result["positions"]

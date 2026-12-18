"""Opt-in, expiring diagnostics for the inbound dispatcher; never changes routing."""

import base64
import hashlib
import json
import os
import time
import uuid
from datetime import UTC, datetime

from fastapi import Request
from loguru import logger

_MAX_CAPTURE_BYTES = 64 * 1024


def capture_received_webhook(request: Request, body: bytes) -> str | None:
    """Log bytes before parsing, only during an explicitly enabled capture window."""
    try:
        until = float(os.environ.get("TELEPHONY_WEBHOOK_CAPTURE_UNTIL", "0"))
    except ValueError:
        return None
    if not time.time() < until or request.url.path != "/api/v1/telephony/inbound/run":
        return None

    capture_id = str(uuid.uuid4())
    headers = []
    for key, value in request.scope.get("headers", []):
        name = key.decode("latin-1")
        sensitive = any(
            term in name.lower()
            for term in ("authorization", "cookie", "token", "api-key", "secret")
        )
        headers.append([name, "[redacted]" if sensitive else value.decode("latin-1")])
    query = request.scope.get("query_string", b"")
    captured = body[:_MAX_CAPTURE_BYTES]
    record = {
        "stage": "received",
        "capture_id": capture_id,
        "at_utc": datetime.now(UTC).isoformat(),
        "method": request.method,
        "path": request.url.path,
        "http_version": request.scope.get("http_version"),
        "client": request.scope.get("client"),
        "headers": headers,
        "query_string": query.decode("utf-8", errors="replace"),
        "query_base64": base64.b64encode(query).decode("ascii"),
        "body_length": len(body),
        "body_sha256": hashlib.sha256(body).hexdigest(),
        "body_base64": base64.b64encode(captured).decode("ascii"),
        "body_utf8": captured.decode("utf-8", errors="replace"),
        "body_truncated": len(body) > len(captured),
    }
    logger.info("TELEPHONY_WEBHOOK_CAPTURE {}", json.dumps(record, ensure_ascii=True))
    return capture_id


def capture_parsed_webhook(capture_id: str | None, data: dict) -> None:
    if capture_id is not None:
        logger.info(
            "TELEPHONY_WEBHOOK_CAPTURE {}",
            json.dumps(
                {
                    "stage": "parsed",
                    "capture_id": capture_id,
                    "at_utc": datetime.now(UTC).isoformat(),
                    "payload": data,
                },
                default=str,
                ensure_ascii=True,
            ),
        )

"""Request body limits, enforced before any route, form parser or sign-in check reads the body.

FastAPI parses a form before it runs an endpoint's dependencies, so a size check inside an
endpoint is too late: by then the whole upload is on disk or in memory, signed in or not.
"""

from __future__ import annotations

from collections.abc import Mapping

from fastapi import HTTPException, UploadFile
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

MEGABYTE = 1024 * 1024
MAX_UPLOAD_BYTES = 5 * MEGABYTE  # more than ten years of taps
MAX_OTHER_BODY_BYTES = 1 * MEGABYTE
FORM_OVERHEAD_BYTES = 64 * 1024  # multipart boundaries and the other form fields


class BodyLimitMiddleware:
    """Answers 413 once a request body passes the limit for its path."""

    def __init__(self, app: ASGIApp, *, default: int, by_path: Mapping[str, int]) -> None:
        self.app = app
        self.default = default
        self.by_path = dict(by_path)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit = self.by_path.get(scope["path"], self.default)
        too_large = f"Request is too large (maximum {limit // MEGABYTE} MB)."

        declared = Headers(scope=scope).get("content-length", "")
        if declared.isdigit() and int(declared) > limit:
            response = JSONResponse({"detail": too_large}, status_code=413)
            await response(scope, receive, send)
            return

        received = 0

        async def limited_receive() -> Message:
            # Content-Length can be missing (chunked uploads), so count what actually arrives.
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > limit:
                raise HTTPException(status_code=413, detail=too_large)
            return message

        await self.app(scope, limited_receive, send)


def read_upload(file: UploadFile) -> bytes:
    """Reads an uploaded file, refusing empty ones and any over MAX_UPLOAD_BYTES."""
    content = file.file.read(MAX_UPLOAD_BYTES + 1)
    if not content:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"File is too large (maximum {MAX_UPLOAD_BYTES // MEGABYTE} MB).",
        )
    return content

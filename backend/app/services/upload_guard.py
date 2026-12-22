"""One gate for every uploaded file: size, real type, page count, readability.

The type comes from the file's own bytes, never from its name or the
browser's content type. Anything refused raises UploadRejected with a message
the person who uploaded it can act on.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import subprocess
import sys
import threading
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from fastapi import HTTPException, UploadFile
from fastapi.responses import JSONResponse
from starlette import requests
from starlette.datastructures import UploadFile as FormFile
from starlette.formparsers import MultiPartParser

MB = 1024 * 1024
MAX_FILE_BYTES = 15 * MB
MAX_FILES = 10
MAX_PDF_PAGES = 50
MAX_IMAGE_PIXELS = 50_000_000
MAX_IMAGE_SIDE = 2000          # the model scales larger images down anyway
MAX_TEXT_CHARS = 200_000
MAX_XLSX_XML_BYTES = 10 * MB   # openpyxl needs roughly 50x this in memory
PDF_PROBE_SECONDS = 25
# Whole request, all files plus form overhead. Counted as it arrives, before it is parsed.
# base64 adds a third, and the Claude API takes at most 32 MB per request.
MAX_REQUEST_BYTES = 22 * MB

DECODE_WAIT_SECONDS = 30
# A photo or a workbook can take hundreds of MB while it is open, a PDF probe a whole core.
# shortcut: counted per process, move to a job queue if the API runs several workers.
_DECODE_SLOT = threading.BoundedSemaphore(1)
_PDF_SLOTS = threading.BoundedSemaphore(2)

_PROBE = Path(__file__).with_name("pdf_probe.py")


class UploadRejected(HTTPException):
    def __init__(self, message: str, status_code: int = 422):
        super().__init__(status_code=status_code, detail=message)


@contextmanager
def decoding(slot: threading.Semaphore = _DECODE_SLOT):
    """Hold a slot while a file is open. Blocking: never use it on the event loop."""
    if not slot.acquire(timeout=DECODE_WAIT_SECONDS):
        raise UploadRejected("Stallion is busy reading other files. Nothing was saved. Try again in a minute.", 503)
    try:
        yield
    finally:
        slot.release()


class RequestSizeLimit:
    """ASGI middleware: refuse a body over MAX_REQUEST_BYTES, whatever its headers say."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        too_big = f"Uploads are limited to {MAX_REQUEST_BYTES // MB} MB in total."
        length = dict(scope["headers"]).get(b"content-length", b"0")
        if not length.isdigit() or int(length) > MAX_REQUEST_BYTES:
            return await JSONResponse({"detail": too_big}, 413)(scope, receive, send)
        received = 0

        async def counted():
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > MAX_REQUEST_BYTES:  # raised into whatever is reading the body
                raise UploadRejected(too_big, 413)
            return message

        await self.app(scope, counted, send)


class _ClosingMultiPartParser(MultiPartParser):
    """Starlette closes its temp files only on its own MultiPartException. A body that is
    too big, malformed, cut short or abandoned by the client left them open."""

    async def parse(self):
        kept: set = set()
        try:
            form = await super().parse()
            kept = {id(v.file) for _, v in form.multi_items() if isinstance(v, FormFile)}
            return form
        finally:
            for f in self._files_to_close_on_error:
                if id(f) not in kept:
                    f.close()


requests.MultiPartParser = _ClosingMultiPartParser


@dataclass(frozen=True)
class Document:
    name: str
    kind: str            # "pdf" | "image" | "text"
    data: bytes          # as sent to the model (images are re-encoded)
    media_type: str
    text: str            # text layer, "" for images and scans
    sha256: str          # of the bytes as uploaded


def _display_name(upload: UploadFile) -> str:
    return re.sub(r"[^\w .()\-]", "_", upload.filename or "")[-100:].strip() or "document"


def _read(upload: UploadFile) -> tuple[str, bytes]:
    name = _display_name(upload)
    upload.file.seek(0)
    raw = upload.file.read(MAX_FILE_BYTES + 1)
    if not raw:
        raise UploadRejected(f"{name} is empty.")
    if len(raw) > MAX_FILE_BYTES:
        raise UploadRejected(f"{name} is larger than {MAX_FILE_BYTES // MB} MB.", 413)
    return name, raw


def _probe_pdf(name: str, raw: bytes) -> str:
    """Return the PDF's text layer, or refuse the file."""
    unreadable = f"{name} is damaged or not a readable PDF. Open it, save a fresh copy and upload that."
    try:
        with decoding(_PDF_SLOTS):
            out = subprocess.run(
                [sys.executable, "-I", str(_PROBE), str(MAX_PDF_PAGES)],
                input=raw, capture_output=True, timeout=PDF_PROBE_SECONDS,
            )
        info = json.loads(out.stdout) if out.returncode == 0 else None
    except (subprocess.TimeoutExpired, json.JSONDecodeError):
        info = None
    if info is None:
        raise UploadRejected(unreadable)
    if info["encrypted"]:
        raise UploadRejected(f"{name} is password-protected or encrypted. Upload an unprotected copy.")
    if info["pages"] < 1:
        raise UploadRejected(unreadable)
    if info["pages"] > MAX_PDF_PAGES:
        raise UploadRejected(f"{name} has {info['pages']} pages; the limit is {MAX_PDF_PAGES}. "
                             "Upload only the invoice and transport pages.")
    return info["text"].strip()


def _clean_image(name: str, raw: bytes) -> bytes:
    from PIL import Image, ImageOps

    try:
        with decoding(), Image.open(io.BytesIO(raw), formats=("PNG", "JPEG")) as img:
            if img.width * img.height > MAX_IMAGE_PIXELS:
                raise UploadRejected(f"{name} has too many pixels. Upload a smaller photo or scan.")
            img = ImageOps.exif_transpose(img).convert("RGB")
            img.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
            out = io.BytesIO()
            img.save(out, "JPEG", quality=90)
            return out.getvalue()
    except UploadRejected:
        raise
    except Exception as exc:
        raise UploadRejected(f"{name} is damaged or not a readable image.") from exc


def read_document(upload: UploadFile) -> Document:
    """Validate an uploaded invoice, BL or AWB. Blocking: call it off the event loop."""
    name, raw = _read(upload)
    sha = hashlib.sha256(raw).hexdigest()
    if raw[:1024].lstrip().startswith(b"%PDF-"):
        return Document(name, "pdf", raw, "application/pdf", _probe_pdf(name, raw), sha)
    if raw.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")):
        return Document(name, "image", _clean_image(name, raw), "image/jpeg", "", sha)
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = "\x00"
    if "\x00" in text or not text.strip():
        raise UploadRejected(f"{name} is not a PDF, PNG or JPG.", 415)
    if len(text) > MAX_TEXT_CHARS:
        raise UploadRejected(f"{name} is too long to read as one document.", 413)
    return Document(name, "text", raw, "text/plain", text, sha)


def read_workbook(upload: UploadFile) -> bytes:
    """Validate an uploaded .xlsx without expanding it."""
    name, raw = _read(upload)
    not_xlsx = f"{name} is not a readable .xlsx workbook."
    if not raw.startswith(b"PK\x03\x04"):
        raise UploadRejected(not_xlsx, 415)
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            members = zf.infolist()
    except zipfile.BadZipFile as exc:
        raise UploadRejected(not_xlsx) from exc
    if any(m.flag_bits & 0x1 for m in members):
        raise UploadRejected(f"{name} is password-protected. Upload an unprotected copy.")
    # zipfile never yields more than a member's declared size, so this bounds the parse.
    if sum(m.file_size for m in members if m.filename.endswith((".xml", ".rels"))) > MAX_XLSX_XML_BYTES:
        raise UploadRejected(f"{name} expands to far more data than a manifest worksheet holds.", 413)
    return raw

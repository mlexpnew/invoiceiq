"""HTTP API for accounting tools and internal dashboards.

    uvicorn invoiceiq.api:app --port 8000

Privacy by design: uploads are held in memory only and never written to disk.
Set INVOICEIQ_API_KEYS (comma separated) to require an X-API-Key header.
"""

from __future__ import annotations

import base64
import hmac
import os
import threading
import time
from collections import deque

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse
from starlette.formparsers import MultiPartParser

from . import __version__, gstin
from .export.excel import workbook
from .export.tally import tally_xml
from .extract.llm import from_env
from .followup import followups
from .pipeline import Result, process
from .reconcile import Gstr2bError, load_gstr2b, summarize

MAX_FILES = 200
MAX_BYTES = 10 * 1024 * 1024  # per file
MAX_REQUEST_BYTES = 100 * 1024 * 1024
RATE_LIMIT = int(os.getenv("INVOICEIQ_RATE_PER_MIN", "30"))
# By default Starlette spools any upload over 1 MB to a temporary file on disk
MultiPartParser.spool_max_size = MAX_REQUEST_BYTES

LLM = from_env()  # at import, so a missing provider key stops the server at startup

app = FastAPI(
    title="InvoiceIQ",
    version=__version__,
    description="GST purchase invoice checks and GSTR-2B reconciliation.",
)
_hits: dict[str, deque[float]] = {}
_hits_lock = threading.Lock()


@app.middleware("http")
async def limit_request_size(request: Request, call_next):
    """Refuse oversized uploads before reading them, since they are held in memory."""
    if request.method == "POST":
        length = request.headers.get("content-length", "")
        if not length.isdigit():
            return JSONResponse({"detail": "Content-Length header required"}, 411)
        if int(length) > MAX_REQUEST_BYTES:
            return JSONResponse({"detail": "request is larger than 100 MB"}, 413)
    return await call_next(request)


def auth(request: Request, x_api_key: str = Header(default="")) -> None:
    keys = [k.strip() for k in os.getenv("INVOICEIQ_API_KEYS", "").split(",") if k.strip()]
    if keys:
        # compare_digest: response time must not reveal how much of a key was right
        if not any([hmac.compare_digest(x_api_key.encode(), k.encode()) for k in keys]):
            raise HTTPException(401, "missing or invalid X-API-Key")
        caller = f"key:{x_api_key}"
    else:  # open mode: limit by address, because the header could be changed on every call
        caller = f"ip:{request.client.host if request.client else 'unknown'}"
    now = time.monotonic()
    with _hits_lock:
        for name in [n for n, q in _hits.items() if now - q[-1] > 60]:
            del _hits[name]
        q = _hits.setdefault(caller, deque())
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= RATE_LIMIT:
            raise HTTPException(429, "rate limit exceeded, retry in a minute")
        q.append(now)


def _read(file: UploadFile) -> bytes:
    data = file.file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise HTTPException(413, f"{file.filename} is larger than 10 MB")
    return data


# The endpoints are plain functions, not async: PDF parsing is CPU work, and FastAPI then
# runs it in a worker thread, so /health keeps answering during a large batch.
def _run(files: list[UploadFile], company_gstin: str, gstr2b: UploadFile | None) -> Result:
    if not files or len(files) > MAX_FILES:
        raise HTTPException(400, f"send 1 to {MAX_FILES} PDF files")
    company = company_gstin.strip().upper()
    if company and (bad := gstin.problems(company)):
        raise HTTPException(422, f"company_gstin: {'; '.join(bad)}")
    pdfs = []
    for f in files:
        data = _read(f)
        if not data.startswith(b"%PDF"):
            raise HTTPException(415, f"{f.filename} is not a PDF")
        pdfs.append((f.filename or "invoice.pdf", data))
    portal = None
    if gstr2b is not None:
        try:
            portal = load_gstr2b(_read(gstr2b), gstr2b.filename or "")
        except Gstr2bError as exc:
            raise HTTPException(422, str(exc)) from exc
    return process(pdfs, company_gstin=company, gstr2b=portal, llm=LLM)


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "version": __version__}


@app.post("/v1/invoices/check", dependencies=[Depends(auth)])
def check(
    files: list[UploadFile] = File(...),
    company_gstin: str = Form(""),
    gstr2b: UploadFile | None = File(None),
) -> dict:
    """Extract and validate invoices; reconcile with GSTR-2B when it is attached."""
    res = _run(files, company_gstin, gstr2b)
    blocked, hold, clean = res.blocked_sources(), res.hold_sources(), res.clean()
    body: dict = {
        "invoices": [
            i.model_dump(mode="json")
            | {
                "status": "blocked" if i.source in blocked else "ok",
                "hold_itc": i.source in hold,
            }
            for i in res.invoices
        ],
        "issues": [i.model_dump(mode="json") for i in res.issues],
        "summary": {
            "invoices": len(res.invoices),
            "ready_to_post": len(clean),
            "blocked": len(res.invoices) - len(clean),
        },
    }
    if res.recon:
        body["summary"]["claim_itc_now"] = len(res.claimable())
        body["reconciliation"] = {
            "rows": [r.model_dump(mode="json") for r in res.recon],
            "summary": summarize(res.recon),
            "followups": followups(res.recon),
        }
    return body


@app.post("/v1/invoices/export", dependencies=[Depends(auth)])
def export(
    files: list[UploadFile] = File(...),
    company_gstin: str = Form(""),
    company_name: str = Form("My Company"),
    gstr2b: UploadFile | None = File(None),
) -> dict:
    """Review workbook (.xlsx, base64 encoded) and Tally XML."""
    res = _run(files, company_gstin, gstr2b)
    clean = res.clean()
    return {
        "xlsx_base64": base64.b64encode(workbook(res)).decode(),
        "tally_xml": tally_xml(clean, company_name, hold=res.hold_sources()),
        "ready_to_post": len(clean),
    }

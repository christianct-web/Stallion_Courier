"""
routes/sheets.py — API surface for the simplified Stallion Sheet.

Mirrors routes/courier.py. Mount in main.py:
    from .routes import sheets
    app.include_router(sheets.router)

Endpoints:
    GET    /sheets                       list
    POST   /sheets                       create (optional seed payload)
    GET    /sheets/{id}                  fetch one
    PATCH  /sheets/{id}                  update header strip
    DELETE /sheets/{id}                  delete
    POST   /sheets/{id}/recompute        force recompute
    POST   /sheets/{id}/lines            add line
    PATCH  /sheets/{id}/lines/{line_no}?line_id=  edit line (inline grid edit)
    DELETE /sheets/{id}/lines/{line_no}?line_id=  delete line
    POST   /sheets/{id}/classify         HS lookup from description (reuses tariff_service)
    GET    /sheets/{id}/worksheet        download XLSX/PDF worksheet
    POST   /sheets/{id}/xml              generate C82 SAD XML
    GET    /sheets/reference             all dropdown reference data
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Header, HTTPException, Request, UploadFile, File, Form
from fastapi.responses import Response

from ..services import sheet_service
from ..services import tariff_service
from ..services import declaration_service
from ..services import checklist_service
from ..auth import current_user, request_user
from .extract import _extract_with_claude, _fallback_extract, read_uploads, run_extraction
from .reference_data import REFERENCE

router = APIRouter(prefix="/sheets", tags=["sheets"])

_BROKER_STATUSES = {"approved", "correction", "submitted", "receipted"}


def _manual() -> Dict[str, Any]:
    """Provenance for a write made by hand through the API."""
    user = current_user()
    return {"source": "manual", "by": user.name if user else ""}


def _given(v: Any) -> bool:
    return v is not None and v != ""


# ── reference dropdowns ──────────────────────────────────────────────────────
@router.get("/reference")
def reference():
    return REFERENCE


# ── sheet CRUD ───────────────────────────────────────────────────────────────
@router.get("")
def sheets_list():
    return sheet_service.list_sheets()


@router.post("")
def sheets_create(req: Dict[str, Any] | None = None, idempotency_key: Optional[str] = Header(None)):
    # The same key gives the same id, so a retried create returns the first job.
    sheet_id = None
    if idempotency_key:
        user = current_user()
        sheet_id = hashlib.sha256(f"{user.username if user else ''}:{idempotency_key}".encode()).hexdigest()[:24]
    return sheet_service.create_sheet(req or {}, source=_manual(), sheet_id=sheet_id)


@router.get("/{sheet_id}")
def sheets_get(sheet_id: str):
    s = sheet_service.get_sheet(sheet_id)
    if not s:
        raise HTTPException(404, "Sheet not found")
    return s


@router.patch("/{sheet_id}")
def sheets_update(sheet_id: str, req: Dict[str, Any]):
    s = sheet_service.update_header(sheet_id, req, source=_manual())
    if not s:
        raise HTTPException(404, "Sheet not found")
    return s


@router.delete("/{sheet_id}")
def sheets_delete(sheet_id: str):
    if not sheet_service.delete_sheet(sheet_id):
        raise HTTPException(404, "Sheet not found")
    return {"ok": True}


@router.post("/{sheet_id}/status")
def sheets_set_status(sheet_id: str, req: Dict[str, Any], request: Request):
    new_status = (req or {}).get("status", "")
    if not new_status:
        raise HTTPException(400, "status required")
    # Who did it, and whether they may, come from the session, never the body.
    user = request_user(request)
    if new_status in _BROKER_STATUSES and user.role not in {"broker", "admin"}:
        raise HTTPException(403, "Only a broker or administrator can do this")
    try:
        s = sheet_service.set_status(
            sheet_id, new_status,
            actor=user.name,
            notes=req.get("notes", ""),
            receipt_number=req.get("receipt_number", ""),
        )
    except ValueError as e:
        raise HTTPException(409, str(e))
    if not s:
        raise HTTPException(404, "Sheet not found")
    return s


@router.post("/{sheet_id}/recompute")
def sheets_recompute(sheet_id: str):
    s = sheet_service.get_sheet(sheet_id)
    if not s:
        raise HTTPException(404, "Sheet not found")
    return sheet_service.update_header(sheet_id, {})


# ── line ops ─────────────────────────────────────────────────────────────────
@router.post("/{sheet_id}/lines")
def lines_add(sheet_id: str, req: Dict[str, Any] | None = None):
    req = req or {}
    # Values the caller supplied are a person's choice; defaults stay unattributed.
    who = _manual()
    s = sheet_service.add_line(sheet_id, req, sources={
        k: who for k in req if k not in ("field_sources", "id", "line_no")})
    if not s:
        raise HTTPException(404, "Sheet not found")
    return s


@router.patch("/{sheet_id}/lines/{line_no}")
def lines_update(sheet_id: str, line_no: int, req: Dict[str, Any], line_id: str):
    s = sheet_service.update_line(sheet_id, line_id, req, source=_manual())
    if not s:
        raise HTTPException(404, "Sheet or line not found")
    return s


@router.delete("/{sheet_id}/lines/{line_no}")
def lines_delete(sheet_id: str, line_no: int, line_id: str):
    s = sheet_service.delete_line(sheet_id, line_id)
    if not s:
        raise HTTPException(404, "Sheet or line not found")
    return s


# ── HS classify (reuses the local 5,810-code tariff DB) ──────────────────────
@router.post("/{sheet_id}/classify")
def classify(sheet_id: str, req: Dict[str, Any]):
    desc = (req.get("description") or "").strip()
    if not desc:
        raise HTTPException(400, "description required")
    # tariff_service exposes a description search; returns ranked HS matches
    if hasattr(tariff_service, "search"):
        results = tariff_service.search(desc, limit=8)
    elif hasattr(tariff_service, "lookup_description"):
        results = tariff_service.lookup_description(desc)  # type: ignore
    elif hasattr(tariff_service, "search_local"):
        results = tariff_service.search_local(desc, limit=8)  # type: ignore
    else:
        results = []
    return {"suggestions": results}


@router.post("/{sheet_id}/extract")
async def extract_to_sheet(sheet_id: str, file: UploadFile = File(...), currency: str = Form("")):
    """Read a document into the job. `currency` is a person's answer when the
    document has amounts but no currency; it never overrules the document."""
    chosen = currency.strip().upper()
    if chosen and not re.fullmatch(r"[A-Z]{3}", chosen):
        raise HTTPException(422, "Give the currency as three letters, such as USD.")
    s = sheet_service.get_sheet(sheet_id)
    if not s:
        raise HTTPException(404, "Sheet not found")

    sheet_service.assert_editable(s)
    [doc] = await read_uploads([file])
    standing = sheet_service.standing_document(s, doc.sha256)
    if standing and not sheet_service.can_read_again(s, standing):
        return _already_read(s, standing)

    # Looked up here, not bound at import, so tests can stand in for the AI.
    parsed = await run_extraction([doc], ai=_extract_with_claude, scan=_fallback_extract)
    if chosen and parsed["currency"] not in (None, chosen):
        raise HTTPException(409, f"{doc.name} says its amounts are in {parsed['currency']}, not {chosen}. Nothing was "
                                 "added. Upload it again without choosing a currency.")
    chosen_by = _manual() if chosen and not parsed["currency"] else None
    parsed["currency"] = parsed["currency"] or chosen or None

    def _line(values: Dict[str, Any]) -> Dict[str, Any]:
        # Only what the document carried is attributed to it; the rest are blanks.
        found = {k: v for k, v in values.items() if _given(v)}
        return {"values": found, "found": list(found)}

    line_items = parsed["lineItems"]
    if line_items:
        lines = [_line({
            "description": li.get("description"),
            "hs_code": li.get("hsCode"),
            "exworks_usd": li.get("lineTotal"),
            "country_of_origin": li.get("countryOfOrigin") or parsed.get("countryOfOrigin"),
            "gross_kg": li.get("grossKg"),
            "net_kg": li.get("netKg"),
            "supplementary_qty": li.get("quantity"),
        }) for li in line_items]
    elif any(parsed.get(k) for k in ("description", "hsCode", "invoiceValueForeign")):
        lines = [_line({
            "description": parsed.get("description"),
            "hs_code": parsed.get("hsCode"),
            "exworks_usd": parsed.get("invoiceValueForeign"),
            "country_of_origin": parsed.get("countryOfOrigin"),
            "gross_kg": parsed.get("grossWeightKg"),
            "net_kg": parsed.get("netWeightKg"),
        })]
    else:
        lines = []  # a transport document: header fields only, no goods line

    # Only write what this document actually yielded. A job can take several
    # documents (invoice, then BL), so a field the current one doesn't carry
    # must not blank out what an earlier one filled. Zero is a value: an
    # extracted freight of 0 is written; an absent one is not.
    def _first(*keys: str) -> Any:
        for k in keys:
            v = parsed.get(k)
            if v is not None and v != "":
                return v
        return None

    extracted = {
        "consignee": _first("consigneeName"),
        "consignor": _first("consignorName"),
        "vessel": _first("vesselOrFlight"),
        "bl_number": _first("blAwbNumber"),
        "arrival_date": _first("shippedOnBoardDate"),
        "bl_date": _first("blAwbDate", "shippedOnBoardDate"),
        "rotation_no": _first("rotationNumber"),
        "invoice_no": _first("invoiceNumber"),
        "invoice_date": _first("invoiceDate"),
        "currency": _first("currency"),
        "export_country_code": _first("exportCountryCode", "countryOfExport"),
        "freight_usd": _first("freightCharges"),
    }
    header = {k: v for k, v in extracted.items() if v is not None}

    def _report(conflicts: List[Dict[str, Any]], other_lines: int) -> Dict[str, Any]:
        # The post-extraction checklist: what the document gave and what needs a human.
        problems = [*parsed["problems"], *({
            "field": c["field"], "status": "review", "severity": "warn",
            "label": f"This document disagrees on {c['field'].replace('_', ' ')}",
            "detail": f"The job had “{c['current']}”; the document says “{c['document']}”. "
                      + ("The job's value was kept." if c["kept"] else "The document's value is now used."),
        } for c in conflicts)]
        if other_lines and lines:
            problems.append({
                "field": "lines", "status": "review", "severity": "warn",
                "label": f"{len(lines)} line{'' if len(lines) == 1 else 's'} added to the {other_lines} already on the job",
                "detail": "Check the same goods aren't listed twice, for example from an invoice and its packing list.",
            })
        return checklist_service.build_extraction_report({**parsed, "problems": problems})

    updated, standing = sheet_service.apply_extraction(
        sheet_id, name=doc.name, sha256=doc.sha256, lines=lines, header=header, report=_report,
        chosen_by=chosen_by)
    if not updated:
        raise HTTPException(404, "Sheet not found")
    if standing:  # the earlier read of this file was kept
        return _already_read(updated, standing)
    report = next(d["report"] for d in updated["documents"] if d["sha256"] == doc.sha256)
    return {"sheet": updated, "report": report}


def _already_read(sheet: Dict[str, Any], doc: Dict[str, Any]) -> Dict[str, Any]:
    """The outcome stored with the document: a retry never looks better than the read did."""
    report = doc["report"]
    partial = report["status"] != "complete"
    note = {"field": "document", "status": "review", "severity": "info",
            "label": f"{doc['name']} is already on this job" + (", read in part" if partial else ""),
            "detail": "Nothing was added. "
                      + ("Reading it again found no more, or its lines have been changed by hand. Fix what is listed "
                         "here, or delete" if partial else "To read it again, delete")
                      + " its lines first" + (" and upload it again." if partial else ".")}
    return {"sheet": sheet, "report": {**report, "items": [note, *report["items"]],
                                       "status": "partial" if partial else "duplicate"}}


@router.get("/{sheet_id}/presubmission")
def presubmission_check(sheet_id: str):
    """Pre-submission checklist computed from the current sheet state."""
    s = sheet_service.get_sheet(sheet_id)
    if not s:
        raise HTTPException(404, "Sheet not found")
    return {"report": checklist_service.build_presubmission_report(s)}


# ── worksheet download ───────────────────────────────────────────────────────
@router.get("/{sheet_id}/worksheet")
def worksheet(sheet_id: str, fmt: str = "xlsx"):
    s = sheet_service.get_sheet(sheet_id)
    if not s:
        raise HTTPException(404, "Sheet not found")
    from ..services import sheet_worksheet  # new generator (see file)
    data, filename, media = sheet_worksheet.build(s, fmt=fmt)
    return Response(content=data, media_type=media, headers={
        "Content-Disposition": f'attachment; filename="{filename}"'
    })


# ── C84 concession document download ─────────────────────────────────────────
@router.get("/{sheet_id}/c84")
def c84_document(sheet_id: str):
    s = sheet_service.get_sheet(sheet_id)
    if not s:
        raise HTTPException(404, "Sheet not found")
    from ..services import c84_document
    data, filename, media = c84_document.build(s)
    return Response(content=data, media_type=media, headers={
        "Content-Disposition": f'attachment; filename="{filename}"'
    })


# ── C82 XML generation ───────────────────────────────────────────────────────
@router.get("/{sheet_id}/warnings")
def xml_warnings(sheet_id: str):
    s = sheet_service.get_sheet(sheet_id)
    if not s:
        raise HTTPException(404, "Sheet not found")
    return {"warnings": sheet_service.preflight_warnings(s)}


@router.post("/{sheet_id}/xml")
def generate_xml(sheet_id: str, req: Dict[str, Any] | None = None):
    s = sheet_service.get_sheet(sheet_id)
    if not s:
        raise HTTPException(404, "Sheet not found")
    # the generate modal may pass last-minute declaration-level fields
    if req:
        s = sheet_service.update_header(sheet_id, req, source=_manual()) or s

    # CPC and origin are chosen per line by a person; never filled for them.
    gaps = sheet_service.missing_line_codes(s) + sheet_service.rollup_cpc_conflicts(s)
    if gaps:
        raise HTTPException(422, {"message": "Every line needs a CPC, a country of origin and (unless rolled up to 9898) a valid HS code before XML is generated. "
                                  + "; ".join(gaps) + ".", "lines": gaps})

    inputs = sheet_service.to_decl_inputs(s)
    decl = declaration_service.build_complete_declaration(
        inputs["header"], inputs["worksheet"], inputs["items"], inputs["containers"]
    )
    report = declaration_service.validate_decl(decl)
    if report.get("status") != "pass":
        raise HTTPException(422, {"message": "Preflight failed", "report": report})

    xml_bytes = declaration_service.export_xml(decl)
    ref = (s.get("reference") or sheet_id).replace("/", "-")
    return Response(content=xml_bytes, media_type="application/xml", headers={
        "Content-Disposition": f'attachment; filename="C82_{ref}.xml"'
    })

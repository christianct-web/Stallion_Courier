"""
Stallion Document Generation routes — pack export, costing PDF, brokerage invoice, file serving.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from ..services.pack_service import generate_pack, resolve_generated_file
from ..services.costing_service import generate_costing_pdf
from ..services.invoice_service import generate_brokerage_invoice
from ..repository import declarations_repo
from ..store import load_declarations
from ..store_clients import load_clients
from ..broker_profile import get_broker_profile

router = APIRouter(tags=["documents"])

# A repeat within this time, with nothing changed, is a double click or a retry.
_REPEAT_WINDOW = timedelta(minutes=10)


def _fingerprint(*inputs: Any) -> str:
    return hashlib.sha256(json.dumps(inputs, sort_keys=True, default=str).encode()).hexdigest()


def _is_repeat(made: Dict[str, Any], key: str, doc_ids: List[str]) -> bool:
    """True when `made` is the same job, just done, with its files still there."""
    if made.get("key") != key or not doc_ids:
        return False
    age = datetime.now(timezone.utc) - datetime.fromisoformat(made["at"])
    return age < _REPEAT_WINDOW and all(resolve_generated_file(d) for d in doc_ids)


# ─── Costing / estimate document ──────────────────────────────────────────────

@router.post("/declarations/{declaration_id}/costing")
def costing_generate(declaration_id: str, req: Dict[str, Any]):
    """
    Generate a shareable pre-declaration cost estimate PDF.
    """
    all_decls = load_declarations()
    decl = next((d for d in all_decls if str(d.get("id")) == declaration_id), None)
    if not decl:
        raise HTTPException(status_code=404, detail="Declaration not found")

    header    = req.get("header")    or decl.get("header")    or {}
    worksheet = req.get("worksheet") or decl.get("worksheet") or {}
    items     = req.get("items")     or decl.get("items")     or []

    bp = get_broker_profile()
    doc_id, _ = generate_costing_pdf(
        header        = header,
        worksheet     = worksheet,
        items         = items,
        broker_firm   = req.get("broker_firm",    bp["firm"]),
        broker_address= req.get("broker_address", bp["address"]),
        broker_phone  = req.get("broker_phone",   bp["phone"]),
        notes         = req.get("notes",          ""),
    )
    return {"ok": True, "doc_id": doc_id, "download_url": f"/pack/file/{doc_id}"}


@router.post("/worksheet/costing")
def costing_from_worksheet(req: Dict[str, Any]):
    """
    Generate a costing PDF directly from a worksheet payload —
    no saved declaration needed.
    """
    header    = req.get("header")    or {}
    worksheet = req.get("worksheet") or {}
    items     = req.get("items")     or []

    bp = get_broker_profile()
    doc_id, _ = generate_costing_pdf(
        header        = header,
        worksheet     = worksheet,
        items         = items,
        broker_firm   = req.get("broker_firm",    bp["firm"]),
        broker_address= req.get("broker_address", bp["address"]),
        broker_phone  = req.get("broker_phone",   bp["phone"]),
        notes         = req.get("notes",          ""),
    )
    return {"ok": True, "doc_id": doc_id, "download_url": f"/pack/file/{doc_id}"}


# ─── Brokerage invoice generation ─────────────────────────────────────────────

@router.post("/declarations/{declaration_id}/brokerage-invoice")
def brokerage_invoice_generate(declaration_id: str, req: Dict[str, Any]):
    all_decls = load_declarations()
    decl = next((d for d in all_decls if str(d.get("id")) == declaration_id), None)
    if not decl:
        raise HTTPException(status_code=404, detail="Declaration not found")
    client: Dict[str, Any] = {}
    client_id = req.get("client_id", "")
    if client_id:
        client = next((c for c in load_clients() if c.get("id") == client_id), {})
    else:
        code = (decl.get("header") or {}).get("consigneeCode", "")
        if code:
            client = next((c for c in load_clients() if c.get("consigneeCode","").upper() == code.upper()), {})
    # Zero is a value: only an absent fee falls back to the client's usual one.
    fee = req.get("brokerage_fee_ttd")
    brokerage_fee = float(client.get("defaultBrokerageFee") or 0) if fee in (None, "") else float(fee)

    key = _fingerprint(decl.get("header"), decl.get("worksheet"), decl.get("items"), decl.get("receipt_number"),
                       decl.get("reference_number"), client, brokerage_fee,
                       req.get("invoice_number"), req.get("notes"), get_broker_profile())

    def _made(row: Dict[str, Any]) -> str | None:
        return next((i["docId"] for i in reversed(row.get("brokerage_invoices") or [])
                     if _is_repeat(i, key, [i["docId"]])), None)

    def _reply(doc_id: str) -> Dict[str, Any]:
        return {"ok": True, "doc_id": doc_id, "download_url": f"/pack/file/{doc_id}"}

    if made := _made(decl):
        return _reply(made)
    doc_id, _ = generate_brokerage_invoice(
        declaration=decl,
        client=client,
        brokerage_fee_ttd=brokerage_fee,
        invoice_number=str(req.get("invoice_number") or ""),
        notes=str(req.get("notes") or ""),
    )
    inv_rec = {"docId": doc_id, "brokerageFee": brokerage_fee, "generatedAt": datetime.utcnow().isoformat() + "Z",
               "key": key, "at": datetime.now(timezone.utc).isoformat()}
    result = {"doc_id": doc_id}

    def _add_invoice(row: Dict[str, Any]) -> Dict[str, Any]:
        # The other half of a double click may have finished first: keep its invoice.
        if made := _made(row):
            result["doc_id"] = made
            return row
        return {**row, "brokerage_invoices": [*(row.get("brokerage_invoices") or []), inv_rec]}

    declarations_repo.update(declaration_id, _add_invoice)
    return _reply(result["doc_id"])


# ─── Pack generation ──────────────────────────────────────────────────────────

@router.post("/pack/generate")
def pack_generate(req: Dict[str, Any]):
    declaration_id = req.get("declaration_id")
    all_items = None
    row_idx: int | None = None

    if declaration_id:
        all_items = load_declarations()
        row_idx = next(
            (i for i, r in enumerate(all_items) if str(r.get("id")) == str(declaration_id)),
            None,
        )
        if row_idx is None:
            raise HTTPException(status_code=404, detail="Declaration not found")

        row = all_items[row_idx]
        row_status = str(row.get("status", "")).lower()
        # F7: only APPROVED declarations may generate an uploadable pack.
        # pending_review previously slipped through and could produce a
        # C82 XML without final broker sign-off.
        if row_status != "approved":
            raise HTTPException(
                status_code=409,
                detail=f"Declaration must be approved by a broker before export (current: {row_status}). Complete the review first.",
            )

    if declaration_id and all_items is not None and row_idx is not None:
        # The approved-status gate above certifies the STORED snapshot, so the
        # pack must be generated from it. Request-body content is ignored —
        # otherwise a caller could pass an approved id with modified
        # header/items and receive uploadable PDF/XML for data that was never
        # approved. Edits go through the upsert endpoint (which invalidates
        # approval), never through pack generation.
        row = all_items[row_idx]
        req = {
            **req,
            "header": row.get("header") or {},
            "worksheet": row.get("worksheet") or {},
            "items": row.get("items") or [],
            "containers": row.get("containers") or [],
        }
        key = _fingerprint(req["header"], req["worksheet"], req["items"], req["containers"], get_broker_profile())

        def _made(r: Dict[str, Any]) -> Dict[str, Any] | None:
            last = r.get("last_pack") or {}
            docs = [d["ref"] for d in (last.get("result") or {}).get("documents") or []]
            return last["result"] if _is_repeat(last, key, docs) else None

        if made := _made(row):
            return made

    result = generate_pack(req)

    if declaration_id and all_items is not None and row_idx is not None:
        event = {
            "at":       result.get("generatedAt"),
            "status":   result.get("status"),
            "ref":      next(
                (d.get("ref") for d in (result.get("documents") or []) if d.get("ref")),
                None,
            ),
            "preflight": result.get("preflight", {}).get("counts", {}),
        }
        kept = {"result": result}

        def _add_export_event(row: Dict[str, Any]) -> Dict[str, Any]:
            # The other half of a double click may have finished first: keep its pack.
            if made := _made(row):
                kept["result"] = made
                return row
            events = row.get("export_events") or []
            if not isinstance(events, list):
                events = []
            events.append(event)
            return {
                **row,
                "export_events": events[-10:],
                "last_export":   event,
                "last_pack":     {"key": key, "at": datetime.now(timezone.utc).isoformat(), "result": result},
            }

        declarations_repo.update(str(declaration_id), _add_export_event)
        return kept["result"]

    return result


@router.get("/pack/file/{doc_id}")
def pack_file(doc_id: str):
    path = resolve_generated_file(doc_id)
    if path is None:
        raise HTTPException(status_code=404, detail="File not found")
    media_type = "application/pdf" if path.suffix.lower() == ".pdf" else "application/xml"
    return FileResponse(path, media_type=media_type, filename=path.name)

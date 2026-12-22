"""
Stallion Document Generation routes — pack export, costing PDF, brokerage invoice, file serving.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from ..services.pack_service import generate_pack, resolve_generated_file
from ..services.costing_service import generate_costing_pdf
from ..services.invoice_service import generate_brokerage_invoice, invoice_breakdown, usable_amount
from ..auth import current_user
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

def _invoice_figures(decl: Dict[str, Any], clients: List[Dict[str, Any]], req: Dict[str, Any]):
    """(client, breakdown) for this request. An unusable amount is refused with what to correct."""
    client: Dict[str, Any] = {}
    client_id = req.get("client_id", "")
    if client_id:
        client = next((c for c in clients if c.get("id") == client_id), {})
    else:
        code = (decl.get("header") or {}).get("consigneeCode", "")
        if code:
            client = next((c for c in clients if c.get("consigneeCode","").upper() == code.upper()), {})
    try:
        # Zero is a value: only an absent fee falls back to the client's usual one.
        fee = usable_amount(req.get("brokerage_fee_ttd"), "brokerage fee")
        if fee is None:
            fee = usable_amount(client.get("defaultBrokerageFee"), "client's usual brokerage fee") or 0.0
        return client, invoice_breakdown(decl, fee)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.get("/declarations/{declaration_id}/brokerage-invoice/breakdown")
def brokerage_invoice_breakdown(declaration_id: str, brokerage_fee_ttd: Optional[str] = None, client_id: str = ""):
    """The figures the invoice would print, for the preview."""
    decl = declarations_repo.get(declaration_id)
    if not decl:
        raise HTTPException(status_code=404, detail="Declaration not found")
    return _invoice_figures(decl, load_clients(), {"brokerage_fee_ttd": brokerage_fee_ttd, "client_id": client_id})[1]


@router.post("/declarations/{declaration_id}/brokerage-invoice")
def brokerage_invoice_generate(declaration_id: str, req: Dict[str, Any]):
    clients = load_clients()
    result: Dict[str, str] = {}

    # Generated with the record locked: the other half of a double click waits,
    # then finds this invoice instead of making its own.
    def _add_invoice(decl: Dict[str, Any]) -> Dict[str, Any]:
        client, breakdown = _invoice_figures(decl, clients, req)
        brokerage_fee = breakdown["brokerage_fee"]
        # A confirmation of anything but these figures is refused, even when they need none.
        acknowledged = req.get("acknowledged")
        if (breakdown["issues"] or acknowledged) and acknowledged != breakdown["check"]:
            raise HTTPException(status_code=409, detail={
                "message": " ".join(["Check these figures before the invoice is issued.", *breakdown["issues"]]),
                "breakdown": breakdown})

        key = _fingerprint(decl.get("header"), decl.get("worksheet"), decl.get("items"), decl.get("receipt_number"),
                           decl.get("reference_number"), client, brokerage_fee,
                           req.get("invoice_number"), req.get("notes"), get_broker_profile())
        invoices = decl.get("brokerage_invoices") or []
        made = next((i["docId"] for i in reversed(invoices) if _is_repeat(i, key, [i["docId"]])), None)
        if made:
            result["doc_id"] = made
            return decl
        result["doc_id"], _ = generate_brokerage_invoice(
            declaration=decl,
            client=client,
            brokerage_fee_ttd=brokerage_fee,
            invoice_number=str(req.get("invoice_number") or ""),
            notes=str(req.get("notes") or ""),
        )
        now = datetime.now(timezone.utc).isoformat()
        inv_rec = {"docId": result["doc_id"], "brokerageFee": brokerage_fee,
                   "generatedAt": datetime.utcnow().isoformat() + "Z", "key": key, "at": now}
        if breakdown["issues"]:
            user = current_user()
            inv_rec["acknowledged"] = {"user_id": user.username if user else "", "by": user.name if user else "",
                                       "at": now, "figures": breakdown}
        return {**decl, "brokerage_invoices": [*invoices, inv_rec]}

    if declarations_repo.update(declaration_id, _add_invoice) is None:
        raise HTTPException(status_code=404, detail="Declaration not found")
    return {"ok": True, "doc_id": result["doc_id"], "download_url": f"/pack/file/{result['doc_id']}"}


# ─── Pack generation ──────────────────────────────────────────────────────────

@router.post("/pack/generate")
def pack_generate(req: Dict[str, Any]):
    declaration_id = req.get("declaration_id")
    if not declaration_id:
        return generate_pack(req)

    kept: Dict[str, Any] = {}

    # Generated with the record locked, so a double click makes one pack and the
    # approval can't be withdrawn half way.
    def _export(row: Dict[str, Any]) -> Dict[str, Any]:
        row_status = str(row.get("status", "")).lower()
        # F7: only APPROVED declarations may generate an uploadable pack.
        # pending_review previously slipped through and could produce a
        # C82 XML without final broker sign-off.
        if row_status != "approved":
            raise HTTPException(
                status_code=409,
                detail=f"Declaration must be approved by a broker before export (current: {row_status}). Complete the review first.",
            )
        # The approved-status gate above certifies the STORED snapshot, so the
        # pack must be generated from it. Request-body content is ignored —
        # otherwise a caller could pass an approved id with modified
        # header/items and receive uploadable PDF/XML for data that was never
        # approved. Edits go through the upsert endpoint (which invalidates
        # approval), never through pack generation.
        stored = {
            "header": row.get("header") or {},
            "worksheet": row.get("worksheet") or {},
            "items": row.get("items") or [],
            "containers": row.get("containers") or [],
        }
        key = _fingerprint(*stored.values(), get_broker_profile())
        last = row.get("last_pack") or {}
        if _is_repeat(last, key, [d["ref"] for d in (last.get("result") or {}).get("documents") or []]):
            kept["result"] = last["result"]
            return row

        result = kept["result"] = generate_pack({**req, **stored})
        event = {
            "at":       result.get("generatedAt"),
            "status":   result.get("status"),
            "ref":      next(
                (d.get("ref") for d in (result.get("documents") or []) if d.get("ref")),
                None,
            ),
            "preflight": result.get("preflight", {}).get("counts", {}),
        }
        events = row.get("export_events") or []
        if not isinstance(events, list):
            events = []
        return {
            **row,
            "export_events": [*events, event][-10:],
            "last_export":   event,
            "last_pack":     {"key": key, "at": datetime.now(timezone.utc).isoformat(), "result": result},
        }

    if declarations_repo.update(str(declaration_id), _export) is None:
        raise HTTPException(status_code=404, detail="Declaration not found")
    return kept["result"]


@router.get("/pack/file/{doc_id}")
def pack_file(doc_id: str):
    path = resolve_generated_file(doc_id)
    if path is None:
        raise HTTPException(status_code=404, detail="File not found")
    media_type = "application/pdf" if path.suffix.lower() == ".pdf" else "application/xml"
    return FileResponse(path, media_type=media_type, filename=path.name)

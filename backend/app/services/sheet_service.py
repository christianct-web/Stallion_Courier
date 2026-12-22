"""
sheet_service.py — Stallion "Sheet" engine.

The simplified replacement for the Workbench. A declaration is now a flat
document: a header strip + a list of line rows, recomputed server-side on
every edit. Mirrors the proven courier_service pattern (create / add_line /
update_line / recompute_all) but uses Stallion's CIF→duty→surcharge→VAT math
and carries the extra C82-only fields each line needs for XML generation.

Persistence: data/declaration_sheets.json via the common store helpers.

Drop into backend/app/services/sheet_service.py
"""
from __future__ import annotations

import math
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

from ..store import DATA
from . import concession_service, tariff_service

SHEETS_FILE = DATA / "declaration_sheets.json"

# Seed an empty store on fresh checkout/deploy. _safe_read() does a bare
# read_text() with no existence guard (same as the other stores), and unlike
# templates.json / declarations.json this file is not seeded in store.py — so
# without this the first /sheets call 500s with FileNotFoundError.
if not SHEETS_FILE.exists():
    SHEETS_FILE.write_text("[]", encoding="utf-8")


# ── small helpers ────────────────────────────────────────────────────────────
def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


def _f(v: Any, default: float = 0.0) -> float:
    if v is None or v == "":
        return default
    try:
        n = float(v)
    except (TypeError, ValueError):
        return default
    return n if math.isfinite(n) else default


# ── per-line compute (Stallion duty math) ────────────────────────────────────
def _compute_line(line: Dict[str, Any], exch: float, factor: float,
                  relieved: bool = False) -> Dict[str, Any]:
    """
    Recompute one line using the ACE single-factor method.

    cif_ttd   = exworks_usd * factor              (factor already folds freight+FX)
    freight_usd = exworks_usd * (factor/exch - 1) -> informational split only
    cif_usd   = cif_ttd / exch

    Tax treatment, in priority order:
      1. A C84 concession_code on the line -> route through concession_service,
         which computes the payable/relieved split (full | capped | rate).
      2. Legacy `relieved` flag (returning-resident effects, whole-entry relief)
         -> duty/surcharge/vat all zero. Equivalent to a FULL concession.
      3. Otherwise -> full assessment.

    The concession path additionally writes relief_* and full_* fields so the
    C84 form and the relief totals have the per-line breakdown.
    """
    exworks = _f(line.get("exworks_usd"))

    cif_ttd = round(exworks * factor, 2)
    cif_usd = round(cif_ttd / exch, 2) if exch else 0.0
    freight_usd = round(cif_usd - exworks, 2)  # informational: freight+ins+other share

    duty_pct = _f(line.get("duty_pct"))
    surch_pct = _f(line.get("surcharge_pct"))
    vat_pct = _f(line.get("vat_pct"), 12.5)
    mvt = _f(line.get("mvt_ttd"))

    concession_code = (line.get("concession_code") or "").strip() or None

    line["freight_usd"] = freight_usd
    line["cif_usd"] = cif_usd
    line["cif_ttd"] = cif_ttd

    # Relief keys we may set; clear them first so toggling concession off resets.
    _relief_keys = ["mvt", "relief_duty", "relief_surcharge", "relief_vat",
                    "relief_mvt", "relief_total", "full_duty", "full_surcharge",
                    "full_vat", "full_mvt", "full_total", "cap_applied_ttd"]

    if concession_code:
        r = concession_service.compute_line_relief(
            cif_ttd=cif_ttd, duty_pct=duty_pct, surcharge_pct=surch_pct,
            vat_pct=vat_pct, concession_code=concession_code,
            engine_cc=_f(line.get("engine_cc")),
            cap_override_ttd=(None if line.get("cap_override_ttd") in (None, "", 0)
                              else _f(line.get("cap_override_ttd"))),
            conc_duty_pct=line.get("conc_duty_pct"),
            conc_vat_pct=line.get("conc_vat_pct"),
            mvt_ttd=mvt,
        )
        line["duty"] = r["duty"]
        line["surcharge"] = r["surcharge"]
        line["vat"] = r["vat"]
        line["total_tax"] = r["total_tax"]
        line["relieved"] = r["relief_total"] > 0
        for k in _relief_keys:
            line[k] = r[k]
        return line

    # No concession on the line. Legacy full-relief or full assessment.
    if relieved:
        duty = surcharge = vat = 0.0
    else:
        duty = round(cif_ttd * duty_pct / 100, 2)
        surcharge = round(cif_ttd * surch_pct / 100, 2)
        vat = round((cif_ttd + duty + surcharge + mvt) * vat_pct / 100, 2)
    total_tax = round(duty + surcharge + vat + (0.0 if relieved else mvt), 2)

    line["duty"] = duty
    line["surcharge"] = surcharge
    line["vat"] = vat
    line["mvt"] = 0.0 if relieved else round(mvt, 2)
    line["total_tax"] = total_tax
    line["relieved"] = relieved
    # Clear concession-only breakdown fields when no concession is active.
    for k in ["relief_duty", "relief_surcharge", "relief_vat", "relief_mvt",
              "relief_total", "full_duty", "full_surcharge", "full_vat",
              "full_mvt", "full_total", "cap_applied_ttd"]:
        line[k] = 0.0
    return line


def _renumber(lines: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    for i, ln in enumerate(lines, start=1):
        ln["line_no"] = i
    return lines


def _factor(sheet: Dict[str, Any]) -> float:
    """
    ACE-style CIF factor = total CIF (TT$) / total ex-works value (USD).

    Folds freight + insurance + other + exchange rate into ONE multiplier.
    Each line's CIF TT$ = line ex-works value * factor. Matches ASYCUDA/ACE
    worksheet output exactly (e.g. 62,624.32 / 1,835.00 = 34.127694822888).
    """
    exch = _f(sheet.get("exchange_rate"), 1.0)
    base = sum(_f(ln.get("exworks_usd")) for ln in sheet.get("lines", []))
    if base <= 0:
        return 0.0
    freight = _f(sheet.get("freight_usd"))
    insurance = _f(sheet.get("insurance_usd"))
    other = _f(sheet.get("other_usd"))
    inland = _f(sheet.get("inland_usd"))
    uplift_pct = _f(sheet.get("uplift_pct"))
    fob = base + inland + (base * uplift_pct / 100)
    cif_usd = fob + freight + insurance + other
    cif_ttd = round(cif_usd * exch, 2)   # ACE derives the factor from the ROUNDED CIF total
    return cif_ttd / base   # e.g. 62,624.32 / 1,835 = 34.127694822888


def recompute(sheet: Dict[str, Any]) -> Dict[str, Any]:
    exch = _f(sheet.get("exchange_rate"), 1.0)
    factor = _factor(sheet)
    sheet["cif_factor"] = factor
    relieved = sheet.get("entry_mode") == "relieved"
    for ln in sheet.get("lines", []):
        # a line can be individually relieved, or the whole entry is relieved
        line_relief = relieved or bool(ln.get("relieved_override"))
        _compute_line(ln, exch, factor, relieved=line_relief)
        ln["tariff_check"] = tariff_service.check_rate(ln.get("hs_code"), ln.get("duty_pct"))
    lines = sheet.get("lines", [])
    cfu = _f(sheet.get("customs_user_fee"), 80.0)
    totals = {
        "exworks_usd": round(sum(_f(l.get("exworks_usd")) for l in lines), 2),
        "cif_usd": round(sum(_f(l.get("cif_usd")) for l in lines), 2),
        "cif_ttd": round(sum(_f(l.get("cif_ttd")) for l in lines), 2),
        "duty": round(sum(_f(l.get("duty")) for l in lines), 2),
        "surcharge": round(sum(_f(l.get("surcharge")) for l in lines), 2),
        "vat": round(sum(_f(l.get("vat")) for l in lines), 2),
        "mvt": round(sum(_f(l.get("mvt")) for l in lines), 2),
        "customs_user_fee": round(cfu, 2),
    }
    # Relief vs payable. Concession lines already carry an exact relief_* split
    # from concession_service; legacy whole-entry relief lines (no concession
    # code, relieved=True) still need their notional relief derived here.
    relief_duty = relief_surch = relief_vat = relief_mvt = 0.0
    for l in lines:
        if l.get("concession_code"):
            relief_duty += _f(l.get("relief_duty"))
            relief_surch += _f(l.get("relief_surcharge"))
            relief_vat += _f(l.get("relief_vat"))
            relief_mvt += _f(l.get("relief_mvt"))
        elif l.get("relieved"):
            base = _f(l.get("cif_ttd"))
            d = round(base * _f(l.get("duty_pct")) / 100, 2)
            s = round(base * _f(l.get("surcharge_pct")) / 100, 2)
            v = round((base + d + s) * _f(l.get("vat_pct"), 12.5) / 100, 2)
            relief_duty += d
            relief_surch += s
            relief_vat += v
    totals["relief_duty"] = round(relief_duty, 2)
    totals["relief_surcharge"] = round(relief_surch, 2)
    totals["relief_vat"] = round(relief_vat, 2)
    totals["relief_mvt"] = round(relief_mvt, 2)
    totals["relief_total"] = round(relief_duty + relief_surch + relief_vat + relief_mvt, 2)
    totals["payable_taxes"] = round(
        totals["duty"] + totals["surcharge"] + totals["vat"] + totals["mvt"], 2)
    totals["total_payable"] = round(totals["payable_taxes"] + cfu, 2)
    sheet["totals"] = totals
    sheet["updated_at"] = _utcnow()
    return sheet


# ── default shapes ───────────────────────────────────────────────────────────
def _blank_line() -> Dict[str, Any]:
    return {
        "id": _new_id(),
        "line_no": 0,
        # grid fields
        # No regulatory defaults: CPC and origin are chosen per line by the
        # clerk/broker (approved by the broker, see docs/PROPOSAL_origin_defaults.md).
        # XML generation refuses while either is blank.
        "cpc": "",
        "hs_code": "",
        "description": "",
        "exworks_usd": 0.0,
        "insurance_usd": 0.0,
        "other_usd": 0.0,
        "freight_usd_override": None,
        "duty_pct": 0.0,
        "surcharge_pct": 0.0,
        "vat_pct": 12.5,
        # C82-only fields (edited in the row drawer, dropdown-driven)
        "country_of_origin": "",
        "gross_kg": 0.0,
        "net_kg": 0.0,
        "supplementary_qty": 0,
        "supplementary_unit": "",
        "package_count": 1,
        "package_type": "PK",
        "package_type_name": "Package",
        "marks1": "AS ADDRESSED",
        "marks2": "",
        "licence_no": "",
        "national_customs_procedure": "000",
        "quota_code": "NEW",
        "rate_of_adjustment": 1,
        # returning-resident handling
        "relieved_override": False,        # relieve this line individually
        "effects_group": "household",      # household | personal -> rolls to 9898 code on XML
        # C84 concession handling (see concession_service)
        "concession_code": "",             # "" | RR_EFFECTS | RR_VEHICLE | DIPLOMATIC | …
        "engine_cc": 0.0,                  # vehicle: drives the relief cap band
        "cap_override_ttd": 0.0,           # vehicle: override the default cap (0 = use band)
        "conc_duty_pct": None,             # rate concession: concessionary duty %
        "conc_vat_pct": None,              # rate concession: concessionary VAT %
        "mvt_ttd": 0.0,                    # vehicle: Motor Vehicle Tax in TT$
        # provenance: {field: {"source": "extracted"|"manual", "doc"?, "by"?, "at"}}.
        # A field with no entry holds a default nobody set. Server-owned.
        "field_sources": {},
        # computed (filled by _compute_line)
        "freight_usd": 0.0, "cif_usd": 0.0, "cif_ttd": 0.0,
        "duty": 0.0, "surcharge": 0.0, "vat": 0.0, "mvt": 0.0, "total_tax": 0.0,
        "relieved": False,
        # concession breakdown (filled when concession_code set)
        "relief_duty": 0.0, "relief_surcharge": 0.0, "relief_vat": 0.0,
        "relief_mvt": 0.0, "relief_total": 0.0,
        "full_duty": 0.0, "full_surcharge": 0.0, "full_vat": 0.0,
        "full_mvt": 0.0, "full_total": 0.0, "cap_applied_ttd": 0.0,
    }


def _blank_sheet() -> Dict[str, Any]:
    now = _utcnow()
    return {
        "id": _new_id(),
        "reference": "",
        "status": "draft",
        # lifecycle: draft -> pending -> approved -> submitted -> receipted
        #            (or -> correction from pending/approved)
        "client_id": "",
        "reviewed_at": "",
        "reviewed_by": "",
        "submitted_at": "",
        "receipt_number": "",
        "status_history": [],
        # header strip
        "consignee": "", "consignee_tin": "", "consignee_address": "",
        "consignor": "", "consignor_address": "",
        "declarant_tin": "", "declarant_name": "", "declarant_address": "",
        "vessel": "", "bl_number": "",
        "port": "TTPTS",
        "arrival_date": "",
        "rotation_no": "",
        "bl_date": "",
        "mode_of_transport": 1,
        "invoice_no": "",
        "invoice_date": "",
        "currency": "USD",
        "export_country_code": "US",
        "export_country_name": "United States",
        "trading_country": "US",
        "country_first_destination": "US",
        "country_of_origin_name": "United States",
        "bank_code": 1,
        "mode_of_payment": "CASH",
        "terms_code": 99,
        "terms_description": "Basic",
        "incoterm": "CFR",
        "exchange_rate": 0.0,
        "freight_usd": 0.0,
        "insurance_usd": 0.0,
        "other_usd": 0.0,
        "inland_usd": 0.0,
        "uplift_pct": 0.0,
        "customs_user_fee": 80.0,
        # entry treatment: "dutiable" (default) | "relieved" (returning resident)
        "entry_mode": "dutiable",
        "rollup_9898": True,   # relieved entries only: on XML, consolidate to 9898 personal/household codes
        # declaration-level C82 fields (generate-XML modal)
        "customs_regime": "C4",
        "nature_of_transaction": "1",
        "total_packages": 0,
        "gross_weight": 0.0,
        # declaration type (set by the New Declaration chooser on the frontend)
        "declaration_type": "import_c82",
        # C84 concession header (the beneficiary / qualification block)
        "concession": {
            "active": False,
            "code": "",                 # primary concession on the declaration
            "beneficiary_name": "",
            "beneficiary_id": "",       # passport / national ID / mission ref
            "approval_ref": "",         # Cabinet/Customs approval or grant reference
            "residence_abroad_from": "",
            "residence_abroad_to": "",
            "return_date": "",
            "declaration_no": "",       # the C84 form serial once filed
            "notes": "",
        },
        # data
        "cif_factor": 0.0,
        # provenance of header fields, same shape as a line's field_sources
        "field_sources": {},
        # documents read into the job: {sha256, name, at, line_ids}. Server-owned.
        "documents": [],
        "lines": [],
        "totals": {},
        "broker_notes": "",
        "created_at": now, "updated_at": now,
    }


# ── store CRUD ───────────────────────────────────────────────────────────────
def _migrate_sheet(sheet: Dict[str, Any]) -> Dict[str, Any]:
    """
    Backfill fields added after a sheet was first written, so older records in
    the JSON store don't KeyError when the new concession code touches them.
    Idempotent; safe to call on every read/update.
    """
    blank = _blank_sheet()
    for k, v in blank.items():
        if k in ("id", "created_at", "updated_at"):
            continue
        if k not in sheet:
            sheet[k] = v
    # concession sub-keys
    if isinstance(sheet.get("concession"), dict):
        for k, v in blank["concession"].items():
            sheet["concession"].setdefault(k, v)
    blank_line = _blank_line()
    for ln in sheet.get("lines", []):
        for k, v in blank_line.items():
            if k not in ln:
                ln[k] = v
    for doc in sheet["documents"]:
        doc.setdefault("report", {
            "status": "unknown", "ready": False, "confidence": None,
            "counts": {"critical": 1, "warn": 0, "ok": 0, "total": 1},
            "items": [{"field": "document", "label": f"How well {doc['name']} was read is not known", "status": "review",
                       "severity": "critical", "detail": "Check its lines and header fields against the document."}]})
    return sheet


def _load() -> List[Dict[str, Any]]:
    from ..repository import sheets_repo
    return sheets_repo.list()


def _save(items: List[Dict[str, Any]]) -> None:
    from ..repository import sheets_repo
    sheets_repo.replace_all(items)


def list_sheets() -> List[Dict[str, Any]]:
    return _load()


def get_sheet(sheet_id: str) -> Optional[Dict[str, Any]]:
    from ..repository import sheets_repo
    s = sheets_repo.get(sheet_id)
    return _migrate_sheet(s) if s else None


# Set only by this module: identity, computed values, and the review record.
_SERVER_OWNED = frozenset({
    "id", "lines", "totals", "cif_factor", "documents", "field_sources", "created_at", "updated_at",
    "status", "status_history", "reviewed_at", "reviewed_by", "submitted_at", "receipt_number",
})
_LINE_SERVER_OWNED = frozenset({"id", "line_no", "field_sources", "tariff_check"})
LOCKED_STATUSES = frozenset({"approved", "submitted", "receipted"})


def assert_editable(sheet: Dict[str, Any]) -> None:
    """Refuse to change or delete a job a broker has signed off."""
    status = sheet.get("status")
    if status in LOCKED_STATUSES:
        how = " Send it back for correction first." if status == "approved" else ""
        raise HTTPException(409, f"This job is {status}, so it can't be changed.{how}")


def create_sheet(payload: Dict[str, Any] | None = None,
                 source: Optional[Dict[str, Any]] = None,
                 sheet_id: Optional[str] = None) -> Dict[str, Any]:
    """Create a sheet. `source` is recorded as provenance for every header and
    line value the caller supplied; defaults stay unattributed. With a
    `sheet_id` already in use, the existing sheet is returned (a retried create)."""
    from ..repository import sheets_repo
    record = _stamp(source)
    sheet = _blank_sheet()
    if payload:
        for k, v in payload.items():
            if k in sheet and k not in _SERVER_OWNED:
                sheet[k] = v
                if record:
                    sheet["field_sources"][k] = record
        for ln in payload.get("lines", []):
            row = _blank_line()
            given = {k: v for k, v in ln.items() if k in row and k not in _LINE_SERVER_OWNED}
            row.update(given)
            if record:
                row["field_sources"] = {k: record for k in given}
            sheet["lines"].append(row)
        _renumber(sheet["lines"])
    recompute(sheet)
    if sheet_id:
        sheet["id"] = sheet_id
    try:
        sheets_repo.insert(sheet)
    except IntegrityError:
        return get_sheet(sheet["id"]) or sheet
    return sheet


def _stamp(source: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """A provenance record for this write, or None when the write is not attributable."""
    if not source:
        return None
    return {**source, "at": _utcnow()}


def update_header(sheet_id: str, patch: Dict[str, Any],
                  source: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Patch header fields. `source` (e.g. {"source": "manual", "by": ...}) is
    recorded in field_sources for every field the patch actually wrote."""
    from ..repository import sheets_repo
    record = _stamp(source)

    def _mutate(sheet: Dict[str, Any]) -> Dict[str, Any]:
        assert_editable(sheet)
        _migrate_sheet(sheet)
        for k, v in patch.items():
            if k in _SERVER_OWNED:
                continue
            # Deep-merge the concession block so partial updates don't wipe fields.
            if k == "concession" and isinstance(v, dict):
                sheet.setdefault("concession", {}).update(v)
            elif k in sheet:
                sheet[k] = v
            else:
                continue
            if record:
                sheet.setdefault("field_sources", {})[k] = record
        recompute(sheet)
        return sheet

    return sheets_repo.update(sheet_id, _mutate)


# Allowed lifecycle transitions. draft -> pending -> approved -> submitted -> receipted,
# with correction reachable from pending/approved and re-openable to pending.
_TRANSITIONS = {
    "draft": {"pending"},
    "pending": {"approved", "correction", "draft"},
    "correction": {"pending", "draft"},
    "approved": {"submitted", "correction"},
    "submitted": {"receipted"},
    "receipted": set(),
}


def set_status(sheet_id: str, new_status: str, *, actor: str = "broker",
               notes: str = "", receipt_number: str = "") -> Optional[Dict[str, Any]]:
    """Move a sheet through its lifecycle, recording history + timestamps."""
    from ..repository import sheets_repo

    def _mutate(sheet: Dict[str, Any]) -> Dict[str, Any]:
        cur = sheet.get("status", "draft")
        if new_status not in _TRANSITIONS.get(cur, set()):
            raise ValueError(f"Illegal transition {cur} -> {new_status}")
        now = _utcnow()
        sheet["status"] = new_status
        sheet.setdefault("status_history", []).append({
            "from": cur, "to": new_status, "at": now, "actor": actor, "notes": notes,
        })
        if new_status in ("approved", "correction", "pending"):
            sheet["reviewed_at"] = now
            sheet["reviewed_by"] = actor
        if new_status == "submitted":
            sheet["submitted_at"] = now
        if new_status == "receipted" and receipt_number:
            sheet["receipt_number"] = receipt_number
        sheet["updated_at"] = now
        return sheet

    return sheets_repo.update(sheet_id, _mutate)


def _new_line(payload: Optional[Dict[str, Any]],
              sources: Optional[Dict[str, Dict[str, Any]]]) -> Dict[str, Any]:
    now = _utcnow()
    row = _blank_line()
    row.update({k: v for k, v in (payload or {}).items() if k in row and k not in _LINE_SERVER_OWNED})
    row["field_sources"] = {k: {**v, "at": now} for k, v in (sources or {}).items() if k in row}
    return row


def standing_document(sheet: Dict[str, Any], sha256: str) -> Optional[Dict[str, Any]]:
    """The earlier read of this exact file, while its result is still on the job.
    Deleting every line it produced lets it be read afresh."""
    doc = next((d for d in sheet.get("documents") or [] if d["sha256"] == sha256), None)
    if doc and doc["line_ids"] and not {l["id"] for l in sheet["lines"]} & set(doc["line_ids"]):
        return None
    return doc


def can_read_again(sheet: Dict[str, Any], doc: Dict[str, Any]) -> bool:
    """Only a partial read is replaced, and never over lines a person has touched."""
    own = [l for l in sheet["lines"] if l["id"] in doc["line_ids"]]
    touched = len(own) < len(doc["line_ids"]) or any(
        src.get("source") == "manual" for l in own for src in (l.get("field_sources") or {}).values())
    return doc["report"]["status"] in ("partial", "unknown") and not touched


def _no_worse(new: Dict[str, Any], new_lines: int, old: Dict[str, Any]) -> bool:
    def scan_only(report: Dict[str, Any]) -> bool:
        return any(i.get("field") == "extraction" for i in report.get("items") or [])

    if new["status"] == "complete":
        return True
    return new_lines >= len(old["line_ids"]) and (scan_only(old["report"]) or not scan_only(new))


_MONEY_FIELDS = ("currency", "exchange_rate", "freight_usd", "insurance_usd", "other_usd", "inland_usd")


def apply_extraction(sheet_id: str, *, name: str, sha256: str, lines: List[Dict[str, Any]],
                     header: Dict[str, Any], report: Callable[[List[Dict[str, Any]], int], Dict[str, Any]],
                     chosen_by: Optional[Dict[str, Any]] = None):
    """Write one document's lines and header fields in a single transaction.

    `lines` are {"values", "found"} pairs; only `found` fields are attributed to
    the document. `report(conflicts, other_lines)` builds the outcome, which is
    stored with the document. Returns (sheet, standing): `standing` is the
    earlier read of the same file when that one was kept and nothing was written.
    A value a person entered is kept. Amounts in another currency, or in one
    nobody has named, are refused. `chosen_by` says who named it when the
    document didn't.
    """
    from ..repository import sheets_repo
    doc = {"source": "extracted", "doc": name, "sha256": sha256}
    result: Dict[str, Any] = {"standing": None}

    def _mutate(sheet: Dict[str, Any]) -> Dict[str, Any]:
        assert_editable(sheet)
        _migrate_sheet(sheet)
        earlier = standing_document(sheet, sha256)
        if earlier and not (can_read_again(sheet, earlier) and _no_worse(report([], 0), len(lines), earlier)):
            result["standing"] = earlier
            return sheet
        replaced = set(earlier["line_ids"]) if earlier else set()
        others = [l for l in sheet["lines"] if l["id"] not in replaced]
        sources = sheet["field_sources"]

        def own(k: str) -> bool:  # set by the read now being replaced
            src = sources.get(k) or {}
            return src.get("sha256") == sha256

        fields, conflicts = dict(header), []
        new_cur, cur = str(header.get("currency") or "").upper(), str(sheet.get("currency") or "").upper()
        # Zero is zero in any currency.
        has_money = bool(_f(header.get("freight_usd")) or any(_f(ln["values"].get("exworks_usd")) for ln in lines))
        if has_money and not new_cur:
            raise HTTPException(409, {"needs_currency": True, "message": (
                f"{name} has amounts, but no currency could be read. Nothing was added. Choose its currency to add it.")})
        if new_cur and cur and new_cur != cur:
            chosen = any(k in sources and not own(k) for k in _MONEY_FIELDS) or any(_f(l.get("exworks_usd")) for l in others)
            if chosen and has_money:
                raise HTTPException(409, (
                    f"{name} is in {new_cur} but this job is in {cur}. Nothing was added. Enter its lines by hand in "
                    f"{cur}, open a separate job for it, or change the job's currency first and check every amount "
                    "and the exchange rate already on it."))
            if chosen:
                conflicts.append({"field": "currency", "current": cur, "document": new_cur, "kept": True})
                del fields["currency"]

        rows = [_new_line(ln["values"], {k: doc for k in ln["found"]}) for ln in lines]
        sheet["lines"] = others + rows
        _renumber(sheet["lines"])
        record = _stamp(doc)
        for k, v in fields.items():
            current, src = sheet.get(k), sources.get(k) or {}
            manual = src.get("source") == "manual"
            # A reread only corrects what the same file gave before.
            keep = manual or bool(earlier and src and not own(k))
            if src and not own(k) and current not in (None, "") and str(current) != str(v):
                conflicts.append({"field": k, "current": current, "document": v, "kept": keep})
            if keep and current not in (None, ""):
                continue  # even when they agree, it stays the person's value
            sheet[k] = v
            sources[k] = _stamp(chosen_by) if k == "currency" and chosen_by else record
        # The invoice number only stands in for a job reference nobody gave.
        if not str(sheet.get("reference") or "").strip() and header.get("invoice_no"):
            sheet["reference"] = header["invoice_no"]
            sources["reference"] = record
        sheet["documents"] = [d for d in sheet["documents"] if d["sha256"] != sha256] + [{
            "sha256": sha256, "name": name, "at": record["at"], "line_ids": [r["id"] for r in rows],
            "report": report(conflicts, len(others))}]
        return recompute(sheet)

    sheet = sheets_repo.update(sheet_id, _mutate)
    return sheet, result["standing"]


def add_line(sheet_id: str, payload: Dict[str, Any] | None = None,
             sources: Optional[Dict[str, Dict[str, Any]]] = None) -> Optional[Dict[str, Any]]:
    """Append a line. `sources` maps field -> provenance for the fields the
    caller can vouch for (extraction passes only what the document carried)."""
    from ..repository import sheets_repo

    def _mutate(sheet: Dict[str, Any]) -> Dict[str, Any]:
        assert_editable(sheet)
        sheet["lines"].append(_new_line(payload, sources))
        _renumber(sheet["lines"])
        recompute(sheet)
        return sheet

    return sheets_repo.update(sheet_id, _mutate)


# Lines are changed by id only: numbers shift when a line is deleted.
def update_line(sheet_id: str, line_id: str, patch: Dict[str, Any],
                source: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    from ..repository import sheets_repo
    record = _stamp(source)

    class _NoLine(Exception):
        pass

    def _mutate(sheet: Dict[str, Any]) -> Dict[str, Any]:
        assert_editable(sheet)
        line = next((l for l in sheet["lines"] if l["id"] == line_id), None)
        if not line:
            raise _NoLine
        if "duty_pct" not in patch and patch.get("hs_code", line.get("hs_code")) != line.get("hs_code"):
            # The rate on the line was chosen for the old code.
            (line.get("field_sources") or {}).pop("duty_pct", None)
        for k, v in patch.items():
            if k in line and k not in _LINE_SERVER_OWNED:
                line[k] = v
                if record:
                    line.setdefault("field_sources", {})[k] = record
        recompute(sheet)
        return sheet

    try:
        return sheets_repo.update(sheet_id, _mutate)
    except _NoLine:
        return None


def delete_line(sheet_id: str, line_id: str) -> Optional[Dict[str, Any]]:
    from ..repository import sheets_repo

    def _mutate(sheet: Dict[str, Any]) -> Dict[str, Any]:
        assert_editable(sheet)
        sheet["lines"] = [l for l in sheet["lines"] if l["id"] != line_id]
        _renumber(sheet["lines"])
        recompute(sheet)
        return sheet

    return sheets_repo.update(sheet_id, _mutate)


def delete_sheet(sheet_id: str) -> bool:
    from ..repository import sheets_repo
    return sheets_repo.delete(sheet_id, check=assert_editable)


# ── adapters to existing generators ──────────────────────────────────────────
def to_worksheet_dict(sheet: Dict[str, Any]) -> Dict[str, Any]:
    """Shape the sheet header into the worksheet dict calculate_from_dict expects."""
    t = sheet.get("totals", {})
    return {
        "invoice_value_foreign": t.get("exworks_usd", 0),
        "freight_foreign": t.get("freight_usd", 0),
        "insurance_foreign": _f(sheet.get("insurance_usd")),
        "exchange_rate": _f(sheet.get("exchange_rate"), 1.0),
        "customs_user_fee": _f(sheet.get("customs_user_fee"), 80.0),
    }


# 9898 consolidated returning-resident effects codes (ACE national tariff)
HS_HOUSEHOLD_EFFECTS = "9898.03.00.201"   # Used Household Effects
HS_PERSONAL_EFFECTS  = "9898.02.00.000"   # Used Personal Effects


def rollup_active(sheet: Dict[str, Any]) -> bool:
    """The 9898 effects rollup applies only to relieved (returning-resident)
    entries with the rollup switched on. Every other entry keeps its itemised
    lines and real HS codes in the XML (approved 2026-10-10)."""
    return bool(sheet.get("rollup_9898")) and sheet.get("entry_mode") == "relieved"


def _rollup_groups(sheet: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    groups: Dict[str, List[Dict[str, Any]]] = {"household": [], "personal": []}
    for ln in sheet.get("lines", []):
        g = ln.get("effects_group", "household")
        groups.get(g, groups["household"]).append(ln)
    return groups


def rollup_cpc_conflicts(sheet: Dict[str, Any]) -> List[str]:
    """A rolled 9898 line takes the CPC chosen on its source lines, so every
    source line in a group must carry the same CPC. Returns one message per
    group whose lines disagree (only when the rollup is on)."""
    if not rollup_active(sheet):
        return []
    out: List[str] = []
    for key, rows in _rollup_groups(sheet).items():
        cpcs = sorted({str(r.get("cpc") or "").strip() for r in rows} - {""})
        if len(cpcs) > 1:
            lines = ", ".join(str(r.get("line_no")) for r in rows)
            out.append(f"{key} effects lines ({lines}) have different CPCs ({' / '.join(cpcs)}); "
                       f"they roll into one 9898 line, so choose one CPC for all of them")
    return out


def _rollup_9898(sheet: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    Consolidate itemized lines into the two ACE 9898 effects lines for the XML.
    Grid stays itemized; only the XML payload is rolled up. Groups by each
    line's effects_group (household|personal).
    """
    groups = _rollup_groups(sheet)

    rolled: List[Dict[str, Any]] = []
    spec = [
        ("household", HS_HOUSEHOLD_EFFECTS, "USED HOUSEHOLD EFFECTS"),
        ("personal", HS_PERSONAL_EFFECTS, "USED PERSONAL EFFECTS"),
    ]
    for key, hs, desc in spec:
        rows = groups[key]
        if not rows:
            continue
        # The CPC chosen on the source lines (approved; one per group, enforced
        # by rollup_cpc_conflicts before XML is generated).
        cpc = next((str(r.get("cpc") or "").strip() for r in rows if str(r.get("cpc") or "").strip()), "")
        rolled.append({
            "cpc": cpc,
            "additionalCpc": "000",
            "extendedCustomsProcedure": int(_f(cpc, 0)),
            "nationalCustomsProcedure": 0,
            "hsCode": hs,
            "description": desc,
            # builder reads itemValue (CIF foreign) + itemValueLocal (CIF national)
            "itemValue": round(sum(_f(r.get("cif_usd")) for r in rows), 2),
            "itemValueLocal": round(sum(_f(r.get("cif_ttd")) for r in rows), 2),
            "currency": sheet.get("currency", "USD"),
            "exchangeRate": _f(sheet.get("exchange_rate"), 1.0),
            "dutyRate": 0,
            "vatRate": 0,
            "duty": round(sum(_f(r.get("duty")) for r in rows), 2),
            "vat": round(sum(_f(r.get("vat")) for r in rows), 2),
            "countryOfOrigin": rows[0].get("country_of_origin") or "",
            "natureOfTransaction": sheet.get("nature_of_transaction", "1"),
            "packageCount": sum(int(_f(r.get("package_count"), 1)) for r in rows),
            "packageType": rows[0].get("package_type", "PK"),
            "packageTypeName": rows[0].get("package_type_name", "Package"),
            "marks1": rows[0].get("marks1", "AS ADDRESSED"),
            "marks2": rows[0].get("marks2", ""),
            "grossKg": round(sum(_f(r.get("gross_kg")) for r in rows), 3),
            "netKg": round(sum(_f(r.get("net_kg")) for r in rows), 3),
            "qty": round(sum(_f(r.get("supplementary_qty")) for r in rows), 3),
            "unitCode": rows[0].get("supplementary_unit", "NMB"),
            "nationalCustomsProcedure": rows[0].get("national_customs_procedure", "000"),
            "quotaCode": rows[0].get("quota_code", "NEW"),
            "rateOfAdjustment": rows[0].get("rate_of_adjustment", 1),
            "relieved": all(r.get("relieved") for r in rows),
        })
    return rolled


def hs_code_ok(code: Any) -> bool:
    """An HS code the declaration builder will emit: at least 8 digits. The
    builder silently drops a line whose code has no digits, which would leave
    goods (and their value) out of the XML while the invoice total stays."""
    return sum(ch.isdigit() for ch in str(code or "")) >= 8


def missing_line_codes(sheet: Dict[str, Any]) -> List[str]:
    """Lines that cannot go into XML: CPC or country of origin not chosen, or
    (itemised entries) no valid HS code. Rolled 9898 lines take the 9898 code."""
    out: List[str] = []
    itemised = not rollup_active(sheet)
    for ln in sheet.get("lines", []):
        gaps = [label for key, label in (("cpc", "CPC"), ("country_of_origin", "country of origin"))
                if not str(ln.get(key) or "").strip()]
        parts = [f"{' and '.join(gaps)} not chosen"] if gaps else []
        if itemised and not hs_code_ok(ln.get("hs_code")):
            parts.append("no valid HS code (8+ digits)")
        if parts:
            out.append(f"Line {ln.get('line_no')}: {'; '.join(parts)}")
    return out


def tariff_flags(sheet: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Lines whose duty rate the local tariff doesn't back up.

    `chosen` is False when nobody ever set the rate, so the line carries the
    blank line's 0%. Rolled-up 9898 entries don't use the line's own code.
    """
    out: List[Dict[str, Any]] = []
    if rollup_active(sheet):
        return out
    for ln in sheet.get("lines", []):
        chk = tariff_service.check_rate(ln.get("hs_code"), ln.get("duty_pct"))
        if chk["status"] in ("none", "match"):
            continue
        used, code = f"{_f(ln.get('duty_pct')):g}%", ln.get("hs_code")
        chosen = "duty_pct" in (ln.get("field_sources") or {})
        why = {
            "unknown": f"HS code {code} is not in the local tariff, so its rate can't be checked",
            "unconfirmed": f"the tariff's own entry for {code} ({chk['tariff_pct'] or 0:g}%) is not confirmed",
            "mismatch": f"{chk['source']} has {chk['tariff_pct'] or 0:g}% for {code}",
        }[chk["status"]]
        out.append({
            "line_no": ln.get("line_no"), "chosen": chosen,
            "message": f"Line {ln.get('line_no')}: duty is {used}"
                       f"{'' if chosen else ', which nobody chose'}; {why}.",
        })
    return out


def preflight_warnings(sheet: Dict[str, Any]) -> List[str]:
    """
    Soft checks run before XML export. These do NOT block generation (the schema
    validator does that) but flag values that produce a technically-valid yet
    substantively wrong SAD — the dangerous case. The route surfaces these to the
    broker so a 0 kg / 0-rate / US-defaulted declaration isn't filed by accident.
    """
    w: List[str] = []
    if _f(sheet.get("exchange_rate")) <= 0:
        w.append("Exchange rate is 0 — every TTD value (CIF, duty, VAT) will be 0.")
    if _f(sheet.get("gross_weight")) <= 0:
        w.append("Gross weight is 0 kg — ASYCUDA expects a real shipment weight.")
    if int(_f(sheet.get("total_packages"))) <= 0:
        w.append("Total packages is 0 — set the package count for the consignment.")
    if not (sheet.get("consignee_tin") or "").strip():
        w.append("Consignee TIN/code is empty — required for import declarations.")
    if not (sheet.get("consignor") or "").strip():
        w.append("Consignor (supplier/exporter) name is empty.")
    if not (sheet.get("invoice_no") or "").strip():
        w.append("Invoice number is empty — supplier document XML will use 0.")
    if not (sheet.get("invoice_date") or "").strip():
        w.append("Invoice date is empty — supplier document date will be blank.")
    if not (sheet.get("bl_date") or "").strip():
        w.append("B/L or AWB date is empty — ASYCUDA comments will not match the transport document.")
    if not (sheet.get("rotation_no") or "").strip():
        w.append("Rotation or manifest number is empty — confirm manifest linkage before filing.")
    if not (sheet.get("export_country_code") or "").strip():
        w.append("Export country is empty — XML may default to United States.")
    if not (sheet.get("trading_country") or "").strip():
        w.append("Trading country is empty — XML may default to United States.")
    if not (sheet.get("mode_of_transport") or ""):
        w.append("Mode of transport is empty — set sea/air/road before XML export.")
    lines = sheet.get("lines", [])
    if not lines:
        w.append("No line items — at least one is required.")
    for ln in lines:
        coo = (ln.get("country_of_origin") or "").strip().upper()
        cpc = str(ln.get("cpc") or "").strip()
        chosen = ln.get("field_sources") or {}
        if not coo:
            w.append(f"Line {ln.get('line_no')}: country of origin is blank — choose it.")
        elif "country_of_origin" not in chosen:
            w.append(f"Line {ln.get('line_no')}: country of origin '{coo}' was never "
                     f"confirmed by a document or a person — check it isn't an old default.")
        if not cpc:
            w.append(f"Line {ln.get('line_no')}: CPC is blank — choose it.")
        elif "cpc" not in chosen:
            w.append(f"Line {ln.get('line_no')}: CPC {cpc} was never chosen by a person "
                     f"— confirm it before filing.")
        if not (ln.get("hs_code") or "").strip():
            w.append(f"Line {ln.get('line_no')}: HS code is blank.")
        if _f(ln.get("gross_kg")) <= 0:
            w.append(f"Line {ln.get('line_no')}: gross weight is 0 kg.")
        if _f(ln.get("net_kg")) <= 0:
            w.append(f"Line {ln.get('line_no')}: net weight is 0 kg.")
    w.extend(f["message"] for f in tariff_flags(sheet))
    return w


def to_decl_inputs(sheet: Dict[str, Any]) -> Dict[str, Any]:
    """
    Build the (header, worksheet, items, containers) tuple-shaped dict that
    declaration_service.build_complete_declaration expects.

    For a relieved entry with rollup_9898 on (rollup_active), items are
    consolidated into the two ACE 9898 effects lines; otherwise every grid
    line is emitted individually.
    """
    t = sheet.get("totals", {})
    nature = sheet.get("nature_of_transaction", "1")
    header = {
        # builder reads consigneeName / consignorName / vesselName / blAwbNumber
        "consigneeName": sheet.get("consignee"),
        "consigneeCode": sheet.get("consignee_tin"),
        "consigneeAddress": sheet.get("consignee_address", ""),
        "consignorName": sheet.get("consignor"),
        "consignorAddress": sheet.get("consignor_address", ""),
        "declarantTIN": sheet.get("declarant_tin") or sheet.get("consignee_tin"),
        "declarantName": sheet.get("declarant_name", ""),
        "declarantAddress": sheet.get("declarant_address", ""),
        "vesselName": sheet.get("vessel"),
        "blAwbNumber": sheet.get("bl_number"),
        "blAwbDate": sheet.get("bl_date", ""),
        "rotationNumber": sheet.get("rotation_no"),
        "invoiceNumber": sheet.get("invoice_no"),
        "invoiceDate": sheet.get("invoice_date"),
        "currency": sheet.get("currency", "USD"),
        "modeOfTransport": sheet.get("mode_of_transport", 1),
        "exportCountryCode": sheet.get("export_country_code", "US"),
        "exportCountryName": sheet.get("export_country_name", "United States"),
        "tradingCountry": sheet.get("trading_country", "US"),
        "countryFirstDestination": sheet.get("country_first_destination", "US"),
        "countryOfOriginName": sheet.get("country_of_origin_name", "United States"),
        "bankCode": sheet.get("bank_code", 1),
        "modeOfPayment": sheet.get("mode_of_payment", "CASH"),
        "termsCode": sheet.get("terms_code", 99),
        "termsDescription": sheet.get("terms_description", "Basic"),
        "port": sheet.get("port"),
        "arrivalDate": sheet.get("arrival_date"),
        "etaDate": sheet.get("arrival_date"),
        "term": sheet.get("incoterm"),
        "customsRegime": sheet.get("customs_regime", "C4"),
        "natureOfTransaction": nature,
        "totalPackages": sheet.get("total_packages", 0),
        "grossWeight": sheet.get("gross_weight", 0),
        "reference": sheet.get("reference"),
    }
    exworks = _f(t.get("exworks_usd"))
    worksheet = {
        "invoice_value_foreign": exworks,
        # Same build-up as _factor, so the XML's total CIF equals its items' CIF.
        "fob_foreign": exworks + _f(sheet.get("inland_usd")) + exworks * _f(sheet.get("uplift_pct")) / 100,
        "other_foreign": _f(sheet.get("other_usd")),
        "freight_foreign": _f(sheet.get("freight_usd")),
        "insurance_foreign": _f(sheet.get("insurance_usd")),
        "exchange_rate": _f(sheet.get("exchange_rate"), 1.0),
        "grossWeight": _f(sheet.get("gross_weight")),
    }

    if rollup_active(sheet):
        items = _rollup_9898(sheet)
    else:
        conc = sheet.get("concession", {}) or {}
        c84_no = conc.get("declaration_no", "")
        items = []
        for ln in sheet.get("lines", []):
            item = {
                "cpc": ln.get("cpc"),
                # CPC is required per line (missing_line_codes gates XML), so no fallback.
                "extendedCustomsProcedure": int(_f(ln.get("cpc"), 0)),
                "nationalCustomsProcedure": 0,
                "hsCode": ln.get("hs_code"),
                "description": ln.get("description"),
                # builder reads itemValue (CIF foreign) + itemValueLocal (CIF national)
                "itemValue": ln.get("cif_usd"),
                "itemValueLocal": ln.get("cif_ttd"),
                "currency": sheet.get("currency", "USD"),
                "exchangeRate": _f(sheet.get("exchange_rate"), 1.0),
                "dutyRate": ln.get("duty_pct"),
                "vatRate": ln.get("vat_pct"),
                # duty/vat reflect PAYABLE amounts after any C84 concession.
                "duty": ln.get("duty"),
                "vat": ln.get("vat"),
                "natureOfTransaction": nature,
                "countryOfOrigin": ln.get("country_of_origin"),
                "grossKg": ln.get("gross_kg"),
                "netKg": ln.get("net_kg"),
                "qty": ln.get("supplementary_qty"),
                "unitCode": ln.get("supplementary_unit"),
                "packageCount": ln.get("package_count"),
                "packageType": ln.get("package_type"),
                "packageTypeName": ln.get("package_type_name"),
                "marks1": ln.get("marks1"),
                "marks2": ln.get("marks2"),
                "licenceNo": ln.get("licence_no"),
                "nationalCustomsProcedure": ln.get("national_customs_procedure"),
                "quotaCode": ln.get("quota_code"),
                "rateOfAdjustment": ln.get("rate_of_adjustment"),
            }
            # When a concession is claimed on the line, attach the C84 linkage so
            # the SAD references the supporting concession document, and surface
            # the relieved amount for downstream consumers.
            if ln.get("concession_code"):
                item["concessionCode"] = ln.get("concession_code")
                item["reliefTotal"] = _f(ln.get("relief_total"))
                if c84_no:
                    item["c84Reference"] = c84_no
            items.append(item)
    return {"header": header, "worksheet": worksheet, "items": items, "containers": []}


def sheet_events() -> List[Dict[str, Any]]:
    """
    Flatten all sheets into activity-log events, shaped like the declarations
    /log feed so the Log page can merge them. One 'created' event per sheet,
    plus one event per status_history entry.
    """
    events: List[Dict[str, Any]] = []
    for s in _load():
        ref = s.get("reference") or s.get("id", "")[:12] or "—"
        consignee = s.get("consignee", "")
        sid = s.get("id", "")
        if s.get("created_at"):
            events.append({
                "event": "created", "declaration_id": sid, "reference": ref,
                "consignee": consignee, "source": "SHEET", "confidence": None,
                "timestamp": s["created_at"], "actor": "ops", "notes": "Sheet created",
            })
        for h in s.get("status_history", []):
            note = h.get("notes", "")
            if h.get("to") == "receipted" and s.get("receipt_number"):
                note = f"Receipt #{s['receipt_number']}"
            events.append({
                "event": h.get("to"), "declaration_id": sid, "reference": ref,
                "consignee": consignee, "source": "SHEET", "confidence": None,
                "timestamp": h.get("at", ""), "actor": h.get("actor", "broker"),
                "notes": note,
            })
    return events

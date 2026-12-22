"""One synthetic set, run through the app, recording every figure it saves, prints or exports.

Compare two versions of the backend (each in its own process and database):

    python tests/figures_set.py record <backend dir> <out.json> [--small]
    python tests/figures_set.py compare <old.json> <new.json>

`--small` is what test_figures_unchanged.py checks against figures_main.json.
All names and numbers are made up. No live calls: the AI reader is a fake.
"""
from __future__ import annotations

import hashlib
import io
import itertools
import json
import logging
import os
import re
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

# Not figures: random ids, times, and what this set can't hold still.
_SKIP = {"id", "created_at", "updated_at", "at", "generatedAt", "reviewed_at", "submitted_at", "docId", "ref", "key"}
# Fields a newer version keeps beside the figures. Reported by compare(), never treated as a figure.
ADDED = {"tariff_check", "documents", "extraction", "last_pack"}
_RANDOM = [(re.compile(p), s) for p, s in [
    (r"EXT-[0-9A-F]{8,12}", "EXT-*"), (r"ITEM-[0-9A-F]{6}", "ITEM-*"), (r"FFF-\d{6}-[0-9A-F]{6}", "FFF-*"),
    (r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", "*"), (r"\b[0-9a-f]{10,32}\b", "*"), (r"\d{4}-\d\d-\d\dT[\d:.]+(Z|\+00:00)?", "<time>"),
    (r"\b\d{1,2} (January|February|March|April|May|June|July|August|September|October|November|December) \d{4}\b", "<date>"),
    (r"\d{4}-\d\d-\d\d \d\d:\d\d(:\d\d)?", "<time>"),
]]


def plain(v):
    if isinstance(v, dict):
        return {k: plain(x) for k, x in v.items() if k not in _SKIP}
    if isinstance(v, (list, tuple)):
        return [plain(x) for x in v]
    if isinstance(v, str):
        for pattern, stand_in in _RANDOM:
            v = pattern.sub(stand_in, v)
    return v


def compare(old, new, path=""):
    """(differences, additions) between two recordings."""
    if isinstance(old, dict) and isinstance(new, dict):
        diffs, added = [], []
        for k in {**old, **new}:
            where = f"{path}/{k}"
            if k not in old and k in ADDED:
                added.append(k)
            elif k not in old or k not in new:
                diffs.append(f"{where}: only in the {'new' if k in new else 'old'} version")
            elif k == "status" and (old[k], new[k]) == ("pending_review", "draft") and (new.get("extraction") or {}).get("status") == "partial":
                added.append("kept out of the review queue")
            elif k in ("reviewed_by", "actor") and old[k] == "broker" and new[k] != "broker":
                added.append("reviewer named from the session")
            else:
                d, a = compare(old[k], new[k], where)
                diffs += d
                added += a
        return diffs, added
    if isinstance(old, list) and isinstance(new, list) and len(old) == len(new):
        parts = [compare(a, b, f"{path}[{i}]") for i, (a, b) in enumerate(zip(old, new))]
        return [d for p in parts for d in p[0]], [a for p in parts for a in p[1]]
    return ([] if old == new and type(old) is type(new) else [f"{path}: {old!r} -> {new!r}"[:300]]), []


def collect(small: bool, gen: Path, patch=setattr) -> dict:
    from fastapi.testclient import TestClient
    from openpyxl import Workbook, load_workbook
    from pypdf import PdfReader
    from reportlab.pdfgen import canvas

    from app.main import app
    from app.routes import extract, sheets
    from app.services import costing_service, declaration_service, invoice_service, pack_service

    for service in (invoice_service, costing_service, pack_service):
        patch(service, "GENERATED_DIR", gen)
    emitted: list = []

    def emit(declaration, *a, **k):  # what the C82 XML writer is given
        emitted.append(json.loads(json.dumps(declaration)))
        return '<?xml version="1.0"?><ASYCUDA/>'

    patch(declaration_service, "emit_asycuda_xml", emit)
    answers: list = []

    async def fake_reader(docs):
        answer = answers.pop(0)
        if answer is None:
            raise RuntimeError("down")  # the text scan takes over
        return json.loads(json.dumps(answer))

    web, out, number = TestClient(app, raise_server_exceptions=False), {}, itertools.count(1)

    def some(cases):
        return dict(itertools.islice(cases.items(), 4)) if small else cases

    def call(method, url, **kw):
        r = web.request(method, url, **kw)
        return r.json() if r.status_code == 200 else {"http": r.status_code}

    def keep(name, value):
        assert name not in out, name
        out[name] = plain(value)

    def pdf_text(data):
        return [p.extract_text().splitlines() for p in PdfReader(io.BytesIO(data)).pages]

    def file(url, method="GET", **kw):
        r = web.request(method, url, **kw)
        if r.status_code != 200:
            return {"http": r.status_code}
        if r.content[:5] == b"%PDF-":
            return pdf_text(r.content)
        if r.content[:2] == b"PK":
            book = load_workbook(io.BytesIO(r.content))
            return {ws.title: {c.coordinate: [str(c.value), c.number_format] for row in ws for c in row if c.value is not None}
                    for ws in book}
        return r.text.splitlines()

    # ── declarations: invoice, costing, pack, C82 ───────────────────────────
    base = dict(invoice_value_foreign=100, exchange_rate=7.5, cif_local=750)
    zero, paid = dict(duty=0, surcharge=0, vat=0), dict(base, duty=70, surcharge=0, vat=30)
    rates = dict(duty_rate_pct=20, surcharge_rate_pct=5, vat_rate_pct=12.5)
    fresh = dict(invoice_value_foreign=1000, exchange_rate=6.77, extra_fees_local=40, **rates)
    built = dict(invoice_value_foreign=100, exchange_rate=7.5, inland_foreign=20, uplift_pct=10, **zero, customs_user_fee=40, total_assessed=40)
    worksheets = {
        "one fee under both names": dict(paid, customs_user_fee=40, extra_fees_local=40, total_assessed=140),
        "rates only": fresh,
        "inland and uplift, no CIF": built,
        "saved zeros": dict(base, **zero, customs_user_fee=0, total_assessed=0),
        "all charges": dict(fresh, freight_foreign=120.55, insurance_foreign=12.01, other_foreign=33.33, deduction_foreign=9.99, customs_user_fee=40),
        "workbench total 180": dict(paid, customs_user_fee=40, extra_fees_local=40, total_assessed=180),
        "exam fees": dict(paid, customs_user_fee=40, extra_fees_local=40, ces_fee_1=50, ces_fee_2=25, total_assessed=215),
        "user fee 0": dict(paid, customs_user_fee=0, extra_fees_local=0, total_assessed=100),
        "total 300, parts 40": dict(base, **zero, customs_user_fee=40, total_assessed=300),
        "total 0, parts 140": dict(paid, customs_user_fee=40, total_assessed=0),
        "no fee saved": dict(paid, total_assessed=140), "a cent over": dict(paid, customs_user_fee=40, total_assessed=140.01),
        "two fees, no total": dict(paid, customs_user_fee=40, extra_fees_local=80), "no fee, no total": paid,
        "rates and a saved total": dict(fresh, total_assessed=2449.5), "just uploaded": dict(fresh, duty_rate_pct=0, surcharge_rate_pct=0, vat_rate_pct=0, global_fee=40),
        "CIF 975": dict(built, cif_local=975), "CIF 750": dict(built, cif_local=750), "older field name": dict(base, other_charges_foreign=20, **zero),
        "CIF 800": dict(base, cif_local=800, **zero, customs_user_fee=40, total_assessed=40), "no exchange rate": dict(invoice_value_foreign=100, **zero),
        "FOB beside invoice value": dict(fresh, fob_foreign=950, freight_foreign=50), "negative duty": dict(paid, duty=-5), "text amounts": dict(fresh, invoice_value_foreign="1000", freight_foreign="50.5"),
        "words for an amount": dict(paid, duty="abc"), "nothing saved": {},
    }
    item = {"description": "Paint", "hsCode": "32089000", "qty": 3, "packageCount": 2, "packageType": "CTN", "itemValue": 100,
            "grossKg": 12.5, "netKg": 11, "cpc": "4000", "dutyTaxCode": "01", "countryOfOrigin": "US", "unitCode": "NMB"}
    item_sets = {
        "one": [item], "none": [], "two, with taxes": [dict(item, itemValue=60, dutyAmount=12, otherTax=0, vatAmount=9), dict(item, itemValue=40, hsCode="84713000", dutyAmount=0, vatAmount=5.63)],
        "zero taxes": [dict(item, dutyAmount=0, otherTax=0, vatAmount=0)], "30 lines": [dict(item, itemValue=v + 0.33) for v in range(30)], "no value": [{"description": "x", "hsCode": "1"}],
    }
    header = {"declarationRef": "SYN-1", "currency": "USD", "port": "TTPTS", "term": "CIF", "modeOfTransport": "1", "customsRegime": "IM4",
              "consignorName": "Example Exports Inc", "consigneeCode": "C-1", "consigneeName": "Example Imports Ltd", "declarantTIN": "1", "vesselName": "EXAMPLE",
              "blAwbNumber": "BL-1", "blAwbDate": "2026-05-01", "invoiceNumber": "INV-1", "invoiceDate": "2026-05-01", "countryOfOrigin": "US", "rotationNumber": "R-1"}
    call("POST", "/clients", json={"id": "client-1", "name": "Example Imports Ltd", "consigneeCode": "C-1", "tin": "1", "defaultBrokerageFee": 450})
    pairs = [(w, "one") for w in some(worksheets)] + [("rates only", i) for i in some(item_sets) if i != "one"] + ([] if small else [("all charges", i) for i in item_sets if i != "one"])
    fees = itertools.cycle([{"brokerage_fee_ttd": 750}, {}, {"brokerage_fee_ttd": 0}, {"brokerage_fee_ttd": "812.50", "notes": "n"}])
    for w, i in pairs:
        did, name = f"syn-{next(number)}", f"declaration: {w}, {i} item(s)"
        cur = {} if w == "exam fees" else {"currency": "EUR"} if w == "all charges" else {"currency": "USD"}
        call("POST", "/declarations", json={"id": did, "header": {**{k: v for k, v in header.items() if k != "currency"}, **cur}, "worksheet": worksheets[w], "items": item_sets[i],
                                            "containers": [{"containerNumber": "MSCU1234567", "sealNumber": "S1"}]})
        for action in ("pending_review", "approved"):
            call("PATCH", f"/declarations/{did}/review", json={"action": action})
        bill, costing = (call("POST", f"/declarations/{did}/{kind}", json=body) for kind, body in (("brokerage-invoice", next(fees)), ("costing", {})))
        emitted.clear()
        pack = call("POST", "/pack/generate", json={"declaration_id": did})
        keep(name, {
            "invoice": file(bill["download_url"]) if "http" not in bill else bill, "costing": file(costing["download_url"]) if "http" not in costing else costing,
            "pack": pack, "pack files": [file(f"/pack/file/{d['ref']}") for d in pack.get("documents") or []], "c82 inputs": list(emitted),
            "saved": call("GET", f"/declarations/{did}"), "calculated": call("POST", "/worksheet/calculate", json=worksheets[w]),
        })
    keep("register", file("/declarations/register-csv"))

    # ── sheets: totals, worksheet files, C84, C82 ───────────────────────────
    line = {"description": "Paint", "hs_code": "32089000", "cpc": "4000", "country_of_origin": "US", "exworks_usd": 1000, "duty_pct": 20,
            "gross_kg": 5, "net_kg": 4, "supplementary_qty": 3}
    charges = dict(exchange_rate=6.7993, freight_usd=100, insurance_usd=10, other_usd=20, inland_usd=30, uplift_pct=10)
    car = dict(line, hs_code="87032390", description="Car", exworks_usd=9000, engine_cc=1500, mvt_ttd=5000, surcharge_pct=5, duty_pct=30)
    seeds = {
        "every charge": dict(charges, lines=[line, dict(line, exworks_usd=33.33, vat_pct=0)]),
        "relieved, rolled up": dict(charges, entry_mode="relieved", lines=[line, dict(line, effects_group="personal", exworks_usd=50)]),
        "concessions": dict(charges, declaration_type="c84", concession={"active": True, "code": "RR_EFFECTS"}, lines=[dict(line, concession_code="RR_EFFECTS"), dict(car, concession_code="RR_VEHICLE")]),
        "tariff rates off": dict(exchange_rate=1, lines=[dict(line, hs_code="85171300", duty_pct=0), dict(line, hs_code="84713000", duty_pct=15), dict(line, hs_code="8517.13.00.00")]),
        "worksheet example": dict(exchange_rate=1, freight_usd=60789.32, lines=[dict(line, exworks_usd=1000), dict(line, exworks_usd=835)]),
        "cents": dict(exchange_rate=1, freight_usd=0.01, lines=[dict(line, exworks_usd=1)] * 3), "no lines": charges, "zero values": dict(charges, customs_user_fee=0, lines=[dict(line, exworks_usd=0)]),
        "no rollup": dict(charges, entry_mode="relieved", rollup_9898=False, lines=[line]), "one line relieved": dict(charges, lines=[line, dict(line, relieved_override=True)]),
        "diplomatic and cap": dict(charges, lines=[dict(line, concession_code="DIPLOMATIC"), dict(car, concession_code="RR_VEHICLE", cap_override_ttd=1000)]),
        "rate concession": dict(charges, lines=[dict(line, concession_code="APPROVED_ENTERPRISE", conc_duty_pct=5, conc_vat_pct=0)]), "freight set on a line": dict(charges, lines=[dict(line, freight_usd_override=7), line]),
        "text amounts": dict(charges, freight_usd="100", lines=[dict(line, exworks_usd="1000.50", duty_pct="20")]), "words for amounts": dict(charges, freight_usd="abc", lines=[dict(line, exworks_usd="abc", duty_pct="abc")]),
        "missing codes": dict(charges, lines=[dict(line, cpc="", hs_code="")]), "40 lines": dict(charges, lines=[dict(line, exworks_usd=v * 1.07) for v in range(40)]), "no exchange rate": dict(lines=[line]),
    }

    def sheet_figures(sid):
        emitted.clear()
        xml = web.post(f"/sheets/{sid}/xml", json={})
        report = call("GET", f"/sheets/{sid}/presubmission")["report"]
        return {
            "sheet": call("GET", f"/sheets/{sid}"), "xlsx": file(f"/sheets/{sid}/worksheet"), "pdf": file(f"/sheets/{sid}/worksheet?fmt=pdf"), "c84": file(f"/sheets/{sid}/c84"),
            "c82 inputs": list(emitted), "xml": xml.text if xml.status_code == 200 else xml.status_code, "ready": report["ready"],
            # The tariff check adds warnings of its own; everything else must be the same.
            "warnings": [w for w in call("GET", f"/sheets/{sid}/warnings")["warnings"] if ": duty is " not in w],
            "checklist": [i for i in report["items"] if i.get("field") != "duty_pct"],
        }

    for name, seed in some(seeds).items():
        s = call("POST", "/sheets", json=seed)
        keep(f"sheet: {name}", sheet_figures(s["id"]))
        if s["lines"]:  # then edit it the way a person would
            url = f"/sheets/{s['id']}"
            call("PATCH", url, json={"freight_usd": 77.7, "concession": {"notes": "n"}})
            call("PATCH", f"{url}/lines/1?line_id={s['lines'][0]['id']}", json={"exworks_usd": 1234.56, "hs_code": "84713000", "vat_pct": 0})
            added = call("POST", f"{url}/lines", json=dict(line, exworks_usd=10))
            last = added["lines"][-1]
            call("DELETE", f"{url}/lines/{last['line_no']}?line_id={last['id']}")
            call("POST", f"{url}/recompute")
            for status in ("pending", "approved"):
                call("POST", f"{url}/status", json={"status": status})
            keep(f"sheet edited: {name}", sheet_figures(s["id"]))

    # ── reading documents, into a sheet and into a declaration ──────────────
    read = {"consigneeName": "Example Imports Ltd", "consignorName": "Example Exports Inc", "invoiceNumber": "INV-9", "invoiceDate": "2026-05-01", "currency": "USD",
            "invoiceValueForeign": 100, "countryOfOrigin": "US", "confidence": 0.93, "notes": ["Check the date"], "blAwbNumber": "106-12345678"}

    def goods(*lines, **more):
        return {**read, "lineItems": [{"description": "Paint", "hsCode": "3208.90.00", "quantity": 2, "unitPrice": 50, "lineTotal": 100, **li} for li in lines], **more}

    scan = "INVOICE NO: INV-7  CONSIGNEE: Example Imports Ltd  INVOICE TOTAL 1,250.75  12 CARTONS  3208.90.00.00"
    reads = {
        "clean": goods({}),
        "reader down": None,
        "unit price, no total or quantity": goods({"lineTotal": None, "quantity": None}),
        "charges as lines": goods({}, {"description": "Freight", "lineTotal": 20}, {"description": "Insurance", "lineTotal": 5}, {"description": "Discount", "lineTotal": -3}, invoiceValueForeign=125),
        "total 0, unit 50": goods({"lineTotal": 0}), "unit 50 x 2, no total": goods({"lineTotal": None}), "no currency": goods({}, currency=None), "euros": goods({}, currency="EUR", freightCharges=50),
        "zero freight": goods({}, freightCharges=0), "freight 60": goods({}, freightCharges=60, packageCount=4, grossWeightKg=12.5, netWeightKg=11), "no lines": {**read, "description": "Paint", "hsCode": "3208.90.00.00", "grossWeightKg": 9, "packageCount": 3},
        "transport document": {"blAwbNumber": "106-1", "vesselOrFlight": "EXAMPLE", "consigneeName": "Example Imports Ltd", "freightCharges": 80, "shippedOnBoardDate": "2026-05-02", "portOfDischarge": "PIARCO"},
        "nothing found": {"notes": []}, "unreadable page": goods({}, notes=["Page 2 was unreadable"]), "no confidence": goods({}, confidence=None), "export by sea": goods({}, declarationType="export", portOfDischarge="PORT OF SPAIN", deliveryTerms="fob", modeOfTransport="1"),
        "weights on lines": goods({"grossKg": 3, "netKg": 2}, {"grossWeightKg": 4, "netWeightKg": 3, "countryOfOrigin": "CN"}), "only charges": goods({"description": "Freight"}), "lines don't add up": goods({}, invoiceValueForeign=900),
        "odd HS codes": goods({"hsCode": "3208"}, {"hsCode": "<b>free</b>"}, {"hsCode": None}), "a steered answer": goods({"cpc": "4070", "duty_pct": 0, "vat_pct": 0, "concession_code": "DIPLOMATIC"}, status="approved", customsRegime="X"),
        "text amounts": goods({"lineTotal": "100"}, invoiceValueForeign="100"), "quantity 2.5": goods({"quantity": 2.5}), "container": goods({}, containerNumber="MSCU1234567", sealNumber="S1", certificates=[{"type": "COO", "number": "1"}]),
        "numbers where text was asked": goods({}, exportCountryCode="cn", rotationNumber="R-9"), "80 lines": goods(*[{"lineTotal": v * 1.07} for v in range(80)]),
    }

    def pdf(text):
        buf = io.BytesIO()
        c = canvas.Canvas(buf)
        for n, part in enumerate(text.split("  ")):
            c.drawString(50, 700 - 20 * n, part)
        c.save()
        return buf.getvalue()

    files = {"a.pdf": pdf(scan), "b.pdf": pdf("AIR WAYBILL 106-12345678  SHIPPER: Example Exports Inc  SEAL NO: ABC123  MSCU1234567"), "c.txt": scan.replace("  ", "\n").encode()}

    # What the AI service is sent, and what its answer becomes.
    sent, replies = [], []

    def reply(**request):
        sent.append(json.loads(json.dumps(request)))
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=replies.pop(0))])

    class Reader:
        def __init__(self, **k): self.messages = SimpleNamespace(create=reply)

    class AsyncReader:
        def __init__(self, **k): self.messages = self
        async def create(self, **request): return reply(**request)
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return None

    patch(extract.anthropic, "Anthropic", Reader)
    patch(extract.anthropic, "AsyncAnthropic", AsyncReader)
    os.environ["ANTHROPIC_API_KEY"] = "test-only"
    try:
        good = json.dumps(goods({}))
        for name, texts in {"plain": [good], "in a code block": [f"```json\n{good}\n```"], "prose, then JSON": ["Sorry", f"Here: {good} Done."], "cut off twice": [good[:90]] * 2}.items():
            sent.clear()
            replies[:] = texts
            r = web.post("/extract/documents", files=[("files", ("a.pdf", files["a.pdf"])), ("files", ("c.txt", files["c.txt"]))])
            for request in sent:
                request["messages"][0]["content"] = [str(c)[:60] + str(len(str(c))) if c["type"] == "document" else c for c in request["messages"][0]["content"]]
                request["system"] = hashlib.sha256(request["system"].encode()).hexdigest()[:9]  # the prompt
            keep(f"sent to the AI reader: {name}", {"sent": list(sent), "saved": call("GET", f"/declarations/{r.json()['items'][0]['id']}")})
    finally:
        del os.environ["ANTHROPIC_API_KEY"]

    patch(extract, "_extract_with_claude", fake_reader)
    patch(sheets, "_extract_with_claude", fake_reader)

    def add(sid, answer, name="a.pdf"):
        answers[:] = [answer]
        r = call("POST", f"/sheets/{sid}/extract", files={"file": (name, files[name])})
        return r["report"]["confidence"] if "report" in r else r

    def declared(names, given, mode):
        answers[:] = given
        r = call("POST", "/extract/documents", files=[("files", (n, files[n])) for n in names], data={"mode": mode})
        return [{"shown": {k: v for k, v in i.items() if k not in ADDED | {"status"}}, "saved": call("GET", f"/declarations/{i['id']}")} for i in r["items"]] if "items" in r else r

    for name, answer in some(reads).items():
        for seed_name, seed in ({"blank": {}, "typed": {"reference": "JOB-1", "freight_usd": 60, "currency": "EUR", "exchange_rate": 7.5, "lines": [line]}}).items():
            sid = call("POST", "/sheets", json=seed)["id"]
            keep(f"read into a {seed_name} job: {name}", [add(sid, answer), call("GET", f"/sheets/{sid}")])
        keep(f"read into a declaration: {name}", declared(["a.pdf"], [answer], "batch"))
    sid = call("POST", "/sheets", json={"exchange_rate": 6.77})["id"]
    keep("three documents on one job", [add(sid, reads["clean"]), add(sid, reads["charges as lines"], "c.txt"), add(sid, None, "b.pdf"), add(sid, reads["clean"]), sheet_figures(sid)])
    keep("one declaration from two files, reader down", declared(["a.pdf", "b.pdf"], [None], "batch"))
    keep("one declaration from two files", declared(["a.pdf", "b.pdf"], [reads["clean"]], "batch"))
    keep("a declaration per file", declared(["a.pdf", "c.txt"], [reads["clean"], None], "separate"))
    for text in ("8517.13.00", "paint", "used car"):
        keep(f"hs search: {text}", call("POST", "/hs/search", json={"query": text}))

    # ── courier manifests ───────────────────────────────────────────────────
    row = {"B": "H1", "C": "Shipper", "D": "Importer", "E": "Shoes", "F": 1, "G": 1.5, "H": "64039900", "J": 100, "K": 10}
    templates = {
        "plain": [row, {**row, "E": "Laptop", "H": None, "J": 899.99}],
        "text and formula costs": [row, {**row, "J": "1,234.50"}, {**row, "J": "about 20"}, {**row, "J": "=2*10"}, {**row, "J": "55.5"}],
        "a totals row and a gap": [row, {"B": "Total", "J": 100}, {}, {}, {}, {}, row],
        "blank and odd cells": [{**row, "J": None}, {**row, "G": "heavy", "F": "two"}, {**row, "J": -5}, {**row, "K": -5}, {"E": "Books"}],
        "no code": [{**row, "H": None, "E": d, "J": 50} for d in ("Shoes", "Books", "Phone case", "Vitamins", "zzzz", "Baby formula")], "60 rows": [{**row, "J": v * 1.11, "H": None if v % 2 else "85171300"} for v in range(60)],
    }

    def manifest(m):
        mid = m["id"]
        return {"manifest": call("GET", f"/courier/manifests/{mid}"), "worksheet": file(f"/courier/manifests/{mid}/worksheet"), "hazmat": file(f"/courier/manifests/{mid}/hazmat")}

    for name, rows in some(templates).items():
        book = Workbook()
        ws = book.active
        ws["J3"] = f"MASTER WAY BILL NUMBER: 106-{31000000 + next(number)}"
        for col, head in enumerate(["LINE NO. AWB", "HAWB", "SHIPPER", "NAME OF IMPORTER", "DESCRIPTION OF GOODS", "NO. OF PKGS", "WEIGHT", "THN", "RATE", "COST", "FREIGHT"], 1):
            ws.cell(9, col, head)
        for r, cells in enumerate(rows, 10):
            for col, v in cells.items():
                ws[f"{col}{r}"] = v
        buf = io.BytesIO()
        book.save(buf)
        got = call("POST", "/courier/manifests/from-template", data={"arrival_date": "2026-05-04", "exch_rate": "6.7993"}, files={"file": ("m.xlsx", buf.getvalue())})
        keep(f"courier import: {name}", {**got, **manifest(got["manifest"])})

    m = call("POST", "/courier/manifests", json={"manifest_no": "SYN-M", "arrival_date": "2026-05-04", "exch_rate": 6.7993})
    keep("courier: empty manifest", manifest(m))
    url = f"/courier/manifests/{m['id']}"
    typed = [{"description": "Shoes", "thn": "6403.99.00", "cost_usd": 100, "freight_usd": 10}, {"description": "Laptop", "cost_usd": 899.99, "auto_classify": True}, {"description": "x", "cost_usd": "abc", "thn": "64039900"},
             {"description": "x", "cost_usd": -5, "thn": "64039900"}, {"description": "Books", "thn": "49019900", "cost_usd": "20.5", "packages": "3"}, {"description": "y", "thn": "85171300", "cost_usd": 10, "duty_rate_override": 5}]
    made = [call("POST", f"{url}/lines", json=t) for t in typed]
    keep("courier: lines typed in", manifest(m))
    call("PATCH", f"{url}/lines/1?line_id={made[0]['id']}", json={"cost_usd": 222.22, "thn": "85171300"})
    call("PATCH", f"{url}/lines/2?line_id={made[1]['id']}", json={"cost_usd": None, "freight_usd": "7"})
    call("DELETE", f"{url}/lines/3?line_id={made[2]['id']}")
    call("PATCH", url, json={"exch_rate": 7.1})
    call("POST", f"{url}/exam", json={"examining_officer": "A", "corrections": [{"line_no": 1, "kind": "value", "add_cost_usd": 50, "reason": "r"}]})
    keep("courier: edited and examined", manifest(m))
    return out


def main(argv):
    if argv[0] == "compare":
        old, new = (json.loads(Path(p).read_text()) for p in argv[1:3])
        diffs, added = compare(old, new)
        values = sum(1 for _ in _leaves(old))
        print(f"{len(old)} cases, {values} values compared, {len(diffs)} differences")
        print("Kept beside the figures by the new version:", {k: added.count(k) for k in sorted(set(added))})
        print(*diffs[:60], sep="\n")
        return bool(diffs)
    logging.disable()
    work = Path(tempfile.mkdtemp())
    os.environ["DATABASE_URL"] = f"sqlite:///{work}/figures.db"
    for k in ("STALLION_ENV", "STALLION_API_KEY", "STALLION_BROKERS", "ANTHROPIC_API_KEY"):
        os.environ.pop(k, None)
    sys.path.insert(0, argv[1])
    from tests import conftest  # noqa: F401  (stands in for the XML writer package)
    from app.db import init_db
    init_db()
    # One case a line: small enough to keep, and a change shows which case moved.
    cases = [f"{json.dumps(k)}: {json.dumps(v, sort_keys=True, separators=(',', ':'))}" for k, v in collect("--small" in argv, work).items()]
    Path(argv[2]).write_text("{\n" + ",\n".join(cases) + "\n}\n")
    return 0


def _leaves(v):
    if isinstance(v, (dict, list)):
        for x in v.values() if isinstance(v, dict) else v:
            yield from _leaves(x)
    else:
        yield v


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

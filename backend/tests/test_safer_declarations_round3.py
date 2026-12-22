"""Third council review of the safer-declarations work.

Two rules: a money figure is saved (or read) as a valid number or it is flagged,
and a confirmation covers one record and the figures shown, nothing else.
"""
import asyncio
import io

import pytest

from tests.test_remediation import _base_header, _base_item
from tests.test_safer_declarations import (  # noqa: F401  (fixtures)
    INVOICE, _import, _template, client, pdf, reader, upload,
)
from tests.test_safer_declarations_review import _with_cells, invoice, new_sheet

SAVED = {"invoice_value_foreign": 1000, "exchange_rate": 6.77, "cif_local": 6770, "duty": 1354, "surcharge": 0,
         "vat": 1015.5, "customs_user_fee": 40, "total_assessed": 2409.5}


def approved(client, did="decl-1", items=None, header=None, **ws):
    client.post("/declarations", json={
        "id": did, "header": _base_header(**{"consigneeName": "Acme Ltd", "currency": "USD", **(header or {})}),
        "items": items or [_base_item()], "worksheet": {k: v for k, v in ws.items() if v is not None}})
    for action in ("pending_review", "approved"):
        assert client.patch(f"/declarations/{did}/review", json={"action": action}).status_code == 200
    return did


def show(client, did="decl-1", fee=750):
    r = client.get(f"/declarations/{did}/brokerage-invoice/breakdown", params={"brokerage_fee_ttd": fee})
    assert r.status_code == 200, r.text
    return r.json()


def bill(client, did="decl-1", **req):
    return client.post(f"/declarations/{did}/brokerage-invoice", json={"brokerage_fee_ttd": 750, **req})


def rows(shown):
    return {c["label"]: c["amount"] for c in shown["charges"]}


# ── 1. nothing worked out is billed unacknowledged ──────────────────────────

def test_a_fully_saved_bill_needs_no_acknowledgement(client):
    approved(client, **SAVED)
    assert show(client)["issues"] == [] and bill(client).status_code == 200


@pytest.mark.parametrize("ws", [
    {**SAVED, "duty": None, "surcharge": None, "vat": None, "duty_rate_pct": 20, "vat_rate_pct": 12.5},
    {**SAVED, "duty": None}, {**SAVED, "customs_user_fee": None}, {**SAVED, "total_assessed": None},
    {**SAVED, "cif_local": None}, {**SAVED, "cif_local": 800}, {**SAVED, "exchange_rate": None},
    {**SAVED, "invoice_value_foreign": None},
])
def test_every_amount_that_is_not_saved_is_flagged(client, ws):
    approved(client, **ws)
    assert show(client)["issues"]
    assert bill(client).status_code == 409


def test_a_saved_total_is_never_explained_with_worked_out_amounts(client):
    approved(client, **{**SAVED, "duty": None, "vat": None, "customs_user_fee": None, "duty_rate_pct": 20, "vat_rate_pct": 12.5})
    shown = show(client)
    assert rows(shown) == {"Assessed amount not broken down": 2409.5} and shown["total"] == 2409.5


def test_legacy_other_charges_and_a_conflicting_cif_are_flagged(client):
    approved(client, "a", invoice_value_foreign=100, exchange_rate=7.5, other_charges_foreign=20)
    shown = show(client, "a")
    assert shown["cif_ttd"] == 900 and any("CIF" in i for i in shown["issues"])
    assert {"label": "Other charges", "amount": 20} in shown["valuation"]

    approved(client, "b", **{**SAVED, "invoice_value_foreign": 100, "exchange_rate": 7.5, "cif_local": 800})
    shown = show(client, "b")
    assert shown["cif_ttd"] == 800 and "750.00" in " ".join(shown["issues"])
    assert not any("CIF" in v["label"] for v in shown["valuation"])  # no 750 printed beside the 800


@pytest.mark.parametrize("ws", [{"duty": "abc"}, {"duty": -5}, {"total_assessed": -1}, {"freight_foreign": "about 20"},
                                {"cif_local": "NaN"}])
def test_an_unusable_saved_amount_is_refused_and_named(client, ws):
    approved(client, **{**SAVED, **ws})
    r = client.get("/declarations/decl-1/brokerage-invoice/breakdown")
    assert r.status_code == bill(client).status_code == 422
    assert next(iter(ws)).split("_")[0] in r.json()["detail"]


def test_an_unsaved_currency_is_flagged(client):
    approved(client, header={"currency": ""}, **SAVED)
    assert any("currency" in i for i in show(client)["issues"])


# ── 2. a confirmation covers one record and the figures shown ───────────────

DOUBTFUL = {**SAVED, "total_assessed": 3000}


def test_acknowledgement_is_for_one_declaration_and_one_fee(client):
    approved(client, "a", **DOUBTFUL)
    approved(client, "b", **DOUBTFUL)
    ack = show(client, "a")["check"]
    assert bill(client, "b", acknowledged=ack).status_code == 409
    assert bill(client, "a", acknowledged=ack, brokerage_fee_ttd=900).status_code == 409
    assert bill(client, "a", acknowledged=ack).status_code == 200


def test_a_stale_acknowledgement_is_refused_even_when_the_figures_are_now_clean(client):
    approved(client, **DOUBTFUL)
    ack = show(client)["check"]
    client.post("/declarations", json={"id": "decl-1", "revise": True, "worksheet": SAVED})
    assert show(client)["issues"] == []
    assert bill(client, acknowledged=ack).status_code == 409
    assert bill(client).status_code == 200


def test_the_confirmed_figures_are_kept_with_who_confirmed_them(client):
    approved(client, **DOUBTFUL)
    shown = show(client)
    assert shown["amount_due"] == 3750
    assert bill(client, acknowledged=shown["check"]).status_code == 200
    kept = client.get("/declarations/decl-1").json()["brokerage_invoices"][0]["acknowledged"]
    assert kept["figures"] == shown and kept["user_id"] and kept["by"]


@pytest.mark.parametrize("fee", ["abc", -1, True, [], "1e999"])
def test_an_unusable_brokerage_fee_is_a_client_error(client, fee):
    approved(client, **SAVED)
    assert bill(client, brokerage_fee_ttd=fee).status_code == 422
    assert client.get("/declarations/decl-1/brokerage-invoice/breakdown?brokerage_fee_ttd=abc").status_code == 422


# ── 3. courier import ───────────────────────────────────────────────────────

def _rejected(r):
    assert r.status_code == 422, r.text
    return {x["row"]: x["reason"] for x in r.json()["detail"]["rejected"]}


@pytest.mark.parametrize("cells", [{"B11": "Total"}, {"C11": "GRAND TOTAL:"}, {"A11": "Sub-total"}, {"B11": "Total cost USD"}])
def test_a_total_in_any_identifying_column_is_not_a_shipment(client, cells):
    data = _with_cells(_template(("Shoes", 5)), {**cells, "E11": "Goods", "J11": 5})
    assert "total" in _rejected(_import(client, data))[11]


@pytest.mark.parametrize("cell, value, says", [
    ("J11", "=2*10", "formula"), ("K11", "=2*10", "formula"), ("J11", "about 20", "about 20"),
    ("K11", "tbc", "tbc"), ("J11", -5, "negative"), ("K11", -5, "negative"), ("J11", "#REF!", "#REF!"),
])
def test_a_row_whose_money_cannot_be_read_is_not_imported(client, cell, value, says):
    data = _with_cells(_template(("Shoes", 5), ("Books", 9)), {"B11": "HAWB-2", cell: value})
    assert says in _rejected(_import(client, data))[11]
    assert client.get("/courier/manifests").json()["items"] == []


def test_every_skipped_row_has_its_reason(client):
    data = _template(("Shoes", 5), *[(f"Item {n}", "tbc") for n in range(23)])
    assert len(_rejected(_import(client, data))) == 23


def test_a_line_with_no_cost_or_an_unreadable_weight_is_pointed_out(client):
    data = _with_cells(_template(("Shoes", 5), ("Books", None)), {"B11": "HAWB-2", "G11": "heavy", "F10": "two"})
    said = " ".join(_import(client, data).json()["summary"]["warnings"])
    assert "no cost" in said and "heavy" in said and "two" in said


def test_a_courier_line_cannot_be_saved_with_a_negative_or_unreadable_amount(client):
    m = _import(client, _template(("Shoes", 5))).json()["manifest"]
    lines, line = f"/courier/manifests/{m['id']}/lines", m["lines"][0]
    for bad in ({"cost_usd": -5}, {"freight_usd": -1}, {"cost_usd": "abc"}):
        assert client.post(lines, json={"description": "x", **bad}).status_code == 400
        assert client.patch(f"{lines}/1?line_id={line['id']}", json=bad).status_code == 400
    assert client.get(f"/courier/manifests/{m['id']}").json()["lines"] == [line]


# ── 4. invoice layout ───────────────────────────────────────────────────────

@pytest.mark.parametrize("n", [1, 11, 12, 16, 20, 25])
def test_the_amount_due_is_always_on_the_page_with_its_figures(monkeypatch, tmp_path, n):
    from pypdf import PdfReader
    from app.services import invoice_service
    monkeypatch.setattr(invoice_service, "GENERATED_DIR", tmp_path)
    ws = {**SAVED, "freight_foreign": 10, "insurance_foreign": 5, "other_foreign": 3, "deduction_foreign": 1,
          "extra_fees_local": 80, "ces_fee_1": 50, "total_assessed": 9000}
    _, path = invoice_service.generate_brokerage_invoice(
        {"header": {"currency": "USD"}, "worksheet": ws, "items": [{"description": "x", "itemValue": 1}] * n},
        {"name": "C", "tin": "1", "address": "a\nb\nc", "contact_name": "d"}, 750, notes="1\n2\n3")
    at = {}
    for number, page in enumerate(PdfReader(path).pages):
        def visit(text, cm, tm, font, size, number=number):
            if text.strip():
                at[text.strip()] = (number, tm[5])
        page.extract_text(visitor_text=visit)
    section = ["DUTY & TAX ASSESSMENT", "Assessed amount not broken down", "Total Government Charges",
               "TOTAL AMOUNT DUE", "TT$ 9,750.00", "Government charges + brokerage fee"]
    assert len({at[s][0] for s in section}) == 1
    assert min(at[s][1] for s in section) > 60  # clear of the footer


# ── 5. rereads and currency ─────────────────────────────────────────────────

def test_rereading_one_scan_never_replaces_the_amounts_of_another(client, reader):
    sid, first, second = new_sheet(client), pdf(text="one"), pdf(text="two")
    reader.answer = invoice(freightCharges=50, unreadable=["Page 2"])
    upload(client, sid, first, "scan.pdf")
    reader.answer = invoice(number="INV-2", freightCharges=80)
    assert upload(client, sid, second, "scan.pdf").json()["sheet"]["freight_usd"] == 80
    reader.answer = invoice(freightCharges=50)
    out = upload(client, sid, first, "scan.pdf").json()
    assert out["sheet"]["freight_usd"] == 80
    assert any(i["field"] == "freight_usd" for i in out["report"]["items"])


def test_amounts_with_no_currency_wait_for_a_person_to_choose_one(client, reader):
    sid, data = new_sheet(client, currency="EUR"), pdf()
    before = client.get(f"/sheets/{sid}").json()
    reader.answer = invoice(currency=None)
    r = upload(client, sid, data)
    assert r.status_code == 409 and r.json()["detail"]["needs_currency"] is True
    assert client.get(f"/sheets/{sid}").json() == before

    def choose(currency):
        return client.post(f"/sheets/{sid}/extract", files={"file": ("doc.pdf", data)}, data={"currency": currency})

    assert choose("euros").status_code == 422
    assert choose("USD").status_code == 409  # the job is in EUR
    out = choose("eur").json()
    assert out["sheet"]["lines"][0]["exworks_usd"] == 100 and out["sheet"]["currency"] == "EUR"
    assert out["report"]["status"] == "complete"

    reader.answer = invoice(currency="USD", number="INV-2")  # what the document says is not overruled
    r = client.post(f"/sheets/{sid}/extract", files={"file": ("b.pdf", pdf(text="b"))}, data={"currency": "EUR"})
    assert r.status_code == 409 and "USD" in str(r.json()["detail"])


def test_a_document_whose_amounts_are_zero_needs_no_currency(client, reader):
    sid = new_sheet(client)
    reader.answer = {"blAwbNumber": "AWB-1", "freightCharges": 0}
    assert upload(client, sid, pdf()).json()["sheet"]["freight_usd"] == 0


def test_a_file_with_no_usable_row_makes_no_manifest(client):
    data = _template(("Shoes", "tbc"))
    r = client.post("/courier/manifests/from-template", files={"file": ("m.xlsx", data)},
                    data={"arrival_date": "2026-05-04", "exch_rate": "6.78", "leave_out_rows": "10"})
    assert _rejected(r) and r.json()["detail"]["importable"] == 0


def test_a_chosen_currency_is_recorded_as_the_persons(client, reader):
    sid = new_sheet(client)
    reader.answer = invoice(currency=None)
    out = client.post(f"/sheets/{sid}/extract", files={"file": ("a.pdf", pdf())}, data={"currency": "GBP"}).json()["sheet"]
    assert out["currency"] == "GBP" and out["field_sources"]["currency"]["source"] == "manual"


def test_a_declaration_made_without_a_known_currency_says_so():
    from app.routes import extract
    ex = extract.clean_extraction({**INVOICE, "currency": None})
    record = extract._build_declaration_record(ex, "batch", ["a.pdf"], "now", "EXT-1")
    assert record["status"] == "draft"
    assert any(p["field"] == "currency" for p in record["extraction"]["problems"])


def test_a_line_value_worked_out_from_the_unit_price_is_flagged():
    from app.services.extraction_service import clean_extraction
    ex = clean_extraction({"lineItems": [{"description": "x", "quantity": 2, "unitPrice": 50}]})
    assert ex["lineItems"][0]["lineTotal"] == 100 and any(p["field"] == "exworks_usd" for p in ex["problems"])


# ── 6. recovering a partial read ────────────────────────────────────────────

def test_a_document_with_no_stored_outcome_is_unknown_not_an_error(client, reader):
    from app.repository import sheets_repo
    sid, data = new_sheet(client), pdf()
    reader.answer = invoice()
    upload(client, sid, data)

    def forget(sheet):
        del sheet["documents"][0]["report"]
        return sheet

    sheets_repo.update(sid, forget)
    report = client.get(f"/sheets/{sid}").json()["documents"][0]["report"]
    assert report["status"] == "unknown" and report["ready"] is False
    # An edit answers with the sheet too; the warning must not drop out of it.
    assert client.patch(f"/sheets/{sid}", json={"broker_notes": "x"}).json()["documents"][0]["report"]["status"] == "unknown"

    reader.answer = RuntimeError("down")
    r = client.post(f"/sheets/{sid}/extract", files={"file": ("doc.pdf", data)}, data={"currency": "USD"})
    assert r.status_code == 200 and r.json()["report"]["status"] == "partial" and r.json()["report"]["ready"] is False
    reader.answer = invoice()
    assert upload(client, sid, data).json()["report"]["status"] == "complete"


# ── 7. temporary files ──────────────────────────────────────────────────────

PART = b'--x\r\nContent-Disposition: form-data; name="files"; filename="a.pdf"\r\n\r\n' + b"a" * (2 << 20)


def _post_body(messages):
    """Send ASGI messages straight to the app, as a server would."""
    from app.main import app
    sent, queue = [], list(messages)

    async def receive():
        return queue.pop(0) if queue else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
             "path": "/extract/documents", "raw_path": b"/extract/documents", "query_string": b"", "root_path": "",
             "headers": [(b"content-type", b"multipart/form-data; boundary=x")],
             "client": ("test", 1), "server": ("test", 80)}

    async def run():
        try:
            await app(scope, receive, send)
        except Exception:
            pass  # a client that has gone gets no answer

    asyncio.run(run())
    return next((m["status"] for m in sent if m["type"] == "http.response.start"), None)


@pytest.mark.parametrize("how", ["too big", "disconnected", "cut short", "malformed", "accepted"])
def test_upload_temp_files_are_closed_on_every_way_out(client, monkeypatch, how):
    from starlette import formparsers
    opened, real = [], formparsers.SpooledTemporaryFile
    monkeypatch.setattr(formparsers, "SpooledTemporaryFile", lambda *a, **kw: opened.append(real(*a, **kw)) or opened[-1])

    def body(chunk, more=True):
        return {"type": "http.request", "body": chunk, "more_body": more}

    status = _post_body({
        "too big": [body(PART)] + [body(b"a" * (1 << 20))] * 30,
        "disconnected": [body(PART), {"type": "http.disconnect"}],
        "cut short": [body(PART, more=False)],
        "malformed": [body(PART), body(b"\r\n--xgarbage", more=False)],
        "accepted": [body(PART + b"\r\n" + PART + b"\r\n--x--\r\n", more=False)],
    }[how])
    assert opened and all(f.closed for f in opened)
    if how == "too big":
        assert status == 413


# ── small ───────────────────────────────────────────────────────────────────

def test_the_same_key_with_another_mode_is_another_upload(client):
    from app.routes import extract
    assert extract._upload_id("k", 0, [], "batch") != extract._upload_id("k", 0, [], "separate")

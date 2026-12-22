"""Second review of the safer-declarations work: each test is one case the reviewer broke.

The simultaneous-request tests also run on PostgreSQL: set DATABASE_URL.
"""
from __future__ import annotations

import io
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException

from tests.test_safer_declarations import (  # noqa: F401  (client and reader are fixtures)
    INVOICE, _approved, _import, _template, client, items, pdf, reader, upload,
)


def invoice(currency="USD", number="INV-1", total=100, **more):
    return {**INVOICE, "currency": currency, "invoiceNumber": number, "invoiceValueForeign": total,
            "lineItems": [{"description": number, "quantity": 1, "unitPrice": total, "lineTotal": total}], **more}


def new_sheet(client, **seed):
    return client.post("/sheets", json=seed).json()["id"]


def at_once(*calls):
    with ThreadPoolExecutor(len(calls)) as pool:
        return [f.result() for f in [pool.submit(c) for c in calls]]


# ── 1. currency ─────────────────────────────────────────────────────────────

def test_second_invoice_cannot_change_the_currency_of_goods_on_the_job(client, reader):
    sid = new_sheet(client, currency="EUR", exchange_rate=7.5)
    reader.answer = invoice("EUR", "INV-1")
    first = upload(client, sid, pdf(text="one")).json()["sheet"]
    assert first["field_sources"]["currency"]["source"] == "manual"  # agreeing doesn't take it over

    reader.answer = invoice("USD", "INV-2")
    r = upload(client, sid, pdf(text="two"))
    assert r.status_code == 409 and "USD" in r.json()["detail"] and "EUR" in r.json()["detail"]
    assert client.get(f"/sheets/{sid}").json() == first


def test_currency_read_from_one_document_is_not_replaced_by_the_next(client, reader):
    sid = new_sheet(client)
    reader.answer = invoice("EUR")  # nobody chose the blank job's USD
    assert upload(client, sid, pdf(text="one")).json()["sheet"]["currency"] == "EUR"
    reader.answer = invoice("USD", "INV-2")
    assert upload(client, sid, pdf(text="two")).status_code == 409
    # Freight alone is money too; a document with no amounts changes nothing.
    reader.answer = {"blAwbNumber": "AWB-1", "currency": "USD", "freightCharges": 20}
    assert upload(client, sid, pdf(text="three")).status_code == 409
    reader.answer = {"blAwbNumber": "AWB-1", "currency": "USD"}
    out = upload(client, sid, pdf(text="four")).json()["sheet"]
    assert (out["currency"], out["bl_number"], len(out["lines"])) == ("EUR", "AWB-1", 1)


def test_simultaneous_invoices_in_two_currencies_leave_one(client):
    from app.services import sheet_service
    sid = new_sheet(client)
    gate = threading.Barrier(2, timeout=5)

    def apply(currency):
        gate.wait()
        try:
            sheet_service.apply_extraction(
                sid, name=currency, sha256=currency, header={"currency": currency}, report=lambda *_: {"status": "complete"},
                lines=[{"values": {"exworks_usd": 5}, "found": ["exworks_usd"]}])
            return currency
        except HTTPException as e:
            return e.status_code

    done = at_once(lambda: apply("EUR"), lambda: apply("GBP"))
    sheet = client.get(f"/sheets/{sid}").json()
    assert 409 in done and sheet["currency"] in done and len(sheet["lines"]) == 1


# ── 2. brokerage invoice ────────────────────────────────────────────────────

def _bill(client, did, **req):
    return client.post(f"/declarations/{did}/brokerage-invoice", json={"brokerage_fee_ttd": 750, **req})


def _preview(client, did):
    return client.get(f"/declarations/{did}/brokerage-invoice/breakdown?brokerage_fee_ttd=750").json()


def _pdf_text(client, reply):
    from pypdf import PdfReader
    return PdfReader(io.BytesIO(client.get(reply["download_url"]).content)).pages[0].extract_text()


def test_saved_total_is_billed_and_a_gap_must_be_acknowledged(client):
    did = _approved(client, total_assessed=300, customs_user_fee=40, duty=0, surcharge=0, vat=0)
    shown = _preview(client, did)
    assert shown["total"] == 300 and "260.00" in " ".join(shown["issues"])

    r = _bill(client, did)
    assert r.status_code == 409 and r.json()["detail"]["breakdown"] == shown
    assert _bill(client, did, acknowledged="something else").status_code == 409
    assert not client.get(f"/declarations/{did}").json().get("brokerage_invoices")

    out = _bill(client, did, acknowledged=shown["check"])
    text = _pdf_text(client, out.json())
    assert "TT$ 300.00" in text and "TT$ 1,050.00" in text and "TT$ 260.00" in text
    [kept] = client.get(f"/declarations/{did}").json()["brokerage_invoices"]
    assert kept["acknowledged"]["figures"] == shown and kept["acknowledged"]["by"]


def test_preview_and_pdf_share_one_cif(client):
    did = _approved(client, invoice_value_foreign=100, exchange_rate=7.5, inland_foreign=20, uplift_pct=10)
    shown = _preview(client, did)
    # Nothing is saved, so the figure and what went into it are shown and a person decides.
    assert "975.00" in " ".join(shown["issues"])
    assert {"label": "Inland charges and uplift", "amount": 30} in shown["valuation"]
    assert _bill(client, did).status_code == 409
    text = _pdf_text(client, _bill(client, did, acknowledged=shown["check"]).json())
    assert f"TT$ {shown['cif_ttd']:,.2f}" in text


def test_saved_cif_is_never_recalculated(client):
    did = _approved(client, invoice_value_foreign=100, exchange_rate=7.5, inland_foreign=20, uplift_pct=10,
                    cif_local=750, duty=0, surcharge=0, vat=0, customs_user_fee=40, total_assessed=40)
    shown = _preview(client, did)
    assert shown["cif_ttd"] == 750 and shown["total"] == 40 and len(shown["issues"]) == 1
    text = _pdf_text(client, _bill(client, did, acknowledged=shown["check"]).json())
    assert "TT$ 750.00" in text and "975" not in text


@pytest.mark.parametrize("fees, total, clean", [
    ({"customs_user_fee": 40, "extra_fees_local": 40}, 140, True),    # one fee under both names
    ({"customs_user_fee": 40, "extra_fees_local": 40}, 180, True),    # two fees
    ({"customs_user_fee": 40, "extra_fees_local": 40}, None, False),  # can't tell which
    ({"customs_user_fee": 0}, 100, True),
    ({}, 100, False),                                                 # no fee saved at all
    ({}, 0, False),                                                   # a saved zero is a total
])
def test_total_is_only_clean_when_the_parts_support_it(client, fees, total, clean):
    did = _approved(client, duty=70, surcharge=0, vat=30, cif_local=33850, **fees,
                    **({} if total is None else {"total_assessed": total}))
    shown = _preview(client, did)
    assert (shown["issues"] == []) is clean, shown
    if total is not None:
        assert shown["total"] == total
    assert round(sum(r["amount"] for r in shown["charges"]), 2) == shown["total"]


# ── 3. courier import ───────────────────────────────────────────────────────

def _with_cells(data, cells):
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(data))
    for ref, value in cells.items():
        wb.active[ref] = value
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def test_rows_after_a_gap_are_imported(client):
    data = _with_cells(_template(("Shoes", 5)), {"E14": "Books", "J14": 9, "D14": "A Person"})
    out = _import(client, data).json()
    assert [ln["description"] for ln in out["manifest"]["lines"]] == ["Shoes", "Books"]


def test_rejected_rows_are_reported_before_anything_is_saved(client):
    data = _with_cells(_template(("Shoes", 5)), {
        "A11": 2,                              # a pre-numbered blank row is not an entry
        "B14": "HAWB-9", "D14": "A Person",    # an entry with no goods and no cost
        "E16": "TOTAL", "J16": 5,
    })
    r = _import(client, data)
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert [r["row"] for r in detail["rejected"]] == [14, 16] and "HAWB-9" in detail["rejected"][0]["text"]
    assert client.get("/courier/manifests").json()["items"] == []

    def send(rows):
        return client.post("/courier/manifests/from-template", files={"file": ("m.xlsx", data)}, data={
            "arrival_date": "2026-05-04", "exch_rate": "6.78", "leave_out_rows": rows})

    assert send("14").status_code == 422  # every row left out has to be named
    out = send("14,16").json()
    assert len(out["manifest"]["lines"]) == 1
    assert out["summary"]["lines_skipped"] == 2 and out["summary"]["lines_in_file"] == 3


def test_a_sheet_that_goes_on_for_ever_is_refused(client):
    r = _import(client, _with_cells(_template(("Shoes", 5)), {"E900000": "x"}))
    assert r.status_code == 422 and "row" in str(r.json()["detail"])


# ── 4. partial reads ────────────────────────────────────────────────────────

@pytest.mark.parametrize("said", [
    {"unreadable": ["Page 2"]}, {"notes": ["Page 2 was unreadable"]}, {"notes": ["The second page is too blurry to read"]},
])
def test_unreadable_page_is_never_a_complete_read(client, reader, said):
    reader.answer = invoice(**said)
    report = upload(client, new_sheet(client), pdf()).json()["report"]
    assert report["status"] == "partial" and report["ready"] is False


def test_partial_read_stays_partial_until_a_better_one_replaces_it(client, reader):
    sid, data = new_sheet(client), pdf()
    reader.answer = invoice(unreadable=["Page 2"])
    upload(client, sid, data)

    again = upload(client, sid, data).json()  # no better this time
    assert again["report"]["status"] == "partial" and again["report"]["ready"] is False
    assert len(again["sheet"]["lines"]) == len(again["sheet"]["documents"]) == 1

    reader.answer = RuntimeError("down")  # the text scan must not wipe what the AI read
    again = upload(client, sid, data).json()
    assert again["report"]["status"] == "partial" and again["sheet"]["lines"][0]["exworks_usd"] == 100

    reader.answer = invoice(total=250, lineItems=[
        {"description": "Paint", "quantity": 1, "lineTotal": 100}, {"description": "Brush", "quantity": 1, "lineTotal": 150}])
    better = upload(client, sid, data).json()
    assert better["report"]["status"] == "complete"
    assert [ln["description"] for ln in better["sheet"]["lines"]] == ["Paint", "Brush"]
    assert len(better["sheet"]["documents"]) == 1

    calls = reader.calls
    kept = upload(client, sid, data).json()["report"]
    assert kept["status"] == "duplicate" and kept["ready"] is True and reader.calls == calls


def test_reading_again_never_discards_what_a_person_changed(client, reader):
    sid, data = new_sheet(client), pdf()
    reader.answer = invoice(unreadable=["Page 2"])
    line = upload(client, sid, data).json()["sheet"]["lines"][0]
    client.patch(f"/sheets/{sid}/lines/1?line_id={line['id']}", json={"exworks_usd": 111})
    reader.answer = invoice()
    out = upload(client, sid, data).json()
    assert [ln["exworks_usd"] for ln in out["sheet"]["lines"]] == [111]
    assert out["report"]["status"] == "partial"


# ── 5. costing PDF and worksheet ────────────────────────────────────────────

def _numbers(module, monkeypatch, tmp_path, make):
    """Every string a PDF generator prints."""
    from pypdf import PdfReader
    monkeypatch.setattr(module, "GENERATED_DIR", tmp_path)
    return PdfReader(make()[1]).pages[0].extract_text()


def test_costing_and_worksheet_treat_a_saved_zero_alike(monkeypatch, tmp_path):
    from app.services import costing_service, pack_service
    ws = {"invoice_value_foreign": 1000, "exchange_rate": 1, "duty_rate_pct": 20, "vat_rate_pct": 5.25,
          "duty": 0, "surcharge": 0, "vat": 0}
    item = {**_item(), "itemValue": 1000, "dutyAmount": 0, "otherTax": 0, "vatAmount": 0}
    costing = _numbers(costing_service, monkeypatch, tmp_path,
                       lambda: costing_service.generate_costing_pdf(_header(), ws, [item]))
    pack = _numbers(pack_service, monkeypatch, tmp_path,
                    lambda: pack_service._write_lb01_worksheet_pdf(_header(), ws, [item]))
    assert ("263.00" in costing) == ("263.00" in pack)
    # The item rows say 263.00 and the saved assessment says nothing is due: say so.
    assert "do not match" in costing


def _item():
    from tests.test_remediation import _base_item
    return _base_item()


def _header():
    from tests.test_remediation import _base_header
    return _base_header()


# ── 7. retries ──────────────────────────────────────────────────────────────

def test_only_a_retry_of_the_same_upload_is_the_same_declaration(client):
    data = pdf(text="INVOICE NO: INV-7 TOTAL 250.00")

    def send(**headers):
        r = client.post("/extract/documents", files=[("files", ("a.pdf", data, "application/pdf"))], headers=headers)
        assert r.status_code == 200, r.text
        return r.json()["items"][0]["id"]

    assert send() != send()  # two shipments can carry identical paperwork
    assert send(**{"Idempotency-Key": "a"}) == send(**{"Idempotency-Key": "a"}) != send(**{"Idempotency-Key": "b"})
    assert len(client.get("/declarations").json()["items"]) == 4


def test_simultaneous_retries_of_one_upload_save_one_declaration(client):
    data = pdf(text="INVOICE NO: INV-7 TOTAL 250.00")
    send = lambda: client.post("/extract/documents", files=[("files", ("a.pdf", data, "application/pdf"))],
                               headers={"Idempotency-Key": "a"}).json()["items"][0]["id"]
    assert len(set(at_once(send, send))) == 1
    assert len(client.get("/declarations").json()["items"]) == 1


def test_transport_document_is_kept_once(client):
    from app.services import sheet_service
    sid = new_sheet(client)
    gate = threading.Barrier(2, timeout=5)

    def apply():
        gate.wait()
        return sheet_service.apply_extraction(sid, name="awb.pdf", sha256="f" * 64, lines=[],
                                              header={"bl_number": "AWB-1"}, report=lambda *_: {"status": "partial"})

    at_once(apply, apply)
    sheet = client.get(f"/sheets/{sid}").json()
    assert len(sheet["documents"]) == 1 and sheet["bl_number"] == "AWB-1"


def test_simultaneous_pack_and_invoice_requests_generate_once(client, monkeypatch, tmp_path):
    from app.routes import documents
    from app.services import invoice_service, pack_service
    monkeypatch.setattr(pack_service, "GENERATED_DIR", tmp_path)
    monkeypatch.setattr(invoice_service, "GENERATED_DIR", tmp_path)
    made = []

    def slow(kind, result):
        def make(*a, **kw):
            made.append(kind)
            time.sleep(0.3)
            (tmp_path / f"{kind}.pdf").write_bytes(b"%PDF-")
            return result
        return make

    monkeypatch.setattr(documents, "generate_pack", slow("pack", {
        "status": "generated", "generatedAt": "now", "documents": [{"ref": "pack"}]}))
    monkeypatch.setattr(documents, "generate_brokerage_invoice", slow("bill", ("bill", "")))
    did = _approved(client, duty=0, surcharge=0, vat=0, customs_user_fee=40, total_assessed=40, cif_local=33850)

    pack = lambda: client.post("/pack/generate", json={"declaration_id": did}).status_code
    assert at_once(pack, pack) == [200, 200] and made == ["pack"]
    bill = lambda: _bill(client, did).status_code
    assert at_once(bill, bill) == [200, 200] and made == ["pack", "bill"]


def test_a_line_is_never_changed_by_number_alone(client):
    sheet = client.post("/sheets", json={"lines": [{"description": "a"}, {"description": "b"}]}).json()
    assert client.delete(f"/sheets/{sheet['id']}/lines/1").status_code == 422
    assert client.patch(f"/sheets/{sheet['id']}/lines/1", json={"description": "x"}).status_code == 422
    assert len(client.get(f"/sheets/{sheet['id']}").json()["lines"]) == 2

    m = _import(client, _template(("Shoes", 5), ("Books", 5))).json()["manifest"]
    url = f"/courier/manifests/{m['id']}/lines/1"
    assert client.delete(url).status_code == client.patch(url, json={"description": "x"}).status_code == 422
    first = f"{url}?line_id={m['lines'][0]['id']}"
    assert client.delete(first).status_code == 200 and client.delete(first).status_code == 404
    assert [ln["description"] for ln in client.get(f"/courier/manifests/{m['id']}").json()["lines"]] == ["Books"]


# ── 8. request size and decoding ────────────────────────────────────────────

def test_body_without_a_length_is_counted_before_it_is_parsed(client, monkeypatch):
    from app.routes import extract
    monkeypatch.setattr(extract, "read_uploads", lambda files: pytest.fail("the body was parsed"))
    sent = []

    def chunks():
        yield b'--x\r\nContent-Disposition: form-data; name="files"; filename="a.pdf"\r\n\r\n'
        for _ in range(40):
            sent.append(1)
            yield b"a" * 1024 * 1024
        yield b"\r\n--x--\r\n"

    r = client.post("/extract/documents", content=chunks(), headers={"Content-Type": "multipart/form-data; boundary=x"})
    assert r.status_code == 413 and "22 MB" in r.json()["detail"]
    r = client.post("/sheets", content=(b" " * 1024 * 1024 for _ in range(40)), headers={"Content-Type": "application/json"})
    assert r.status_code == 413


def test_images_and_workbooks_are_decoded_one_at_a_time(monkeypatch):
    from app.services import courier_template_parser, upload_guard
    from PIL import Image
    png = io.BytesIO()
    Image.new("RGB", (4, 4)).save(png, "PNG")
    running, most = [], []
    real_open, real_load = Image.open, courier_template_parser.load_workbook

    def watched(real):
        def call(*a, **kw):
            running.append(1)
            most.append(len(running))
            time.sleep(0.1)
            running.pop()
            return real(*a, **kw)
        return call

    monkeypatch.setattr(Image, "open", watched(real_open))
    monkeypatch.setattr(courier_template_parser, "load_workbook", watched(real_load))
    image = lambda: upload_guard._clean_image("a.png", png.getvalue())
    book = lambda: courier_template_parser.parse_ttpost_template(_template(("Shoes", 5)))
    at_once(image, image, book, book)
    assert max(most) == 1


def test_a_full_decoder_says_try_again(monkeypatch):
    from app.services import upload_guard
    monkeypatch.setattr(upload_guard, "DECODE_WAIT_SECONDS", 0.01)
    with upload_guard.decoding(), pytest.raises(HTTPException) as e:
        upload_guard._clean_image("a.png", b"\x89PNG\r\n\x1a\n")
    assert e.value.status_code == 503

"""A bad upload, a double click or the wrong person must not reach a declaration.

No live calls: the AI reader is a fake, and documents are made here. The
simultaneous-request tests also run on PostgreSQL: set DATABASE_URL.
"""
from __future__ import annotations

import asyncio
import io
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from openpyxl import Workbook

from app.middleware_auth import _DEV_PUBLIC
from app.routes import extract as extract_routes
from app.routes import sheets as sheets_routes
from app.services import sheet_service
from tests.test_remediation import _base_header, _base_item, _session_client, _users_json


@pytest.fixture()
def client(monkeypatch):
    for k in ("STALLION_ENV", "STALLION_API_KEY", "STALLION_BROKERS", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    from app.main import app
    return TestClient(app)


@pytest.fixture()
def reader(monkeypatch):
    """A fake AI reader. Set `.answer` to a dict or an exception; `.calls` counts."""
    fake = types.SimpleNamespace(answer={}, calls=0)

    async def read(docs):
        fake.calls += 1
        if isinstance(fake.answer, Exception):
            raise fake.answer
        return fake.answer

    monkeypatch.setattr(sheets_routes, "_extract_with_claude", read)
    monkeypatch.setattr(extract_routes, "_extract_with_claude", read)
    return fake


INVOICE = {"invoiceNumber": "INV-1", "consigneeName": "Acme Ltd", "currency": "USD", "invoiceValueForeign": 100,
           "lineItems": [{"description": "Paint", "quantity": 2, "unitPrice": 50, "lineTotal": 100}]}


def pdf(pages=1, text="INVOICE NO: INV-7", password=None) -> bytes:
    from reportlab.pdfgen import canvas
    out = io.BytesIO()
    c = canvas.Canvas(out, encrypt=password)
    for _ in range(pages):
        c.drawString(50, 700, text)
        c.showPage()
    c.save()
    return out.getvalue()


def upload(client, sheet_id, data=b"an invoice", name="doc.txt", key=None):
    return client.post(f"/sheets/{sheet_id}/extract", files={"file": (name, data)},
                       headers={"Idempotency-Key": key} if key else {})


def declare(client, *files, mode="batch", key=None):
    return client.post("/extract/documents", files=[("files", f) for f in files], data={"mode": mode},
                       headers={"Idempotency-Key": key} if key else {})


def new_sheet(client, **seed):
    return client.post("/sheets", json=seed).json()["id"]


def at_once(*calls):
    with ThreadPoolExecutor(len(calls)) as pool:
        return [f.result() for f in [pool.submit(c) for c in calls]]


def critical(report):
    return [i["label"] for i in report["items"] if i["severity"] == "critical" and i["status"] != "ok"]


# ── uploads: accepted or refused by content ─────────────────────────────────

@pytest.mark.parametrize("name, data, status, says", [
    ("a.pdf", b"", 422, "empty"),
    ("a.pdf", b"MZ\x90\x00\x03\x00", 415, "not a readable PDF"),
    ("a.pdf", b"plain text", 415, "not a readable PDF"),
    ("a.txt", lambda: pdf(), 415, "Rename it"),
    ("a.png", b"\x89PNG\r\n\x1a\n....", 415, "photo"),
    ("a.jpg", b"\xff\xd8\xff\xe0....", 415, "photo"),
    ("a.pdf", b"%PDF-1.4 nothing here", 422, "damaged"),
    ("a.pdf", lambda: pdf(password="secret"), 422, "password"),
    ("a.pdf", lambda: pdf(pages=51), 422, "51 pages"),
    ("a.pdf", b"a" * (15 * 1024 * 1024 + 1), 413, "15 MB"),
    ("a.txt", b"a" * 500_001, 413, "too long"),
], ids=["empty", "program", "text as pdf", "pdf as text", "png", "jpg", "broken", "encrypted", "too many pages",
        "too big", "too long"])
def test_bad_file_is_refused_before_the_ai_sees_it(client, reader, name, data, status, says):
    reader.answer = INVOICE
    data, sid = data() if callable(data) else data, new_sheet(client)
    for r in (upload(client, sid, data, name), declare(client, (name, data))):
        assert r.status_code == status and says in r.json()["detail"]
    assert reader.calls == 0
    assert client.get(f"/sheets/{sid}").json()["lines"] == client.get("/declarations").json()["items"] == []


def test_a_file_that_is_not_a_workbook_is_refused(client):
    assert _import(client, b"PK\x03\x04 not a workbook").status_code == 422
    assert _import(client, b"plain text").status_code == 415


def test_the_pdf_text_is_the_same_text_as_before_the_separate_process():
    from pypdf import PdfReader
    from app.services.upload_guard import _probe_pdf
    data = pdf(pages=3, text="TOTAL 1,250.00")
    assert _probe_pdf("a.pdf", data) == "\n".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(data)).pages)


def test_body_over_the_limit_is_refused_before_it_is_parsed(client, monkeypatch):
    r = client.post("/extract/documents", content=b"x", headers={"Content-Length": str(500 * 1024 * 1024)})
    assert r.status_code == 413

    monkeypatch.setattr(extract_routes, "read_uploads", lambda files: pytest.fail("the body was parsed"))

    def chunks():  # no Content-Length to go by
        yield b'--x\r\nContent-Disposition: form-data; name="files"; filename="a.pdf"\r\n\r\n'
        for _ in range(40):
            yield b"a" * 1024 * 1024
        yield b"\r\n--x--\r\n"

    r = client.post("/extract/documents", content=chunks(), headers={"Content-Type": "multipart/form-data; boundary=x"})
    assert r.status_code == 413 and "22 MB" in r.json()["detail"]


def test_workbooks_are_opened_one_at_a_time_and_a_full_queue_says_try_again(client, monkeypatch):
    from app.services import courier_template_parser, upload_guard
    running, most, real = [], [], courier_template_parser.load_workbook

    def watched(*a, **kw):
        running.append(1)
        most.append(len(running))
        time.sleep(0.1)
        running.pop()
        return real(*a, **kw)

    monkeypatch.setattr(courier_template_parser, "load_workbook", watched)
    at_once(lambda: _import(client, _template(("Shoes", 5), number="106-11111111")),
            lambda: _import(client, _template(("Shoes", 5), number="106-22222222")))
    assert max(most) == 1

    monkeypatch.setattr(upload_guard, "DECODE_WAIT_SECONDS", 0.01)
    with upload_guard.decoding():
        assert _import(client, _template(("Shoes", 5), number="106-33333333")).status_code == 503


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


# Guards the pinned versions in requirements.txt: upload_guard.py extends a private part of Starlette.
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


# ── failed and partial reads ────────────────────────────────────────────────

def test_failed_ai_read_is_labelled_and_the_label_is_kept(client, reader):
    sid = new_sheet(client)
    reader.answer = RuntimeError("down")
    out = upload(client, sid, pdf(), "a.pdf").json()  # the text scan finds the invoice number
    assert out["sheet"]["invoice_no"] == "INV-7"
    assert out["report"]["status"] == "partial" and out["report"]["ready"] is False
    assert "This document was not read properly" in critical(out["report"])
    [kept] = client.get(f"/sheets/{sid}").json()["documents"]
    assert kept["report"] == out["report"] and kept["name"] == "a.pdf"

    reader.answer = INVOICE
    assert upload(client, sid).json()["report"]["status"] == "complete"
    assert len(client.get(f"/sheets/{sid}").json()["documents"]) == 2


@pytest.mark.parametrize("note", ["Page 2 was unreadable", "The second page is too blurry to read", "Line totals cut off"])
def test_a_read_that_says_part_was_unreadable_is_partial(client, reader, note):
    reader.answer = {**INVOICE, "notes": [note]}
    assert upload(client, new_sheet(client)).json()["report"]["status"] == "partial"
    assert declare(client, ("a.txt", b"x")).json()["items"][0]["status"] == "draft"


def test_only_a_clean_read_goes_to_the_review_queue(client, reader):
    reader.answer = INVOICE
    [clean] = declare(client, ("a.txt", b"x")).json()["items"]
    assert clean["status"] == "pending_review" and clean["extraction"] == {"status": "complete", "problems": []}

    reader.answer = RuntimeError("down")
    [partial] = declare(client, ("a.pdf", pdf(text="INVOICE NO: INV-7 TOTAL 250.00"), "application/pdf")).json()["items"]
    saved = client.get(f"/declarations/{partial['id']}").json()
    assert saved["status"] == "draft" and saved["extraction"]["status"] == "partial"
    labels = [p["label"] for p in saved["extraction"]["problems"]]
    assert "This document was not read properly" in labels and "Currency" in labels  # the scan assumes USD
    # Only a read writes the outcome: saving an edited copy can't clear it.
    client.post("/declarations", json={**saved, "extraction": {"status": "complete", "problems": []}})
    assert client.get(f"/declarations/{partial['id']}").json()["extraction"] == saved["extraction"]
    # A person can still send it on.
    r = client.patch(f"/declarations/{partial['id']}/review", json={"action": "pending_review"})
    assert r.status_code == 200 and r.json()["status"] == "pending_review"


@pytest.mark.parametrize("answer", [
    {**INVOICE, "lineItems": ["not a line"]}, {**INVOICE, "lineItems": [{"description": "x", "lineTotal": float("nan")}]},
])
def test_an_unusable_answer_saves_nothing(client, reader, answer):
    sid = new_sheet(client)
    before, reader.answer = client.get(f"/sheets/{sid}").json(), answer
    for r in (upload(client, sid), declare(client, ("a.txt", b"x"))):
        assert r.status_code == 422 and "Nothing was saved" in r.json()["detail"]
    assert client.get(f"/sheets/{sid}").json() == before
    assert client.get("/declarations").json()["items"] == []


def test_one_bad_file_saves_none_of_the_batch(client, reader):
    reader.answer = INVOICE
    r = declare(client, ("a.txt", b"x"), ("b.pdf", b"%PDF-1.4 broken"), mode="separate")
    assert r.status_code == 422 and client.get("/declarations").json()["items"] == []


def test_the_ai_answer_is_never_logged(monkeypatch, caplog):
    class Messages:
        async def create(self, **kw):
            return types.SimpleNamespace(content=[types.SimpleNamespace(text="Sorry, SECRET CLIENT is illegible")])

    class FakeClaude:
        def __init__(self, **kw): self.messages = Messages()
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return None

    from app.services.upload_guard import Document
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-only")
    monkeypatch.setattr(extract_routes.anthropic, "AsyncAnthropic", FakeClaude)
    ex = asyncio.run(extract_routes.run_extraction([Document("a.txt", "text", b"x", "x", "0")]))
    assert ex["readFailure"] and caplog.records and "SECRET" not in caplog.text


# ── reviewed work ───────────────────────────────────────────────────────────

def test_signed_off_sheet_cannot_be_changed_or_deleted(client, reader):
    reader.answer = INVOICE
    sid = new_sheet(client, lines=[{"exworks_usd": 100}])
    for status in ("pending", "approved"):
        assert client.post(f"/sheets/{sid}/status", json={"status": status}).status_code == 200
    before = client.get(f"/sheets/{sid}").json()
    line = f"/sheets/{sid}/lines/1?line_id={before['lines'][0]['id']}"
    for r in (
        client.patch(f"/sheets/{sid}", json={"freight_usd": 1}),
        client.post(f"/sheets/{sid}/lines", json={}),
        client.patch(line, json={"exworks_usd": 1}),
        client.delete(line),
        client.post(f"/sheets/{sid}/recompute"),
        client.post(f"/sheets/{sid}/xml", json={"freight_usd": 1}),
        upload(client, sid),
        client.delete(f"/sheets/{sid}"),
    ):
        assert r.status_code == 409, r.request.url
    assert client.get(f"/sheets/{sid}").json() == before and reader.calls == 0


def test_review_record_cannot_be_forged(client):
    forged = {"status": "approved", "reviewed_by": "Someone", "receipt_number": "R1", "documents": [{}]}
    sid = new_sheet(client, **forged)
    out = client.patch(f"/sheets/{sid}", json=forged).json()
    assert out["status"] == "draft" and out["documents"] == []
    assert not out.get("reviewed_by") and not out.get("receipt_number")

    client.post(f"/sheets/{sid}/status", json={"status": "pending"})
    out = client.post(f"/sheets/{sid}/status", json={"status": "approved", "actor": "Someone"}).json()
    assert out["reviewed_by"] != "Someone" and out["status_history"][-1]["actor"] != "Someone"


def test_clerk_cannot_approve_a_sheet(monkeypatch):
    web, admin, clerk = _session_client(monkeypatch)
    web.app.include_router(sheets_routes.router)
    sid = sheet_service.create_sheet({})["id"]

    def move(status, token):
        return web.post(f"/sheets/{sid}/status", json={"status": status}, headers={"Authorization": "Bearer " + token}).status_code

    assert [move("pending", clerk), move("approved", clerk), move("approved", admin)] == [200, 403, 200]


def _approved(client, *more):
    did = "decl-1"
    client.post("/declarations", json={
        "id": did, "header": _base_header(consigneeName="Acme Ltd", currency="USD"), "items": [_base_item()],
        "worksheet": {"invoice_value_foreign": 5000, "exchange_rate": 6.77}})
    for action in ("pending_review", "approved", *more):
        r = client.patch(f"/declarations/{did}/review", json={"action": action, "receipt_number": "R-1"})
        assert r.status_code == 200, r.text
    return did


def test_repeated_review_keeps_the_first_review(client):
    did = _approved(client, "submitted", "receipted")
    before = client.get(f"/declarations/{did}").json()

    def again(**kw):
        return client.patch(f"/declarations/{did}/review", json={"action": "receipted", **kw}).status_code

    assert [again(receipt_number="R-1"), again(), again(receipt_number="R-2")] == [200, 200, 409]
    assert client.get(f"/declarations/{did}").json() == before


def test_stale_save_cannot_wipe_the_review_and_locked_record_cannot_be_deleted(client):
    did = _approved(client)
    before = client.get(f"/declarations/{did}").json()
    client.post("/declarations", json={"id": did, "reviewed_by": None, "reviewed_at": None, "receipt_number": "X"})
    after = client.get(f"/declarations/{did}").json()
    assert (after["reviewed_by"], after["reviewed_at"]) == (before["reviewed_by"], before["reviewed_at"])
    assert after.get("receipt_number") != "X"
    assert client.delete(f"/declarations/{did}").status_code == 409


# ── access ──────────────────────────────────────────────────────────────────

def test_download_grant_is_not_a_session(monkeypatch):
    from app.auth import AuthUser, issue_download_token
    web, _, _ = _session_client(monkeypatch)
    grant = issue_download_token(AuthUser("admin", "A", "admin"), "/pack/file/abc123", ttl_seconds=90)
    assert web.get("/declarations", headers={"Authorization": "Bearer " + grant}).status_code == 401


def test_every_route_needs_a_session(monkeypatch):
    monkeypatch.setenv("STALLION_SESSION_SECRET", "s" * 64)
    monkeypatch.setenv("STALLION_USERS_JSON", _users_json())
    from app.main import app
    web = TestClient(app)
    routes = [(m.upper(), p) for p, ops in app.openapi()["paths"].items() for m in ops if p not in _DEV_PUBLIC]
    assert len(routes) > 50
    for method, path in routes:
        assert web.request(method, path).status_code == 401, (method, path)


# ── repeats ─────────────────────────────────────────────────────────────────

def test_repeated_create_and_line_delete_hit_the_same_record(client):
    seed = {"reference": "JOB-1", "lines": [{"description": "a"}, {"description": "b"}, {"description": "c"}]}
    a, b = (client.post("/sheets", json=seed, headers={"Idempotency-Key": "form-1"}).json() for _ in range(2))
    assert a["id"] == b["id"] and len(client.get("/sheets").json()) == 1

    url = f"/sheets/{a['id']}/lines/1?line_id={a['lines'][0]['id']}"
    client.delete(url)
    left = client.delete(url).json()["lines"]
    assert [ln["description"] for ln in left] == ["b", "c"]


def test_a_retried_upload_adds_its_lines_once(client, reader):
    reader.answer, sid = INVOICE, new_sheet(client)
    first = upload(client, sid, key="k").json()
    assert upload(client, sid, key="k").json() == first and reader.calls == 1
    # Without the key it is a new upload, as it always was: the lines are added again, and it says so.
    again = upload(client, sid).json()
    assert len(again["sheet"]["lines"]) == 2
    assert again["report"]["status"] == "complete" and "already on this job" in again["report"]["items"][0]["label"]


def test_simultaneous_retries_save_one(client, reader):
    reader.answer, sid = INVOICE, new_sheet(client)
    a, b = at_once(*[lambda: upload(client, sid, key="k").json()] * 2)
    assert a["report"] == b["report"] and len(client.get(f"/sheets/{sid}").json()["lines"]) == 1

    a, b = at_once(*[lambda: declare(client, ("a.txt", b"x"), key="k").json()["items"][0]["id"]] * 2)
    assert a == b and len(client.get("/declarations").json()["items"]) == 1


def test_only_a_retry_of_the_same_upload_is_the_same_declaration(client, reader):
    reader.answer = INVOICE

    def send(**kw):
        return declare(client, ("a.txt", b"x"), **kw).json()["items"][0]["id"]

    assert send() != send()  # two shipments can carry identical paperwork
    assert send(key="a") == send(key="a") != send(key="b")
    assert send(key="a", mode="separate") != send(key="a")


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
    did = _approved(client)

    def pack():
        return client.post("/pack/generate", json={"declaration_id": did}).status_code

    def bill(fee=750):
        return client.post(f"/declarations/{did}/brokerage-invoice", json={"brokerage_fee_ttd": fee}).status_code

    assert at_once(pack, pack) == [200, 200] and made == ["pack"]
    assert at_once(bill, bill) == [200, 200] and made == ["pack", "bill"]
    assert bill(800) == 200 and made == ["pack", "bill", "bill"]  # another fee is another invoice
    row = client.get(f"/declarations/{did}").json()
    assert len(row["export_events"]) == 1 and len(row["brokerage_invoices"]) == 2


def _template(*rows, number="106-31244382") -> bytes:
    wb = Workbook()
    ws = wb.active
    ws["J3"] = f"MASTER WAY BILL NUMBER: {number}"
    for col, head in enumerate(["LINE NO. AWB", "HAWB", "SHIPPER", "NAME OF IMPORTER", "DESCRIPTION OF GOODS",
                                "NO. OF PKGS", "WEIGHT", "THN", "RATE", "COST", "FREIGHT"], start=1):
        ws.cell(9, col, head)
    for r, (desc, cost) in enumerate(rows, start=10):
        ws.cell(r, 5, desc), ws.cell(r, 7, 1), ws.cell(r, 10, cost)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _import(client, data):
    return client.post("/courier/manifests/from-template", data={"arrival_date": "2026-05-04", "exch_rate": "6.78"},
                       files={"file": ("m.xlsx", data)})


def test_failed_template_import_leaves_nothing_behind(client, monkeypatch):
    from app.services import courier_matcher
    real = courier_matcher.suggest_thns

    def fails_on_books(description, limit=5):
        if description == "Books":
            raise ValueError("bad row")
        return real(description, limit=limit)

    monkeypatch.setattr(courier_matcher, "suggest_thns", fails_on_books)
    assert _import(client, _template(("Shoes", 5), ("Books", 5))).status_code == 400
    assert client.get("/courier/manifests").json()["items"] == []
    monkeypatch.setattr(courier_matcher, "suggest_thns", real)
    assert _import(client, _template(("Shoes", 5), ("Books", 5))).status_code == 200
    assert _import(client, _template(("Shoes", 5))).status_code == 409


def test_simultaneous_manifest_creates_make_one(monkeypatch):
    from app.services import courier_service
    gate, real_new_id = threading.Barrier(2, timeout=5), courier_service._new_id

    def slow_id():
        gate.wait()  # both requests are past any earlier check
        return real_new_id()

    monkeypatch.setattr(courier_service, "_new_id", slow_id)

    def create():
        try:
            return courier_service.create_manifest({"manifest_no": "M-1", "arrival_date": "2026-05-04", "exch_rate": 6.78})
        except ValueError:
            return None

    assert len([m for m in at_once(create, create) if m]) == 1 and len(courier_service.list_manifests()) == 1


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


# ── the tariff check only points things out ─────────────────────────────────

@pytest.mark.parametrize("code, rate, status", [
    ("85171300", 20, "match"), ("8517.13.00.00", 20, "match"), ("85171300", 0, "mismatch"), ("85171300", "abc", "mismatch"),
    ("84713000", 0, "match"), ("32089000", 20, "unknown"), ("", 0, "none"),
])
def test_a_rate_the_tariff_does_not_back_up_is_flagged_and_nothing_else(client, code, rate, status):
    line = {"hs_code": code, "duty_pct": rate, "exworks_usd": 10, "cpc": "4000", "country_of_origin": "US"}
    s = client.post("/sheets", json={"lines": [line], "consignee": "A", "invoice_no": "1", "currency": "USD"}).json()
    assert s["lines"][0]["tariff_check"]["status"] == status and s["lines"][0]["duty_pct"] == rate
    report = client.get(f"/sheets/{s['id']}/presubmission").json()["report"]
    flags = [i["severity"] for i in report["items"] if i.get("field") == "duty_pct"]
    warned = [w for w in client.get(f"/sheets/{s['id']}/warnings").json()["warnings"] if "duty is" in w]
    assert flags == ([] if status in ("match", "none") else ["warn"]) and len(warned) == len(flags)

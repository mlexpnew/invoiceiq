import pytest
from fastapi.testclient import TestClient

from invoiceiq import api
from invoiceiq.api import app
from invoiceiq.synth import COMPANY, generate, render


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("INVOICEIQ_API_KEYS", "k1")
    return TestClient(app)


def pdfs(n=2):
    return [("files", (d.file, render(d), "application/pdf")) for d in generate(n, 6, 0)]


def test_health(client):
    assert client.get("/health").json()["status"] == "ok"


def test_requires_key(client):
    assert client.post("/v1/invoices/check", files=pdfs()).status_code == 401


def test_check_returns_invoices_and_summary(client):
    r = client.post("/v1/invoices/check", files=pdfs(), data={"company_gstin": COMPANY[1]},
                    headers={"X-API-Key": "k1"})  # fmt: skip
    body = r.json()
    assert r.status_code == 200 and body["summary"]["invoices"] == 2


def test_rejects_non_pdf(client):
    r = client.post("/v1/invoices/check", files=[("files", ("x.pdf", b"hello", "text/plain"))],
                    headers={"X-API-Key": "k1"})  # fmt: skip
    assert r.status_code == 415


def test_bad_inputs_get_clear_errors(client):
    def post(**kw):
        return client.post("/v1/invoices/check", headers={"X-API-Key": "k1"}, **kw)

    assert post(files=pdfs(1), data={"company_gstin": "123"}).status_code == 422
    r = post(files=pdfs(1) + [("gstr2b", ("2b.json", b"{}", "application/json"))])
    assert r.status_code == 422 and "docdata" in r.json()["detail"]
    r = post(files=[("files", ("x.pdf", b"%PDF junk", "application/pdf"))])
    assert r.status_code == 200 and r.json()["summary"]["blocked"] == 1


def test_size_limits(client, monkeypatch):
    monkeypatch.setattr(api, "MAX_BYTES", 100)
    r = client.post("/v1/invoices/check", files=pdfs(1), headers={"X-API-Key": "k1"})
    assert r.status_code == 413
    monkeypatch.setattr(api, "MAX_REQUEST_BYTES", 100)
    assert client.post("/v1/invoices/check", files=pdfs(1)).status_code == 413


def test_rate_limit_cannot_be_dodged_by_changing_the_header(client, monkeypatch):
    monkeypatch.delenv("INVOICEIQ_API_KEYS")
    monkeypatch.setattr(api, "RATE_LIMIT", 2)
    monkeypatch.setattr(api, "_hits", {})
    seen = [
        client.post("/v1/invoices/check", files=pdfs(1), headers={"X-API-Key": f"k{i}"}).status_code
        for i in range(3)
    ]
    assert seen == [200, 200, 429]


def test_export_and_reconciliation(client):
    import json

    from invoiceiq.synth import gstr2b

    docs = generate(4, 6, 0)
    data = json.dumps(gstr2b(docs)[0]).encode()
    files = [("files", (d.file, render(d), "application/pdf")) for d in docs]
    files.append(("gstr2b", ("2b.json", data, "application/json")))
    kw = {"files": files, "headers": {"X-API-Key": "k1"}}
    body = client.post("/v1/invoices/check", **kw).json()
    assert "followups" in body["reconciliation"] and "claim_itc_now" in body["summary"]
    out = client.post("/v1/invoices/export", **kw).json()
    assert out["ready_to_post"] == 4 and out["tally_xml"].startswith("<?xml")

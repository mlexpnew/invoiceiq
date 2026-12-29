"""Regressions for bugs that let a wrong invoice through or let one bad file stop a batch."""

import io
import json
import xml.etree.ElementTree as ET
from datetime import date

import pytest
from openpyxl import load_workbook

from conftest import COMPANY, SUPPLIER_KA, TODAY
from invoiceiq.cli import main
from invoiceiq.duplicates import find_duplicates
from invoiceiq.export.excel import workbook
from invoiceiq.export.tally import tally_xml
from invoiceiq.extract.llm import LLMExtractor, from_env, grounded, merge
from invoiceiq.extract.pdf import MAX_PAGES, UnreadablePdf, pdf_text
from invoiceiq.extract.rules import document_type, extract
from invoiceiq.followup import followups
from invoiceiq.models import Invoice, ReconStatus
from invoiceiq.pipeline import Result, process
from invoiceiq.reconcile import Gstr2bError, load_gstr2b, reconcile, summarize
from invoiceiq.synth import generate, render
from invoiceiq.validate import validate


def codes(inv):
    return {i.code for i in validate(inv, company_gstin=COMPANY, today=TODAY)}


def portal(b2b=(), b2ba=(), cdnr=()):
    def wrap(docs, key):
        return [{"ctin": SUPPLIER_KA, "trdnm": "S", key: list(docs)}] if docs else []

    docdata = {"b2b": wrap(b2b, "inv"), "b2ba": wrap(b2ba, "inv"), "cdnr": wrap(cdnr, "nt")}
    return json.dumps({"data": {"docdata": docdata}})


def doc(no, cgst=512.5, sgst=512.5, igst=0, dt="14-08-2026", **extra):
    items = [{"txval": 7500, "cgst": cgst, "sgst": sgst, "igst": igst}]
    return {"inum": no, "dt": dt, "itcavl": "Y", "items": items} | extra


# --- fail closed ---


def test_nan_from_a_model_cannot_become_an_amount():
    assert merge(Invoice(), {"total": "nan", "cgst": "inf"}).total == 0.0
    with pytest.raises(ValueError):
        Invoice(total=float("nan"))


def test_missing_buyer_gstin_and_missing_lines_block(good_invoice):
    no_buyer = good_invoice.model_copy(update={"buyer_gstin": ""})
    assert codes(no_buyer) == {"MISSING_FIELD"}
    assert codes(good_invoice.model_copy(update={"items": []})) == {"NO_LINE_ITEMS"}


@pytest.mark.parametrize(
    ("line", "kind"),
    [("CREDIT NOTE", "credit note"), ("Pro-forma Invoice", "pro-forma invoice"),
     ("Credit Note No: CN/7", "credit note"), ("Document Type: Credit Note", "credit note"),
     ("Quotation", "quotation"), ("TAX INVOICE", "tax invoice"),
     ("Delivery Challan No: 44", "tax invoice"), ("Purchase Order No: 12", "tax invoice")],
)  # fmt: skip
def test_document_type(line, kind):
    assert document_type(["Acme Traders", line]) == kind


def test_credit_note_is_blocked(good_invoice):
    assert codes(good_invoice.model_copy(update={"doc_type": "credit note"})) == {"DOC_TYPE"}


def test_e_invoice_ack_date_is_not_the_invoice_date():
    inv = extract("Ack No.: 11 Ack Date: 15/08/2026\nDocument Date: 14/08/2026")
    assert inv.invoice_date == date(2026, 8, 14)


# --- one bad file never stops the batch ---


def test_damaged_pdf_is_reported_and_the_rest_continue():
    d = generate(1, seed=5, fault_rate=0)[0]
    res = process([("bad.pdf", b"%PDF-1.4 junk"), (d.file, render(d))], COMPANY, today=TODAY)
    assert [i.code for i in res.issues] == ["UNREADABLE_PDF"]
    assert [i.source for i in res.clean()] == [d.file]


def test_password_and_page_limit():
    from reportlab.lib.pdfencrypt import StandardEncryption
    from reportlab.pdfgen import canvas

    def make(pages, **kw):
        buf = io.BytesIO()
        c = canvas.Canvas(buf, **kw)
        for _ in range(pages):
            c.drawString(50, 500, "x")
            c.showPage()
        c.save()
        return buf.getvalue()

    with pytest.raises(UnreadablePdf, match="password"):
        pdf_text(make(1, encrypt=StandardEncryption("secret")))
    with pytest.raises(UnreadablePdf, match="limit"):
        pdf_text(make(MAX_PAGES + 1))


def test_two_files_with_one_name_stay_apart():
    a, b = generate(2, seed=5, fault_rate=0)
    res = process([("bill.pdf", render(a)), ("bill.pdf", render(b))], COMPANY, today=TODAY)
    assert [i.source for i in res.invoices] == ["bill.pdf", "bill (2).pdf"]


# --- duplicates ---


def test_different_invoices_are_not_duplicates(good_invoice):
    def variant(no, **kw):
        return good_invoice.model_copy(update={"source": no, "invoice_no": no} | kw)

    assert not find_duplicates([variant("INV/1/11"), variant("INV/11/1", total=99.0)])
    # numbering restarted in the new financial year
    last_year = variant("SO/0012/26-27", invoice_date=date(2026, 2, 1), total=99.0)
    assert not find_duplicates([good_invoice, last_year])


# --- GSTR-2B ---


@pytest.mark.parametrize(
    "raw",
    ["{bad", '{"x": 1}', "a,b\n1,2", b"\xff\xfe\x00", "gstin,invoice_no,igst\nX,1,abc"],
)
def test_wrong_portal_file_is_refused(raw):
    with pytest.raises(Gstr2bError):
        load_gstr2b(raw)


def test_csv_with_indian_commas():
    assert load_gstr2b('gstin,invoice_no,igst\nX,1,"1,00,000.50"')[0]["tax"] == 100000.5


def test_wrong_tax_head_is_a_mismatch(good_invoice):
    raw = portal([doc(good_invoice.invoice_no, cgst=0, sgst=0, igst=1025)])
    (row,) = reconcile([good_invoice], load_gstr2b(raw))
    assert row.status is ReconStatus.VALUE_MISMATCH and row.itc_at_risk == 1025


def test_amendment_replaces_original(good_invoice):
    no = good_invoice.invoice_no
    raw = portal([doc(no, cgst=1, sgst=1)], b2ba=[doc(no, oinum=no, oidt="14-08-2026")])
    (row,) = reconcile([good_invoice], load_gstr2b(raw))
    assert row.status is ReconStatus.MATCHED


def test_credit_note_reduces_available_itc(good_invoice):
    note = {"ntnum": "CN/1", "typ": "C", "dt": "20-08-2026", "itcavl": "Y",
            "items": [{"txval": 1000, "cgst": 90, "sgst": 90}]}  # fmt: skip
    raw = portal([doc(good_invoice.invoice_no)], cdnr=[note])
    rows = reconcile([good_invoice], load_gstr2b(raw))
    assert [r.status for r in rows] == [ReconStatus.MATCHED, ReconStatus.CREDIT_NOTE]
    assert summarize(rows)["itc_in_2b"] == 1025 - 180


def test_number_without_separators_needs_equal_tax(good_invoice):
    status = lambda d: reconcile([good_invoice], load_gstr2b(portal([d])))[0].status  # noqa: E731
    assert status(doc("SO00122627")) is ReconStatus.MATCHED
    assert status(doc("SO00122627", cgst=1, sgst=1)) is ReconStatus.MISSING_IN_2B


def test_unclaimable_tax_goes_to_the_pending_ledger(good_invoice):
    res = Result(invoices=[good_invoice], recon=reconcile([good_invoice], []))
    assert res.clean() == [good_invoice] and res.claimable() == []
    xml = tally_xml(res.clean(), "C", hold=res.hold_sources())
    assert "Input CGST - Pending 2B" in xml and "<LEDGERNAME>Input CGST<" not in xml


def test_followup_email_names_the_invoice(good_invoice):
    mail = followups(reconcile([good_invoice], []), "Nimbus")[good_invoice.supplier_gstin]
    assert "SO/0012/26-27" in mail["body"] and "1,025.00" in mail["body"]
    assert mail["subject"] == "GST credit pending on 1 invoice"


# --- hostile text in a PDF ---


def test_formula_and_control_characters_are_harmless(good_invoice):
    good_invoice.supplier_name = '=HYPERLINK("http://x","y")\x01'
    ws = load_workbook(io.BytesIO(workbook(Result(invoices=[good_invoice]))))["Invoices"]
    assert ws["C2"].data_type == "s"
    ET.fromstring(tally_xml([good_invoice], "C"))


def test_model_values_must_be_printed_on_the_invoice():
    out = grounded({"invoice_no": "A/1", "supplier_gstin": SUPPLIER_KA, "total": 1180, "cgst": 90},
                   "Bill A/1 amount 1,180.00")  # fmt: skip
    assert out == {"invoice_no": "A/1", "supplier_gstin": "", "total": 1180, "cgst": 0}


def test_llm_client_parses_and_configures(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "k")
    reply = {"choices": [{"message": {"content": '{"invoice_no": "A/1"}'}}]}
    seen = {}

    def post(url, headers, body):
        seen.update(headers, model=body["model"])
        return reply

    assert LLMExtractor("groq", post=post).fields("Bill A/1")["invoice_no"] == "A/1"
    assert seen["Authorization"] == "Bearer k" and seen["model"] == "openai/gpt-oss-120b"
    monkeypatch.setenv("INVOICEIQ_LLM", "nope")
    with pytest.raises(RuntimeError, match="unknown LLM provider"):
        from_env()
    monkeypatch.delenv("INVOICEIQ_LLM")
    assert from_env() is None


# --- command line ---


def test_cli_explains_bad_input(tmp_path, capsys):
    (tmp_path / "A.PDF").write_bytes(b"%PDF junk")  # upper-case extension is still found
    bad = tmp_path / "2b.json"
    bad.write_text("{}")
    out = ["--out", str(tmp_path / "o.xlsx")]
    assert main([str(tmp_path), *out]) == 0
    assert main([str(tmp_path / "nope")]) == 2
    assert main([str(tmp_path), "--company-gstin", "123", *out]) == 2
    assert main([str(tmp_path), "--gstr2b", str(bad), *out]) == 2
    assert main([str(tmp_path), "--llm", "nope", *out]) == 2
    assert "docdata" in capsys.readouterr().err


def test_benchmark_passes_its_gate(tmp_path):
    from invoiceiq.evaluate import main as evaluate

    assert evaluate(["--n", "40", "--held-out-n", "10", "--gate", "--out", str(tmp_path)]) == 0
    held_out = json.loads((tmp_path / "results.json").read_text())["held_out"]["extraction"]
    routing = held_out["routing"]
    assert routing["wrong_sent_to_llm"] == routing["wrong_docs"]  # nothing wrong passes silently

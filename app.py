"""InvoiceIQ demo app (Streamlit). Deploy free on Streamlit Community Cloud.

    pip install -e ".[app]" && streamlit run app.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import streamlit as st

sys.path.insert(0, str(Path(__file__).parent / "src"))

from invoiceiq import gstin  # noqa: E402
from invoiceiq.export.excel import workbook  # noqa: E402
from invoiceiq.export.tally import tally_xml  # noqa: E402
from invoiceiq.extract.llm import from_env  # noqa: E402
from invoiceiq.followup import followups  # noqa: E402
from invoiceiq.pipeline import Result, process  # noqa: E402
from invoiceiq.reconcile import Gstr2bError, load_gstr2b, summarize  # noqa: E402
from invoiceiq.synth import COMPANY, generate, gstr2b, render  # noqa: E402

st.set_page_config(page_title="InvoiceIQ", page_icon="🧾", layout="wide")
st.title("InvoiceIQ")
st.write("Check GST purchase invoices and reconcile them with GSTR-2B before you claim ITC.")


@st.cache_data
def sample_pack() -> tuple[list[tuple[str, bytes]], bytes]:
    docs = generate(24, seed=21)
    data, _ = gstr2b(docs)
    return [(d.file, render(d)) for d in docs], json.dumps(data).encode()


try:
    llm, llm_error = from_env(), ""
except RuntimeError as exc:
    llm, llm_error = None, str(exc)

with st.sidebar:
    company = st.text_input("Your GSTIN (buyer)", value=COMPANY[1]).strip().upper()
    company_name = st.text_input("Company name for Tally", value=COMPANY[0])
    use_sample = st.toggle("Use sample invoices", value=True)
    if llm_error:
        st.warning(f"AI fallback is off: {llm_error}")
    st.caption(
        f"Unfamiliar layouts are sent to {llm.model} to be read. Nothing is stored."
        if llm
        else "Files are processed in memory, never stored, and not sent to any AI service."
    )

files: list[tuple[str, bytes]]
portal_raw: bytes | None
if use_sample:
    files, portal_raw = sample_pack()
    portal_name = "sample.json"
    st.info(f"Loaded {len(files)} sample invoices, some with typical errors, and a GSTR-2B.")
else:
    uploads = st.file_uploader("Invoice PDFs", type="pdf", accept_multiple_files=True)
    portal_up = st.file_uploader("GSTR-2B (JSON from the portal, or CSV)", type=["json", "csv"])
    files = [(u.name, u.getvalue()) for u in uploads or []]
    portal_raw = portal_up.getvalue() if portal_up else None
    portal_name = portal_up.name if portal_up else ""

# Results stay in the session, so pressing a download button does not clear the page.
# They are tied to the exact inputs, so old results never show next to new files.
inputs = hash((tuple(files), portal_raw, company))
if st.button("Check invoices", type="primary", disabled=not files):
    st.session_state.pop("result", None)
    if company and (bad := gstin.problems(company)):
        st.error(f"Your GSTIN is not valid: {'; '.join(bad)}")
        st.stop()
    try:
        portal = load_gstr2b(portal_raw, portal_name) if portal_raw else None
    except Gstr2bError as exc:
        st.error(str(exc))
        st.stop()
    with st.spinner("Checking invoices"):
        st.session_state["result"] = (inputs, process(files, company, portal, llm))


def show(res: Result) -> None:
    clean, claimable = res.clean(), res.claimable()
    summary = summarize(res.recon) if res.recon else None
    cols = st.columns(5)
    cols[0].metric("Invoices", len(res.invoices))
    cols[1].metric("Blocked", len(res.invoices) - len(clean))
    cols[2].metric("Ready to post", len(clean))
    cols[3].metric("Claim ITC now", len(claimable) if summary else "Add GSTR-2B")
    cols[4].metric("ITC at risk", f"₹{summary['itc_at_risk']:,.0f}" if summary else "Add GSTR-2B")

    left, right, _ = st.columns([1, 1, 2])
    left.download_button("Review workbook (Excel)", workbook(res), "invoiceiq_review.xlsx",
                         width="stretch")  # fmt: skip
    right.download_button("Tally import (XML)",
                          tally_xml(clean, company_name, hold=res.hold_sources()),
                          "tally_import.xml", width="stretch")  # fmt: skip

    issues, invoices, recon, chase = st.tabs(
        ["Issues", "Invoices", "GSTR-2B reconciliation", "Supplier follow-ups"]
    )
    with issues:
        st.dataframe(
            [{"Severity": i.severity.value, "File": i.source, "Invoice": i.invoice_no,
              "Check": i.code, "What is wrong": i.message}
             for i in sorted(res.issues, key=lambda i: i.severity.value)],
            width="stretch", hide_index=True,
        )  # fmt: skip
    with invoices:
        blocked, hold = res.blocked_sources(), res.hold_sources()
        st.dataframe(
            [{"File": i.source,
              "Status": "Blocked" if i.source in blocked
              else "Hold ITC" if i.source in hold else "OK",
              "Supplier": i.supplier_name, "GSTIN": i.supplier_gstin, "Invoice": i.invoice_no,
              "Date": i.invoice_date, "Taxable": i.taxable_value, "Tax": i.total_tax,
              "Total": i.total} for i in res.invoices],
            width="stretch", hide_index=True,
        )  # fmt: skip
    with recon:
        if res.recon:
            st.dataframe(
                [{"Status": r.status.value.replace("_", " "), "Supplier": r.supplier_name,
                  "Invoice": r.invoice_no, "Date": r.invoice_date, "Tax in books": r.books_tax,
                  "Tax in 2B": r.gstr2b_tax, "ITC at risk": r.itc_at_risk, "Note": r.note}
                 for r in sorted(res.recon, key=lambda r: -r.itc_at_risk)],
                width="stretch", hide_index=True,
            )  # fmt: skip
        else:
            st.write("Attach a GSTR-2B file to reconcile.")
    with chase:
        mails = followups(res.recon, company_name)
        if not mails:
            st.write("No supplier needs a follow-up.")
        for g, m in mails.items():
            with st.expander(f"{m['supplier']} ({g})"):
                st.code(f"Subject: {m['subject']}\n\n{m['body']}", language=None, wrap_lines=True)


saved = st.session_state.get("result")
if saved and saved[0] == inputs:
    show(saved[1])

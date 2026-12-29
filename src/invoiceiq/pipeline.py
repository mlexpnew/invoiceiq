"""End to end: PDFs (+ optional GSTR-2B) in, checked invoices and a reconciliation out."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date

from .duplicates import find_duplicates
from .extract.pdf import UnreadablePdf, pdf_text
from .extract.rules import extract
from .models import Invoice, Issue, ReconRow, ReconStatus, Severity
from .reconcile import Gstr2bEntry, reconcile
from .validate import validate

log = logging.getLogger(__name__)
LLM_THRESHOLD = 0.8


@dataclass
class Result:
    invoices: list[Invoice] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)
    recon: list[ReconRow] = field(default_factory=list)

    def blocked_sources(self) -> set[str]:
        return {i.source for i in self.issues if i.severity is Severity.ERROR}

    def clean(self) -> list[Invoice]:
        """Invoices safe to post: no errors."""
        blocked = self.blocked_sources()
        return [inv for inv in self.invoices if inv.source not in blocked]

    def hold_sources(self) -> set[str]:
        """Invoices whose credit must wait: GSTR-2B does not support the claim yet.

        The purchase itself can be booked. Only the input tax credit is on hold.
        """
        return {r.source for r in self.recon if r.source and r.status is not ReconStatus.MATCHED}

    def claimable(self) -> list[Invoice]:
        """Clean and matched in GSTR-2B. Empty when no GSTR-2B was given."""
        matched = {r.source for r in self.recon if r.status is ReconStatus.MATCHED}
        return [inv for inv in self.clean() if inv.source in matched]


def read_invoice(data: bytes, source: str, company_gstin: str = "", llm=None) -> Invoice:
    text = pdf_text(data)
    if not text.strip():
        inv = Invoice(source=source, extractor="none")
        inv.confidence = 0.0
        return inv
    inv = extract(text, source=source, company_gstin=company_gstin)
    if llm is not None and inv.confidence < LLM_THRESHOLD:
        from .extract.llm import merge

        try:
            inv = merge(inv, llm.fields(text))
        except Exception as exc:  # the LLM is a helper, never a single point of failure
            log.warning("LLM fallback failed for %s: %s", source, exc)
    return inv


def _unique(names: list[str]) -> list[str]:
    """Issues are tracked by file name, so two uploads called bill.pdf must stay apart."""
    taken: set[str] = set()
    out = []
    for name in names:
        candidate, n = name, 2
        while candidate in taken:
            stem, dot, ext = name.rpartition(".")
            candidate = f"{stem} ({n}).{ext}" if dot else f"{name} ({n})"
            n += 1
        taken.add(candidate)
        out.append(candidate)
    return out


def process(
    files: list[tuple[str, bytes]],
    company_gstin: str = "",
    gstr2b: list[Gstr2bEntry] | None = None,
    llm=None,
    today: date | None = None,
) -> Result:
    res = Result()
    for name, data in zip(_unique([n for n, _ in files]), (d for _, d in files), strict=True):
        try:
            inv = read_invoice(data, name, company_gstin, llm)
        except UnreadablePdf as exc:  # one bad file must not stop the batch
            res.invoices.append(Invoice(source=name, extractor="none"))
            res.issues.append(Issue(code="UNREADABLE_PDF", severity=Severity.ERROR, source=name,
                                    message=str(exc)))  # fmt: skip
            continue
        res.invoices.append(inv)
        if inv.extractor == "none":
            res.issues.append(
                Issue(code="SCANNED_PDF", severity=Severity.ERROR, source=name,
                      message="no text layer: scanned image, needs OCR or manual entry")
            )  # fmt: skip
            continue
        res.issues += validate(inv, company_gstin=company_gstin, today=today)
    res.issues += find_duplicates([i for i in res.invoices if i.extractor != "none"])
    if gstr2b is not None:
        dup_sources = {i.source for i in res.issues if i.code == "DUPLICATE"}
        books = [
            i for i in res.invoices
            if i.source not in dup_sources and i.invoice_no and i.doc_type == "tax invoice"
        ]  # fmt: skip
        res.recon = reconcile(books, gstr2b)
    return res

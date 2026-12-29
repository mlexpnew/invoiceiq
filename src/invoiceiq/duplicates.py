"""Duplicate invoices: the most common way ITC gets claimed twice.

Exact duplicate: same supplier and same invoice number after normalising formatting
("INV/007" and "inv-7" are the same document) within one financial year, because
suppliers may restart numbering every April. Possible duplicate: same supplier, same
total and same date under a different number, which usually means a re-issued copy.
"""

from __future__ import annotations

import re
from datetime import date

from .models import Invoice, Issue, Severity


def normalize_invoice_no(no: str) -> str:
    """Split into letter and number groups, ignoring case, separators and leading zeros.

    Groups stay apart, so INV/1/11 and INV/11/1 remain two different invoices.
    """
    return "-".join(
        str(int(g)) if g.isdigit() else g for g in re.findall(r"[A-Z]+|[0-9]+", no.upper())
    )


def financial_year(d: date | None) -> int | None:
    """Starting year of the Indian financial year (April to March)."""
    return None if d is None else d.year if d.month >= 4 else d.year - 1


def find_duplicates(invoices: list[Invoice]) -> list[Issue]:
    issues: list[Issue] = []
    seen_no: dict[tuple, Invoice] = {}
    seen_amount: dict[tuple, Invoice] = {}
    for inv in invoices:
        key = (
            inv.supplier_gstin,
            normalize_invoice_no(inv.invoice_no),
            financial_year(inv.invoice_date),
        )
        if inv.invoice_no and key in seen_no:
            first = seen_no[key]
            issues.append(
                Issue(
                    code="DUPLICATE",
                    severity=Severity.ERROR,
                    message=f"same supplier and invoice number as {first.source}",
                    source=inv.source,
                    invoice_no=inv.invoice_no,
                )
            )
            continue
        seen_no[key] = inv

        amount_key = (inv.supplier_gstin, inv.invoice_date, round(inv.total, 0))
        if inv.total > 0 and inv.invoice_date and amount_key in seen_amount:
            first = seen_amount[amount_key]
            issues.append(
                Issue(
                    code="POSSIBLE_DUPLICATE",
                    severity=Severity.WARNING,
                    message=(
                        f"same supplier, date and total as {first.source} "
                        f"({first.invoice_no}) under a different number"
                    ),
                    source=inv.source,
                    invoice_no=inv.invoice_no,
                )
            )
        else:
            seen_amount.setdefault(amount_key, inv)
    return issues

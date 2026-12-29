"""Ready-to-send follow-up emails for suppliers whose invoices put your ITC at risk."""

from __future__ import annotations

from collections import defaultdict

from .models import ReconRow, ReconStatus

ASK = {
    ReconStatus.MISSING_IN_2B: "not in our GSTR-2B: please report it in your GSTR-1",
    ReconStatus.VALUE_MISMATCH: "tax differs from what you reported: please check and amend",
}


def followups(rows: list[ReconRow], company: str = "") -> dict[str, dict[str, str]]:
    """GSTIN -> supplier, subject and body, highest credit at risk first.

    ITC marked unavailable is left out: that is a rule on the portal, and the supplier
    cannot fix it.
    """
    grouped: dict[str, list[ReconRow]] = defaultdict(list)
    for r in rows:
        if r.itc_at_risk > 0 and r.status in ASK and r.supplier_gstin:
            grouped[r.supplier_gstin].append(r)
    ranked = sorted(grouped.items(), key=lambda kv: -sum(r.itc_at_risk for r in kv[1]))
    out = {}
    for gstin, items in ranked:
        name = next((r.supplier_name for r in items if r.supplier_name), "Supplier")
        lines = [
            f"{n}. Invoice {r.invoice_no}"
            + (f" dated {r.invoice_date:%d %b %Y}" if r.invoice_date else "")
            + f", GST Rs. {r.books_tax:,.2f}: {ASK[r.status]}."
            for n, r in enumerate(items, 1)
        ]
        total = sum(r.itc_at_risk for r in items)
        out[gstin] = {
            "supplier": name,
            "subject": f"GST credit pending on {len(items)} invoice{'s'[: len(items) > 1]}",
            "body": "\n".join(
                [f"Dear {name},", "", "We matched our purchases with GSTR-2B and found:", "",
                 *lines, "",
                 f"Input tax credit of Rs. {total:,.2f} is on hold until this is corrected. "
                 "Please confirm the date by which you will update your return.",
                 "", "Regards,", company or "Accounts team"]
            ),
        }  # fmt: skip
    return out

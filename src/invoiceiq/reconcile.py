"""Reconcile the purchase register against GSTR-2B.

GSTR-2B is what suppliers actually reported to the GST portal. ITC is claimable only for
invoices that appear there, so every invoice in the books but missing from 2B is tax
credit at risk, and the supplier needs a follow-up before the return is filed.
"""

from __future__ import annotations

import csv
import io
import json
import math
import re
from collections import defaultdict
from datetime import date, datetime

from .duplicates import financial_year, normalize_invoice_no
from .models import Invoice, ReconRow, ReconStatus
from .text import clean

TAX_TOLERANCE = 1.0
HEADS = ("igst", "cgst", "sgst")
CSV_REQUIRED = {"gstin", "invoice_no"}


class Gstr2bError(ValueError):
    """The GSTR-2B file cannot be used; the message is safe to show to the user."""


class Gstr2bEntry(dict):
    """gstin, name, invoice_no, invoice_date, taxable, tax (and per head), itc_available, kind."""


def _parse_date(s: str) -> date | None:
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s.strip(), fmt).date()
        except (ValueError, AttributeError):
            continue
    return None


def _num(value) -> float:
    n = float(str(value or 0).replace(",", "").strip() or 0)
    if not math.isfinite(n):
        raise ValueError(f"{value} is not a number")
    return n


def load_gstr2b(raw: bytes | str, filename: str = "") -> list[Gstr2bEntry]:
    """Read the portal's GSTR-2B JSON, or a flat CSV export of it.

    Raises Gstr2bError instead of returning an empty list for a wrong file: with an empty
    portal side, every invoice would be reported as missing.
    """
    try:
        text = raw.decode("utf-8-sig") if isinstance(raw, bytes) else raw
        if filename.lower().endswith(".csv") or not text.lstrip().startswith("{"):
            return _from_csv(text)
        return _from_json(json.loads(text))
    except Gstr2bError:
        raise
    except UnicodeDecodeError as exc:
        raise Gstr2bError("GSTR-2B file is not text: upload the portal JSON or a CSV") from exc
    except json.JSONDecodeError as exc:
        raise Gstr2bError(f"GSTR-2B file is not valid JSON (line {exc.lineno})") from exc
    except (ValueError, TypeError, AttributeError, csv.Error) as exc:
        raise Gstr2bError(f"GSTR-2B file has unexpected content: {exc}") from exc


def _from_json(data: dict) -> list[Gstr2bEntry]:
    docdata = (data.get("data") or data).get("docdata")
    if not isinstance(docdata, dict):
        raise Gstr2bError("no 'docdata' section: this is not a GSTR-2B JSON from the portal")
    invoices = [
        _entry(sup, inv, "invoice")
        for sup in docdata.get("b2b") or []
        for inv in sup.get("inv") or []
    ]
    # An amendment (b2ba) replaces the original invoice it names
    for sup in docdata.get("b2ba") or []:
        for inv in sup.get("inv") or []:
            entry = _entry(sup, inv, "invoice")
            old = {normalize_invoice_no(str(inv.get(k) or "")) for k in ("oinum", "inum")}
            years = {financial_year(_parse_date(inv.get(k) or "")) for k in ("oidt", "dt")}
            invoices = [
                e for e in invoices
                if e["gstin"] != entry["gstin"]
                or normalize_invoice_no(e["invoice_no"]) not in old
                or financial_year(e["invoice_date"]) not in years
            ]  # fmt: skip
            invoices.append(entry)
    notes = [
        _entry(sup, note, "credit_note", number="ntnum")
        for sup in docdata.get("cdnr") or []
        for note in sup.get("nt") or []
        if str(note.get("typ", "C")).upper().startswith("C")
    ]
    return invoices + notes


def _entry(sup: dict, doc: dict, kind: str, number: str = "inum") -> Gstr2bEntry:
    items = doc.get("items") or []
    heads = {h: round(sum(_num(i.get(h)) for i in items), 2) for h in HEADS}
    return Gstr2bEntry(
        gstin=str(sup.get("ctin", "")).upper(),
        name=clean(str(sup.get("trdnm", ""))),
        invoice_no=clean(str(doc.get(number, ""))),
        invoice_date=_parse_date(doc.get("dt", "")),
        taxable=round(sum(_num(i.get("txval")) for i in items), 2),
        tax=round(sum(heads.values()), 2),
        itc_available=str(doc.get("itcavl", "Y")).upper() != "N",
        kind=kind,
        **heads,
    )


def _from_csv(text: str) -> list[Gstr2bEntry]:
    reader = csv.DictReader(io.StringIO(text))
    columns = {(c or "").strip().lower() for c in reader.fieldnames or []}
    missing = CSV_REQUIRED - columns
    if not columns & set(HEADS):
        missing = missing | {"igst / cgst / sgst"}
    if missing:
        raise Gstr2bError(f"GSTR-2B CSV is missing columns: {', '.join(sorted(missing))}")
    out = []
    for row in reader:
        r = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
        heads = {h: round(_num(r.get(h)), 2) for h in HEADS}
        out.append(
            Gstr2bEntry(
                gstin=r.get("gstin", "").upper(),
                name=clean(r.get("supplier_name", "")),
                invoice_no=clean(r.get("invoice_no", "")),
                invoice_date=_parse_date(r.get("invoice_date", "")),
                taxable=_num(r.get("taxable_value")),
                tax=round(sum(heads.values()), 2),
                itc_available=r.get("itc_available", "Y").upper() not in ("N", "NO"),
                kind="invoice",
                **heads,
            )
        )
    return out


def _find(inv: Invoice, candidates: list[int], gstr2b: list[Gstr2bEntry]) -> int | None:
    """Same number and same financial year; an unknown date on either side is accepted."""
    year = financial_year(inv.invoice_date)
    for i in candidates:
        portal_year = financial_year(gstr2b[i]["invoice_date"])
        if year is None or portal_year is None or year == portal_year:
            return i
    return None


def reconcile(books: list[Invoice], gstr2b: list[Gstr2bEntry]) -> list[ReconRow]:
    portal: dict[tuple[str, str], list[int]] = defaultdict(list)
    squashed: dict[tuple[str, str], list[int]] = defaultdict(list)
    for i, e in enumerate(gstr2b):
        if e.get("kind", "invoice") == "invoice":
            portal[(e["gstin"], normalize_invoice_no(e["invoice_no"]))].append(i)
            squashed[(e["gstin"], _squash(e["invoice_no"]))].append(i)
    rows: list[ReconRow] = []
    used: set[int] = set()

    def free(ids: list[int]) -> list[int]:
        return [i for i in ids if i not in used]

    # Exact numbers claim their portal entry first, so a looser match can never take it
    found: dict[int, int] = {}
    for n, inv in enumerate(books):
        key = (inv.supplier_gstin, normalize_invoice_no(inv.invoice_no))
        if (hit := _find(inv, free(portal.get(key, [])), gstr2b)) is not None:
            found[n] = hit
            used.add(hit)
    for n, inv in enumerate(books):
        if n in found:
            continue
        # Some suppliers type SO001226-27 on the portal for SO/0012/26-27: accept that only
        # when the tax agrees too
        key = (inv.supplier_gstin, _squash(inv.invoice_no))
        same_tax = [
            i for i in free(squashed.get(key, []))
            if abs(gstr2b[i]["tax"] - inv.total_tax) <= TAX_TOLERANCE
        ]  # fmt: skip
        if (hit := _find(inv, same_tax, gstr2b)) is not None:
            found[n] = hit
            used.add(hit)

    for n, inv in enumerate(books):
        base = dict(
            source=inv.source,
            supplier_gstin=inv.supplier_gstin,
            supplier_name=inv.supplier_name,
            invoice_no=inv.invoice_no,
            invoice_date=inv.invoice_date,
            books_tax=inv.total_tax,
        )
        if n not in found:
            rows.append(
                ReconRow(
                    status=ReconStatus.MISSING_IN_2B,
                    itc_at_risk=inv.total_tax,
                    note="supplier has not reported this invoice: ask them to file GSTR-1",
                    **base,
                )
            )
            continue
        e = gstr2b[found[n]]
        diff = round(inv.total_tax - e["tax"], 2)
        # Compare head by head: IGST credit is not CGST credit even when the sums agree
        excess = {h: round(getattr(inv, h) - e.get(h, 0.0), 2) for h in HEADS}
        if not e["itc_available"]:
            status, risk, note = (
                ReconStatus.ITC_UNAVAILABLE,
                inv.total_tax,
                "reported, but marked ITC not available in 2B",
            )
        elif abs(diff) > TAX_TOLERANCE:
            status, risk = ReconStatus.VALUE_MISMATCH, max(diff, 0.0)
            note = f"books {inv.total_tax:,.2f} vs portal {e['tax']:,.2f}: confirm with supplier"
        elif any(abs(x) > TAX_TOLERANCE for x in excess.values()):
            status = ReconStatus.VALUE_MISMATCH
            risk = round(sum(x for x in excess.values() if x > 0), 2)
            note = "same tax, different heads (IGST vs CGST/SGST): one side must be corrected"
        else:
            status, risk, note = ReconStatus.MATCHED, 0.0, ""
        portal_date = e["invoice_date"]
        if status is ReconStatus.MATCHED and portal_date and portal_date != inv.invoice_date:
            note = f"date differs: portal shows {e['invoice_date']}"
        rows.append(
            ReconRow(
                status=status, gstr2b_tax=e["tax"], difference=diff, itc_at_risk=risk,
                note=note, itc_available=e["itc_available"], **base,
            )
        )  # fmt: skip
    for i, e in enumerate(gstr2b):
        if i in used:
            continue
        credit = e.get("kind") == "credit_note"
        tax = -e["tax"] if credit else e["tax"]
        rows.append(
            ReconRow(
                status=ReconStatus.CREDIT_NOTE if credit else ReconStatus.MISSING_IN_BOOKS,
                supplier_gstin=e["gstin"],
                supplier_name=e["name"],
                invoice_no=e["invoice_no"],
                invoice_date=e["invoice_date"],
                gstr2b_tax=tax,
                difference=-tax,
                itc_available=e["itc_available"],
                note="credit note from the supplier: reduce your ITC by this amount"
                if credit
                else "on the portal but not in your books: unrecorded purchase or wrong entry",
            )
        )
    return rows


def _squash(no: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", no.upper())


def summarize(rows: list[ReconRow]) -> dict:
    by_status: dict[str, int] = defaultdict(int)
    for r in rows:
        by_status[r.status.value] += 1
    chase: dict[str, dict] = {}
    for r in rows:
        if r.itc_at_risk > 0:
            c = chase.setdefault(
                r.supplier_gstin, {"supplier": r.supplier_name, "invoices": 0, "itc_at_risk": 0.0}
            )
            c["invoices"] += 1
            c["itc_at_risk"] = round(c["itc_at_risk"] + r.itc_at_risk, 2)
    return {
        "counts": dict(by_status),
        "itc_in_books": round(sum(r.books_tax for r in rows), 2),
        "itc_in_2b": round(
            sum(r.gstr2b_tax for r in rows if r.itc_available), 2
        ),
        "itc_at_risk": round(sum(r.itc_at_risk for r in rows), 2),
        "suppliers_to_chase": dict(
            sorted(chase.items(), key=lambda kv: kv[1]["itc_at_risk"], reverse=True)
        ),
    }

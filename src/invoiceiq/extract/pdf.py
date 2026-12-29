"""PDF to text. Text-layer PDFs only; scanned images are flagged, not guessed at."""

from __future__ import annotations

import io

from ..text import clean

MAX_PAGES = 50  # an invoice is short; this stops a huge file from tying up the server


class UnreadablePdf(ValueError):
    """Corrupt, password protected or far too long to be an invoice."""


def pdf_text(data: bytes) -> str:
    import pdfplumber
    from pdfminer.pdfdocument import PDFPasswordIncorrect

    try:
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            if len(pdf.pages) > MAX_PAGES:
                raise UnreadablePdf(f"{len(pdf.pages)} pages, the limit is {MAX_PAGES}")
            return clean("\n".join(page.extract_text() or "" for page in pdf.pages))
    except UnreadablePdf:
        raise
    except Exception as exc:  # pdfminer raises many unrelated types on damaged files
        if isinstance(exc, PDFPasswordIncorrect) or any(
            isinstance(a, PDFPasswordIncorrect) for a in exc.args
        ):
            raise UnreadablePdf("password protected: remove the password and retry") from exc
        raise UnreadablePdf("damaged or not a real PDF: ask the supplier for a new copy") from exc

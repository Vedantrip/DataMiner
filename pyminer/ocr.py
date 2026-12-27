from __future__ import annotations

import re
from pathlib import Path

MIN_CHARS_PER_PAGE = 120
# Share of characters that must be letters. Clean prose sits near 0.7 to 0.8.
# A scan with broken text falls below 0.55.
MIN_LETTER_RATIO = 0.55


def text_quality(text: str, pages: int) -> dict:
    """Measure how readable the extracted text is. Low values suggest a scan."""
    text = text or ""
    letters = sum(1 for char in text if char.isalpha())
    words = len(re.findall(r"[A-Za-z\u0900-\u097f]{3,}", text))
    total = len(text)
    word_ratio = (words * 3) / total if total else 0.0
    letter_ratio = letters / total if total else 0.0
    chars_per_page = total / pages if pages else total
    replacement_ratio = text.count("\ufffd") / total if total else 0.0
    score = 0.0
    if total:
        score = min(1.0, chars_per_page / 800.0) * 0.5
        score += min(1.0, word_ratio / 0.5) * 0.4
        score += (1.0 - min(1.0, replacement_ratio * 20)) * 0.1
    needs_ocr = pages > 0 and (
        chars_per_page < MIN_CHARS_PER_PAGE
        or letter_ratio < MIN_LETTER_RATIO
        or replacement_ratio > 0.02
    )
    return {
        "score": round(score, 3),
        "chars_per_page": round(chars_per_page, 1),
        "word_ratio": round(word_ratio, 3),
        "letter_ratio": round(letter_ratio, 3),
        "letters": letters,
        "needs_ocr": bool(needs_ocr),
    }


_WINDOWS_TESSERACT_PATHS = (
    r"C:\Program Files\Tesseract-OCR\tesseract.exe",
    r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
)


def _find_tesseract(pytesseract) -> None:
    """Point pytesseract at the Tesseract program when it is not on PATH."""
    import os
    import shutil

    current = pytesseract.pytesseract.tesseract_cmd
    # The default value is the bare name "tesseract", so check that it runs.
    if current and (os.path.isfile(current) or shutil.which(current)):
        return
    found = shutil.which("tesseract")
    if found:
        pytesseract.pytesseract.tesseract_cmd = found
        return
    for raw in _WINDOWS_TESSERACT_PATHS:
        if os.path.isfile(raw):
            pytesseract.pytesseract.tesseract_cmd = raw
            return
    local = os.environ.get("LOCALAPPDATA")
    if local:
        raw = os.path.join(local, "Programs", "Tesseract-OCR", "tesseract.exe")
        if os.path.isfile(raw):
            pytesseract.pytesseract.tesseract_cmd = raw


def ocr_available() -> tuple[bool, str]:
    try:
        import pytesseract  # noqa: F401
        import pymupdf  # noqa: F401
    except ImportError as exc:
        return False, (
            f"OCR needs PyMuPDF and pytesseract ({exc}). Run: pip install -r requirements.txt"
        )
    try:
        import pytesseract

        _find_tesseract(pytesseract)
        pytesseract.get_tesseract_version()
    except Exception:
        return False, (
            "The Tesseract program is not installed or not on PATH. "
            "Install it from https://github.com/UB-Mannheim/tesseract/wiki, then try again."
        )
    return True, ""


def ocr_pdf(path: Path, *, lang: str = "eng", dpi: int = 200, max_pages: int | None = None) -> tuple[str, int, str]:
    """Read a PDF again with OCR. Returns (text, pages, error)."""
    ok, message = ocr_available()
    if not ok:
        return "", 0, message
    try:
        import pymupdf
        import pytesseract
        from PIL import Image
        import io
    except ImportError as exc:
        return "", 0, f"OCR import failed: {exc}"

    chunks = []
    pages = 0
    try:
        with pymupdf.open(path) as doc:
            pages = doc.page_count
            limit = min(pages, max_pages) if max_pages else pages
            for page_no in range(limit):
                page = doc.load_page(page_no)
                pixmap = page.get_pixmap(dpi=dpi)
                image = Image.open(io.BytesIO(pixmap.tobytes("png")))
                text = pytesseract.image_to_string(image, lang=lang)
                if text.strip():
                    chunks.append(f"\n[PAGE {page_no + 1}]\n{text}")
    except Exception as exc:
        return "\n".join(chunks), pages, f"OCR failed: {exc}"
    return "\n".join(chunks), pages, ""

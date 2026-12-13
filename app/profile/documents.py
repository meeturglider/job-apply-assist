"""Read the text out of an uploaded resume file (PDF, Word, Markdown or plain text).

Uploads are untrusted, so every format is bounded: file size, PDF page count, and the
uncompressed size of a Word file (a .docx is a zip archive and could be a zip bomb).
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

MAX_FILE_BYTES = 5_000_000
MAX_PDF_PAGES = 20
MAX_DOCX_UNCOMPRESSED_BYTES = 30_000_000
MIN_TEXT_CHARS = 200

TEXT_SUFFIXES = {".md", ".markdown", ".txt"}
SUPPORTED_SUFFIXES = TEXT_SUFFIXES | {".pdf", ".docx"}
# Bullet characters that PDF and Word exports commonly produce.
_BULLETS = (
    "\u2022",  # bullet
    "\u25cf",  # black circle
    "\u25aa",  # small black square
    "\u25e6",  # white bullet
    "\u2023",  # triangular bullet
    "\u2219",  # bullet operator
    "\u00b7",  # middle dot
    "\uf0b7",  # Symbol-font bullet from Word exports
    "\uf0a7",  # Wingdings square from Word exports
    "\uf076",  # Wingdings diamond from Word exports
    "\u2013",  # en dash
    "\u2014",  # em dash
)


class ResumeFileError(ValueError):
    """The file cannot be used as a resume; the message is safe to show the user."""


def resume_suffix(filename: str) -> str:
    suffix = Path(filename or "").suffix.casefold()
    if suffix == ".doc":
        raise ResumeFileError("Old .doc files are not supported. Save it as .docx or PDF.")
    if suffix not in SUPPORTED_SUFFIXES:
        raise ResumeFileError("Upload a PDF, Word (.docx), Markdown or text resume.")
    return suffix


def extract_resume_text(data: bytes, filename: str) -> str:
    """Return the resume's text, with list items marked as "* " bullets."""
    suffix = resume_suffix(filename)
    if not data:
        raise ResumeFileError("The uploaded file is empty.")
    if len(data) > MAX_FILE_BYTES:
        raise ResumeFileError("The resume file must be 5 MB or smaller.")
    if suffix in TEXT_SUFFIXES:
        text = data.decode("utf-8", errors="replace")
    elif suffix == ".pdf":
        text = _pdf_text(data)
    else:
        text = _docx_text(data)
    text = _normalise(text)
    if len(text) < MIN_TEXT_CHARS:
        if suffix == ".pdf":
            raise ResumeFileError(
                "No readable text was found in that PDF. It may be a scanned image; "
                "upload a text-based PDF or a Word file."
            )
        raise ResumeFileError("That file has too little text to be a resume.")
    return text


def _pdf_text(data: bytes) -> str:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise ResumeFileError("That PDF is password-protected. Upload an unlocked copy.")
        if len(reader.pages) > MAX_PDF_PAGES:
            raise ResumeFileError(f"The PDF has more than {MAX_PDF_PAGES} pages.")
        return "\n".join(page.extract_text() or "" for page in reader.pages)
    except ResumeFileError:
        raise
    except (PdfReadError, ValueError, KeyError, TypeError) as exc:
        raise ResumeFileError("That PDF could not be read. Try exporting it again.") from exc


def _docx_text(data: bytes) -> str:
    from docx import Document

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if sum(item.file_size for item in archive.infolist()) > MAX_DOCX_UNCOMPRESSED_BYTES:
                raise ResumeFileError("That Word file is too large to process.")
        document = Document(io.BytesIO(data))
    except ResumeFileError:
        raise
    except (zipfile.BadZipFile, KeyError, ValueError) as exc:
        raise ResumeFileError("That Word file could not be read. Save it again as .docx.") from exc

    lines: list[str] = []
    for paragraph in document.paragraphs:
        text = paragraph.text.strip()
        if not text:
            lines.append("")
            continue
        style = (paragraph.style.name if paragraph.style is not None else "").casefold()
        numbered = paragraph._p.pPr is not None and paragraph._p.pPr.numPr is not None
        is_list = "list" in style or numbered
        lines.append(f"* {text}" if is_list else text)
    for table in document.tables:
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
            if cells:
                lines.append(" | ".join(dict.fromkeys(cells)))
    return "\n".join(lines)


def _normalise(text: str) -> str:
    lines: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = " ".join(raw.split())
        for bullet in _BULLETS:
            if line.startswith(bullet + " ") or (line.startswith(bullet) and len(line) > 1):
                line = "* " + line[len(bullet) :].strip()
                break
        if line.startswith("- "):
            line = "* " + line[2:].strip()
        lines.append(line)
    return "\n".join(lines).strip()

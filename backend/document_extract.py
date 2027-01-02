"""
Document text extraction for PDF and DOCX files.

Text-rich documents feed the text analysis pipeline; scanned or visual
PDFs fall back to a first-page render so the vision pipeline can describe them.
"""

from io import BytesIO
from typing import Any, Dict, Optional

from PIL import Image

try:
    import pypdfium2 as pdfium
    HAVE_PDF = True
except ImportError:
    HAVE_PDF = False

try:
    from docx import Document as DocxDocument
    HAVE_DOCX = True
except ImportError:
    HAVE_DOCX = False

# Below this much extracted text, a PDF is treated as visual/scanned
TEXT_RICH_THRESHOLD = 100
# Cap extraction cost on huge documents
MAX_PDF_PAGES = 15


def extract_pdf(contents: bytes) -> Dict[str, Any]:
    """
    Extract text from a PDF; also render page 1 for visual fallback.

    Returns {"text": str, "pages": int, "first_page_image": PIL.Image|None}
    or {"error": str}.
    """
    if not HAVE_PDF:
        return {"error": "pypdfium2 not installed"}
    pdf = None
    try:
        pdf = pdfium.PdfDocument(contents)
        n_pages = len(pdf)
        texts = []
        for i in range(min(n_pages, MAX_PDF_PAGES)):
            try:
                page = pdf[i]
                textpage = page.get_textpage()
                texts.append(textpage.get_text_range())
                textpage.close()
                page.close()
            except Exception:
                continue
        text = "\n\n".join(t.strip() for t in texts if t and t.strip())

        first_page_image: Optional[Image.Image] = None
        if n_pages > 0:
            try:
                page = pdf[0]
                bitmap = page.render(scale=2.0)
                first_page_image = bitmap.to_pil().convert("RGB")
                page.close()
            except Exception:
                first_page_image = None

        return {"text": text, "pages": n_pages, "first_page_image": first_page_image}
    except Exception as e:
        return {"error": f"PDF extraction failed: {e}"}
    finally:
        if pdf is not None:
            try:
                pdf.close()
            except Exception:
                pass


def extract_docx(contents: bytes) -> Dict[str, Any]:
    """Extract text from a DOCX file, including basic table content."""
    if not HAVE_DOCX:
        return {"error": "python-docx not installed"}
    try:
        doc = DocxDocument(BytesIO(contents))
        parts = [p.text for p in doc.paragraphs if p.text and p.text.strip()]
        for table in doc.tables:
            for row in table.rows:
                cells = [c.text.strip() for c in row.cells if c.text and c.text.strip()]
                if cells:
                    parts.append(" | ".join(cells))
        return {"text": "\n".join(parts), "pages": None, "first_page_image": None}
    except Exception as e:
        return {"error": f"DOCX extraction failed: {e}"}


def extract_document(filename: str, contents: bytes) -> Dict[str, Any]:
    """Dispatch by extension. Result always has text/pages/first_page_image or error."""
    lower = filename.lower()
    if lower.endswith(".pdf"):
        return extract_pdf(contents)
    if lower.endswith(".docx"):
        return extract_docx(contents)
    return {"error": "Unsupported document type"}


def is_text_rich(result: Dict[str, Any]) -> bool:
    return bool(result.get("text")) and len(result["text"].strip()) >= TEXT_RICH_THRESHOLD

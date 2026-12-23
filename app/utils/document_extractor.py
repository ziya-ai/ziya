"""
Document extraction utilities for PDF, DOC/DOCX, and XLS/XLSX files.

This module provides functions to extract text content from various document formats
so they can be meaningfully included in the context for the LLM.
"""

import os
import io
import base64
import threading
from typing import Optional, Dict, Any, List
import logging
from functools import lru_cache

from app.utils.logging_utils import logger


class NoExtractableTextError(RuntimeError):
    """A document has no extractable text and no usable image fallback.

    Distinguished from a generic RuntimeError so the upload route can map
    it to a typed 422 (unprocessable document — a client-side condition)
    rather than a 500 (server fault).  Subclasses RuntimeError so existing
    ``except RuntimeError`` handlers continue to catch it.
    """


# Track which libraries are available
_LIBRARIES_CHECKED = False
_AVAILABLE_LIBRARIES = {
    'pypdf2': False,
    'pdfplumber': False,
    'python_docx': False,
    'openpyxl': False,
    'xlrd': False,
    'pandas': False,
    'python_pptx': False
}

# Cache for extracted document content
# Key: (file_path, mtime), Value: extracted text
_DOCUMENT_CACHE: Dict[tuple, str] = {}
_CACHE_MAX_SIZE = 100  # Maximum number of documents to cache
# PenPal #131/#149 [CWE-667]: _DOCUMENT_CACHE is mutated from >1 real
# thread — the background TokenCalculation thread and the async request
# path both call extract_document_text(). The check-evict-insert below is
# a straight-line sequence with no natural yield, so it is GIL-safe in
# practice today; this lock closes the window in principle (two threads
# selecting the same `oldest` key -> double `del` -> KeyError) and future-
# proofs against a yield being introduced. Held only around the O(1) dict
# ops, never across the slow extraction, so it does not serialize I/O.
_DOCUMENT_CACHE_LOCK = threading.Lock()

def _check_libraries():
    """Check which document processing libraries are available."""
    global _LIBRARIES_CHECKED, _AVAILABLE_LIBRARIES
    
    if _LIBRARIES_CHECKED:
        return
    
    # Check PDF libraries
    try:
        import pypdf
        _AVAILABLE_LIBRARIES['pypdf'] = True
        # pypdf warns once per malformed xref entry it repairs (hundreds
        # per bad PDF).  See app/utils/pdf_noise.py.
        from app.utils.pdf_noise import quiet_pypdf_repair_warnings
        quiet_pypdf_repair_warnings()
    except ImportError:
        pass
    
    try:
        import pdfplumber
        _AVAILABLE_LIBRARIES['pdfplumber'] = True
        # pdfminer (pdfplumber's engine) warns once per font when a PDF's
        # font descriptor lacks FontBBox — which every Skia/Chromium PDF
        # does, including Ziya's own exports — flooding the console with
        # a non-actionable, gracefully-handled condition.  Install the
        # message-targeted filter (other pdfminer warnings stay visible).
        from app.utils.pdf_noise import install_pdfminer_noise_filter
        install_pdfminer_noise_filter()
    except ImportError:
        pass
    
    # Check Word document libraries
    try:
        import docx
        _AVAILABLE_LIBRARIES['python_docx'] = True
    except ImportError:
        pass
    
    # Check Excel libraries
    try:
        import openpyxl
        _AVAILABLE_LIBRARIES['openpyxl'] = True
    except ImportError:
        pass
    
    try:
        import xlrd
        _AVAILABLE_LIBRARIES['xlrd'] = True
    except ImportError:
        pass
    
    try:
        import pandas
        _AVAILABLE_LIBRARIES['pandas'] = True
    except ImportError:
        pass
    
    try:
        import pptx
        _AVAILABLE_LIBRARIES['python_pptx'] = True
    except ImportError:
        pass
    
    _LIBRARIES_CHECKED = True
    
    # Log available libraries
    available = [lib for lib, avail in _AVAILABLE_LIBRARIES.items() if avail]
    if available:
        logger.info(f"Document extraction libraries available: {', '.join(available)}")
    else:
        logger.warning("No document extraction libraries found. Install with: pip install pypdf pdfplumber python-docx openpyxl pandas python-pptx")

def is_document_file(file_path: str) -> bool:
    """
    Check if a file is a supported document type.
    
    Args:
        file_path: Path to the file
        
    Returns:
        True if the file is a supported document type
    """
    # Extension first.  This runs for every file read, and the library probe
    # below imports pandas and pdfplumber, which takes seconds on a cold
    # start; a non-document path must not pay for it.
    if archive_kind(file_path):
        # Read with the standard library; no optional dependency involved.
        return os.path.exists(file_path)
    ext = os.path.splitext(file_path)[1].lower()
    supported_extensions = {'.pdf', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx'}
    if ext not in supported_extensions:
        return False

    _check_libraries()

    # If no libraries are available, don't treat any files as documents
    if not any(_AVAILABLE_LIBRARIES.values()):
        return False

    return os.path.exists(file_path)


def _pcap_upload_handler(tmp_path: str, filename: str) -> dict:
    from app.utils.pcap_analyzer import analyze_pcap_file, is_pcap_supported
    import json as _json
    if not is_pcap_supported():
        raise RuntimeError("Scapy is not installed. Install with: pip install scapy")
    result = analyze_pcap_file(tmp_path, operation="summary")
    if isinstance(result, dict) and result.get("error"):
        raise RuntimeError(result.get("message", result["error"]))
    summary_text = _json.dumps(result, indent=2) if isinstance(result, dict) else str(result)
    return {
        "text": f"# PCAP summary: {filename}\n\n```json\n{summary_text}\n```\n",
        "chars": len(summary_text),
    }


def _document_upload_handler(tmp_path: str, filename: str) -> dict:
    text = extract_document_text(tmp_path)
    if text is None:
        ext = os.path.splitext(tmp_path)[1].lower()
        _check_libraries()
        if any(_AVAILABLE_LIBRARIES.values()):
            if ext == '.pdf':
                page_images = extract_pdf_page_images(tmp_path)
                if page_images:
                    return {
                        "text": None,
                        "chars": 0,
                        "images": page_images,
                        "message": f"No readable text found. Extracted {len(page_images)} page image(s) from the PDF.",
                    }
            raise NoExtractableTextError(
                f"Could not extract readable text from {filename}. "
                "The document may be a scanned image without a text layer, or may be empty."
            )
        raise RuntimeError(
            f"Could not extract text from {filename}. "
            "Ensure required libraries are installed: pip install pypdf pdfplumber python-docx openpyxl python-pptx"
        )
    return {"text": text, "chars": len(text)}


def _zip_upload_handler(tmp_path: str, filename: str) -> dict:
    unsafe = _check_document_safe_to_extract(tmp_path, '.zip')
    if unsafe:
        raise NoExtractableTextError(f"Refusing to read {filename}: {unsafe}")
    text = extract_zip_text(tmp_path, display_name=filename)
    if text is None:
        raise NoExtractableTextError(
            f"Could not read {filename}: it is not a valid ZIP archive."
        )
    return {"text": text, "chars": len(text)}


def _tar_upload_handler(tmp_path: str, filename: str) -> dict:
    unsafe = _check_document_safe_to_extract(tmp_path, '.tar')
    if unsafe:
        raise NoExtractableTextError(f"Refusing to read {filename}: {unsafe}")
    text, reason = _render_tar(tmp_path, display_name=filename)
    if text is None:
        raise NoExtractableTextError(f"Could not read {filename}: {reason}.")
    return {"text": text, "chars": len(text)}


# Registry: maps lowercase extension (with dot) to a handler callable.
# Each handler receives (tmp_path: str, filename: str) and returns a dict
# with at least {"text": str, "chars": int}.  To add support for a new
# file type, register it here — no other file needs to change.
UPLOAD_HANDLER_REGISTRY: dict = {
    ext: _document_upload_handler
    for ext in ('.pdf', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx')
}
UPLOAD_HANDLER_REGISTRY.update({
    ext: _pcap_upload_handler
    for ext in ('.pcap', '.pcapng', '.cap')
})
UPLOAD_HANDLER_REGISTRY['.zip'] = _zip_upload_handler
# The upload route keys on the last extension only, so 'logs.tar.gz' arrives
# as '.gz'.  The handler reads the content: a .gz/.bz2/.xz that does not
# hold a tar is refused with a message.
UPLOAD_HANDLER_REGISTRY.update({
    ext: _tar_upload_handler
    for ext in ('.tar', '.tgz', '.tbz', '.tbz2', '.txz', '.gz', '.bz2', '.xz')
})


def get_supported_upload_extensions() -> list:
    """Return sorted list of extensions (without dot) handled by the registry."""
    return sorted(ext.lstrip('.') for ext in UPLOAD_HANDLER_REGISTRY)


def is_tool_backed_file(file_path: str) -> bool:
    """
    Check if a file has specialized tool support (like pcap files).
    These files should be marked with -1 tokens to indicate tool availability.
    """
    ext = os.path.splitext(file_path)[1].lower()
    tool_backed_extensions = {'.pcap', '.pcapng', '.cap', '.dmp'}
    return ext in tool_backed_extensions

def extract_pdf_text(file_path: str) -> Optional[str]:
    """
    Extract text from a PDF file.
    
    Args:
        file_path: Path to the PDF file
        
    Returns:
        Extracted text or None if extraction failed
    """
    _check_libraries()
    
    # Large-PDF RAG path: if the file exceeds the configured size/page
    # threshold, return a stub (metadata + outline + first/last pages +
    # instructions) instead of the full extracted text.  The agent can
    # then pull specific pages or search the document via the
    # pdf_read_pages / pdf_search / pdf_outline MCP tools.
    try:
        from app.utils.pdf_rag import should_use_pdf_rag, get_pdf_stub
        if should_use_pdf_rag(file_path):
            stub = get_pdf_stub(file_path)
            if stub:
                logger.info(
                    f"PDF {file_path} routed through RAG stub "
                    f"(returning outline + excerpts instead of full text)"
                )
                return stub
            logger.warning(
                f"PDF {file_path} flagged as large but stub generation failed; "
                f"falling back to full extraction"
            )
    except Exception as e:
        logger.warning(f"PDF RAG check failed for {file_path}: {e} — falling back to atomic extraction")

    # Try pdfplumber first (better text extraction)
    if _AVAILABLE_LIBRARIES['pdfplumber']:
        try:
            logger.debug(f"Using pdfplumber to extract from: {file_path}")
            import pdfplumber
            
            text_content = []
            with pdfplumber.open(file_path) as pdf:
                page_count = len(pdf.pages)
                for page in pdf.pages:
                    text = page.extract_text()
                    if text:
                        text_content.append(text)
            
            if text_content:
                logger.debug(f"pdfplumber: extracted text from {len(text_content)}/{page_count} pages")
            else:
                logger.warning(f"pdfplumber: opened {file_path} ({page_count} pages) but no text found — may be a scanned image")
            return '\n\n'.join(text_content) if text_content else None
            
        except Exception as e:
            logger.warning(f"pdfplumber failed for {file_path}: {e}")
    
    # Fallback to pypdf
    if _AVAILABLE_LIBRARIES['pypdf']:
        try:
            import pypdf
            
            text_content = []
            with open(file_path, 'rb') as file:
                pdf_reader = pypdf.PdfReader(file)
                for page in pdf_reader.pages:
                    text = page.extract_text()
                    if text:
                        text_content.append(text)
            
            return '\n\n'.join(text_content) if text_content else None
            
        except Exception as e:
            logger.warning(f"pypdf failed for {file_path}: {e}")
    
    logger.error(f"No PDF libraries available to extract text from {file_path}")
    return None


def extract_pdf_text_from_bytes(data: bytes) -> Optional[str]:
    """
    Extract text from in-memory PDF bytes (e.g. content fetched over HTTP).

    Mirrors extract_pdf_text but operates on a bytes buffer instead of a
    file path, so PDF content arriving via non-file transports (the fetch
    tool, API uploads held in memory) gets the same text extraction that
    local PDF files do.

    Args:
        data: Raw PDF file bytes.

    Returns:
        Extracted text, or None if no text could be extracted.
    """
    _check_libraries()

    # Try pdfplumber first (better text extraction)
    if _AVAILABLE_LIBRARIES['pdfplumber']:
        try:
            import pdfplumber
            text_content = []
            with pdfplumber.open(io.BytesIO(data)) as pdf:
                for page in pdf.pages:
                    text = page.extract_text()
                    if text:
                        text_content.append(text)
            if text_content:
                return '\n\n'.join(text_content)
        except Exception as e:
            logger.warning(f"pdfplumber failed on PDF bytes: {e}")

    # Fallback to pypdf
    if _AVAILABLE_LIBRARIES['pypdf']:
        try:
            import pypdf
            text_content = []
            pdf_reader = pypdf.PdfReader(io.BytesIO(data))
            for page in pdf_reader.pages:
                text = page.extract_text()
                if text:
                    text_content.append(text)
            return '\n\n'.join(text_content) if text_content else None
        except Exception as e:
            logger.warning(f"pypdf failed on PDF bytes: {e}")

    logger.error("No PDF libraries available to extract text from PDF bytes")
    return None


def extract_pdf_page_images(file_path: str, max_pages: int = 20, max_edge: int = 1568) -> Optional[List[Dict[str, Any]]]:
    """
    Render PDF pages as images.  Useful for scanned PDFs that contain no
    extractable text — the page images can be sent to a vision-capable model.

    Uses pypdfium2 (a pdfplumber dependency) to render each page.

    Args:
        file_path: Path to the PDF file.
        max_pages: Maximum number of pages to render.
        max_edge:  Maximum pixel dimension on the longer edge.

    Returns:
        A list of dicts ``{data, mediaType, page, width, height}`` where
        *data* is a base64-encoded JPEG string, or ``None`` on failure.
    """
    try:
        import pypdfium2 as pdfium
        from PIL import Image as PILImage
    except ImportError:
        logger.warning("pypdfium2 or Pillow not available — cannot render PDF pages as images")
        return None

    try:
        pdf = pdfium.PdfDocument(file_path)
    except Exception as e:
        logger.warning(f"pypdfium2 could not open {file_path}: {e}")
        return None

    page_count = len(pdf)
    if page_count == 0:
        pdf.close()
        return None

    pages_to_render = min(page_count, max_pages)
    logger.info(f"Rendering {pages_to_render}/{page_count} PDF pages as images from {file_path}")

    images: List[Dict[str, Any]] = []
    for i in range(pages_to_render):
        try:
            page = pdf[i]
            # Render at 150 DPI (good balance of quality vs size)
            bitmap = page.render(scale=150 / 72)
            pil_image = bitmap.to_pil()

            # Resize if larger than max_edge
            w, h = pil_image.size
            if max(w, h) > max_edge:
                scale = max_edge / max(w, h)
                pil_image = pil_image.resize(
                    (round(w * scale), round(h * scale)),
                    PILImage.LANCZOS,
                )
                w, h = pil_image.size

            buf = io.BytesIO()
            pil_image.save(buf, format="JPEG", quality=80)
            b64 = base64.b64encode(buf.getvalue()).decode("ascii")

            images.append({
                "data": b64,
                "mediaType": "image/jpeg",
                "page": i + 1,
                "width": w,
                "height": h,
            })
        except Exception as e:
            logger.warning(f"Failed to render page {i + 1} of {file_path}: {e}")

    pdf.close()
    return images if images else None


def extract_docx_text(file_path: str) -> Optional[str]:
    """
    Extract text from a DOCX file.
    
    Args:
        file_path: Path to the DOCX file
        
    Returns:
        Extracted text or None if extraction failed
    """
    _check_libraries()
    
    if not _AVAILABLE_LIBRARIES['python_docx']:
        logger.error(f"python-docx library not available to extract text from {file_path}")
        return None
    
    try:
        import docx
        
        doc = docx.Document(file_path)
        text_content = []
        
        for paragraph in doc.paragraphs:
            if paragraph.text.strip():
                text_content.append(paragraph.text)
        
        # Also extract text from tables
        for table in doc.tables:
            for row in table.rows:
                row_text = []
                for cell in row.cells:
                    if cell.text.strip():
                        row_text.append(cell.text.strip())
                if row_text:
                    text_content.append(' | '.join(row_text))
        
        return '\n\n'.join(text_content) if text_content else None
        
    except Exception as e:
        logger.error(f"Failed to extract text from DOCX {file_path}: {e}")
        return None

def extract_excel_text(file_path: str) -> Optional[str]:
    """
    Extract text from an Excel file (XLS or XLSX).
    
    Args:
        file_path: Path to the Excel file
        
    Returns:
        Extracted text or None if extraction failed
    """
    _check_libraries()
    
    # Try pandas first (handles both XLS and XLSX)
    if _AVAILABLE_LIBRARIES['pandas']:
        try:
            import pandas as pd
            
            # Read all sheets
            excel_file = pd.ExcelFile(file_path)
            text_content = []
            
            for sheet_name in excel_file.sheet_names:
                df = pd.read_excel(file_path, sheet_name=sheet_name)
                
                # Convert DataFrame to text representation
                sheet_text = f"Sheet: {sheet_name}\n"
                sheet_text += df.to_string(index=False, na_rep='')
                text_content.append(sheet_text)
            
            return '\n\n'.join(text_content) if text_content else None
            
        except Exception as e:
            logger.error(f"Failed to extract text from Excel {file_path}: {e}")
            return None
    
    logger.error(f"No Excel libraries available to extract text from {file_path}")
    return None

def extract_pptx_text(file_path: str) -> Optional[str]:
    """
    Extract text from a PowerPoint file (PPT or PPTX).
    
    Args:
        file_path: Path to the PowerPoint file
        
    Returns:
        Extracted text or None if extraction failed
    """
    _check_libraries()
    
    if not _AVAILABLE_LIBRARIES['python_pptx']:
        logger.error(f"python-pptx library not available to extract text from {file_path}")
        return None
    
    try:
        import pptx
        
        presentation = pptx.Presentation(file_path)
        text_content = []
        
        for slide_num, slide in enumerate(presentation.slides, 1):
            slide_text = f"Slide {slide_num}:"
            slide_content = []
            
            for shape in slide.shapes:
                if hasattr(shape, "text") and shape.text.strip():
                    slide_content.append(shape.text.strip())
            
            if slide_content:
                slide_text += "\n" + "\n".join(slide_content)
                text_content.append(slide_text)
        
        return '\n\n'.join(text_content) if text_content else None
        
    except Exception as e:
        logger.error(f"Failed to extract text from PowerPoint {file_path}: {e}")
        return None

def extract_document_text(file_path: str) -> Optional[str]:
    """
    Extract text from a document file based on its extension.
    Uses caching to avoid re-extracting unchanged documents.
    
    Args:
        file_path: Path to the document file
        
    Returns:
        Extracted text or None if extraction failed
    """
    global _DOCUMENT_CACHE
    
    # Check cache first
    if not os.path.exists(file_path):
        logger.error(f"Document file not found: {file_path}")
        return None
    
    try:
        mtime = os.path.getmtime(file_path)
        cache_key = (file_path, mtime)
        
        # Check if we have cached content
        with _DOCUMENT_CACHE_LOCK:
            if cache_key in _DOCUMENT_CACHE:
                logger.debug(f"Returning cached content for: {file_path}")
                return _DOCUMENT_CACHE[cache_key]
    except OSError as e:
        logger.warning(f"Could not get mtime for {file_path}: {e}")
        # Continue without caching
    
    # Extract the document
    extracted_text = _extract_document_text_impl(file_path)
    
    # Cache the result if extraction was successful
    if extracted_text is not None and 'cache_key' in locals():
        # Implement simple LRU by clearing oldest entries if cache is full
        with _DOCUMENT_CACHE_LOCK:
            if len(_DOCUMENT_CACHE) >= _CACHE_MAX_SIZE:
                # Remove oldest entry (first item in dict). Guard against a
                # concurrent evictor having already emptied/rotated it.
                try:
                    oldest_key = next(iter(_DOCUMENT_CACHE))
                    del _DOCUMENT_CACHE[oldest_key]
                    logger.debug(f"Cache full, removed oldest entry: {oldest_key[0]}")
                except (StopIteration, KeyError):
                    pass
            _DOCUMENT_CACHE[cache_key] = extracted_text
        logger.debug(f"Cached extracted content for: {file_path} (cache size: {len(_DOCUMENT_CACHE)})")
    
    return extracted_text

# ZIP-bomb / oversized-document guards (PenPal #80/#81 [CWE-502/400], #76).
# Office formats (.docx/.xlsx/.pptx) are ZIP containers whose central
# directory declares each member's *uncompressed* size — a small file can
# claim gigabytes, OOMing the parser on open. PDFs and everything else are
# bounded by an on-disk size cap (the large-PDF RAG stub path in
# extract_pdf_text handles the common big-but-legitimate PDF case first).
# All limits are env-overridable; a non-positive value disables that check.
_MAX_DOCUMENT_DISK_BYTES = int(os.environ.get("ZIYA_MAX_DOCUMENT_DISK_BYTES", str(200 * 1024 * 1024)))
_MAX_ZIP_UNCOMPRESSED_BYTES = int(os.environ.get("ZIYA_MAX_ZIP_UNCOMPRESSED_BYTES", str(1024 * 1024 * 1024)))
_MAX_ZIP_COMPRESSION_RATIO = int(os.environ.get("ZIYA_MAX_ZIP_COMPRESSION_RATIO", "200"))

_ZIP_CONTAINER_EXTS = frozenset({'.docx', '.xlsx', '.pptx', '.zip'})


def _check_document_safe_to_extract(file_path: str, ext: str) -> Optional[str]:
    """Return a human-readable rejection reason if *file_path* is unsafe to
    extract, or None if it is within bounds.

    Two guards:
      1. On-disk size cap for every format (cheap stat, catches a plainly
         oversized file before any parser touches it).
      2. For ZIP-container Office formats, sum the central directory's
         declared *uncompressed* sizes and check the compression ratio, so a
         zip bomb is refused before the parser inflates it into memory.
    """
    try:
        disk_size = os.path.getsize(file_path)
    except OSError:
        return None  # let the extractor surface the real I/O error

    if _MAX_DOCUMENT_DISK_BYTES > 0 and disk_size > _MAX_DOCUMENT_DISK_BYTES:
        return (
            f"file is {disk_size:,} bytes on disk, exceeding the "
            f"{_MAX_DOCUMENT_DISK_BYTES:,}-byte extraction cap"
        )

    if ext in _ZIP_CONTAINER_EXTS:
        import zipfile
        try:
            with zipfile.ZipFile(file_path) as zf:
                total_uncompressed = sum(i.file_size for i in zf.infolist())
        except zipfile.BadZipFile:
            return None  # not a valid zip — let the parser report it
        except OSError:
            return None

        if _MAX_ZIP_UNCOMPRESSED_BYTES > 0 and total_uncompressed > _MAX_ZIP_UNCOMPRESSED_BYTES:
            return (
                f"archive declares {total_uncompressed:,} bytes uncompressed, "
                f"exceeding the {_MAX_ZIP_UNCOMPRESSED_BYTES:,}-byte cap "
                f"(possible zip bomb)"
            )
        if (_MAX_ZIP_COMPRESSION_RATIO > 0 and disk_size > 0
                and total_uncompressed / disk_size > _MAX_ZIP_COMPRESSION_RATIO):
            return (
                f"archive compression ratio "
                f"{total_uncompressed / disk_size:.0f}:1 exceeds the "
                f"{_MAX_ZIP_COMPRESSION_RATIO}:1 cap (possible zip bomb)"
            )
    return None


# ── Archives (ZIP, TAR) ─────────────────────────────────────────────────
# An archive is presented as one document: a listing of its members followed
# by the content of the members that are text (or documents this module can
# extract).  Members are read from the archive in memory, each read bounded
# by a byte cap; nothing is ever written to a path derived from a member
# name, so a crafted name ("../../x") cannot escape anywhere, and a tar
# symlink or device entry is listed, never followed.
# The ZIYA_ZIP_* caps apply to tar archives as well.
_ZIP_MAX_TOTAL_CHARS = int(os.environ.get("ZIYA_ZIP_MAX_TOTAL_CHARS", "200000"))
_ZIP_MAX_MEMBER_CHARS = int(os.environ.get("ZIYA_ZIP_MAX_MEMBER_CHARS", "60000"))
_ZIP_MAX_LISTED_ENTRIES = int(os.environ.get("ZIYA_ZIP_MAX_LISTED_ENTRIES", "1000"))
_ZIP_MAX_NESTED_DOC_BYTES = int(os.environ.get("ZIYA_ZIP_MAX_NESTED_DOC_BYTES", str(25 * 1024 * 1024)))

_ZIP_NESTED_DOC_EXTS = frozenset({'.pdf', '.docx', '.xlsx', '.pptx'})
# Binary by extension, in addition to file_utils.BINARY_EXTENSIONS.
_ZIP_BINARY_EXTS = frozenset({
    '.bmp', '.tiff', '.tif', '.heic', '.psd', '.icns',
    '.mp3', '.mp4', '.m4a', '.wav', '.flac', '.ogg', '.mov', '.avi', '.mkv', '.webm',
    '.tar', '.gz', '.tgz', '.bz2', '.tbz', '.tbz2', '.xz', '.txz', '.zst',
    '.7z', '.rar', '.jar', '.war', '.whl', '.egg',
    '.o', '.a', '.lib', '.wasm', '.pdb', '.sqlite', '.db', '.parquet', '.npy', '.npz',
    '.pkl', '.pickle', '.doc', '.xls', '.ppt', '.pcap', '.pcapng', '.cap', '.dmp',
})

# Names read as tar archives.  The compression is detected from the file's
# first bytes, not from the name.
_TAR_SUFFIXES = ('.tar', '.tar.gz', '.tgz', '.tar.bz2', '.tbz2', '.tbz', '.tar.xz', '.txz')
# The ratio check on a compressed tar starts only past this much output: a
# small archive of repetitive text exceeds any ratio without being a bomb.
_TAR_RATIO_FLOOR_BYTES = 64 * 1024 * 1024


def archive_kind(file_path: str) -> Optional[str]:
    """'zip' or 'tar' when *file_path* is named as a readable archive, else
    None.  By name only; os.path.splitext cannot see '.tar.gz'."""
    name = str(file_path).lower()
    if name.endswith('.zip'):
        return 'zip'
    if name.endswith(_TAR_SUFFIXES):
        return 'tar'
    return None


def _zip_binary_exts() -> frozenset:
    try:
        # Imported here: file_utils imports this module at load time.
        from app.utils.file_utils import BINARY_EXTENSIONS
        return _ZIP_BINARY_EXTS | frozenset(BINARY_EXTENSIONS)
    except Exception:
        return _ZIP_BINARY_EXTS


def _name_kind(name: str, binary_exts: frozenset) -> str:
    """Classify a regular-file member by name: 'junk', 'document', 'binary'
    or 'text'."""
    base = name.rsplit('/', 1)[-1]
    if name.startswith('__MACOSX/') or base == '.DS_Store' or base.startswith('._'):
        return 'junk'
    ext = os.path.splitext(base)[1].lower()
    if ext in _ZIP_NESTED_DOC_EXTS:
        return 'document'
    if ext in binary_exts:
        return 'binary'
    return 'text'


def _zip_member_kind(info, binary_exts: frozenset) -> str:
    """Classify a member from the central directory alone:
    'dir', 'junk', 'encrypted', 'document', 'binary' or 'text'."""
    if info.is_dir():
        return 'dir'
    kind = _name_kind(info.filename, binary_exts)
    if kind != 'junk' and info.flag_bits & 0x1:
        return 'encrypted'
    return kind


def _zip_display_name(name: str) -> str:
    return ''.join(c if c.isprintable() else '?' for c in name)


def _looks_binary(chunk: bytes) -> bool:
    if not chunk:
        return False
    if b'\x00' in chunk:
        return True
    non_printable = sum(1 for b in chunk if b < 32 and b not in (9, 10, 13))
    return non_printable / len(chunk) > 0.3


def _extract_nested_document(data: bytes, ext: str) -> Optional[str]:
    """Text of a PDF/DOCX/XLSX/PPTX held in memory, or None."""
    if len(data) > _ZIP_MAX_NESTED_DOC_BYTES:
        return None
    _check_libraries()
    if ext == '.pdf':
        # From bytes, so a large PDF is not routed to the RAG index, which
        # would be keyed to a temporary path.
        return extract_pdf_text_from_bytes(data)
    import tempfile
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as tmp:
            tmp_path = tmp.name
            tmp.write(data)
        if _check_document_safe_to_extract(tmp_path, ext):
            return None
        if ext == '.docx':
            return extract_docx_text(tmp_path)
        if ext == '.xlsx':
            return extract_excel_text(tmp_path)
        return extract_pptx_text(tmp_path)
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)


class _ArchiveLimitExceeded(Exception):
    """A tar stream expanded past the uncompressed-size or ratio cap."""


class _ArchiveRender:
    """Accumulates the listing and member contents of one archive, within
    the caps.  Shared by the ZIP and TAR readers."""

    def __init__(self, label: str, title: str, source: str):
        self.label = label
        self.title = title
        self.source = source
        self.listing: List[str] = []
        self.bodies: List[str] = []
        self.used = 0
        self.n_files = 0
        self.n_shown = 0
        self.total_bytes = 0

    def saturated(self) -> bool:
        """No further member can add content or a listing line."""
        return (self.used >= _ZIP_MAX_TOTAL_CHARS
                and len(self.listing) >= _ZIP_MAX_LISTED_ENTRIES)

    def add(self, raw_name: str, size: int, kind: str, read) -> None:
        """Record one member.  *read(n)* returns up to n bytes of it."""
        if kind in ('dir', 'junk'):
            return
        self.n_files += 1
        self.total_bytes += size
        name = _zip_display_name(raw_name)
        note = ''
        text = None

        if kind == 'encrypted':
            note = 'encrypted, not shown'
        elif kind == 'special':
            note = 'link or special file, not shown'
        elif kind == 'binary':
            note = 'binary, not shown'
        elif self.used >= _ZIP_MAX_TOTAL_CHARS:
            note = 'not shown, archive size limit reached'
        else:
            try:
                if kind == 'document':
                    if size > _ZIP_MAX_NESTED_DOC_BYTES:
                        note = 'document too large, not shown'
                    else:
                        ext = os.path.splitext(raw_name)[1].lower()
                        text = _extract_nested_document(read(_ZIP_MAX_NESTED_DOC_BYTES + 1), ext)
                        if not text:
                            text = None
                            note = 'no text extracted'
                else:
                    byte_cap = _ZIP_MAX_MEMBER_CHARS * 4
                    raw = read(byte_cap + 1)
                    if _looks_binary(raw[:1024]):
                        note = 'binary, not shown'
                    else:
                        text = raw[:byte_cap].decode('utf-8', errors='replace')
                        if len(raw) > byte_cap:
                            note = 'truncated'
            except _ArchiveLimitExceeded:
                raise
            except Exception as e:
                logger.debug(f"archive member {raw_name!r} in {self.source} unreadable: {e}")
                text = None
                note = 'unreadable'

        if text is not None:
            limit = min(_ZIP_MAX_MEMBER_CHARS, _ZIP_MAX_TOTAL_CHARS - self.used)
            if len(text) > limit:
                text = text[:limit]
                note = 'truncated'
            self.used += len(text)
            self.n_shown += 1
            self.bodies.append(
                f"===== {name}{' (truncated)' if note == 'truncated' else ''} =====\n"
                f"{text}\n===== end {name} ====="
            )

        if len(self.listing) < _ZIP_MAX_LISTED_ENTRIES:
            self.listing.append(
                f"  {name}  ({size:,} bytes)" + (f"  [{note}]" if note else "")
            )

    def render(self, trailer: Optional[str] = None) -> str:
        listing = list(self.listing)
        if self.n_files > len(listing):
            listing.append(f"  ... and {self.n_files - len(listing):,} more file(s) not listed")
        if trailer:
            listing.append(f"  ... {trailer}")
        header = (
            f"{self.label} archive: {self.title}\n"
            f"{self.n_files:,} file(s), {self.total_bytes:,} bytes uncompressed; "
            f"content of {self.n_shown:,} shown below.\n\nContents:\n"
            + ("\n".join(listing) if listing else "  (empty archive)")
        )
        return header + ("\n\n" + "\n\n".join(self.bodies) if self.bodies else "") + "\n"


def extract_zip_text(file_path: str, display_name: Optional[str] = None) -> Optional[str]:
    """Render a ZIP archive as text: a member listing, then the content of
    each text or extractable-document member, within the size caps.

    Returns None when the file is not a readable ZIP archive.  The caller is
    responsible for the zip-bomb check (_check_document_safe_to_extract).
    """
    import zipfile
    binary_exts = _zip_binary_exts()
    out = _ArchiveRender('ZIP', display_name or os.path.basename(file_path), file_path)
    try:
        with zipfile.ZipFile(file_path) as zf:
            for info in zf.infolist():
                def read(n, _info=info):
                    with zf.open(_info) as fh:
                        return fh.read(n)
                out.add(info.filename, info.file_size, _zip_member_kind(info, binary_exts), read)
    except (zipfile.BadZipFile, OSError) as e:
        logger.error(f"Failed to read ZIP archive {file_path}: {e}")
        return None
    return out.render()


class _BoundedReader:
    """Counts the bytes a tar reader pulls from a (decompressing) stream and
    stops it at the expansion caps.  A tar has no central directory, so the
    declared sizes cannot be summed up front the way a ZIP's are; the bound
    is enforced as the stream is read instead."""

    def __init__(self, raw, compressed_size: int):
        self._raw = raw
        self._compressed_size = compressed_size   # 0: input is not compressed
        self.count = 0

    def read(self, size=-1):
        data = self._raw.read(size)
        self.count += len(data)
        if _MAX_ZIP_UNCOMPRESSED_BYTES > 0 and self.count > _MAX_ZIP_UNCOMPRESSED_BYTES:
            raise _ArchiveLimitExceeded(
                f"archive expands past the {_MAX_ZIP_UNCOMPRESSED_BYTES:,}-byte "
                f"uncompressed cap (possible decompression bomb)"
            )
        if (_MAX_ZIP_COMPRESSION_RATIO > 0 and self._compressed_size > 0
                and self.count > _TAR_RATIO_FLOOR_BYTES
                and self.count / self._compressed_size > _MAX_ZIP_COMPRESSION_RATIO):
            raise _ArchiveLimitExceeded(
                f"archive compression ratio exceeds the "
                f"{_MAX_ZIP_COMPRESSION_RATIO}:1 cap (possible decompression bomb)"
            )
        return data


def _open_tar_stream(fh):
    """(stream, is_compressed) for an open tar file, by its magic bytes."""
    magic = fh.read(6)
    fh.seek(0)
    if magic[:2] == b'\x1f\x8b':
        import gzip
        return gzip.GzipFile(fileobj=fh), True
    if magic[:3] == b'BZh':
        import bz2
        return bz2.BZ2File(fh), True
    if magic == b'\xfd7zXZ\x00':
        import lzma
        return lzma.LZMAFile(fh), True
    return fh, False


def _render_tar(file_path: str, display_name: Optional[str] = None):
    """(text, None) for a readable tar archive, else (None, reason)."""
    import tarfile
    binary_exts = _zip_binary_exts()
    out = _ArchiveRender('TAR', display_name or os.path.basename(file_path), file_path)
    trailer = None
    fh = None
    try:
        disk_size = os.path.getsize(file_path)
        fh = open(file_path, 'rb')
        stream, compressed = _open_tar_stream(fh)
        bounded = _BoundedReader(stream, disk_size if compressed else 0)
        # Stream mode: one forward pass, members read in archive order.
        with tarfile.open(fileobj=bounded, mode='r|') as tf:
            for member in tf:
                if member.isdir():
                    continue
                kind = _name_kind(member.name, binary_exts) if member.isfile() else 'special'

                def read(n, _m=member):
                    f = tf.extractfile(_m)
                    return f.read(n) if f is not None else b''

                out.add(member.name, member.size, kind, read)
                if out.saturated():
                    # Going on would decompress the rest only to count it.
                    trailer = "listing stopped here; the archive may hold more files"
                    break
    except _ArchiveLimitExceeded as e:
        return None, str(e)
    except ImportError as e:
        return None, f"this Python build cannot read its compression ({e})"
    except Exception as e:
        # tarfile.TarError, EOFError (cut-off gzip), OSError, zlib/lzma errors.
        if out.n_files == 0:
            logger.error(f"Failed to read tar archive {file_path}: {e}")
            return None, "it is not a readable tar archive"
        logger.warning(f"Tar archive {file_path} ended early: {e}")
        trailer = "the archive is truncated or damaged; reading stopped here"
    finally:
        if fh is not None:
            fh.close()
    return out.render(trailer), None


def extract_tar_text(file_path: str, display_name: Optional[str] = None) -> Optional[str]:
    """Render a tar archive (plain, gzip, bzip2 or xz) as text, in the same
    form as extract_zip_text.  Returns None when the file is not a readable
    tar archive or expands past the decompression caps."""
    text, reason = _render_tar(file_path, display_name)
    if text is None:
        logger.warning(f"Not extracting {file_path}: {reason}")
    return text


def estimate_zip_tokens(file_path: str) -> int:
    """Approximate token cost of extract_zip_text(file_path), from the
    archive's central directory only (no member is decompressed)."""
    import zipfile
    binary_exts = _zip_binary_exts()
    chars = 0
    listed = 0
    try:
        with zipfile.ZipFile(file_path) as zf:
            for info in zf.infolist():
                kind = _zip_member_kind(info, binary_exts)
                if kind in ('dir', 'junk'):
                    continue
                listed += 1
                if kind == 'text':
                    chars += min(info.file_size, _ZIP_MAX_MEMBER_CHARS)
                elif kind == 'document':
                    # Office/PDF containers hold far less text than bytes.
                    chars += min(info.file_size // 10, _ZIP_MAX_MEMBER_CHARS)
    except (zipfile.BadZipFile, OSError):
        return 0
    chars = min(chars, _ZIP_MAX_TOTAL_CHARS)
    chars += 60 * min(listed, _ZIP_MAX_LISTED_ENTRIES) + 120
    return max(1, chars // 4)


def estimate_archive_tokens(file_path: str) -> int:
    """Approximate token cost of an archive in context, without
    decompressing anything.  A ZIP is sized from its central directory.  A
    tar has none, and reading its headers means decompressing the whole
    stream, so it is sized from the file alone: an upper-leaning guess that
    assumes the content is text."""
    if archive_kind(file_path) == 'zip':
        return estimate_zip_tokens(file_path)
    try:
        size = os.path.getsize(file_path)
    except OSError:
        return 0
    compressed = not str(file_path).lower().endswith('.tar')
    chars = min(size * (4 if compressed else 1), _ZIP_MAX_TOTAL_CHARS)
    return max(1, (chars + 120) // 4)


def _extract_document_text_impl(file_path: str) -> Optional[str]:
    """
    Internal implementation of document text extraction.
    This is called by extract_document_text after cache check.
    
    Args:
        file_path: Path to the document file
        
    Returns:
        Extracted text or None if extraction failed
    """
    # An archive is read with the standard library, so it is handled before
    # the optional-library gate below.
    _archive = archive_kind(file_path)
    if _archive:
        _unsafe = _check_document_safe_to_extract(file_path, '.' + _archive)
        if _unsafe:
            logger.warning(f"Refusing to extract {file_path}: {_unsafe}")
            return None
        return extract_zip_text(file_path) if _archive == 'zip' else extract_tar_text(file_path)

    # Check if we have any document processing libraries
    _check_libraries()

    if not any(_AVAILABLE_LIBRARIES.values()):
        logger.warning(f"Cannot extract text from {file_path}: document extraction libraries not installed")
        return None
    
    logger.debug(f"Attempting to extract text from document: {file_path}")
    
    ext = os.path.splitext(file_path)[1].lower()

    # Refuse oversized files / zip bombs before handing to any parser
    # (PenPal #80/#81/#76). Returns a reason string when unsafe.
    _unsafe = _check_document_safe_to_extract(file_path, ext)
    if _unsafe:
        logger.warning(f"Refusing to extract {file_path}: {_unsafe}")
        return None
    
    if ext == '.pdf':
        logger.debug(f"Processing PDF file: {file_path}")
        return extract_pdf_text(file_path)
    elif ext in ['.doc', '.docx']:
        logger.debug(f"Processing Word document: {file_path}")
        return extract_docx_text(file_path)
    elif ext in ['.xls', '.xlsx']:
        logger.debug(f"Processing Excel file: {file_path}")
        return extract_excel_text(file_path)
    elif ext in ['.ppt', '.pptx']:
        return extract_pptx_text(file_path)
    else:
        logger.warning(f"Unsupported document type: {ext}")
        return None

"""
Tool result sanitizer — strips bulk content from tool results before they
enter conversation context.

General-purpose transforms shipped with the core release:
- Base64 document blobs (PDFs → extracted text, other binary → placeholders)
- Hard size cap

Site-specific transforms (e.g. Quip sectionId stripping) are registered
via the ToolResultFilterProvider plugin interface.
"""

import base64
import os
import re
import zipfile
import tempfile
from typing import Optional

from app.utils.logging_utils import get_mode_aware_logger

logger = get_mode_aware_logger(__name__)

# Base64 blobs: runs of 200+ base64 characters.
_BASE64_BLOB_RE = re.compile(r'[A-Za-z0-9+/]{200,}={0,3}')

# PDF magic bytes in base64: %PDF = JVBERi
_PDF_BASE64_PREFIX = 'JVBERi'

# OLE2 magic bytes in base64: \xd0\xcf\x11\xe0 → 0M8R4K (legacy .doc/.xls/.ppt)
_OLE2_BASE64_PREFIX = '0M8R4K'

# After all transforms, cap total result size.
MAX_CONTEXT_RESULT_CHARS = int(os.environ.get('TOOL_RESULT_MAX_CHARS', '100000'))


# Tools whose output is what a command the model chose printed, or a file
# the model chose to read.  A base64 run there is the answer the model asked
# for (``base64 -w0 cert.der``, macOS ``base64`` which never wraps), not an
# attachment riding along, so it is passed through.  The size cap still
# applies.  Names are compared after stripping ``mcp_`` prefixes.
_VERBATIM_OUTPUT_TOOLS = frozenset({
    'run_shell_command',
    'shadow_send', 'shadow_send_keys', 'shadow_read', 'shadow_wait',
    'job_read', 'job_wait',
    'file_read',
})


def _base_tool_name(tool_name: str) -> str:
    name = tool_name or ''
    while name.startswith('mcp_'):
        name = name[4:].lstrip('$_')
    return name


def sanitize_for_context(result_text: str, tool_name: str = '', args: dict | None = None) -> str:
    """Legacy presentation entry; shared normalization stays independently usable."""
    if not result_text or _base_tool_name(tool_name) == 'tool_result_read':
        return result_text  # Producer bounds the serialized page; do not transform it.
    return _cap_size(normalize_for_context(result_text, tool_name, args), tool_name)


# Tools whose output is the content of a project file.  The model edits
# those files against that text, so it is not redacted.
_NO_REDACT_TOOLS = frozenset({
    'file_read', 'file_search', 'file_list', 'show_document', 'context_add_file',
    'ast_get_tree', 'ast_search', 'ast_references',
    'pdf_read_pages', 'pdf_search', 'pdf_outline', 'tool_result_read',
})


def _redact_credentials(text: str, tool_name: str) -> str:
    """``text`` without the credentials app/shadow/redaction.py recognises
    (strict form).  A command's output (``env``, ``pip config list``, ``curl
    -v``) otherwise put them in the transcript and the retained-result
    store.  Never raises."""
    if not isinstance(text, str) or not text or _base_tool_name(tool_name) in _NO_REDACT_TOOLS:
        return text
    try:
        from app.shadow.redaction import redact_text
        return redact_text(text, strict=True)
    except Exception:  # noqa: BLE001 -- a redactor fault must not lose the result
        return text


def normalize_for_context(result_text: str, tool_name: str = '', args: dict | None = None) -> str:
    """Sanitize a tool result for inclusion in conversation context.

    Applies in order:
    1. Plugin filters (site-specific, e.g. Quip sectionId stripping)
    2. Base64 blob replacement (general-purpose; skipped for the
       command-output tools in ``_VERBATIM_OUTPUT_TOOLS``)
    Size capping is separate so retained text is normalized exactly once.

    Args:
        result_text: Raw tool result text.
        tool_name: Normalized tool name.
        args: Tool arguments (passed to plugin filters for context).
    """
    result_text = _redact_credentials(result_text, tool_name)
    if not result_text or len(result_text) < 200:
        return result_text

    original_len = len(result_text)
    text = result_text
    if args is None:
        args = {}

    # Phase 1: Plugin filters (site-specific)
    text = _apply_plugin_filters(text, tool_name, args)

    # Phase 2: General-purpose base64 blob replacement
    if _base_tool_name(tool_name) not in _VERBATIM_OUTPUT_TOOLS:
        text = _replace_base64_blobs(text, tool_name)

    # Size presentation follows normalization at the consumer boundary.

    stripped = original_len - len(text)
    if stripped > 1000:
        logger.info(
            f"Sanitized tool result for '{tool_name}': "
            f"{original_len:,} → {len(text):,} chars ({stripped:,} removed)"
        )

    return text


def _apply_plugin_filters(text: str, tool_name: str, args: dict) -> str:
    """Run registered ToolResultFilterProvider plugins."""
    try:
        from app.plugins import get_tool_result_filter_providers
        for provider in get_tool_result_filter_providers():
            try:
                if provider.should_filter(tool_name):
                    text = provider.filter_result(tool_name, text, args)
            except Exception as e:
                logger.warning(
                    f"Tool result filter '{getattr(provider, 'provider_id', '?')}' "
                    f"failed for '{tool_name}': {e}"
                )
    except ImportError:
        pass  # Plugin system not available
    return text


def _replace_base64_blobs(text: str, tool_name: str) -> str:
    """Find base64 blobs and replace with extracted text or placeholders."""
    def _replace_blob(match: re.Match) -> str:
        blob = match.group(0)
        blob_bytes = len(blob)

        if blob.startswith(_PDF_BASE64_PREFIX):
            extracted = _extract_text_from_base64(blob, '.pdf')
            if extracted:
                return (
                    f'\n[Extracted text from PDF ({blob_bytes:,} bytes of '
                    f'base64 replaced)]\n{extracted}\n'
                )

        # OLE2 container (legacy .doc, .xls, .ppt)
        if blob.startswith(_OLE2_BASE64_PREFIX):
            extracted = _extract_text_from_base64(blob, '.xls')
            if extracted:
                return (
                    f'\n[Extracted text from document ({blob_bytes:,} bytes of '
                    f'base64 replaced)]\n{extracted}\n'
                )

        # Try decoding to detect ZIP-based Office formats (docx, xlsx, pptx)
        office_ext = _detect_office_format(blob)
        if office_ext:
            extracted = _extract_text_from_base64(blob, office_ext)
            if extracted:
                fmt = office_ext.lstrip('.').upper()
                return (
                    f'\n[Extracted text from {fmt} ({blob_bytes:,} bytes of '
                    f'base64 replaced)]\n{extracted}\n'
                )

        return f'[binary content removed: {blob_bytes:,} base64 chars]'

    return _BASE64_BLOB_RE.sub(_replace_blob, text)


def _detect_office_format(b64_data: str) -> Optional[str]:
    """Detect ZIP-based Office format by peeking inside the archive."""
    try:
        raw = base64.b64decode(b64_data[:64])  # Only need first few bytes
    except Exception:
        return None
    if raw[:4] != b'PK\x03\x04':
        return None
    # Full decode needed to inspect ZIP contents
    try:
        import io
        full = base64.b64decode(b64_data)
        with zipfile.ZipFile(io.BytesIO(full)) as zf:
            names = zf.namelist()
            if any(n.startswith('word/') for n in names):
                return '.docx'
            if any(n.startswith('xl/') for n in names):
                return '.xlsx'
            if any(n.startswith('ppt/') for n in names):
                return '.pptx'
    except Exception:
        pass
    return None


def _extract_text_from_base64(b64_data: str, suffix: str) -> Optional[str]:
    """Decode a base64 document and extract text using document_extractor."""
    tmp_path = None
    try:
        doc_bytes = base64.b64decode(b64_data)
    except Exception:
        return None

    try:
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
            tmp.write(doc_bytes)
            tmp_path = tmp.name
        from app.utils.document_extractor import extract_document_text
        return extract_document_text(tmp_path)
    except Exception as e:
        logger.warning(f'Failed to extract text from base64 {suffix} blob: {e}')
        return None
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def strip_shell_echo_header(result_text: str, tool_name: str = '') -> str:
    """Strip the single echoed ``$ command`` header line that the shell
    server prepends to ``run_shell_command`` output for shell-like display
    (see app/mcp_servers/shell_server.py, ``output = f"$ {command}\\n"``).

    The model-facing conversation history does not need the echo — the
    command is already present in the model's own tool_use input.  Only
    the LEADING header line is removed, and only for shell-tool results.

    Replaces an inline executor heuristic that removed EVERY line
    starting with ``$ `` from ANY tool result containing ``"$ "``,
    which corrupted legitimate output (docs, Makefiles, shell
    transcripts) that merely contains such lines.
    """
    if not isinstance(result_text, str) or not result_text.startswith('$ '):
        return result_text
    # Normalize away repeated mcp_ prefixes (mirrors the executor's
    # _normalize_tool_name) so 'mcp_run_shell_command' matches too.
    name = tool_name or ''
    while name.startswith('mcp_'):
        name = name[4:].lstrip('$_')
    if name != 'run_shell_command':
        return result_text
    # Header only, no output: preserve the old empty-string behavior —
    # the demarcation wrapper downstream turns this into an explicit
    # "completed successfully with no output" note for the model.
    if '\n' not in result_text:
        return ''
    return result_text.split('\n', 1)[1].strip()


def _cap_size(text: str, tool_name: str) -> str:
    """Hard cap on result size with a note about truncation."""
    if len(text) <= MAX_CONTEXT_RESULT_CHARS:
        return text
    logger.warning(
        f"Tool result for '{tool_name}' still {len(text):,} chars after "
        f"sanitization — truncating to {MAX_CONTEXT_RESULT_CHARS:,}"
    )
    return (
        text[:MAX_CONTEXT_RESULT_CHARS]
        + f'\n\n[result truncated — {len(text):,} total chars]'
    )

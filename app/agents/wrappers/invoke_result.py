"""What the direct (non-LangChain) model wrappers return from ``ainvoke``.

The wrappers return ``{"content": text}``.  Callers written for LangChain
models read ``response.content`` and fall back to ``str(response)``, which
for a plain dict is its repr: the tangent summary of ``ziya chat``, the
delegate summary and the compaction summary were stored as
``{'content': '...'}``.  This is that dict with the attribute as well, so
both ways of reading it give the text.
"""
from typing import Any


class InvokeResult(dict):
    """``{"content": text}`` whose text is also ``.content``."""

    @property
    def content(self) -> Any:
        return self.get("content", "")

"""Local memory embeddings: BAAI/bge-small-en-v1.5 on onnxruntime.

Used by app.services.embedding_service when the session is not on Bedrock
(where Titan is unreachable: Anthropic has no embeddings API), or when
ZIYA_EMBEDDING_PROVIDER=local.  No torch: the model is the official ONNX
export (133 MB), run with onnxruntime and the ``tokenizers`` fast
tokenizer.  The files are fetched once from the Hugging Face Hub at a
pinned revision and checked against pinned SHA-256 digests; afterwards
nothing goes over the network.  HF_ENDPOINT, HF_HOME and HF_HUB_OFFLINE
are honoured through huggingface_hub.

Pooling is the CLS token followed by L2 normalisation, as the model's
1_Pooling/config.json specifies.  Checked 2026-12-23 against the reference
transformers model: largest element difference 2.4e-7.

Cosine scale.  bge scores unrelated text much higher than Titan V2 at 256
dimensions (random-pair median 0.53 against 0.19), so a threshold tuned on
Titan is wrong here.  ``bge_threshold`` maps a Titan-scale value to the bge
value that flags the same fraction of pairs (equipercentile linking),
measured on 37.3M pairs from 8,639 sentences of this repository's prose,
each embedded by both models (Titan through Bedrock at 256 dimensions).
"""

from __future__ import annotations

import hashlib
import os
import threading
from pathlib import Path
from typing import Callable, List, Optional, Tuple

import numpy as np

from app.services.embedding_service import EmbeddingProvider
from app.utils.logging_utils import logger

MODEL_NAME = "bge-small-en-v1.5"
REPO_ID = "BAAI/bge-small-en-v1.5"
REVISION = "5c38ec7c405ec4b44b94cc5a9bb96e735b38267a"
DIM = 384
# repo path -> SHA-256.  model.onnx matches the Hub's LFS digest.
FILES = {
    "onnx/model.onnx": "828e1496d7fabb79cfa4dcd84fa38625c0d3d21da474a00f08db0f559940cf35",
    "tokenizer.json": "d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66",
}
MODEL_MB = 134
MAX_TOKENS = 512
MAX_CHARS = 8000          # same cap the Titan provider applies before sending
BATCH = 32

# (Titan V2 256-dim cosine, bge-small-en-v1.5 cosine) at equal pair
# fraction.  Rows from 0.30 up come from the 37.3M-pair run; 0.03 and 0.19
# are the 1st and 50th percentiles of a 4.5M-pair run on the same corpus.
TITAN_TO_BGE = (
    (-1.0, -1.0), (0.03, 0.348), (0.19, 0.525), (0.30, 0.627), (0.40, 0.694),
    (0.45, 0.721), (0.50, 0.746), (0.55, 0.768), (0.60, 0.790), (0.65, 0.812),
    (0.70, 0.833), (0.75, 0.861), (0.80, 0.889), (0.85, 0.914), (0.88, 0.928),
    (0.90, 0.938), (0.92, 0.946), (0.95, 0.975), (1.0, 1.0),
)
_KX = np.array([k[0] for k in TITAN_TO_BGE])
_KY = np.array([k[1] for k in TITAN_TO_BGE])


def bge_threshold(titan_value: float) -> float:
    """The bge-small cosine equivalent of a Titan-scale threshold."""
    return round(float(np.interp(float(titan_value), _KX, _KY)), 4)


# Installed by `ziya-install-extras --memory` (extras_registry "memory",
# whose probe_modules must equal this).
DEPENDENCY_MODULES = ("onnxruntime", "tokenizers", "huggingface_hub")


def missing_dependency() -> Optional[str]:
    """Name of the first runtime library that is not importable, else None."""
    import importlib.util
    for mod in DEPENDENCY_MODULES:
        if importlib.util.find_spec(mod) is None:
            return mod
    return None


_verified: set = set()


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def model_files(download: bool) -> Optional[Tuple[Path, Path]]:
    """(model.onnx, tokenizer.json) at the pinned revision, or None.

    With ``download`` False only the local Hub cache is consulted.  A file
    whose digest differs from the pinned one is refused (ValueError), so a
    tampered or truncated cache entry is never loaded.
    """
    from huggingface_hub import hf_hub_download
    paths = []
    for name, digest in FILES.items():
        try:
            p = Path(hf_hub_download(REPO_ID, name, revision=REVISION,
                                     local_files_only=not download))
        except Exception as e:  # noqa: BLE001 -- not cached / offline / network
            if download:
                raise
            logger.debug(f"local embeddings: {name} not in the Hub cache ({type(e).__name__})")
            return None
        key = str(p.resolve())
        if key not in _verified:
            got = _sha256(p)
            if got != digest:
                raise ValueError(f"{REPO_ID}/{name} has SHA-256 {got}, expected {digest}")
            _verified.add(key)
        paths.append(p)
    return paths[0], paths[1]


class LocalBgeProvider(EmbeddingProvider):
    """bge-small-en-v1.5 through onnxruntime.  Construct with ``load``."""

    name = "local_bge_small"

    def __init__(self, onnx_path: Path, tokenizer_path: Path):
        import onnxruntime as ort
        from tokenizers import Tokenizer
        tok = Tokenizer.from_file(str(tokenizer_path))
        tok.enable_truncation(MAX_TOKENS)
        tok.enable_padding(pad_id=0, pad_token="[PAD]")
        self._tok = tok
        so = ort.SessionOptions()
        # Backfill runs beside a live server; leave cores for it.
        so.intra_op_num_threads = max(1, min(4, os.cpu_count() or 1))
        self._sess = ort.InferenceSession(str(onnx_path), so,
                                          providers=["CPUExecutionProvider"])
        self._inputs = {i.name for i in self._sess.get_inputs()}
        self._warned = False

    @classmethod
    def load(cls, download: bool) -> Optional["LocalBgeProvider"]:
        files = model_files(download)
        return cls(*files) if files else None

    @property
    def dim(self) -> int:
        return DIM

    def _run(self, texts: List[str]) -> np.ndarray:
        enc = self._tok.encode_batch([t[:MAX_CHARS] for t in texts])
        ids = np.array([e.ids for e in enc], dtype=np.int64)
        feed = {"input_ids": ids,
                "attention_mask": np.array([e.attention_mask for e in enc], dtype=np.int64)}
        if "token_type_ids" in self._inputs:
            feed["token_type_ids"] = np.zeros_like(ids)
        cls_vecs = self._sess.run(None, feed)[0][:, 0, :].astype(np.float32)
        norms = np.linalg.norm(cls_vecs, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return cls_vecs / norms

    def embed_text(self, text: str) -> Optional[np.ndarray]:
        if not text or not text.strip():
            return None
        return self.embed_batch([text])[0]

    def embed_batch(self, texts: List[str]) -> List[Optional[np.ndarray]]:
        out: List[Optional[np.ndarray]] = [None] * len(texts)
        live = [i for i, t in enumerate(texts) if t and t.strip()]
        try:
            for s in range(0, len(live), BATCH):
                idx = live[s:s + BATCH]
                for i, v in zip(idx, self._run([texts[i] for i in idx])):
                    out[i] = v
        except Exception as e:  # noqa: BLE001 -- a local model has no outage to signal
            if not self._warned:
                logger.warning(f"Local embedding failed (keyword fallback for this text): {e}")
                self._warned = True
        return out


_download_lock = threading.Lock()
_download_started = False


def start_download(on_ready: Callable[[LocalBgeProvider], None]) -> bool:
    """Fetch the model in a daemon thread, then call ``on_ready``.

    At most one attempt per process.  Returns True when this call started
    it.  Embedding stays keyword-only until ``on_ready`` runs, so the
    download never holds up a turn.
    """
    global _download_started
    with _download_lock:
        if _download_started:
            return False
        _download_started = True

    def _run():
        import time
        t0 = time.time()
        logger.info(f"🧠 Embeddings: downloading {REPO_ID} (~{MODEL_MB} MB, once) "
                    f"for local memory search")
        try:
            provider = LocalBgeProvider.load(download=True)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"🧠 Embeddings: download of {REPO_ID} failed ({e}); memory "
                           f"search stays keyword-only until the next start")
            return
        logger.info(f"🧠 Embeddings: {MODEL_NAME} ready after {time.time() - t0:.0f}s")
        try:
            on_ready(provider)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"🧠 Embeddings: activating {MODEL_NAME} failed: {e}")

    threading.Thread(target=_run, name="ziya-embedding-download", daemon=True).start()
    return True

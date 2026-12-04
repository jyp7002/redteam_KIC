"""다국어 임베딩 (intfloat/multilingual-e5-small, MIT) — ONNX Runtime 으로 CPU 실행.

한글 주장으로 영문 공시 문단을 찾기 위한 용도입니다. torch 없이 동작하도록 ONNX 판을 씁니다.
e5 규칙: 질의에는 "query: ", 문서에는 "passage: " 접두어를 붙입니다.
"""
from __future__ import annotations

import os
from pathlib import Path

import numpy as np

from .. import config

REPO = "intfloat/multilingual-e5-small"
MODEL_FILE = os.environ.get("REDLINE_E5_FILE", "onnx/model.onnx")
DIM = 384


class Embedder:
    def __init__(self, model_dir: Path | None = None, max_length: int = 512, threads: int | None = None):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        d = Path(model_dir or config.MODEL_DIR) / "multilingual-e5-small"
        d.mkdir(parents=True, exist_ok=True)
        model_p, tok_p = d / MODEL_FILE, d / "onnx/tokenizer.json"
        if not (model_p.exists() and tok_p.exists()):       # 이미 받아 둔 파일이 있으면 실행 중에 Hub 에 접속하지 않습니다
            from huggingface_hub import hf_hub_download
            model_p = hf_hub_download(REPO, MODEL_FILE, local_dir=d)
            tok_p = hf_hub_download(REPO, "onnx/tokenizer.json", local_dir=d)
        # 경로에 한글이 있어도 안전하도록 파일 내용을 직접 넘깁니다
        self.tok = Tokenizer.from_str(Path(tok_p).read_text(encoding="utf-8"))
        self.tok.enable_truncation(max_length=max_length)
        self.tok.enable_padding(pad_id=1, pad_token="<pad>")
        so = ort.SessionOptions()
        if threads:
            so.intra_op_num_threads = threads
        self.sess = ort.InferenceSession(Path(model_p).read_bytes(), sess_options=so, providers=["CPUExecutionProvider"])
        self.input_names = {i.name for i in self.sess.get_inputs()}

    def _encode(self, texts: list[str]) -> np.ndarray:
        enc = self.tok.encode_batch(texts)
        ids = np.array([e.ids for e in enc], dtype=np.int64)
        mask = np.array([e.attention_mask for e in enc], dtype=np.int64)
        feed = {"input_ids": ids, "attention_mask": mask}
        if "token_type_ids" in self.input_names:
            feed["token_type_ids"] = np.zeros_like(ids)
        hidden = self.sess.run(None, feed)[0]                     # (B, T, H)
        m = mask[..., None].astype(np.float32)
        pooled = (hidden * m).sum(1) / np.clip(m.sum(1), 1e-9, None)
        return pooled / np.clip(np.linalg.norm(pooled, axis=1, keepdims=True), 1e-9, None)

    def embed(self, texts: list[str], prefix: str, batch_size: int = 16) -> np.ndarray:
        order = np.argsort([len(t) for t in texts])               # 길이순으로 묶어 패딩 낭비를 줄임
        out = np.zeros((len(texts), DIM), dtype=np.float32)
        for i in range(0, len(texts), batch_size):
            idx = order[i:i + batch_size]
            out[idx] = self._encode([prefix + texts[j] for j in idx])
        return out

    def passages(self, texts: list[str], batch_size: int = 16) -> np.ndarray:
        return self.embed(texts, "passage: ", batch_size)

    def query(self, text: str) -> np.ndarray:
        return self.embed([text], "query: ")[0]


_singleton: Embedder | None = None
_failed = False


def get_embedder() -> Embedder | None:
    """임베딩 모델을 불러올 수 없는 환경이면 None 을 돌려주고, 검색은 BM25 단독으로 동작합니다."""
    global _singleton, _failed
    if _singleton is None and not _failed:
        try:
            _singleton = Embedder()
        except Exception as e:  # 모델 다운로드 실패 등
            _failed = True
            print(f"[embed] 임베딩 모델을 불러오지 못했습니다 → BM25 단독 검색: {e}")
    return _singleton

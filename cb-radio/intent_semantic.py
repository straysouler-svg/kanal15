# -*- coding: utf-8 -*-
"""Ступень 2: локальный семантический fallback (ONNX rubert-tiny2-int8) поверх intents.py.

Вызывается ТОЛЬКО когда intents.understand(text) вернул intent=None (пилот semantic_intent_pilot=False).
Конфигурация стенда build/semantic_intent_stand/report_2026-12-18.md:
- CLS pooling + L2-норма + centroid, сырой текст (имена/обращения не вырезаем);
- intra_op_num_threads=1, inter_op_num_threads=1, CPUExecutionProvider;
- tau=0.75, margin=0.02, повышенный margin для RISKY_INTENTS, жёсткий запрет BLOCKED_INTENTS;
- точечный контекстный буст +0.08 только профильному интенту CONTEXT_PRIMARY;
- фразы >=12 слов дополнительно делятся на клаузы >=4 слов (max скор по полной фразе и клаузам).
"""
import os

for _v in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_v, "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

import json
import re
import sys
import threading
from datetime import datetime
from pathlib import Path

import numpy as np

ROOT = (Path(sys.executable).resolve().parent if getattr(sys, "frozen", False)
        else Path(__file__).resolve().parent)
MODEL_KEY = "rubert-tiny2-int8"
ONNX_REL = Path("onnx") / f"{MODEL_KEY}.onnx"
TOKENIZER_NAME = "tokenizer.json"
CENTROIDS_NAME = f"prototypes_{MODEL_KEY}_cls_raw.npz"

TAU = 0.75
MARGIN = 0.02
BORDERLINE_SCORE = 0.68
CONTEXT_BOOST = 0.08
RISKY_INTENTS = {"rude": 0.04, "help": 0.04, "swear": 0.04, "hush": 0.05}
BLOCKED_INTENTS = frozenset({"stream", "stream_on", "stream_off"})
CONTEXT_PRIMARY = {
    "low_fuel": ("life_route",),
    "rain": ("weather",),
    "night": ("night",),
    "fine_recent": ("police_rules",),
    "jam_recent": ("road",),
}
LONG_PHRASE_WORDS = 12
MIN_CLAUSE_WORDS = 4
MAX_LOG_BYTES = 1_000_000
LOG_TAIL_BYTES = 262_144
LOG_FILE = ROOT / "semantic_fallback.log"

_CLAUSE_RE = re.compile(r"\s*(?:[,;]|\b(?:и|а|но|или|когда|если)\b)\s*", re.IGNORECASE)

_lock = threading.Lock()
_state = {
    "tried": False,
    "backend": None,
    "degrade_logged": False,
}


def _candidate_model_dirs():
    """Без жёстких абсолютных путей: рядом с рацией, затем песочница стенда в build/."""
    return [
        ROOT / "models" / MODEL_KEY,
        ROOT.parent / "build" / "semantic_intent_stand" / "models" / MODEL_KEY,
    ]


def find_model_files():
    """-> (onnx_path, tokenizer_path, centroids_path) или None, если комплект не найден."""
    for mdir in _candidate_model_dirs():
        onnx = mdir / ONNX_REL
        tok = mdir / TOKENIZER_NAME
        if not (onnx.is_file() and tok.is_file()):
            continue
        for cdir in (mdir, mdir.parent, mdir.parent.parent, ROOT / "models", ROOT):
            npz = cdir / CENTROIDS_NAME
            if npz.is_file():
                return onnx, tok, npz
    return None


def _write_log(record, log_path=None):
    """JSONL в semantic_fallback.log с капом размера (хвост ~256 КБ). Ошибки диска не роняют рацию."""
    path = Path(log_path) if log_path is not None else LOG_FILE
    try:
        line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
        if path.exists() and path.stat().st_size + len(line) > MAX_LOG_BYTES:
            raw = path.read_bytes()[-LOG_TAIL_BYTES:]
            nl = raw.find(b"\n")
            if 0 <= nl < len(raw) - 1:
                raw = raw[nl + 1:]
            path.write_bytes(raw)
        with path.open("ab") as f:
            f.write(line)
    except OSError:
        pass


def _log_degrade_once(msg, log_path=None):
    if not _state["degrade_logged"]:
        _state["degrade_logged"] = True
        _write_log({
            "ts": datetime.now().isoformat(timespec="seconds"),
            "event": "degraded",
            "reason": msg,
        }, log_path)


def _load_disk_backend():
    files = find_model_files()
    if files is None:
        return None, "модель/центроиды rubert-tiny2-int8 не найдены"
    onnx_path, tok_path, npz_path = files
    try:
        import onnxruntime as ort
        from tokenizers import Tokenizer
    except ImportError as e:
        return None, f"нет пакета onnxruntime/tokenizers ({e!r})"
    try:
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        opts.inter_op_num_threads = 1
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        opts.log_severity_level = 3
        session = ort.InferenceSession(str(onnx_path), opts, providers=["CPUExecutionProvider"])
        tokenizer = Tokenizer.from_file(str(tok_path))
        with np.load(npz_path, allow_pickle=False) as z:
            centroids = np.asarray(z["centroids"], dtype=np.float32)
            intent_names = [str(x) for x in z["intent_names"]]
        return _make_backend(session, tokenizer, centroids, intent_names), None
    except Exception as e:
        return None, f"ошибка загрузки ONNX/центроидов ({e!r})"


def _make_backend(session, tokenizer, centroids, intent_names):
    if session is not None:
        input_names = [i.name for i in session.get_inputs()]
        output_name = session.get_outputs()[0].name
    else:
        input_names, output_name = [], None
    pad_id = 1
    if tokenizer is not None and getattr(tokenizer, "padding", None):
        pad = tokenizer.padding
        pad_id = int(pad.get("pad_id", 1) if isinstance(pad, dict) else getattr(pad, "pad_id", 1) or 0)
    mat = np.asarray(centroids, dtype=np.float32)
    mat = mat / np.clip(np.linalg.norm(mat, axis=1, keepdims=True), 1e-12, None)
    return {
        "session": session,
        "tokenizer": tokenizer,
        "centroids": mat,
        "intent_names": [str(x) for x in intent_names],
        "input_names": input_names,
        "output_name": output_name,
        "pad_id": pad_id,
    }


def _get_backend(session=None, centroids=None, intent_names=None, log_path=None):
    """Ленивая загрузка при первом вызове; поддерживает явную инъекцию session/centroids (тесты)."""
    if session is not None or centroids is not None:
        if session is None or centroids is None:
            disk = _get_backend(log_path=log_path)
            if disk is None:
                return None
            session = session or disk["session"]
            if centroids is None:
                centroids = disk["centroids"]
            if intent_names is None:
                intent_names = disk["intent_names"]
        if isinstance(centroids, dict):
            intent_names = intent_names or centroids.get("intent_names")
            centroids = centroids["centroids"]
        if intent_names is None:
            return None
        tok = None
        if session is not None and not hasattr(session, "run"):
            tok = session
            session = None
        return _make_backend(session, tok, centroids, intent_names)
    with _lock:
        if not _state["tried"]:
            _state["tried"] = True
            backend, err = _load_disk_backend()
            _state["backend"] = backend
            if backend is None:
                _log_degrade_once(f"semantic_intent недоступен: {err}", log_path)
        return _state["backend"]


def _reset_cache():
    """Сброс ленивого кэша (для изолированных юнит-тестов деградации/загрузки)."""
    with _lock:
        _state["tried"] = False
        _state["backend"] = None
        _state["degrade_logged"] = False


def available():
    """True, если ONNX-модель и центроиды загружены/доступны; при отсутствии — False (1 лог, без исключений)."""
    try:
        return _get_backend() is not None
    except Exception as e:
        _log_degrade_once(f"semantic_intent недоступен: {e!r}")
        return False


def split_clauses(text):
    """Клаузы >=4 слов после разбиения по ', ', '; ', ' и ', ' а ', ' но ', ' или ', ' когда ', ' если '."""
    parts = [p.strip() for p in _CLAUSE_RE.split(text or "")]
    return [p for p in parts if len(p.split()) >= MIN_CLAUSE_WORDS]


def phrase_segments(text):
    """Для фразы >=12 слов — [полная фраза] + клаузы >=4 слов; для короткой — только полная фраза."""
    text = (text or "").strip()
    if not text:
        return []
    if len(text.split()) < LONG_PHRASE_WORDS:
        return [text]
    out = [text]
    for c in split_clauses(text):
        if c not in out:
            out.append(c)
    return out


def _encode_segments(segments, backend):
    tokenizer = backend["tokenizer"]
    session = backend["session"]
    if session is None:
        # Инъекция готовых векторов в тестах: encoder.encode(segments) -> (n, dim)
        vecs = np.asarray(tokenizer.encode(segments), dtype=np.float32)
        return vecs / np.clip(np.linalg.norm(vecs, axis=-1, keepdims=True), 1e-12, None)
    encoded = [tokenizer.encode(s) for s in segments]
    max_len = max(len(e.ids) for e in encoded)
    max_len = ((max_len + 7) // 8) * 8
    n = len(encoded)
    input_ids = np.full((n, max_len), backend["pad_id"], dtype=np.int64)
    attention_mask = np.zeros((n, max_len), dtype=np.int64)
    token_type_ids = np.zeros((n, max_len), dtype=np.int64)
    for i, e in enumerate(encoded):
        ln = len(e.ids)
        input_ids[i, :ln] = e.ids
        attention_mask[i, :ln] = e.attention_mask
        if e.type_ids and len(e.type_ids) == ln:
            token_type_ids[i, :ln] = e.type_ids
    feeds = {
        "input_ids": input_ids,
        "attention_mask": attention_mask,
        "token_type_ids": token_type_ids,
    }
    feeds = {k: v for k, v in feeds.items() if k in backend["input_names"]}
    hidden = session.run([backend["output_name"]], feeds)[0]
    cls = hidden[:, 0, :].astype(np.float32)
    return cls / np.clip(np.linalg.norm(cls, axis=-1, keepdims=True), 1e-12, None)


def semantic_intent(text, context_flags=(), session=None, centroids=None, intent_names=None, log_path=None):
    """Fallback только при промахе Ступени 1.
    -> {"intent": str|None, "score": float, "margin": float, "top2": str|None, "accepted": bool, ...}
    """
    empty = {
        "intent": None, "top1": None, "score": 0.0, "score1": 0.0,
        "top2": None, "score2": 0.0, "margin": 0.0,
        "accepted": False, "clauses": 0, "reason": "empty",
    }
    if not text or not str(text).strip():
        return dict(empty)
    try:
        backend = _get_backend(session=session, centroids=centroids, intent_names=intent_names, log_path=log_path)
        if backend is None:
            return dict(empty, reason="unavailable")
        segments = phrase_segments(str(text))
        vecs = _encode_segments(segments, backend)
        per_intent = (vecs @ backend["centroids"].T).max(axis=0)
        boosted = per_intent.copy()
        names = backend["intent_names"]
        idx_of = {n: i for i, n in enumerate(names)}
        flags = tuple(context_flags or ())
        for flag in flags:
            for target in CONTEXT_PRIMARY.get(flag, ()):
                if target in idx_of:
                    boosted[idx_of[target]] += CONTEXT_BOOST
        order = np.argsort(-boosted)
        i1 = int(order[0])
        i2 = int(order[1]) if len(order) > 1 else i1
        top1, top2 = names[i1], names[i2]
        s1, s2 = float(boosted[i1]), float(boosted[i2])
        margin = s1 - s2
        req_margin = max(MARGIN, RISKY_INTENTS.get(top1, 0.0))
        if top1 in BLOCKED_INTENTS:
            accepted, reason = False, "blocked"
        elif s1 < TAU:
            accepted, reason = False, "low_score"
        elif margin < req_margin:
            accepted, reason = False, "low_margin"
        else:
            accepted, reason = True, "accepted"
        res = {
            "intent": top1 if accepted else None,
            "top1": top1,
            "score": round(s1, 4),
            "score1": round(s1, 4),
            "top2": top2,
            "score2": round(s2, 4),
            "margin": round(margin, 4),
            "accepted": accepted,
            "clauses": len(segments),
            "context": flags,
            "reason": reason,
        }
        if accepted or s1 >= BORDERLINE_SCORE:
            _write_log({
                "ts": datetime.now().isoformat(timespec="seconds"),
                "q": str(text)[:300],
                "top1": top1,
                "score1": round(s1, 4),
                "top2": top2,
                "score2": round(s2, 4),
                "margin": round(margin, 4),
                "accepted": accepted,
                "reason": reason,
                "clauses": len(segments),
                "context": list(flags),
            }, log_path)
        return res
    except Exception as e:
        _log_degrade_once(f"semantic_intent ошибка инференса: {e!r}", log_path)
        return dict(empty, reason="error")

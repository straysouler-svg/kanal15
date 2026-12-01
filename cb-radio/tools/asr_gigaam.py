"""GigaAM v3 (sherpa-onnx, Сбер) — распознавание для QA сухих TTS-треков.

Только для dry-записей: на звуке с радиоэффектом кабины сыплется (там — faster-whisper).
Веса и параметры init (feature_dim=64, model_type="nemo_transducer") проверены 18.11.
"""
import sys
from pathlib import Path

import numpy as np

_here = Path(__file__).resolve()
# 29.11 (аудит A.16): parents[2] при установке в корень диска давал IndexError — защищено
WS_ROOT = _here.parents[2] if len(_here.parents) > 2 else _here.parent
MODEL_DIR = WS_ROOT / "build" / "sherpa-onnx-nemo-transducer-punct-giga-am-v3-russian-2025-12-16"

_REC = None


def find_model_dir(explicit=""):
    """-> папка модели или None. explicit — из конфига; иначе ищем cb-radio/models/gigaam-v3,
    затем build/sherpa-onnx-... (дев-дерево, только НЕ-frozen — аудит A.16). Решение о бандле
    модели в установщик — на релизе."""
    if explicit:
        d = Path(explicit)
        return d if (d / "encoder.int8.onnx").exists() else None
    here = Path(__file__).resolve()
    cands = []
    if len(here.parents) > 1:                      # аудит A.16: файл в корне диска — parents[1] нет
        cands.append(here.parents[1] / "models" / "gigaam-v3")
    if not getattr(sys, "frozen", False):          # дев-дерево build/ — только в исходниках
        cands.append(WS_ROOT / "build" / "sherpa-onnx-nemo-transducer-punct-giga-am-v3-russian-2025-12-16")
    for cand in cands:
        if (cand / "encoder.int8.onnx").exists():
            return cand
    return None


def _c_path(p):
    """Путь к файлу модели для C++ sherpa_onnx/onnxruntime (29.11, аудит B.12): кириллица в
    %LOCALAPPDATA% (русское имя пользователя Windows) ломала открытие файлов. Launcher делает
    chdir(ROOT) — внутри него отдаём ОТНОСИТЕЛЬНЫЙ путь; снаружи с не-ASCII — короткий 8.3 путь WinAPI."""
    p = Path(p)
    try:
        rel = str(p.resolve().relative_to(Path.cwd().resolve()))
        if rel.isascii():
            return rel
    except (OSError, ValueError):
        pass
    s = str(p)
    if s.isascii():
        return s
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(1024)
        n = ctypes.windll.kernel32.GetShortPathNameW(s, buf, 1024)
        if n:
            return buf.value
    except Exception:
        pass
    return s


def recognizer(model_dir=""):
    global _REC
    if _REC is None:
        import sherpa_onnx
        d = find_model_dir(model_dir)
        if d is None:
            raise FileNotFoundError(f"модель GigaAM не найдена (gigaam_model_dir={model_dir!r})")
        _REC = sherpa_onnx.OfflineRecognizer.from_transducer(
            encoder=_c_path(d / "encoder.int8.onnx"),
            decoder=_c_path(d / "decoder.onnx"),
            joiner=_c_path(d / "joiner.onnx"),
            tokens=_c_path(d / "tokens.txt"),
            num_threads=4,
            sample_rate=16000,
            feature_dim=64,
            decoding_method="greedy_search",
            model_type="nemo_transducer",
        )
    return _REC


def unload():
    """Выгрузка по простою (тот же механизм IDLE_UNLOAD_S, что у whisper)."""
    global _REC
    _REC = None


def heard_text(x, model_dir=""):
    """x — float32 mono 16 кГц (диапазон [-1,1]) -> распознанный текст."""
    rec = recognizer(model_dir)
    stream = rec.create_stream()
    stream.accept_waveform(16000, np.clip(x, -1.0, 1.0).astype(np.float32))
    rec.decode_stream(stream)
    return stream.result.text

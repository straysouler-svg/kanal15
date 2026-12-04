"""Re-render every transmission from the saved dry ElevenLabs mp3s: cab background + radio FX.
No API calls, no credits.

  remix.py              everything (singles, scenes, reactions, kerchunks, variants/*)
  remix.py boroda ...   only lines of the given actor(s)
  remix.py --variants-only  only audio/variants/<variant>/{level3,scenes,reactions}
                        (no main dirs, no kerchunks); honours actor filter, --nocab, --with-music
  remix.py --backup     first copy the current wavs to audio/_backup_<time>
                        (with --variants-only copies only variants/)
  remix.py --nocab      render without the cab background (old sound)
  remix.py --with-music bake the cab music into the wavs (30.11: по умолчанию музыка НЕ
                        запекается — она живёт в движковом беде cab_bed; --nomusic = no-op)
  graf/voice            склеивается с лаем Графа (audio/fx/graf_bark_2.wav), как graf_voice_bark.py
"""
import json
import shutil
import sys
import time
from pathlib import Path

import numpy as np
import soundfile as sf
from scipy.signal import resample_poly

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cab  # noqa: E402
import gen_level3 as g  # noqa: E402

ROOT = g.ROOT
A = ROOT / "audio"


def dry(mp3):
    x, sr = sf.read(mp3, dtype="float32")
    if x.ndim > 1:
        x = x.mean(axis=1)
    if sr != g.SR:
        x = resample_poly(x, g.SR, sr).astype(np.float32)
    return x


def src(base, actor):
    """Dry source for a line: NN.mp3 (ElevenLabs) or NN_dry.wav (local clone), by the actor's engine."""
    mp3, wav = base.with_suffix(".mp3"), base.parent / f"{base.name}_dry.wav"
    order = (wav, mp3) if actor.get("engine") in ("xtts", "gpt-audio") else (mp3, wav)
    return next((p for p in order if p.exists()), None)


def phone(x):
    """A messenger voice note: narrow phone band, a little compression, no CB static/squelch."""
    v = x / (np.max(np.abs(x)) + 1e-9)
    v = g._band(v, 300, 3600, 4)
    v = np.tanh(v * 1.4) / np.tanh(1.4)
    pad = np.zeros(int(0.15 * g.SR))
    v = np.concatenate([pad, v, pad]) + np.random.default_rng(1).standard_normal(len(v) + 2 * len(pad)) * 0.002
    return (v / (np.max(np.abs(v)) + 1e-9) * 10 ** (-3 / 20)).astype(np.float32)


def forced_cab(c, force):
    """A line that talks about a sound ("сделаю потише", "Дизель, слезь") gets exactly that sound:
    force = ["rock"] / ["meow"] -> those extras always on, his other extras off."""
    if not c or not force:
        return c
    c = dict(c)
    ex = []
    for e in c.get("extras", []):
        e = dict(e)
        e["chance"] = 1.0 if (e.get("style") in force or e["kind"] in force) else 0.0
        ex.append(e)
    have = {e.get("style", e["kind"]) for e in ex} | {e["kind"] for e in ex}
    for k in force:
        if k not in have:
            ex.append({"kind": "music", "style": k, "db": -14} if k in ("retro", "rock", "pop", "dance", "hiphop",
                      "classic", "romance", "folk", "dutar", "uzpop", "course", "drums") else {"kind": k, "db": -14})
    c["extras"] = ex
    return c


def render(x, actor, far, rng, use_cab=True, force=None, no_music=True, ptt_fx=None):
    if actor.get("fx") == "phone":
        return phone(x)
    cab_spec = forced_cab(actor.get("cab"), force) if use_cab else None
    if no_music and cab_spec:
        # 25.11 (cab_bed_pilot): music-экстра уходит в движковый бед — в wet её не запекаем (иначе двойная музыка)
        # 01.12 (стрим #20): и bark — лай Графа звучит в cb_radio.py вторым актёром (_mix_graf_bark);
        # запечённый + живой = двойной лай в одной реплике. whine (скулёж) остаётся в wet.
        cab_spec = dict(cab_spec)
        cab_spec["extras"] = [e for e in cab_spec.get("extras", []) if e.get("kind") not in ("music", "bark")]
    x2 = cab.with_bed(x, cab_spec, rng)
    rcfg = dict(actor.get("radio", {}), far=far)
    if ptt_fx is not None:
        rcfg["ptt_fx"] = bool(ptt_fx)
    return g.radio(x2, rcfg, rng)


def want_ptt(key, actor):
    """Проезжим x_* с включённым ptt_fx — реальная тангента вместо синтетического клика/хвоста."""
    return key.startswith("x_") and actor.get("radio", {}).get("ptt_fx") is not False


def seed(*parts):
    return np.random.default_rng(abs(hash("|".join(map(str, parts)))) % 2**32)


def render_variants(data, only, use_cab, no_music):
    """Перерендер audio/variants/<variant>/{level3,scenes,reactions} из сухих исходников
    (.mp3 или _dry.wav), лежащих рядом с wet. Метаданные (actor/far/cab) — из
    phrases/level3_eleven.json по относительному пути wet-файла. Без API, кредиты не тратятся."""
    actors = data["actors"]
    vroot = A / "variants"
    if not vroot.exists():
        return 0, 0
    n = skipped = 0
    for vdir in sorted(p for p in vroot.iterdir() if p.is_dir()):
        variant = vdir.name
        for f in sorted(vdir.rglob("*.wav")):
            if f.stem.endswith("_dry"):
                continue
            parts = f.relative_to(vdir).with_suffix("").parts
            try:
                if parts[0] == "level3":
                    akey, i = parts[1], int(parts[2])
                    a = actors[akey]
                    item = a["phrases"][i - 1]
                    ln = item if isinstance(item, dict) else {}
                    far = False
                elif parts[0] == "scenes":
                    ln = data["scenes"][parts[1]][int(parts[2]) - 1]
                    akey = ln["actor"]
                    a = actors[akey]
                    far = ln.get("far", False)
                elif parts[0] == "reactions":
                    group, kind, i = parts[1], parts[2], int(parts[3])
                    node = data["reactions"][group][kind]
                    if isinstance(node, dict):
                        # вложенные пулы (knows: <actor> -> <target> -> [lines]) -> плоские kind__sub
                        k1, k2 = kind.split("__", 1)
                        node = data["reactions"][group][k1][k2]
                    ln = node[i - 1]
                    akey = ln["actor"]
                    a = actors[akey]
                    far = ln.get("far", False)
                else:
                    raise ValueError(f"неизвестный раздел {parts[0]!r}")
            except (KeyError, IndexError, ValueError, TypeError) as e:
                print(f"  !! variants/{variant}: нет метаданных для {'/'.join(parts)} ({e!r})")
                skipped += 1
                continue
            if only and akey not in only:
                continue
            mp3 = src(f.with_suffix(""), a)
            if not mp3:
                print(f"  !! variants/{variant}: нет сухого исходника для {'/'.join(parts)}")
                skipped += 1
                continue
            x = dry(mp3)
            # 30.11 (стрим #20): graf/voice — СНАЧАЛА лай Графа, потом голос (как в основном прогоне)
            if parts[0] == "reactions" and parts[1] == "graf" and parts[2] == "voice" \
                    and (A / "fx" / "graf_bark_2.wav").exists():
                bark = dry(A / "fx" / "graf_bark_2.wav")
                x = np.concatenate([bark / (np.abs(bark).max() + 1e-9) * 0.55,
                                    np.zeros(int(0.25 * g.SR), np.float32),
                                    x / (np.abs(x).max() + 1e-9) * 0.9]).astype(np.float32)
            sf.write(f, render(x, a, far, seed("variants", variant, *parts), use_cab, ln.get("cab"),
                               no_music=no_music,
                               ptt_fx=True if want_ptt(akey, a) else None), g.SR)
            n += 1
    return n, skipped


def main(argv):
    use_cab = "--nocab" not in argv
    # 30.11 (стрим #20): музыка живёт в движковом беде (cab_bed) и в wet НЕ запекается — это дефолт;
    # --with-music возвращает старое поведение, --nomusic оставлен для совместимости (no-op)
    no_music = "--with-music" not in argv
    variants_only = "--variants-only" in argv
    only = {x for x in argv if not x.startswith("--")} or None
    data = json.loads((ROOT / "phrases" / "level3_eleven.json").read_text(encoding="utf-8"))
    actors = data["actors"]
    if "--backup" in argv:
        b = A / f"_backup_{time.strftime('%Y%m%d_%H%M%S')}"
        subs = ("variants",) if variants_only else ("level3", "scenes", "reactions", "fx", "variants")
        for sub in subs:
            for f in (A / sub).rglob("*.wav"):
                dst = b / f.relative_to(A)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, dst)
        print("копия:", b)
    if variants_only:
        n, skipped = render_variants(data, only, use_cab, no_music)
        tail = f", только: {', '.join(sorted(only))}" if only else ""
        print(f"пересобрано файлов: {n} (variants{tail}, пропусков {skipped}, "
              f"{'с фоном кабины' if use_cab else 'без фона'})")
        return
    n = 0
    # singles (dropped ones are kept in level3_clean as NN_dropped.wav)
    for key, a in actors.items():
        if only and key not in only:
            continue
        drop = set(a.get("drop", []))
        for i in range(1, len(a["phrases"]) + 1):
            mp3 = src(A / "level3_clean" / key / f"{i:02d}", a)
            if not mp3:
                continue
            out = (A / "level3_clean" / key / f"{i:02d}_dropped.wav") if i in drop else (A / "level3" / key / f"{i:02d}.wav")
            item = a["phrases"][i - 1]
            force = item.get("cab") if isinstance(item, dict) else None
            sf.write(out, render(dry(mp3), a, False, seed(key, i), use_cab, force,
                                 no_music=no_music,
                                 ptt_fx=True if want_ptt(key, a) else None), g.SR)
            n += 1
    # scenes
    for sid, lines in data.get("scenes", {}).items():
        for i, ln in enumerate(lines, 1):
            if only and ln["actor"] not in only:
                continue
            mp3 = src(A / "scenes" / sid / f"{i:02d}", actors[ln["actor"]])
            if mp3:
                sf.write(A / "scenes" / sid / f"{i:02d}.wav",
                         render(dry(mp3), actors[ln["actor"]], ln.get("far", False), seed(sid, i), use_cab, ln.get("cab"),
                                no_music=no_music,
                                ptt_fx=True if want_ptt(ln["actor"], actors[ln["actor"]]) else None), g.SR)
                n += 1
    # reactions
    def render_reactions(group, kind, lines):
        nonlocal n
        # 30.11 (стрим #20): graf/voice — СНАЧАЛА лай Графа, потом Вера (как tools/graf_voice_bark.py),
        # иначе полный прогон remix затирал склейку сухим голосом
        bark = None
        if group == "graf" and kind == "voice" and (A / "fx" / "graf_bark_2.wav").exists():
            bark = dry(A / "fx" / "graf_bark_2.wav")
        for i, ln in enumerate(lines, 1):
            if only and ln["actor"] not in only:
                continue
            mp3 = src(A / "reactions" / group / kind / f"{i:02d}", actors[ln["actor"]])
            if mp3:
                x = dry(mp3)
                if bark is not None:
                    x = np.concatenate([bark / (np.abs(bark).max() + 1e-9) * 0.55,
                                        np.zeros(int(0.25 * g.SR), np.float32),
                                        x / (np.abs(x).max() + 1e-9) * 0.9]).astype(np.float32)
                sf.write(A / "reactions" / group / kind / f"{i:02d}.wav",
                         render(x, actors[ln["actor"]], ln.get("far", False), seed(group, kind, i), use_cab,
                                ln.get("cab"), no_music=no_music,
                                ptt_fx=True if want_ptt(ln["actor"], actors[ln["actor"]]) else None),
                         g.SR)
                n += 1

    for group, kinds in data.get("reactions", {}).items():
        if group.startswith("_"):
            continue
        for kind, lines in kinds.items():
            if kind.startswith("_"):
                continue
            if isinstance(lines, dict):
                # вложенные пулы (knows: <actor> -> <target> -> [lines]) -> плоские <actor>__<target>
                for sub, sublines in lines.items():
                    render_reactions(group, f"{kind}__{sub}", sublines)
            else:
                render_reactions(group, kind, lines)
    # variants: те же реплики с обращениями по имени (audio/variants/<variant>) из сухих исходников рядом с wet
    vn, vskipped = render_variants(data, only, use_cab, no_music)
    n += vn
    print(f"variants: пересобрано {vn}, пропусков {vskipped}")
    # kerchunks: somebody keys up in his cab and says nothing
    if only:
        print(f"пересобрано файлов: {n} (только: {', '.join(sorted(only))})")
        return
    rng = np.random.default_rng(2026)
    keys = list(actors)
    for i in range(1, 9):
        a = actors[keys[i % len(keys)]]
        secs = rng.uniform(0.15, 0.8)
        x = cab.kerchunk_bed(secs, a.get("cab") if use_cab else None, rng)
        cfg = {"noise_db": rng.uniform(-30, -20), "far": bool(rng.integers(0, 2)), "roger_beep": i == 8}
        w = g.radio(x if np.any(x) else np.zeros(int(secs * g.SR), np.float32), cfg, rng) * rng.uniform(0.35, 0.7)
        sf.write(A / "fx" / f"kerchunk_{i:02d}.wav", w.astype(np.float32), g.SR)
        n += 1
    print(f"пересобрано файлов: {n} ({'с фоном кабины' if use_cab else 'без фона'})")


if __name__ == "__main__":
    main(sys.argv[1:])

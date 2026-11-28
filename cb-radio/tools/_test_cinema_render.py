# -*- coding: utf-8 -*-
"""Рендер-прoba layout=cinema: реальные русские переводы рекламных роликов из ads/cafes.json.
Кадры: n=26 (самый короткий перевод, 118 знаков), n=159 (самый длинный, 246), медианный по длине.
Скриншоты headless Chrome 1920x1080 -> D:/_kimi_shots/real_rus_{short,long,mid}.png"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "cb-radio"))
import overlay

PORT = 47999
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
OUT = Path(r"D:/_kimi_shots")

overlay.start(PORT, str(ROOT / "cb-radio/phrases/level3_eleven.json"), log=lambda m: None)

cafes = json.loads((ROOT / "cb-radio/ads/cafes.json").read_text(encoding="utf-8"))["cafes"]
by_n = {c["n"]: c for c in cafes}
short = min(by_n.values(), key=lambda c: len(c["rus"]))
long = max(by_n.values(), key=lambda c: len(c["rus"]))
mid = min(by_n.values(), key=lambda c: abs(len(c["rus"]) - 168))
for tag, c in (("short", short), ("long", long), ("mid", mid)):
    print(tag, "n=", c["n"], "len=", len(c["rus"]), "ogg=", (ROOT / f"cb-radio/ads/{c['n']:03d}.ogg").exists())

def shot(scene):
    p = OUT / f"real_rus_{scene}.png"
    subprocess.run([CHROME, "--headless=new", "--disable-gpu", "--window-size=1920,1080",
                    "--hide-scrollbars", f"--screenshot={p.as_posix()}",
                    f"--user-data-dir={Path(os.environ['TEMP']) / ('ov3_' + scene)}",
                    "--virtual-time-budget=4000", f"http://127.0.0.1:{PORT}/?layout=cinema"])
    print("shot", p)

overlay.ad(short["rus"], 22)
time.sleep(0.4); shot("short")
overlay.ad(long["rus"], 30)
time.sleep(0.4); shot("long")
overlay.ad(mid["rus"], 25)
time.sleep(0.4); shot("mid")
overlay.stop()

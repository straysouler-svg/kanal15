# -*- coding: utf-8 -*-
"""Нарезка рекламного щита (layout=cinema, kind "ad") из promo/overlay_art/billboard/billboard_2.png.

Вырезает щит с белого фона (мягкая альфа, свечение лампочек не съедается), режет на 3 слоя:
  billboard_top.png — стрелка с лампочками + верх рамы + начало поля (строки 67..232)
  billboard_mid.png — ровный тайлящийся срез поля с одной дорожкой, шов молоко-к-молоку (строки 233..283)
  billboard_bot.png — низ рамы + ножки (строки 284..812)

Заодно генерирует cb-radio/overlay_assets.py — base64-константы слоёв, шрифта Orelega One
и координаты лампочек стрелки (для CSS-моргания). overlay.py импортирует этот модуль,
поэтому PyInstaller-сборке и CODE-zip ничего дополнительно не нужно.

Запуск: py -3 cb-radio/overlay_assets/make_billboard.py   (из корня репо)
"""
import base64
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "promo/overlay_art/billboard/billboard_2.png"
OUT_DIR = Path(__file__).resolve().parent
FONT = ROOT / "promo/design/Channel15_Design_Pack/fonts/OrelegaOne-Regular.ttf"
GEN_MODULE = Path(__file__).resolve().parents[1] / "overlay_assets.py"

# строки нарезки (см. анализ растра 28.11): не-белое начинается с y=67; двойные дорожки поля
# идут с шагом ~52 px (221-228, 275-280, 332, ..., 634-642); рама-низ ~647-663, ножки до 812.
# 28.11 (правка Шефа): ВСЯ рифлёная часть поля — в тайлящемся mid, bot начинается ПОСЛЕ последней
# дорожки — только рама-низ + ножки. Иначе в bot запечены лишние ряды поля и под коротким текстом
# остаётся пустая полоса (щит должен облегать текст и расти только за счёт mid).
ROW_TOP_END = 232        # конец верха (после первой двойной дорожки 221-228)
ROW_MID_START, ROW_MID_END = 233, 283   # 51 px: молоко + дорожка 275-280, шов молоко
ROW_BOT_START = 643      # после последней дорожки (634-642): рама-низ + ножки, без лишнего поля
COL0, COL1 = 110, 1150   # обрезка прозрачных полей по бокам (не-белое 121..1142 + запас)


def _alpha_cut(im):
    """Белый фон -> прозрачность. Молочное поле (#f8f4e3, min-канал ~227) остаётся непрозрачным,
    серая тень под ножками — мягко полупрозрачной, белый фон и его светлый градиент/шум уходят в 0."""
    import numpy as np
    from scipy import ndimage
    rgb = np.asarray(im.convert("RGB")).astype(int)
    mn = rgb.min(2)
    a = np.clip((250 - mn) * 12, 0, 255).astype(np.uint8)
    a[mn > 245] = 0                          # почти чистый белый — прозрачен всегда
    neutral = (rgb.max(2) - mn < 12) & (mn > 225)
    a[neutral] = 0                           # серая студийная тень — прозрачна (молоко поля тёплое, остаётся)
    mask = a > 0
    lab, n = ndimage.label(mask)
    for i in range(1, n + 1):                # мелкий шум/крошки белого — в ноль
        if (lab == i).sum() < 200:
            a[lab == i] = 0
    out = np.dstack([rgb.astype(np.uint8), a])
    return Image.fromarray(out, "RGBA")


def _bulb_coords(im):
    """Тёплые светящиеся точки стрелки (y 65..150) — центры кластеров в координатах ИСХОДНИКА."""
    import numpy as np
    from scipy import ndimage
    a = np.asarray(im.convert("RGB")).astype(int)
    r, g, b = a[:, :, 0], a[:, :, 1], a[:, :, 2]
    mask = (r > 210) & (g > 150) & (g < 235) & (b < 140) & (r - b > 90)
    mask[:65] = False
    mask[150:] = False
    lab, n = ndimage.label(mask)
    bulbs = []
    for i in range(1, n + 1):
        yy, xx = np.where(lab == i)
        if len(xx) >= 30:                       # мелкий мусор отбрасываем
            bulbs.append((round(float(xx.mean())), round(float(yy.mean()))))
    return sorted(bulbs)


def main():
    im = Image.open(SRC)
    cut = _alpha_cut(im)
    # ВАЖНО (брак 28.11): все три слоя режутся по ОДНОМУ горизонтальному окну — стрелка и ножки
    # входят в общий холст с прозрачными полями. Иначе у слоёв разная ширина и при width:100%
    # красные кромки рамы в top/mid/bot масштабируются по-разному и вертикаль «съезжает».
    gx0, gx1 = COL0, COL1
    layers = {
        "top": (0, ROW_TOP_END),
        "mid": (ROW_MID_START, ROW_MID_END),
        "bot": (ROW_BOT_START, im.height),
    }
    sizes = {}
    parts = []
    for name, (y0, y1) in layers.items():
        layer = cut.crop((gx0, y0, gx1, y1))
        bbox = layer.getbbox()
        ytop, ybot = (bbox[1], bbox[3]) if bbox else (0, y1 - y0)
        layer = layer.crop((0, ytop, gx1 - gx0, ybot))   # горизонталь БЕЗ обрезки, вертикаль — по содержимому
        path = OUT_DIR / f"billboard_{name}.png"
        layer.save(path, optimize=True)
        sizes[name] = [layer.size[0], layer.size[1]]
        print(f"{path.name}: {layer.size[0]}x{layer.size[1]} "
              f"{path.stat().st_size // 1024} КБ (исходная строка {y0 + ytop}..{y0 + ybot})")
        b64 = base64.b64encode(path.read_bytes()).decode()
        parts.append(f'BILLBOARD_{name.upper()} = (\n'
                     + "\n".join(f'    "{b64[i:i + 100]}"' for i in range(0, len(b64), 100))
                     + "\n)\n")
    parts.append(f"BILLBOARD_SIZES = {sizes!r}\n")
    font_b64 = base64.b64encode(FONT.read_bytes()).decode()
    parts.append('ORELEGA_ONE_FONT = (\n'
                 + "\n".join(f'    "{font_b64[i:i + 100]}"' for i in range(0, len(font_b64), 100))
                 + "\n)\n")
    bulbs = _bulb_coords(im)
    parts.append(f"ARROW_BULBS = {bulbs!r}\n")
    header = ('# -*- coding: utf-8 -*-\n'
              '"""Сгенерировано overlay_assets/make_billboard.py из billboard_2.png — НЕ править руками.\n'
              'Base64-слои рекламного щита (layout=cinema), шрифт Orelega One (OFL) и координаты лампочек."""\n')
    GEN_MODULE.write_text(header + "\n".join(parts), encoding="utf-8")
    print(f"lamps: {len(bulbs)}; module {GEN_MODULE} {GEN_MODULE.stat().st_size // 1024} КБ")


if __name__ == "__main__":
    main()

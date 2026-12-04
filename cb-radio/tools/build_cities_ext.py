# -*- coding: utf-8 -*-
"""Города мега-сборки (модовые карты) -> map/cities_ext.json (этап 1 расширения географии).

Источники координат (мировая сетка ETS2, те же единицы, что map/cities_full.json):
  1. Открытые JSON Koenvh1/ETS2-City-Coordinate-Retriever (реальные (x, z) модов на общей
     сетке Европы). cities_sibirmap.json НЕ используем — он на старой несовместимой сетке.
  2. Курированная таблица CURATED (реальные lat/lon ключевых городов мега-сборки) — для
     городов, которых нет у Koenvh1: проекция SCS Lambert (fit_map.lcc/fit/predict, order=1),
     обученная на европейских городах cities_full.json (country != "uk"). Контрольные точки
     брифа: Хабаровск (291559, -285874), Тегеран (184207, 41392).

Приоритет: токен есть в валидных записях Koenvh1 -> координаты Koenvh1 (src "koenvh1"),
русское имя/страна/регион — из CURATED; иначе проекция Lambert (src "lambert").
Sanity-чек записей Koenvh1: x < 25000 (сбой сетки восточных модов), |x|/|z| > 1e6,
невалидные float, изоляция от кластера своей страны > 50 км (напр. tanta promods_me
висит в 73 км от ближайшего египетского города — явный сбой записи).

Железный инвариант: ни один токен cities_full.json не попадает в cities_ext.json (0 пересечений).

  build/venv/Scripts/python.exe -X utf8 cb-radio/tools/build_cities_ext.py
"""
import json
import math
import sys
import urllib.request
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent                                   # cb-radio/
sys.path.insert(0, str(HERE))
from fit_map import lcc, fit, predict                # noqa: E402

M = ROOT / "map"
KOENVH1_BASE = "https://raw.githubusercontent.com/Koenvh1/ETS2-City-Coordinate-Retriever/master/"
KOENVH1_FILES = [                                    # порядок = приоритет при дублях токенов
    "cities_rusmap_2.0.json",
    "cities_srm.json",
    "cities_kz.json",
    "cities_promods_me_2.45.json",
    "cities_yks_turkey.json",
    "cities_egypt.json",
    "cities_open_spaces.json",
]
X_MIN = 25000.0          # восточные моды: x меньше — сбой сетки (Zagreb 20444 в yks_turkey)
XY_MAX = 1_000_000.0
CLUSTER_MAX_M = 50_000.0  # дальше от ближайшего города своей страны — изолированный сбой записи

COUNTRY_NORM = {"saudia": "saudi_arabia"}            # написание Koenvh1 -> единый токен

# макрорегион по стране (для записей Koenvh1 вне курированной таблицы); russia — по координатам
REGION_BY_COUNTRY = {
    "belarus": "eu_ru",
    "georgia": "caucasus", "armenia": "caucasus", "azerbaijan": "caucasus",
    "kazakhstan": "central_asia", "uzbekistan": "central_asia", "kyrgyzstan": "central_asia",
    "tajikistan": "central_asia", "turkmenistan": "central_asia",
    "mongolia": "east_asia", "china": "east_asia",
    "turkey": "middle_east", "iran": "middle_east", "iraq": "middle_east",
    "lebanon": "middle_east", "syria": "middle_east", "jordan": "middle_east",
    "israel": "middle_east", "egypt": "middle_east", "saudi_arabia": "middle_east",
    "uae": "middle_east", "kktc": "middle_east", "westbank": "middle_east",
}

# Курированная таблица: (токен, русское имя, страна, макрорегион, lat, lon).
# Токены совпадают с ETS2/Koenvh1 там, где город у них есть (тогда координаты — Koenvh1);
# lat/lon — реальные, для Lambert-проекции остальных и кросс-чека совпавших.
CURATED = [
    # --- eu_ru ---
    ("moscow", "Москва", "russia", "eu_ru", 55.7558, 37.6173),
    ("minsk", "Минск", "belarus", "eu_ru", 53.9006, 27.5590),
    ("brect", "Брест", "belarus", "eu_ru", 52.0976, 23.7341),
    ("gomel", "Гомель", "belarus", "eu_ru", 52.4345, 30.9754),
    ("vitebsk", "Витебск", "belarus", "eu_ru", 55.1848, 30.2016),
    ("grodno", "Гродно", "belarus", "eu_ru", 53.6694, 23.8131),
    ("smolensk", "Смоленск", "russia", "eu_ru", 54.7826, 32.0453),
    ("bryansk", "Брянск", "russia", "eu_ru", 53.2521, 34.3717),
    ("voronezh", "Воронеж", "russia", "eu_ru", 51.6720, 39.1843),
    ("kursk", "Курск", "russia", "eu_ru", 51.7304, 36.1926),
    ("belgorod", "Белгород", "russia", "eu_ru", 50.5956, 36.5873),
    ("tula", "Тула", "russia", "eu_ru", 54.1961, 37.6182),
    ("tver", "Тверь", "russia", "eu_ru", 56.8584, 35.9119),
    ("yaroslavl", "Ярославль", "russia", "eu_ru", 57.6261, 39.8845),
    ("vladimir", "Владимир", "russia", "eu_ru", 56.1290, 40.4066),
    ("nowajgorod", "Нижний Новгород", "russia", "eu_ru", 56.2965, 43.9361),
    ("kazan", "Казань", "russia", "eu_ru", 55.7887, 49.1221),
    ("samara", "Самара", "russia", "eu_ru", 53.1959, 50.1002),
    ("saratov", "Саратов", "russia", "eu_ru", 51.5336, 46.0343),
    ("volgograd", "Волгоград", "russia", "eu_ru", 48.7080, 44.5133),
    ("astrakhan", "Астрахань", "russia", "eu_ru", 46.3497, 48.0408),
    ("ufa", "Уфа", "russia", "eu_ru", 54.7388, 55.9721),
    ("orenburg", "Оренбург", "russia", "eu_ru", 51.7676, 55.0972),
    ("krasnodar", "Краснодар", "russia", "eu_ru", 45.0355, 38.9753),
    ("rostov", "Ростов-на-Дону", "russia", "eu_ru", 47.2357, 39.7015),
    ("sochi", "Сочи", "russia", "eu_ru", 43.5855, 39.7231),
    ("novorossiysk", "Новороссийск", "russia", "eu_ru", 44.7235, 37.7687),
    ("stavropol", "Ставрополь", "russia", "eu_ru", 45.0428, 41.9734),
    ("arxangelsk", "Архангельск", "russia", "eu_ru", 64.5401, 40.5433),
    ("murmansk_rp", "Мурманск", "russia", "eu_ru", 68.9585, 33.0827),
    ("petrozavodsk", "Петрозаводск", "russia", "eu_ru", 61.7891, 34.3597),
    ("siktivkar", "Сыктывкар", "russia", "eu_ru", 61.6688, 50.8356),
    ("kirov", "Киров", "russia", "eu_ru", 58.6035, 49.6679),
    # --- ural_sib ---
    ("perm", "Пермь", "russia", "ural_sib", 58.0105, 56.2502),
    ("yekaterinburg", "Екатеринбург", "russia", "ural_sib", 56.8389, 60.6057),
    ("chelyabinsk", "Челябинск", "russia", "ural_sib", 55.1644, 61.4368),
    ("kurgan", "Курган", "russia", "ural_sib", 55.4407, 65.3411),
    ("tyumen", "Тюмень", "russia", "ural_sib", 57.1522, 65.5272),
    ("surgut", "Сургут", "russia", "ural_sib", 61.2540, 73.3962),
    ("omsk", "Омск", "russia", "ural_sib", 54.9885, 73.3242),
    ("novosibirsk", "Новосибирск", "russia", "ural_sib", 55.0084, 82.9357),
    ("barnaul", "Барнаул", "russia", "ural_sib", 53.3549, 83.7698),
    ("gorno_altaysk", "Горно-Алтайск", "russia", "ural_sib", 51.9584, 85.9603),
    ("kemerovo", "Кемерово", "russia", "ural_sib", 55.3333, 86.0833),
    ("novokuznetsk", "Новокузнецк", "russia", "ural_sib", 53.7596, 87.1216),
    ("tomsk", "Томск", "russia", "ural_sib", 56.4846, 84.9476),
    ("krasnoyarsk", "Красноярск", "russia", "ural_sib", 56.0153, 92.8932),
    ("abakan", "Абакан", "russia", "ural_sib", 53.7106, 91.4292),
    ("bratsk", "Братск", "russia", "ural_sib", 56.1514, 101.6340),
    ("irkutsk", "Иркутск", "russia", "ural_sib", 52.2869, 104.3050),
    ("ulan_ude", "Улан-Удэ", "russia", "ural_sib", 51.8334, 107.5841),
    # --- fareast ---
    ("chita", "Чита", "russia", "fareast", 52.0317, 113.5009),
    ("blagoveshchensk", "Благовещенск", "russia", "fareast", 50.2642, 127.5363),
    ("belogorsk", "Белогорск", "russia", "fareast", 50.9214, 128.4736),
    ("birobidzhan", "Биробиджан", "russia", "fareast", 48.7946, 132.9218),
    ("khabarovsk", "Хабаровск", "russia", "fareast", 48.4827, 135.0837),
    ("komsomolsk", "Комсомольск-на-Амуре", "russia", "fareast", 50.5503, 137.0079),
    ("ussuriysk", "Уссурийск", "russia", "fareast", 43.7974, 131.9511),
    ("vladivostok", "Владивосток", "russia", "fareast", 43.1155, 131.8855),
    ("nakhodka", "Находка", "russia", "fareast", 42.8240, 132.8928),
    ("yuzhno_sakhalinsk", "Южно-Сахалинск", "russia", "fareast", 46.9591, 142.7381),
    ("magadan", "Магадан", "russia", "fareast", 59.5682, 150.8085),
    ("yakutsk", "Якутск", "russia", "fareast", 62.0355, 129.6755),
    # --- caucasus ---
    ("tbilisi", "Тбилиси", "georgia", "caucasus", 41.7151, 44.8271),
    ("batumi", "Батуми", "georgia", "caucasus", 41.6461, 41.6400),
    ("kutaisi", "Кутаиси", "georgia", "caucasus", 42.2679, 42.6946),
    ("yerevan", "Ереван", "armenia", "caucasus", 40.1872, 44.5152),
    ("gyumri", "Гюмри", "armenia", "caucasus", 40.7894, 43.8475),
    ("baku", "Баку", "azerbaijan", "caucasus", 40.4093, 49.8671),
    ("gyandzha", "Гянджа", "azerbaijan", "caucasus", 40.6828, 46.3606),
    ("vladikavkaz", "Владикавказ", "russia", "caucasus", 43.0370, 44.6819),
    ("grozny", "Грозный", "russia", "caucasus", 43.3168, 45.6983),
    ("makhachkala", "Махачкала", "russia", "caucasus", 42.9849, 47.5047),
    # --- central_asia ---
    ("atyrau", "Атырау", "kazakhstan", "central_asia", 47.1167, 51.8833),
    ("aktobe", "Актобе", "kazakhstan", "central_asia", 50.2839, 57.1670),
    ("uralsk", "Уральск", "kazakhstan", "central_asia", 51.2333, 51.3667),
    ("kostanay", "Костанай", "kazakhstan", "central_asia", 53.2144, 63.6246),
    ("petropavlovsk", "Петропавловск", "kazakhstan", "central_asia", 54.8753, 69.1622),
    ("astana", "Астана", "kazakhstan", "central_asia", 51.1694, 71.4491),
    ("karaganda", "Караганда", "kazakhstan", "central_asia", 49.8047, 73.1094),
    ("pavlodar", "Павлодар", "kazakhstan", "central_asia", 52.2870, 76.9674),
    ("ust_kamenogorsk", "Усть-Каменогорск", "kazakhstan", "central_asia", 49.9483, 82.6275),
    ("semey", "Семей", "kazakhstan", "central_asia", 50.4111, 80.2275),
    ("almaty", "Алматы", "kazakhstan", "central_asia", 43.2380, 76.9450),
    ("taraz", "Тараз", "kazakhstan", "central_asia", 42.9000, 71.3667),
    ("shymkent", "Шымкент", "kazakhstan", "central_asia", 42.3417, 69.5903),
    ("kyzylorda", "Кызылорда", "kazakhstan", "central_asia", 44.8488, 65.4823),
    ("aktau", "Актау", "kazakhstan", "central_asia", 43.6500, 51.1500),
    ("tashkent", "Ташкент", "uzbekistan", "central_asia", 41.2995, 69.2401),
    ("samarkand", "Самарканд", "uzbekistan", "central_asia", 39.6542, 66.9597),
    ("bukhara", "Бухара", "uzbekistan", "central_asia", 39.7747, 64.4286),
    ("nukus", "Нукус", "uzbekistan", "central_asia", 42.4731, 59.6103),
    ("bishkek", "Бишкек", "kyrgyzstan", "central_asia", 42.8746, 74.5698),
    ("osh", "Ош", "kyrgyzstan", "central_asia", 40.5283, 72.7985),
    ("dushanbe", "Душанбе", "tajikistan", "central_asia", 38.5598, 68.7870),
    ("ashgabat", "Ашхабад", "turkmenistan", "central_asia", 37.9601, 58.3261),
    ("turkmenbashi", "Туркменбаши", "turkmenistan", "central_asia", 40.0228, 52.9697),
    # --- east_asia ---
    ("ulaanbaatar", "Улан-Батор", "mongolia", "east_asia", 47.8864, 106.9057),
    ("darkhan", "Дархан", "mongolia", "east_asia", 49.4686, 105.9228),
    ("bayan_olgii", "Баян-Улгий", "mongolia", "east_asia", 48.9683, 89.9708),
    ("urumqi", "Урумчи", "china", "east_asia", 43.8256, 87.6168),
    ("kashgar", "Кашгар", "china", "east_asia", 39.4677, 75.9938),
    ("hami", "Хами", "china", "east_asia", 42.8185, 93.5149),
    ("lanzhou", "Ланьчжоу", "china", "east_asia", 36.0611, 103.8343),
    ("harbin", "Харбин", "china", "east_asia", 45.8038, 126.5349),
    ("manzhouli", "Маньчжурия", "china", "east_asia", 49.5979, 117.4339),
    ("beijing", "Пекин", "china", "east_asia", 39.9042, 116.4074),
    # --- middle_east ---
    ("ankara", "Анкара", "turkey", "middle_east", 39.9334, 32.8597),
    ("izmir", "Измир", "turkey", "middle_east", 38.4237, 27.1428),
    ("antalya", "Анталья", "turkey", "middle_east", 36.8841, 30.7056),
    ("adana", "Адана", "turkey", "middle_east", 37.0000, 35.3213),
    ("gaziantep", "Газиантеп", "turkey", "middle_east", 37.0662, 37.3833),
    ("samsun", "Самсун", "turkey", "middle_east", 41.2867, 36.3300),
    ("trabzon", "Трабзон", "turkey", "middle_east", 41.0015, 39.7178),
    ("erzurum", "Эрзурум", "turkey", "middle_east", 39.9043, 41.2679),
    ("van", "Ван", "turkey", "middle_east", 38.4948, 43.3832),
    ("tehran", "Тегеран", "iran", "middle_east", 35.6892, 51.3890),
    ("tabriz", "Тебриз", "iran", "middle_east", 38.0962, 46.2738),
    ("isfahan", "Исфахан", "iran", "middle_east", 32.6546, 51.6680),
    ("shiraz", "Шираз", "iran", "middle_east", 29.5918, 52.5837),
    ("mashhad", "Мешхед", "iran", "middle_east", 36.2972, 59.6067),
    ("bandar_abbas", "Бендер-Аббас", "iran", "middle_east", 27.1832, 56.2666),
    ("baghdad", "Багдад", "iraq", "middle_east", 33.3152, 44.3661),
    ("basra", "Басра", "iraq", "middle_east", 30.5085, 47.7804),
    ("erbil", "Эрбиль", "iraq", "middle_east", 36.1912, 44.0092),
    ("beirut", "Бейрут", "lebanon", "middle_east", 33.8938, 35.5018),
    ("damascus", "Дамаск", "syria", "middle_east", 33.5138, 36.2765),
    ("amman", "Амман", "jordan", "middle_east", 31.9454, 35.9284),
    ("aqaba", "Акаба", "jordan", "middle_east", 29.5321, 35.0063),
    ("jerusalem", "Иерусалим", "israel", "middle_east", 31.7683, 35.2137),
    ("telaviv", "Тель-Авив", "israel", "middle_east", 32.0853, 34.7818),
    ("haifa", "Хайфа", "israel", "middle_east", 32.7940, 34.9896),
    ("cairo", "Каир", "egypt", "middle_east", 30.0444, 31.2357),
    ("alexandria", "Александрия", "egypt", "middle_east", 31.2001, 29.9187),
    ("suez", "Суэц", "egypt", "middle_east", 29.9668, 32.5498),
    ("riyadh", "Эр-Рияд", "saudi_arabia", "middle_east", 24.7136, 46.6753),
    ("jeddah", "Джидда", "saudi_arabia", "middle_east", 21.4858, 39.1925),
    ("dubai", "Дубай", "uae", "middle_east", 25.2048, 55.2708),
    ("abu_dhabi", "Абу-Даби", "uae", "middle_east", 24.4539, 54.3773),
]

ANCHORS = ["khabarovsk", "vladivostok", "novosibirsk", "moscow", "astana", "samarkand",
           "tbilisi", "tehran", "amman", "urumqi", "ulaanbaatar"]


def train_lambert(full, geo):
    """SCS Lambert (order=1) на европейских городах cities_full (country != "uk"):
    контроль брифа — Хабаровск (291559, -285874), Тегеран (184207, 41392)."""
    ts = [t for t, c in full.items() if c["country"] != "uk" and t in geo]
    P = np.array([lcc(geo[t]["lat"], geo[t]["lon"]) for t in ts])
    G = np.array([[full[t]["x"], full[t]["z"]] for t in ts])
    print(f"lambert: {len(ts)} опорных городов (country != uk), order 1")
    return fit(P, G, 1)


def fetch_koenvh1():
    """Валидные записи Koenvh1: {tok: {name, country, x, z}}. Санити-чек сбоев сетки."""
    recs = {}
    for fname in KOENVH1_FILES:
        with urllib.request.urlopen(KOENVH1_BASE + fname, timeout=30) as r:
            data = json.loads(r.read().decode("utf-8"))
        n0 = len(recs)
        for c in data.get("citiesList") or []:
            tok = str(c.get("gameName") or "").strip().lower()
            if not tok:
                continue
            try:
                x, z = float(c["x"]), float(c["z"])
            except (TypeError, ValueError):
                print(f"  sanity-drop {fname}:{tok} — невалидные float")
                continue
            if x < X_MIN or abs(x) > XY_MAX or abs(z) > XY_MAX:
                print(f"  sanity-drop {fname}:{tok} — вне сетки ({x:.0f}, {z:.0f})")
                continue
            if tok in recs:
                continue                              # дубль токена: первый файл в списке главнее
            country = str(c.get("country") or "").strip().lower()
            recs[tok] = {"name": str(c.get("realName") or tok).strip() or tok,
                         "country": COUNTRY_NORM.get(country, country), "x": x, "z": z}
        print(f"  {fname}: +{len(recs) - n0}")
    # изоляция от кластера своей страны (сбой записи, напр. tanta в 73 км от египетских городов)
    by_country = {}
    for t, r in recs.items():
        by_country.setdefault(r["country"], []).append(t)
    drops = []
    for t, r in recs.items():
        peers = [u for u in by_country[r["country"]] if u != t]
        if not peers:
            continue
        dmin = min(math.hypot(recs[u]["x"] - r["x"], recs[u]["z"] - r["z"]) for u in peers)
        if dmin > CLUSTER_MAX_M:
            drops.append((t, dmin, r["country"]))
    for t, dmin, country in drops:
        print(f"  sanity-drop {t} — {dmin / 1000:.0f} км до ближайшего города ({country})")
        del recs[t]
    return recs


def main():
    full = json.loads((M / "cities_full.json").read_text(encoding="utf-8"))
    geo = json.loads((M / "city_geo.json").read_text(encoding="utf-8"))
    coef = train_lambert(full, geo)
    koenvh1 = fetch_koenvh1()
    print(f"koenvh1: {len(koenvh1)} валидных записей")

    out, curated_toks = {}, []
    for tok, ru, country, region, lat, lon in CURATED:
        if tok in full:                               # железный инвариант — 0 пересечений
            print(f"  skip curated {tok} — уже есть в cities_full.json")
            continue
        curated_toks.append(tok)
        if tok in koenvh1:
            k = koenvh1.pop(tok)
            x, z, src = k["x"], k["z"], "koenvh1"
            pr = predict(coef, np.array([lcc(lat, lon)]), 1)[0]
            dev = math.hypot(pr[0] - x, pr[1] - z)
            if dev > 150_000:
                print(f"  ! {tok}: koenvh1 ({x:.0f}, {z:.0f}) в {dev / 1000:.0f} км от lambert")
        else:
            pr = predict(coef, np.array([lcc(lat, lon)]), 1)[0]
            x, z, src = float(pr[0]), float(pr[1]), "lambert"
        out[tok] = {"name": ru, "country": country, "region": region,
                    "x": round(x, 1), "z": round(z, 1), "src": src}

    for tok, k in koenvh1.items():                    # остальные валидные записи Koenvh1
        if tok in full or tok in out:
            continue
        region = REGION_BY_COUNTRY.get(k["country"])
        if region is None:                            # russia и пр. — по ближайшему курированному
            near = min(curated_toks, key=lambda t: (out[t]["x"] - k["x"]) ** 2
                       + (out[t]["z"] - k["z"]) ** 2)
            region = out[near]["region"]
        out[tok] = {"name": k["name"], "country": k["country"], "region": region,
                    "x": round(k["x"], 1), "z": round(k["z"], 1), "src": "koenvh1"}

    inter = sorted(set(out) & set(full))
    assert not inter, f"пересечение с cities_full.json: {inter}"
    missing = [t for t in ANCHORS if t not in out]
    assert not missing, f"нет опорных токенов: {missing}"
    for t, c in out.items():
        assert all(k in c for k in ("name", "country", "region", "x", "z", "src")), t
        assert c["src"] in ("koenvh1", "lambert"), t

    (M / "cities_ext.json").write_text(json.dumps(out, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
                                       encoding="utf-8")
    from collections import Counter
    print(f"cities_ext: {len(out)} городов, пересечений с cities_full: 0")
    print("  по src:", dict(Counter(c["src"] for c in out.values())))
    print("  по region:", dict(Counter(c["region"] for c in out.values())))
    print("  опорные:", {t: (out[t]["x"], out[t]["z"]) for t in ANCHORS})


if __name__ == "__main__":
    main()

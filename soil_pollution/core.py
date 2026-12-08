"""Расчёты без QGIS и numpy: разбор значений, справочник норм, Kc, Zc, классы, тексты."""
import csv
import io
import json
import os
import math
import re

PLUGIN_DIR = os.path.dirname(__file__)
FORMS = ("Валовое", "Подвижная", "Водорастворимая")
GROUPS = (("pesch", "песчаные и супесчаные"),
          ("kisl", "суглинистые и глинистые, pH KCl < 5,5"),
          ("neitr", "суглинистые и глинистые, pH KCl > 5,5"))
# границы классов Zc; первая включается в «умеренно опасную» (16 ≤ Zc ≤ 32), остальные — в меньшую категорию
SCALES = {
    4: ((16, 32, 128), ("Допустимая", "Умеренно опасная", "Опасная", "Чрезвычайно опасная")),
    5: ((16, 32, 64, 128), ("Допустимая", "Умеренно опасная", "Опасная", "Очень опасная",
                            "Чрезвычайно опасная")),
}
MODELS = {"auto": "авто", "sph": "сферическая", "exp": "экспоненциальная", "gau": "гауссова"}
METHODS = {"ok": "обычный кригинг", "rk": "регрессионный кригинг", "ked": "кригинг с внешним дрейфом"}

_norms = None


def parse(v):
    """Значение пробы → (число, «ниже предела обнаружения») или None, если числа нет."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        x, lod = float(v), False
    else:
        s = re.sub(r"[\s\u00a0\u202f]", "", str(v))
        lod = s.startswith("<")
        s = s[1:] if lod else s
        if not re.match(r"^(\d+[.,]?\d*|[.,]\d+)([eE][+-]?\d+)?$", s):
            return None
        x = float(s.replace(",", "."))
    if x != x or x in (float("inf"), float("-inf")) or x < 0:
        return None
    return x, lod


def load_norms():
    global _norms
    if _norms is None:
        with open(os.path.join(PLUGIN_DIR, "norms.json"), encoding="utf-8") as fh:
            _norms = json.load(fh)
    return _norms


def norm_for(item, group="kisl"):
    """Норматив компонента: ПДК, а если её нет — ОДК по группе почв (pesch, kisl, neitr)."""
    if item.get("pdk") is not None:
        return item["pdk"]
    odk = item.get("odk")
    return odk.get(group) if odk else None


def match_fields(names, form="Валовое"):
    """Поля слоя → записи справочника: первый буквенный токен имени сверяется с символом и названиями."""
    keys = {}
    for item in load_norms()["items"]:
        if item["form"] != form or (item.get("pdk") is None and not item.get("odk")):
            continue
        for k in [item["sym"], item["name"]] + list(item.get("aliases", [])):
            if k:
                keys.setdefault(k.lower(), item)
    found = {}
    for name in names:
        for pattern in (r"[^\W\d_]+\d*", r"[^\W\d_]+"):   # «Cr6» целиком, потом «Pb» из «Pb_1»
            m = re.match(pattern, name.strip())
            if m and m.group(0).lower() in keys:
                found[name] = keys[m.group(0).lower()]
                break
    return found


def ratio(raw, norm):
    """C / норматив (для «<x» берётся x); None — числа нет или норматива нет."""
    p = parse(raw)
    if p is None or not norm or norm <= 0:
        return None
    return p[0] / norm


def point_kc_zc(values, comps, only_gt1=True):
    """Kc по компонентам, Zc, n и число пропусков для одной точки.

    values — {поле: значение}; comps — [{field, bg, use}]. Kc = C / фон. В Zc входят Kc > 1
    (или все, если only_gt1 выключен), значения «<x» — никогда: Zc = ΣKc − (n − 1); при n = 0 Zc = 1.
    Компонент без фона (пусто или 0) в расчёте не участвует. Zc = None — у точки нет ни одного значения.
    """
    kc, terms, miss, seen = {}, [], 0, 0
    for c in comps:
        bg = c.get("bg")
        if not c.get("use", True) or not bg or bg <= 0:
            continue
        p = parse(values.get(c["field"]))
        if p is None:
            kc[c["field"]] = None
            miss += 1
            continue
        k = p[0] / bg
        kc[c["field"]] = k
        seen += 1
        if not p[1] and (k > 1 or not only_gt1):
            terms.append(k)
    if not seen:
        return kc, None, 0, miss
    return kc, (sum(terms) - (len(terms) - 1) if terms else 1.0), len(terms), miss


def zc_class(z, scale=4):
    """Номер класса по Zc: 0 — допустимая…"""
    z = round(z, 9)
    breaks = SCALES[scale][0]
    i = 1 if z >= breaks[0] else 0
    for b in breaks[1:]:
        i += z > b
    return i


def class_range(i, scale=4):
    breaks = SCALES[scale][0]
    lo = "" if i == 0 else "{:g}".format(breaks[i - 1])
    hi = "" if i == len(breaks) else "{:g}".format(breaks[i])
    if not lo:
        return "< {}".format(hi)
    if not hi:
        return "> {}".format(lo)
    return "{} – {}".format(lo, hi)


def utm_epsg(lon, lat):
    """EPSG зоны UTM по долготе и широте."""
    zone = int((lon + 180) // 6) % 60 + 1
    return (32600 if lat >= 0 else 32700) + zone


def nice(x):
    """Круглое число (1, 2 или 5 × 10^k), не меньше x."""
    mag = 10 ** math.floor(math.log10(x))
    return next(m * mag for m in (1, 2, 5, 10) if m * mag >= x * 0.999)


def contour_levels(lo, hi, n=6):
    """Уровни изолиний внутри (lo, hi): круглый шаг ≈ (hi − lo)/n; 1 (норма), если попадает, — всегда уровень."""
    if not (hi > lo):
        return []
    step = nice((hi - lo) / n)
    k0 = math.floor(lo / step) + 1
    levels = [round(k * step, 10) for k in range(k0, int(math.ceil(hi / step)))]
    levels = [v for v in levels if lo < v < hi]
    if lo < 1 < hi and all(abs(v - 1) > 1e-9 for v in levels):
        levels = sorted(levels + [1.0])
    return levels


def fmt(x, digits=None):
    """Число для человека: запятая, без хвоста нулей."""
    if x is None:
        return ""
    if digits is None:
        digits = 0 if abs(x) >= 1000 else 1 if abs(x) >= 100 else 2 if abs(x) >= 1 else 3 if abs(x) >= 0.01 else 4
    return "{:.{}f}".format(x, digits).rstrip("0").rstrip(".").replace(".", ",") if digits else \
        "{:.0f}".format(x)


def summary_tables(summary):
    """Таблицы сводки для окна, CSV и XLSX: [(название, заголовки, строки)]; в строках числа без округления."""
    classes = [[c["name"], c["range"], c["area_ha"], c["share"], c["points"]] for c in summary["classes"]]
    comps = [[c["field"], c["label"], c["pdk"], c["bg"], c["count"], c["lod"], c["min"], c["max"], c["median"],
              c["kc_max"], "да" if c["use"] else c["reason"]] for c in summary["components"]]
    maps = []
    for t in summary["targets"]:
        cv = t.get("cv") or {}
        maps.append([t["title"], t["points"], MODELS.get(t.get("model"), ""), t.get("nugget"), t.get("sill"),
                     t.get("range"), cv.get("me"), cv.get("rmse"), cv.get("r"), t.get("skipped", "")])
    return [
        ("Классы Zc", ["Класс", "Диапазон Zc", "Площадь, га", "Доля, %", "Точек"], classes),
        ("Компоненты", ["Поле", "Подпись", "ПДК/ОДК", "Фон", "Значений", "Ниже предела", "Мин.", "Макс.",
                        "Медиана", "Kc макс.", "В расчёте"], comps),
        ("Карты", ["Карта", "Точек", "Вариограмма", "Наггет", "Порог", "Радиус, м", "ME", "RMSE", "r",
                   "Примечание"], maps),
    ]


def cell_text(v):
    """Значение ячейки таблицы для человека."""
    return fmt(v) if isinstance(v, float) else "" if v is None else str(v)


def summary_csv(summary):
    """Сводка расчёта (summary.json) одним CSV с разделителем «;»: классы, компоненты, карты."""
    out = io.StringIO()
    w = csv.writer(out, delimiter=";", lineterminator="\n")
    for i, (title, header, rows) in enumerate(summary_tables(summary)):
        if i:
            w.writerow([])
        w.writerow([title])
        w.writerow(header)
        for row in rows:
            w.writerow([cell_text(v) for v in row])
    return out.getvalue()


def methodology_text(summary):
    """Текст методики с фактическими параметрами расчёта."""
    scale = summary["scale"]
    breaks, names = SCALES[scale]
    method = summary["method"]
    L = []
    L.append("Методика построения карты загрязнения почв")
    L.append("")
    L.append("1. Исходные данные")
    L.append("Точек опробования: {}. Система координат расчёта: {}.".format(summary["points"], summary["crs"]))
    L.append("Содержание компонентов C — по результатам лабораторных испытаний проб; значения вида «<x» "
             "(ниже предела обнаружения) берутся как x при расчёте C / норматив и в картах компонентов "
             "и в Zc не входят никогда. Нечисловые значения («н/о», пусто) пропускаются.")
    L.append("Нормативы — ПДК, а при их отсутствии ОДК по группе почв (СанПиН 1.2.3685-21, табл. 4.1). "
             "Фон по умолчанию — медиана по загруженным точкам; значения фона заданы в таблице компонентов.")
    for c in summary["components"]:
        if c["use"]:
            L.append("  {} ({}): норматив {}, фон {}".format(c["label"], c["field"], fmt(c["pdk"]) or "не задан",
                                                             fmt(c["bg"])))
        else:
            L.append("  {} ({}): в расчёт не входит — {}".format(c["label"], c["field"], c["reason"]))
    L.append("")
    L.append("2. Коэффициент концентрации и суммарный показатель")
    L.append("Kc = C / Cфон; Kc считается как превышение фона только при C > Cфон "
             "(СП 502.1325800.2021, п. 5.11.12).")
    L.append("Zc = ΣKc − (n − 1), где n — число компонентов с Kc > 1 (формула 5.1 СП 502.1325800.2021). "
             "Если ни у одного компонента Kc не больше 1 (n = 0), принято Zc = 1 (продолжение формулы, "
             "практика АЛЬТАН).")
    if not summary["only_gt1"]:
        L.append("В этом расчёте в Zc включены все компоненты, а не только Kc > 1 (отступление от СП 502).")
    if summary["kc_mode"] == "pdk":
        L.append("Карты компонентов построены в кратности ПДК/ОДК (C / норматив). Zc всегда считается от фона, "
                 "а не от ПДК.")
    else:
        L.append("Карты компонентов построены по Kc = C / Cфон. Zc считается от фона.")
    L.append("")
    L.append("3. Шкала опасности загрязнения (Zc)")
    for i, n in enumerate(names):
        L.append("  {}: Zc {}".format(n, class_range(i, scale)))
    upper = ["{:g}".format(b) for b in breaks[1:]]
    L.append("Границы {} отнесены к меньшей категории (практика АЛЬТАН).".format(
        " и ".join([", ".join(upper[:-1]), upper[-1]] if len(upper) > 1 else upper)))
    if scale == 4:
        L.append("Шкала — СП 502.1325800.2021, табл. 5.2; СанПиН 1.2.3685-21, табл. 4.5.")
    else:
        L.append("Пятиклассная шкала взята по МУ 2.1.7.730-99 и не из действующих норм; названия классов 64–128 "
                 "условные.")
    L.append("")
    L.append("4. Интерполяция")
    L.append("Метод: {}. Сетка — ячейка {} м, ячеек в расчёте {}, площадь {} га. Соседей в окне поиска: {}{}."
             .format(METHODS[method], fmt(summary["cell"]), summary["cells"], fmt(summary["area_ha"]),
                     summary["neighbors"], " (если точек не больше {}, в расчёте все точки)".format(
                         min(2 * summary["neighbors"], 64))))
    L.append("Вариограмма — {}; модель, наггет, порог и радиус для каждой карты — в таблице «Результаты». "
             "Значения ниже допустимого предела заменены им (Zc — единицей, Kc — нулём{}).".format(
                 "; карта C/ПДК — наименьшим пределом обнаружения «<x» компонента (если измерено меньшее — им), "
                 "делённым на ПДК: ниже него значения не измерялись" if summary["kc_mode"] == "pdk" else "",
                 "заданы вручную" if summary["variogram"] == "manual" else
                 "подобрана автоматически по эмпирической вариограмме (сферическая, экспоненциальная, "
                 "гауссова; выбрана с наименьшей взвешенной суммой квадратов)"))
    if method == "rk":
        L.append("Регрессионный кригинг: линейный тренд по факторам ({}) вычитается из значений, остатки "
                 "интерполируются обычным кригингом, результат = тренд + остаток.".format(
                     ", ".join(summary["factors"])))
    if method == "ked":
        L.append("Кригинг с внешним дрейфом: факторы ({}) входят в систему уравнений как дрейф; вариограмма "
                 "построена по остаткам линейной регрессии.".format(", ".join(summary["factors"])))
    if summary["log"]:
        L.append("Значения перед интерполяцией логарифмированы, результат возведён в степень exp без поправки на "
                 "смещение: оценка соответствует медиане, а не среднему.")
    L.append("")
    L.append("5. Контроль качества")
    L.append("Кросс-валидация «исключение по одной точке» (ME — средняя ошибка, RMSE — среднеквадратичная "
             "ошибка, r — корреляция расчёта с измерением) — в таблице «Результаты».")
    if method == "rk":
        L.append("При регрессионном кригинге тренд подобран по всем точкам, поэтому кросс-валидация "
                 "оптимистична.")
    L.append("Площадь класса = число ячеек × площадь ячейки. Карта — вероятностная оценка между точками "
             "опробования и не заменяет опробование.")
    if summary.get("warnings"):
        L.append("")
        L.append("Замечания расчёта:")
        L.extend("  " + w for w in summary["warnings"])
    return "\n".join(L)

"""Проверки модуля без экрана. Запуск: tests/run_tests.sh

Ожидаемые значения — из СП 502.1325800.2021 (Kc, Zc), СанПиН 1.2.3685-21 табл. 4.1 и ручных выкладок
в комментариях, а не из самого кода модуля.
"""

import json
import os
import random
import shutil
import sys
import time
import unittest
import warnings

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from qgis.PyQt.QtCore import QCoreApplication, QSettings  # noqa: E402

PROFILE = os.path.join(HERE, "_profile")
OUT = os.path.join(HERE, "_out", "test")   # чистится только эта папка: рядом лежат снимки окон и отчёты проверки
shutil.rmtree(PROFILE, ignore_errors=True)
shutil.rmtree(OUT, ignore_errors=True)
os.makedirs(OUT, exist_ok=True)
QSettings.setDefaultFormat(QSettings.Format.IniFormat)
QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, PROFILE)
QCoreApplication.setOrganizationName("soil-pollution-tests")
QCoreApplication.setApplicationName("soil-pollution-tests")

import numpy as np  # noqa: E402
from osgeo import gdal  # noqa: E402
from qgis.core import (  # noqa: E402
    Qgis,
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsFeature,
    QgsGeometry,
    QgsPointXY,
    QgsProject,
    QgsRasterLayer,
    QgsVectorLayer,
)
from qgis.gui import QgsMapCanvas, QgsMessageBar, QgsRubberBand  # noqa: E402
from qgis.PyQt import sip  # noqa: E402
from qgis.PyQt.QtCore import QObject, Qt  # noqa: E402
from qgis.PyQt.QtWidgets import QMainWindow, QMenu, QToolBar  # noqa: E402

app = QgsApplication([], True, PROFILE)
if os.environ.get("QGIS_PREFIX_PATH"):
    app.setPrefixPath(os.environ["QGIS_PREFIX_PATH"], True)
app.initQgis()
# initQgis переключает QSettings на профиль «default»: путь задаём заново, иначе настройки копятся между прогонами
QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, PROFILE)
assert QSettings(QSettings.Format.IniFormat, QSettings.Scope.UserScope, "x", "y").fileName().startswith(PROFILE)

for path in os.environ.get("PYTHONPATH", "").split(os.pathsep):
    plugins = os.path.join(path, "plugins")
    if os.path.isdir(os.path.join(plugins, "processing")) and plugins not in sys.path:
        sys.path.append(plugins)
import processing  # noqa: E402
from processing.core.Processing import Processing  # noqa: E402

Processing.initialize()

with warnings.catch_warnings():
    warnings.simplefilter("error", DeprecationWarning)
    import soil_pollution  # noqa: E402
    from soil_pollution import core, kriging  # noqa: E402
    from soil_pollution.processing.provider import SoilPollutionProvider  # noqa: E402

PROVIDER = SoilPollutionProvider()   # ссылку держать: иначе сборщик мусора удалит алгоритмы
QgsApplication.processingRegistry().addProvider(PROVIDER)
ALG = "soilpollution:map"
CRS_M = "EPSG:32637"
LOG = []
QgsApplication.messageLog().messageReceived.connect(lambda msg, tag, level: LOG.append((tag, level, msg)))


class Base(unittest.TestCase):
    """Предупреждения журнала с тегами модуля и Processing проваливают тест (expect_log = True — ждём их)."""
    expect_log = False

    def setUp(self):
        del LOG[:]
        QgsProject.instance().clear()

    def tearDown(self):
        if not self.expect_log:
            bad = [m for m in LOG if m[1] in (Qgis.MessageLevel.Warning, Qgis.MessageLevel.Critical)
                   and m[0] in ("Processing", "Карта загрязнения почв", "soil_pollution")]
            self.assertEqual(bad, [])


# --------------------------------------------------------------------------- core

class CoreTest(Base):
    def test_parse(self):
        cases = {"0,5": (0.5, False), "0.5": (0.5, False), "<0,5": (0.5, True), "< 5": (5.0, True),
                 " 1 200 ": (1200.0, False), 7: (7.0, False), 2.5: (2.5, False), "0": (0.0, False)}
        for raw, expected in cases.items():
            self.assertEqual(core.parse(raw), expected, raw)
        for raw in ("н/о", "", None, "NULL", "-1", -3, "abc", "1_0", "nan", "<", True, float("nan"),
                    float("inf")):
            self.assertIsNone(core.parse(raw), repr(raw))

    def test_zc_examples(self):
        def zc(kcs, only=True):
            comps = [{"field": "c%d" % i, "bg": 1.0} for i in range(len(kcs))]
            vals = {"c%d" % i: k for i, k in enumerate(kcs)}
            return core.point_kc_zc(vals, comps, only)
        # Kc 10 и 7: 10 + 7 − (2 − 1) = 16
        self.assertAlmostEqual(zc([10, 7])[1], 16.0, delta=0.01)
        # Kc 9,9 и 7: 9,9 + 7 − 1 = 15,9
        self.assertAlmostEqual(zc([9.9, 7])[1], 15.9, delta=0.01)
        self.assertEqual(zc([0.5, 0.8])[1:3], (1.0, 0))          # ни один Kc не > 1: n = 0, Zc = 1
        self.assertAlmostEqual(zc([0.5, 3])[1], 3.0, delta=0.01)  # 0,5 не входит, n = 1: Zc = 3
        # все компоненты, а не только Kc > 1: 0,5 + 3 − 1 = 2,5
        self.assertAlmostEqual(zc([0.5, 3], only=False)[1], 2.5, delta=0.01)
        self.assertIsNone(core.point_kc_zc({}, [{"field": "a", "bg": 1.0}])[1])   # значений нет — Zc нет

    def test_classes(self):
        # границы 32 и 128 — к меньшей категории, 16 — уже «умеренно опасная»
        cases = [(15.9, 0), (16, 1), (32, 1), (32.01, 2), (128, 2), (128.01, 3)]
        for z, expected in cases:
            self.assertEqual(core.zc_class(z, 4), expected, z)
        self.assertEqual([core.zc_class(z, 5) for z in (15.9, 16, 32, 32.01, 64, 64.01, 128, 128.01)],
                         [0, 1, 1, 2, 2, 3, 3, 4])

    def test_lod(self):
        comps = [{"field": "Pb", "bg": 15.0}, {"field": "Cd", "bg": 0.2}]
        kc, zc, n, miss = core.point_kc_zc({"Pb": "<20", "Cd": 0.6}, comps)
        # Pb «<20» в Zc не входит; Cd: Kc = 0,6 / 0,2 = 3, n = 1, Zc = 3
        self.assertAlmostEqual(zc, 3.0, delta=0.01)
        self.assertEqual((n, miss), (1, 0))
        self.assertAlmostEqual(kc["Pb"], 20 / 15.0, places=6)   # в карте компонента берётся x = 20
        _kc, zc, n, miss = core.point_kc_zc({"Pb": "н/о", "Cd": 0.6}, comps)
        self.assertEqual((round(zc, 6), n, miss), (3.0, 1, 1))   # нечисловое учтено в miss, Zc — по остальным

    def test_norm_ratio(self):
        items = {(i["name"], i["form"]): i for i in core.load_norms()["items"]}
        pb = next(i for i in core.load_norms()["items"] if i["sym"] == "Pb" and i["form"] == "Валовое")
        self.assertAlmostEqual(core.ratio(100, core.norm_for(pb, "kisl")), 100 / 65.0, delta=0.01)   # 1,54
        self.assertAlmostEqual(core.ratio("<5", core.norm_for(pb, "kisl")), 5 / 65.0, places=4)      # 0,0769
        self.assertIsNone(core.ratio("н/о", 65))
        self.assertIsNone(core.ratio(10, None))
        self.assertTrue(items)

    def test_norms_reference(self):
        norms = core.load_norms()
        items = norms["items"]
        self.assertEqual(len(items), 41)

        def get(sym, form="Валовое"):
            return next(i for i in items if i["sym"] == sym and i["form"] == form)
        self.assertEqual(get("Cd")["odk"], {"pesch": 0.5, "kisl": 1.0, "neitr": 2.0})
        self.assertEqual(get("Pb")["odk"], {"pesch": 32.0, "kisl": 65.0, "neitr": 130.0})
        self.assertEqual(get("Hg")["pdk"], 2.1)
        self.assertEqual(get("Pb", "Подвижная")["pdk"], 6.0)
        # ПДК есть — берётся она, иначе ОДК по группе
        self.assertEqual(core.norm_for(get("Hg"), "pesch"), 2.1)
        self.assertEqual(core.norm_for(get("Cd"), "neitr"), 2.0)
        self.assertEqual(core.norm_for(get("Pb", "Подвижная"), "pesch"), 6.0)
        found = core.match_fields(["Pb_mgkg", "cd", "Cr6", "Hg", "x1", "Свинец"])
        self.assertEqual({k: v["sym"] for k, v in found.items()},
                         {"Pb_mgkg": "Pb", "cd": "Cd", "Cr6": "Cr6", "Hg": "Hg", "Свинец": "Pb"})
        self.assertEqual(core.match_fields(["Pb"], "Подвижная")["Pb"]["pdk"], 6.0)

    def test_utm(self):
        self.assertEqual(core.utm_epsg(39.0, 45.0), 32637)    # зона 37: 36–42° в. д.
        self.assertEqual(core.utm_epsg(-70.0, -33.0), 32719)  # южное полушарие: 327xx

    def test_texts(self):
        with open(os.path.join(HERE, "data", "summary_example.json"), encoding="utf-8") as fh:
            summary = json.load(fh)
        text = core.methodology_text(summary)
        for part in ("ΣKc − (n − 1)", "n = 0", "Zc = 1", "СП 502.1325800.2021", "32 и 128", "медиана",
                     "Кросс-валидация"):
            self.assertIn(part, text)
        self.assertNotIn("оптимистична", text)
        summary.update({"method": "rk", "factors": ["Расстояние до дороги"], "log": True})
        text = core.methodology_text(summary)
        for part in ("оптимистична", "Регрессионный кригинг", "Расстояние до дороги", "без поправки"):
            self.assertIn(part, text)
        csv_text = core.summary_csv(summary)
        self.assertIn("Классы Zc", csv_text)
        self.assertIn("Допустимая;< 16", csv_text)


# --------------------------------------------------------------------------- кригинг

def sph(h, c0, sill, a):
    return kriging.gamma("sph", h, c0, sill, a)


class KrigingTest(Base):
    def test_variogram_fit_exact(self):
        h = np.linspace(10, 150, 15)
        n = np.full(15, 100.0)
        # точные значения γ по формулам модели: наггет 0,2, порог 1,2, радиус 120
        for model in ("sph", "exp", "gau"):
            g = kriging.gamma(model, h, 0.2, 1.2, 120.0)
            fit = kriging.fit_variogram(h, g, n)
            self.assertEqual(fit["model"], model)
            self.assertAlmostEqual(fit["nugget"] / 0.2, 1.0, delta=0.01, msg=model)
            self.assertAlmostEqual(fit["sill"] / 1.2, 1.0, delta=0.01, msg=model)
            self.assertAlmostEqual(fit["range"] / 120.0, 1.0, delta=0.01, msg=model)

    def test_gaussian_nugget_floor(self):
        h = np.linspace(10, 150, 15)
        n = np.full(15, 100.0)
        # точная гауссова γ без наггета: без пола подбор дал бы наггет 0 и вырожденную систему кригинга
        g = kriging.gamma("gau", h, 0.0, 1.0, 120.0)
        fit = kriging.fit_variogram(h, g, n, "gau")
        self.assertGreaterEqual(fit["nugget"], 0.0099 * fit["sill"])
        self.assertAlmostEqual(fit["nugget"] / fit["sill"], 0.01, places=3)
        # у сферической пола нет
        self.assertAlmostEqual(kriging.fit_variogram(h, kriging.gamma("sph", h, 0.0, 1.0, 120.0), n, "sph")["nugget"],
                               0.0, delta=1e-3)
        # ручной ввод: гауссова с наггетом ниже пола — наггет поднимается и это помечено
        fixed = kriging.fit_variogram(None, None, None, "gau", (0.0, 4.0, 100.0))
        self.assertAlmostEqual(fixed["nugget"], 0.04, places=9)
        self.assertTrue(fixed["raised"])
        self.assertFalse(kriging.fit_variogram(None, None, None, "gau", (1.0, 4.0, 100.0))["raised"])

    def spot(self, seed, n=200, noise=True):
        """Пятно Zc от 1 до 21 на площадке 2 × 2 км; мультипликативный шум 2–30 %."""
        rs = np.random.RandomState(seed)
        xy = rs.uniform(0, 2000, (n, 2))
        d = np.hypot(xy[:, 0] - 1000, xy[:, 1] - 1000)
        z = 1 + 20 * np.exp(-(d / 450) ** 2)
        if noise:
            z = z * (1 + rs.uniform(0.02, 0.3, n) * rs.choice([-1, 1], n))
        gx, gy = np.meshgrid(np.linspace(0, 2000, 60), np.linspace(0, 2000, 60))
        return xy, z, np.column_stack([gx.ravel(), gy.ravel()])

    def test_gaussian_map_stays_within_points(self):
        # гауссова модель выбиралась «Авто» почти всегда; без пола наггета прогноз выходил на сотни единиц
        for seed in range(4):
            xy, z, grid = self.spot(seed)
            for model in ("auto", "gau"):
                pred, vario = kriging.interpolate(xy, z, grid, model=model)
                self.assertGreaterEqual(vario["nugget"], 0.0099 * vario["sill"] if vario["model"] == "gau" else 0.0)
                span = z.max() - z.min()
                self.assertLess(pred.max(), z.max() + 0.25 * span, (seed, model, vario))
                self.assertGreater(pred.min(), z.min() - 0.25 * span, (seed, model, vario))

    def test_gaussian_without_noise(self):
        xy, z, grid = self.spot(5, noise=False)
        pred, vario = kriging.interpolate(xy, z, grid, model="gau")
        self.assertEqual(vario["model"], "gau")
        self.assertLess(pred.max(), 21.5)   # гладкое пятно 1…21: точное воспроизведение в пределах значений
        self.assertGreater(pred.min(), 0.5)
        centre = np.argmin(np.hypot(grid[:, 0] - 1000, grid[:, 1] - 1000))
        self.assertAlmostEqual(pred[centre], 21.0, delta=1.5)

    def test_empirical_variogram(self):
        rng = np.random.RandomState(3)
        xy = rng.rand(120, 2) * 1000
        z = xy[:, 0] / 100.0
        h, g, n = kriging.empirical_variogram(xy, z)
        self.assertTrue(np.all(n >= 10))
        self.assertTrue(np.all(np.diff(g) > 0))   # для линейного поля γ растёт с расстоянием
        self.assertLessEqual(h.max(), 0.5 * np.max(np.hypot(*(xy[:, None] - xy[None]).transpose(2, 0, 1))))

    def test_exact_at_nodes(self):
        rng = np.random.RandomState(1)
        xy = rng.rand(40, 2) * 1000
        z = rng.rand(40) * 10
        vario = {"model": "sph", "nugget": 0.0, "sill": 4.0, "range": 500.0}
        pred = kriging.krige(xy, z, xy, vario, k=16)
        np.testing.assert_allclose(pred, z, atol=1e-6)

    def test_constant_field(self):
        rng = np.random.RandomState(2)
        xy = rng.rand(30, 2) * 100
        z = np.full(30, 7.5)
        pred, _vario = kriging.interpolate(xy, z, rng.rand(20, 2) * 100)
        np.testing.assert_allclose(pred, 7.5, atol=1e-9)
        vario = {"model": "sph", "nugget": 0.1, "sill": 1.0, "range": 50.0}
        np.testing.assert_allclose(kriging.krige(xy, z, rng.rand(20, 2) * 100, vario), 7.5, atol=1e-8)

    def test_two_symmetric_points(self):
        xy = np.array([[-1.0, 0.0], [1.0, 0.0]])
        pred = kriging.krige(xy, np.array([2.0, 6.0]), np.array([[0.0, 0.0]]),
                             {"model": "sph", "nugget": 0.0, "sill": 1.0, "range": 10.0})
        self.assertAlmostEqual(pred[0], 4.0, places=6)   # среднее двух значений

    def test_drift_reproduces_linear(self):
        rng = np.random.RandomState(5)
        xy = rng.rand(40, 2) * 100
        gxy = rng.rand(30, 2) * 100

        def factor(p):
            return (np.sin(p[:, 0] / 20.0) + np.cos(p[:, 1] / 30.0))[:, None]
        z = 3.0 + 2.0 * factor(xy)[:, 0]
        expected = 3.0 + 2.0 * factor(gxy)[:, 0]
        for method in ("ked", "rk"):
            pred, _v = kriging.interpolate(xy, z, gxy, method, k=16, Fp=factor(xy), Fg=factor(gxy))
            np.testing.assert_allclose(pred, expected, atol=1e-6, err_msg=method)

    def test_loo(self):
        rng = np.random.RandomState(4)
        xy = rng.rand(50, 2) * 100
        vario = {"model": "sph", "nugget": 0.0, "sill": 1.0, "range": 40.0}
        const = np.full(50, 3.0)
        stats = kriging.cv_stats(const, kriging.loo(xy, const, vario))
        self.assertEqual((stats["rmse"], stats["me"], stats["r"]), (0.0, 0.0, None))
        z = rng.rand(50) * 10
        stats = kriging.cv_stats(z, kriging.loo(xy, z, vario, k=8))
        self.assertGreater(stats["rmse"], 0.1 * float(np.std(z)))   # случайное поле: без точки ошибка заметна
        self.assertEqual(stats["n"], 50)
        # три точки на прямой: у средней соседи равноудалены, значит, без неё оценка = среднее (2 + 6) / 2 = 4
        line = np.array([[-1.0, 0.0], [0.0, 0.0], [1.0, 0.0]])
        pred = kriging.loo(line, np.array([2.0, 5.0, 6.0]), vario)
        self.assertAlmostEqual(pred[1], 4.0, places=6)

    def test_duplicate_points_do_not_crash(self):
        xy = np.array([[0.0, 0.0], [0.0, 0.0], [10.0, 0.0], [0.0, 10.0], [10.0, 10.0]])
        z = np.array([1.0, 1.0, 2.0, 3.0, 4.0])
        vario = {"model": "gau", "nugget": 0.0, "sill": 2.0, "range": 20.0}
        pred = kriging.krige(xy, z, np.array([[5.0, 5.0]]), vario, k=5)
        self.assertTrue(np.all(np.isfinite(pred)))


# --------------------------------------------------------------------------- алгоритм

COMPS = [{"field": "Pb", "label": "Свинец", "pdk": 65, "bg": 10, "use": True},
         {"field": "Cd", "label": "Кадмий", "pdk": 1, "bg": 0.2, "use": True},
         {"field": "Zn", "label": "Цинк", "pdk": 110, "bg": 50, "use": True}]


def synth_layer(n=60, seed=1, crs="EPSG:4326", name="Пробы", extra="", known=True):
    """Точки опробования в районе 39–39,04° в. д., 45–45,04° с. ш. Pb — строка с «<5»."""
    rnd = random.Random(seed)
    layer = QgsVectorLayer("Point?crs={}&field=id:integer&field=Pb:string(50)&field=Cd:double&field=Zn:double{}"
                           .format(crs, extra), name, "memory")
    feats = []
    for i in range(n):
        u, v = rnd.random(), rnd.random()
        f = QgsFeature(layer.fields())
        f.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(39.0 + 0.04 * u, 45.0 + 0.04 * v)))
        pb = "<5" if i % 7 == 3 else "{:.1f}".format(10 + 900 * u * u + rnd.random()).replace(".", ",")
        f.setAttributes([i, pb, round(0.2 + 8 * v + rnd.random() * 0.1, 3), round(50 + 300 * u * v, 1)]
                        + [None] * (len(layer.fields()) - 4))
        feats.append(f)
    if not known:
        layer.dataProvider().addFeatures(feats)
        return layer
    # две строки с точно известным ответом (выкладка в test_points_fields_and_zc)
    feats[0].setAttributes([0, "20", 0.6, 40.0] + [None] * (len(layer.fields()) - 4))        # Kc: 2; 3; 0,8 → Zc = 2 + 3 − 1 = 4
    feats[1].setAttributes([1, "<20", 0.6, 150.0] + [None] * (len(layer.fields()) - 4))      # Pb не входит; Kc: 3; 3 → Zc = 3 + 3 − 1 = 5
    layer.dataProvider().addFeatures(feats)
    return layer


def area_layer(wkt="POLYGON((38.995 44.995,39.045 44.995,39.045 45.045,38.995 45.045,38.995 44.995))"):
    layer = QgsVectorLayer("Polygon?crs=EPSG:4326", "Область", "memory")
    f = QgsFeature()
    f.setGeometry(QgsGeometry.fromWkt(wkt))
    layer.dataProvider().addFeatures([f])
    return layer


def run_alg(layer, comps=COMPS, **extra):
    out = os.path.join(OUT, "alg_{:.0f}".format(time.time() * 1000))
    params = {"INPUT": layer, "COMPONENTS": json.dumps(comps), "CRS": QgsCoordinateReferenceSystem(CRS_M),
              "OUT_DIR": out}
    params.update(extra)
    return processing.run(ALG, params)


def read_summary(result):
    with open(result["SUMMARY"], encoding="utf-8") as fh:
        return json.load(fh)


class AlgorithmTest(Base):
    @classmethod
    def setUpClass(cls):
        cls.layer = synth_layer()
        cls.area = area_layer()
        cls.result = run_alg(cls.layer, AREA=cls.area)
        cls.summary = read_summary(cls.result)
        cls.out = cls.result["RUN_DIR"]

    def gpkg(self, table):
        layer = QgsVectorLayer("{}|layername={}".format(os.path.join(self.out, "result.gpkg"), table), table, "ogr")
        self.assertTrue(layer.isValid(), table)
        return layer

    def test_files(self):
        names = set(os.listdir(self.out))
        for f in ("zc.tif", "kc_Pb.tif", "kc_Cd.tif", "kc_Zn.tif", "result.gpkg", "summary.json", "summary.csv",
                  "metodika.txt"):
            self.assertIn(f, names)
        self.assertTrue(os.path.basename(self.out).startswith("run_"))
        raster = QgsRasterLayer(os.path.join(self.out, "zc.tif"))
        self.assertTrue(raster.isValid())
        self.assertEqual(raster.crs().authid(), CRS_M)   # СК записана в GeoTIFF
        ds = gdal.Open(os.path.join(self.out, "zc.tif"))
        self.assertEqual(ds.GetRasterBand(1).GetNoDataValue(), -9999.0)
        self.assertEqual(ds.GetRasterBand(1).DataType, gdal.GDT_Float32)

    def test_points_fields_and_zc(self):
        points = self.gpkg("points")
        self.assertEqual(points.featureCount(), 60)
        self.assertEqual(points.crs().authid(), CRS_M)
        names = points.fields().names()
        for f in ("id", "Pb", "Cd", "Zn", "kc_Pb", "kc_Cd", "kc_Zn", "cp_Pb", "cp_Cd", "cp_Zn", "zc", "zc_class",
                  "miss"):
            self.assertIn(f, names)
        rows = {f["id"]: f for f in points.getFeatures()}
        # строка 0: Pb 20 / фон 10 = 2; Cd 0,6 / 0,2 = 3; Zn 40 / 50 = 0,8 (не > 1) → Zc = 2 + 3 − 1 = 4
        self.assertAlmostEqual(rows[0]["zc"], 4.0, delta=0.01)
        self.assertEqual(rows[0]["zc_class"], "Допустимая")
        self.assertAlmostEqual(rows[0]["cp_Pb"], 20 / 65.0, places=4)
        # строка 1: Pb «<20» в Zc не входит; Cd Kc = 3, Zn 150 / 50 = 3 → Zc = 3 + 3 − 1 = 5
        self.assertAlmostEqual(rows[1]["zc"], 5.0, delta=0.01)
        self.assertAlmostEqual(rows[1]["kc_Pb"], 2.0, places=4)   # в поле Kc берётся x = 20
        # строка с «<5» (i = 3): Pb/ПДК = 5 / 65
        self.assertAlmostEqual(rows[3]["cp_Pb"], 5 / 65.0, places=4)

    def test_contours_and_classes(self):
        levels = {round(f["zc"], 6) for f in self.gpkg("zc_contours").getFeatures()}
        self.assertTrue(levels)
        self.assertTrue(levels <= {16.0, 32.0, 128.0}, levels)
        classes = {f["class"] for f in self.gpkg("zc_classes").getFeatures()}
        self.assertTrue(len(classes) >= 3, classes)

    def test_class_areas(self):
        s = self.summary
        cell_ha = s["cell"] ** 2 / 1e4
        total = sum(c["area_ha"] for c in s["classes"])
        self.assertLessEqual(abs(total - s["area_ha"]), cell_ha)   # сумма классов = площадь маски ±1 ячейка
        ds = gdal.Open(os.path.join(self.out, "zc.tif"))
        arr = ds.GetRasterBand(1).ReadAsArray()
        self.assertEqual(int((arr != -9999.0).sum()), s["cells"])
        self.assertEqual(sum(c["points"] for c in s["classes"]), 60)
        shares = sum(c["share"] for c in s["classes"])
        self.assertAlmostEqual(shares, 100.0, places=6)

    def raster(self, name):
        ds = gdal.Open(os.path.join(self.out, name))
        arr = ds.GetRasterBand(1).ReadAsArray()
        return arr[arr != -9999.0]

    def test_maps_stay_within_points(self):
        # карта не выходит за значения точек больше чем на половину размаха; Zc ≥ 1, Kc ≥ 0 по определению
        feats = list(self.gpkg("points").getFeatures())
        for key, field, floor in (("zc.tif", "zc", 1.0), ("kc_Pb.tif", "kc_Pb", 0.0), ("kc_Cd.tif", "kc_Cd", 0.0),
                                  ("kc_Zn.tif", "kc_Zn", 0.0)):
            pts = np.array([f[field] for f in feats if f[field] is not None], dtype=float)
            arr = self.raster(key)
            span = pts.max() - pts.min()
            self.assertLessEqual(arr.max(), pts.max() + 0.5 * span, key)
            self.assertGreaterEqual(arr.min(), max(pts.min() - 0.5 * span, floor), key)

    def test_class_points_inside_area_only(self):
        # область — западная половина; в классы идут только точки в ячейках карты
        wkt = "POLYGON((38.995 44.995,39.02 44.995,39.02 45.045,38.995 45.045,38.995 44.995))"
        r = run_alg(synth_layer(), AREA=area_layer(wkt), TARGETS=[0])
        s = read_summary(r)
        inside = sum(c["points"] for c in s["classes"])
        self.assertLess(inside, 60)
        self.assertGreater(inside, 10)
        # то же по растру: точка учитывается, если под ней есть значение Zc
        run_dir = r["RUN_DIR"]
        ds = gdal.Open(os.path.join(run_dir, "zc.tif"))
        gt, arr = ds.GetGeoTransform(), ds.GetRasterBand(1).ReadAsArray()
        layer = QgsVectorLayer("{}|layername=points".format(os.path.join(run_dir, "result.gpkg")), "p", "ogr")
        count = 0
        for f in layer.getFeatures():
            p = f.geometry().asPoint()
            c, r = int((p.x() - gt[0]) / gt[1]), int((gt[3] - p.y()) / -gt[5])
            if 0 <= r < arr.shape[0] and 0 <= c < arr.shape[1] and arr[r, c] != -9999.0:
                count += 1
        self.assertEqual(inside, count)

    def test_summary(self):
        s = self.summary
        self.assertEqual(s["points"], 60)
        self.assertEqual([t["key"] for t in s["targets"]], ["zc", "kc_Pb", "kc_Cd", "kc_Zn"])
        for t in s["targets"]:
            self.assertEqual(t["skipped"], "")
            self.assertGreater(t["cv"]["rmse"], 0.0)
            self.assertEqual(t["cv"]["n"], 60)
        pb = next(c for c in s["components"] if c["field"] == "Pb")
        self.assertEqual(pb["lod"], 10)     # i % 7 == 3 при i < 60 — девять строк (3, 10, … 59) и строка 1 «<20"
        with open(os.path.join(self.out, "metodika.txt"), encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("Zc = ΣKc − (n − 1)", text)

    def test_default_cell_and_crs(self):
        # ячейка — круглое число около диагонали / 250
        self.assertIn(self.summary["cell"], (10.0, 20.0, 50.0, 5.0, 100.0))
        auto = run_alg(synth_layer(), CRS=QgsCoordinateReferenceSystem())   # СК не задана — UTM по месту
        self.assertEqual(read_summary(auto)["crs"], "EPSG:32637")

    def test_log_and_pdk_mode(self):
        result = run_alg(synth_layer(), KC_MODE=1, LOG=True, TARGETS=[1])
        s = read_summary(result)
        self.assertEqual([t["key"] for t in s["targets"]], ["kc_Pb", "kc_Cd", "kc_Zn"])
        self.assertEqual(s["kc_mode"], "pdk")
        self.assertTrue(all(t["min"] >= 0 for t in s["targets"]))   # значения ниже нуля заменены нулём
        # ниже предела обнаружения не измеряли: карта Pb не ниже наименьшего «<x» / ПДК = 5 / 65 (и при логарифме)
        pb = next(t for t in s["targets"] if t["key"] == "kc_Pb")
        self.assertAlmostEqual(pb["floor"], 5 / 65)
        self.assertGreaterEqual(pb["min"], 5 / 65 - 1e-6)
        self.assertEqual(next(t for t in s["targets"] if t["key"] == "kc_Cd")["floor"], 0.0)   # без «<x»
        # без логарифма карта Pb доходит до границы — значит, обрезка работает (без неё минимум 0)
        lin = read_summary(run_alg(synth_layer(), KC_MODE=1, TARGETS=[1]))
        self.assertAlmostEqual(next(t for t in lin["targets"] if t["key"] == "kc_Pb")["min"], 5 / 65)
        # «<0» границу не снимает; измеренное ниже «<x» опускает границу до себя
        layer = synth_layer()
        layer.startEditing()
        idx = layer.fields().indexOf("Pb")
        ids = [f.id() for f in layer.getFeatures()]
        layer.changeAttributeValue(ids[2], idx, "<0")
        layer.changeAttributeValue(ids[4], idx, "3")
        layer.commitChanges()
        t = next(t for t in read_summary(run_alg(layer, KC_MODE=1, TARGETS=[1]))["targets"] if t["key"] == "kc_Pb")
        self.assertAlmostEqual(t["floor"], 3 / 65)

    def test_scale5_and_zc_independent_of_mode(self):
        r = run_alg(synth_layer(), SCALE=1, TARGETS=[0])
        a = read_summary(r)
        self.assertEqual(len(a["classes"]), 5)
        with open(os.path.join(r["RUN_DIR"], "metodika.txt"), encoding="utf-8") as fh:
            self.assertIn("Границы 32, 64 и 128 отнесены к меньшей категории", fh.read())
        b = read_summary(run_alg(synth_layer(), SCALE=1, TARGETS=[0], KC_MODE=1))
        self.assertEqual([c["cells"] for c in a["classes"]], [c["cells"] for c in b["classes"]])   # Zc не зависит

    def test_skipped_few_values(self):
        self.expect_log = True
        layer = synth_layer()
        layer.startEditing()
        idx = layer.fields().indexOf("Zn")
        for f in list(layer.getFeatures())[6:]:
            layer.changeAttributeValue(f.id(), idx, None)   # значений Zn остаётся 6 < 10
        layer.commitChanges()
        s = read_summary(run_alg(layer))
        zn = next(t for t in s["targets"] if t["key"] == "kc_Zn")
        self.assertEqual(zn["file"], "")
        self.assertIn("мало точек", zn["skipped"])
        self.assertTrue(next(t for t in s["targets"] if t["key"] == "zc")["file"])   # остальные карты построены
        self.assertEqual(next(c for c in s["components"] if c["field"] == "Zn")["count"], 6)

    def test_manual_variogram(self):
        s = read_summary(run_alg(synth_layer(), TARGETS=[0], NUGGET=0.5, SILL=40.0, RANGE=500.0, MODEL=1))
        t = s["targets"][0]
        self.assertEqual((t["model"], t["nugget"], t["sill"], t["range"]), ("sph", 0.5, 40.0, 500.0))
        self.assertEqual(s["variogram"], "manual")

    def test_errors(self):
        from qgis.core import QgsProcessingException
        layer = synth_layer(extra="&field=zc:double")
        with self.assertRaises(QgsProcessingException) as cm:
            run_alg(layer)
        self.assertIn("«zc»", str(cm.exception))       # конфликт имени поля — ошибка, не перезапись
        self.assertIn("уже есть", str(cm.exception))
        empty = QgsVectorLayer("Point?crs=EPSG:4326&field=Pb:double", "пусто", "memory")
        with self.assertRaises(QgsProcessingException) as cm:
            run_alg(empty, [{"field": "Pb", "label": "Pb", "pdk": 1, "bg": 1, "use": True}])
        self.assertIn("нет точек", str(cm.exception))
        with self.assertRaises(QgsProcessingException) as cm:
            run_alg(synth_layer(), [{"field": "Pb", "label": "Pb", "pdk": 65, "bg": 0, "use": True}])
        self.assertIn("фон", str(cm.exception))
        with self.assertRaises(QgsProcessingException) as cm:
            run_alg(synth_layer(), [{"field": "Нет", "label": "x", "pdk": 1, "bg": 1, "use": True}])
        self.assertIn("«Нет»", str(cm.exception))
        with self.assertRaises(QgsProcessingException) as cm:
            run_alg(synth_layer(), CRS=QgsCoordinateReferenceSystem("EPSG:4326"))
        self.assertIn("градусах", str(cm.exception))
        with self.assertRaises(QgsProcessingException) as cm:
            run_alg(synth_layer(), CELL=0.0001)
        self.assertIn("ячеек", str(cm.exception))

    def test_numbers_as_strings(self):
        # из qgis_process фон и ПДК приходят строками, в том числе с запятой
        from qgis.core import QgsProcessingException
        comps = [dict(c, bg=str(c["bg"]).replace(".", ","), pdk=str(c["pdk"])) for c in COMPS]
        a = read_summary(run_alg(synth_layer(), comps, TARGETS=[0]))
        b = read_summary(run_alg(synth_layer(), TARGETS=[0]))
        self.assertEqual(a["targets"][0]["max"], b["targets"][0]["max"])
        with self.assertRaises(QgsProcessingException) as cm:
            run_alg(synth_layer(), [dict(COMPS[0], bg="много")])
        self.assertIn("не число", str(cm.exception))
        self.assertIn("«Pb»", str(cm.exception))

    def test_manual_nugget_above_sill(self):
        from qgis.core import QgsProcessingException
        with self.assertRaises(QgsProcessingException) as cm:
            run_alg(synth_layer(), TARGETS=[0], NUGGET=50.0, SILL=40.0, RANGE=500.0)
        self.assertIn("Наггет", str(cm.exception))
        # ручная гауссова с наггетом 0: наггет поднят до 1 % порога, об этом — в журнале
        self.expect_log = True
        s = read_summary(run_alg(synth_layer(), TARGETS=[0], NUGGET=0.0, SILL=40.0, RANGE=500.0, MODEL=3))
        self.assertAlmostEqual(s["targets"][0]["nugget"], 0.4, places=9)

    def test_bad_output_folder(self):
        from qgis.core import QgsProcessingException
        blocker = os.path.join(OUT, "файл.txt")
        with open(blocker, "w") as fh:
            fh.write("x")
        with self.assertRaises(QgsProcessingException) as cm:
            run_alg(synth_layer(), OUT_DIR=os.path.join(blocker, "вложенная"))
        self.assertIn("Не удалось создать папку", str(cm.exception))

    def test_date_and_bool_fields(self):
        from qgis.PyQt.QtCore import QDate
        layer = synth_layer(extra="&field=d:date&field=ok:boolean")
        layer.startEditing()
        first = next(layer.getFeatures())
        layer.changeAttributeValue(first.id(), layer.fields().indexOf("d"), QDate(2026, 12, 8))
        layer.changeAttributeValue(first.id(), layer.fields().indexOf("ok"), True)
        layer.commitChanges()
        r = run_alg(layer, TARGETS=[0])
        rows = {f["id"]: f for f in QgsVectorLayer("{}|layername=points".format(
            os.path.join(r["RUN_DIR"], "result.gpkg")), "p", "ogr").getFeatures()}
        self.assertEqual(rows[0]["d"], "2026-12-08")      # дата — ISO-строкой, а не «PyQt5.QtCore.QDate(…)»
        self.assertEqual(int(rows[0]["ok"]), 1)

    def test_duplicates_averaged(self):
        self.expect_log = True
        layer = synth_layer()
        f = QgsFeature(layer.fields())
        first = next(layer.getFeatures())
        f.setGeometry(first.geometry())
        f.setAttributes([100, "50", 1.0, 80.0])
        layer.dataProvider().addFeatures([f])    # вторая точка в тех же координатах
        s = read_summary(run_alg(layer))
        self.assertEqual(s["points"], 61)
        self.assertEqual(next(t for t in s["targets"] if t["key"] == "zc")["points"], 60)   # усреднены


def factor_raster(name, lat0=44.99, lat1=45.05, constant=None):
    """GeoTIFF в EPSG:4326: значение = (широта − 45) / 0,04 (то есть v точек из synth_layer) или константа."""
    path = os.path.join(OUT, name + ".tif")
    nx = ny = 60
    lon0, lon1 = 38.99, 39.05
    ds = gdal.GetDriverByName("GTiff").Create(path, nx, ny, 1, gdal.GDT_Float32)
    ds.SetGeoTransform((lon0, (lon1 - lon0) / nx, 0, lat1, 0, -(lat1 - lat0) / ny))
    ds.SetProjection(QgsCoordinateReferenceSystem("EPSG:4326").toWkt())
    lat = lat1 - (np.arange(ny) + 0.5) * (lat1 - lat0) / ny
    arr = np.repeat(((lat - 45.0) / 0.04)[:, None], nx, axis=1)
    ds.GetRasterBand(1).WriteArray(np.full_like(arr, constant) if constant is not None else arr)
    ds.GetRasterBand(1).SetNoDataValue(-9999.0)
    ds.FlushCache()
    return path


def line_layer(lat=44.97):
    """Линия («дорога») к югу от точек — вне сетки расчёта."""
    layer = QgsVectorLayer("LineString?crs=EPSG:4326", "Дорога", "memory")
    f = QgsFeature()
    f.setGeometry(QgsGeometry.fromWkt("LINESTRING(38.9 {0},39.1 {0})".format(lat)))
    layer.dataProvider().addFeatures([f])
    return layer


def cv_rmse(summary, key):
    return next(t for t in summary["targets"] if t["key"] == key)["cv"]["rmse"]


class FactorTest(Base):
    def test_distance_helper(self):
        from soil_pollution.processing import algorithm
        hit = np.zeros((5, 5), bool)
        hit[0, 0] = True
        # ячейка 10 м: до (0, 3) — 3 ячейки = 30 м; до (4, 4) — √(40² + 40²) = 56,57 м
        arr = algorithm._distance(hit, (0.0, 10.0, 0.0, 50.0, 0.0, -10.0), QgsCoordinateReferenceSystem(CRS_M).toWkt())
        self.assertAlmostEqual(arr[0, 3], 30.0, delta=0.01)
        self.assertAlmostEqual(arr[4, 4], 56.5685, delta=0.01)
        self.assertEqual(arr[0, 0], 0.0)

    def test_rk_and_ked_beat_ok_with_raster(self):
        layer = synth_layer(known=False)
        raster = factor_raster("relief")
        base = read_summary(run_alg(layer, TARGETS=[1]))
        # Cd = 0,2 + 8·v + шум 0–0,1, а растр = v: тренд объясняет почти всё. Обычный кригинг с устойчивой
        # вариограммой (наггет гауссовой ≥ 1 % порога) уже неплох, поэтому выигрыш — не меньше 20 %
        for method in (1, 2):
            s = read_summary(run_alg(layer, TARGETS=[1], METHOD=method, FACTORS=[raster]))
            self.assertEqual(s["factors"], ["relief"])
            self.assertLess(cv_rmse(s, "kc_Cd"), 0.8 * cv_rmse(base, "kc_Cd"), method)

    def test_vector_distance_factor_outside_area(self):
        layer = synth_layer(known=False)
        base = read_summary(run_alg(layer, TARGETS=[1]))
        # дорога на 44,97° с. ш. лежит за сеткой: расстояние растёт с широтой так же, как Cd
        s = read_summary(run_alg(layer, TARGETS=[1], METHOD=2, FACTOR_DIST=[line_layer()]))
        self.assertEqual(s["factors"], ["Расстояние до «Дорога»"])
        self.assertLess(cv_rmse(s, "kc_Cd"), 0.8 * cv_rmse(base, "kc_Cd"))

    def test_factor_errors(self):
        from qgis.core import QgsProcessingException
        layer = synth_layer()
        with self.assertRaises(QgsProcessingException) as cm:
            run_alg(layer, METHOD=1)
        self.assertIn("хотя бы один фактор", str(cm.exception))
        with self.assertRaises(QgsProcessingException) as cm:
            run_alg(layer, METHOD=1, FACTORS=[factor_raster("далеко", 10.0, 10.05)])
        self.assertIn("не пересекается", str(cm.exception))
        self.expect_log = True
        s = read_summary(run_alg(layer, TARGETS=[1], METHOD=1, FACTORS=[factor_raster("const", constant=5.0)]))
        self.assertTrue(all(t["file"] == "" and "не меняются" in t["skipped"] for t in s["targets"]))
        # 12 точек и два фактора: нужно больше 5·(2 + 1) = 15
        s = read_summary(run_alg(synth_layer(12), TARGETS=[0], METHOD=2, FACTORS=[factor_raster("r2")],
                                 FACTOR_DIST=[line_layer()]))
        self.assertIn("больше 15", s["targets"][0]["skipped"])

    def test_partial_factor_coverage(self):
        # растр закрывает только северную половину: южные ячейки — без данных, точки там не участвуют
        result = run_alg(synth_layer(), TARGETS=[1], METHOD=1, FACTORS=[factor_raster("half", 45.02, 45.05)])
        s = read_summary(result)
        cd = next(t for t in s["targets"] if t["key"] == "kc_Cd")
        self.assertTrue(cd["file"])
        self.assertLess(cd["points"], 60)
        ds = gdal.Open(os.path.join(result["RUN_DIR"], cd["file"]))
        arr = ds.GetRasterBand(1).ReadAsArray()
        self.assertTrue((arr == -9999.0).any())
        self.assertTrue((arr != -9999.0).any())

    def test_class_points_follow_partial_coverage(self):
        # Zc по растру, который закрывает север: точки на юге в классы не попадают
        result = run_alg(synth_layer(), TARGETS=[0], METHOD=1, FACTORS=[factor_raster("half2", 45.02, 45.05)])
        s = read_summary(result)
        ds = gdal.Open(os.path.join(result["RUN_DIR"], "zc.tif"))
        gt, arr = ds.GetGeoTransform(), ds.GetRasterBand(1).ReadAsArray()
        layer = QgsVectorLayer("{}|layername=points".format(os.path.join(result["RUN_DIR"], "result.gpkg")), "p", "ogr")
        count = 0
        for f in layer.getFeatures():
            p = f.geometry().asPoint()
            c, r = int((p.x() - gt[0]) / gt[1]), int((gt[3] - p.y()) / -gt[5])
            count += 0 <= r < arr.shape[0] and 0 <= c < arr.shape[1] and arr[r, c] != -9999.0
        self.assertEqual(sum(c["points"] for c in s["classes"]), count)
        self.assertLess(count, 60)


# --------------------------------------------------------------------------- модуль в QGIS

class Bar:
    def __init__(self):
        self.messages = []
        self.bar = QgsMessageBar()

    def pushMessage(self, *a, **k):
        self.messages.append(a)

    def createMessage(self, *a):
        return self.bar.createMessage(*a)

    def pushWidget(self, widget, level, duration):
        self.messages.append((widget.text(), level))


class Iface(QObject):
    def __init__(self):
        super().__init__()
        self.window = QMainWindow()
        self.canvas = QgsMapCanvas(self.window)
        self.canvas.setDestinationCrs(QgsCoordinateReferenceSystem(CRS_M))
        self.bar = Bar()
        self.menu = []
        self.plugin_menu = QMenu("Модули")
        self.docks = []

    def mainWindow(self): return self.window
    def mapCanvas(self): return self.canvas
    def messageBar(self): return self.bar
    def addToolBar(self, name):
        from qgis.PyQt.QtWidgets import QToolBar
        bar = QToolBar(name)
        self.window.addToolBar(bar)
        sip.transferback(bar)
        return bar
    def pluginMenu(self): return self.plugin_menu
    def addPluginToMenu(self, m, a): self.menu.append((m, a.text()))
    def removePluginMenu(self, m, a): self.menu.remove((m, a.text()))
    def addDockWidget(self, area, dock):
        self.docks.append(dock)
        self.window.addDockWidget(area, dock)
    def removeDockWidget(self, dock):
        self.docks.remove(dock)
        self.window.removeDockWidget(dock)


def wait_for(condition, timeout=90):
    end = time.time() + timeout
    while time.time() < end:
        QCoreApplication.processEvents()
        if condition():
            return True
        time.sleep(0.02)
    return False


class PluginTest(Base):
    def make(self):
        iface = Iface()
        plugin = soil_pollution.classFactory(iface)
        plugin.initProcessing()   # провайдер уже есть (PROVIDER) — второй отвергается
        plugin.initGui()
        return iface, plugin

    def test_button_and_unload(self):
        iface, plugin = self.make()
        self.assertEqual(len(iface.menu), 1)
        bar = iface.window.findChild(QToolBar, "AltanEcoToolbar")
        self.assertEqual(len(bar.actions()), 1)
        plugin.run()
        plugin.run()   # повторный вызов — то же окно
        self.assertEqual(len(iface.docks), 1)
        plugin.unload()
        self.assertEqual(iface.menu, [])
        self.assertEqual(iface.docks, [])
        self.assertIsNone(iface.window.findChild(QToolBar, "AltanEcoToolbar"))
        self.assertIsNone(plugin.dialog)

    def test_group_of_layers(self):
        """Расчёт задачей в фоне и группа слоёв со стилями (главный поток)."""
        iface, plugin = self.make()
        layer = synth_utm(200)
        QgsProject.instance().addMapLayer(layer)
        params = {"INPUT": layer.id(), "COMPONENTS": json.dumps(COMPS), "CRS": QgsCoordinateReferenceSystem(CRS_M),
                  "OUT_DIR": os.path.join(OUT, "task"), "TARGETS": [0, 1]}
        plugin.start(params)
        self.assertTrue(wait_for(lambda: plugin._running is None), "расчёт не завершился")
        root = QgsProject.instance().layerTreeRoot()
        group = root.children()[0]
        self.assertTrue(group.name().startswith("Загрязнение почв: "), group.name())
        self.assertEqual([c.name() for c in group.children()],
                         ["Точки: Zc и Kc", "Zc: изолинии", "Zc: классы", "Zc: карта", "Компоненты"])
        sub = group.children()[-1]
        self.assertFalse(sub.itemVisibilityChecked())
        self.assertEqual(len(sub.children()), 6)   # 3 карты + 3 слоя изолиний
        for node in group.findLayers() + sub.findLayers():
            self.assertTrue(node.layer().isValid(), node.name())
        points, contours, classes = (group.children()[i].layer() for i in range(3))
        self.assertEqual(points.renderer().type(), "categorizedSymbol")
        self.assertEqual(classes.renderer().type(), "categorizedSymbol")
        self.assertEqual(len(classes.renderer().categories()), 4)
        self.assertTrue(contours.labelsEnabled())
        zc = group.children()[3].layer()
        self.assertEqual(zc.renderer().type(), "singlebandpseudocolor")
        kc = sub.children()[1].layer()   # [0] — изолинии этой карты
        self.assertEqual(kc.renderer().type(), "singlebandpseudocolor")
        # дискретная шкала: ровно 16 — «умеренно опасная», 32 и 128 — к меньшей категории
        shader = zc.renderer().shader().rasterShaderFunction()
        colors = {z: "#%02x%02x%02x" % tuple(shader.shade(z)[1:4]) for z in (15.9, 16.0, 32.0, 32.1, 128.0, 128.1)}
        self.assertEqual(list(colors.values()), ["#4caf50", "#ffeb3b", "#ffeb3b", "#ff9800", "#ff9800", "#7f0000"])
        self.assertTrue(any("Готово" in str(m) for m in iface.bar.messages), iface.bar.messages)
        plugin.unload()


    def test_group_without_zc(self):
        """Только карты компонентов (без Zc): первая карта видна, точки — по значению компонента, а не по Zc."""
        iface, plugin = self.make()
        layer = synth_utm(200)
        QgsProject.instance().addMapLayer(layer)
        params = {"INPUT": layer.id(), "COMPONENTS": json.dumps(COMPS), "CRS": QgsCoordinateReferenceSystem(CRS_M),
                  "OUT_DIR": os.path.join(OUT, "task_kc"), "TARGETS": [1], "KC_MODE": 1}
        plugin.start(params)
        self.assertTrue(wait_for(lambda: plugin._running is None), "расчёт не завершился")
        group = QgsProject.instance().layerTreeRoot().children()[0]
        names = [c.name() for c in group.children()]
        self.assertEqual(names[-1], "Компоненты")
        self.assertTrue(names[0].startswith("Точки: ") and "Zc" not in names[0], names)
        sub = group.children()[-1]
        self.assertTrue(sub.itemVisibilityChecked())
        layers = sub.findLayers()   # изолинии и карта первого компонента видны, остальные выключены
        self.assertEqual([n.itemVisibilityChecked() for n in layers], [True, True] + [False] * (len(layers) - 2))
        self.assertEqual(layers[0].name(), layers[1].name() + ": изолинии")
        renderer = group.children()[0].layer().renderer()
        self.assertEqual(renderer.type(), "graduatedSymbol")
        # первый компонент COMPS — Pb в режиме C/ПДК: поле cp_Pb, подпись — исходное поле Pb
        self.assertEqual(renderer.classAttribute(), "cp_Pb")
        points = group.children()[0].layer()
        self.assertTrue(points.labelsEnabled())
        self.assertEqual(points.labeling().settings().fieldName, "Pb")
        # изолинии первой карты: видны, подписаны, уровни — из сводки
        iso = [n for n in sub.findLayers() if n.name().endswith(": изолинии")]
        self.assertEqual(len(iso), 3)
        self.assertTrue(iso[0].itemVisibilityChecked() and not any(n.itemVisibilityChecked() for n in iso[1:]))
        self.assertTrue(iso[0].layer().labelsEnabled())
        values = {round(f["value"], 6) for f in iso[0].layer().getFeatures()}
        self.assertTrue(values, "изолиний нет")
        summary = json.load(open(os.path.join(os.path.dirname(iso[0].layer().source().split("|")[0]),
                                              "summary.json"), encoding="utf-8"))
        levels = {round(v, 6) for v in summary["targets"][0]["levels"]}
        self.assertTrue(values <= levels, (values, levels))
        plugin.unload()

    def test_few_points_use_all(self):
        """20 точек при 16 соседях: в расчёте все 19 соседей, окно не переключается (без ступенек)."""
        s = read_summary(run_alg(synth_utm(20), TARGETS=[0]))
        self.assertEqual(s["targets"][0]["neighbors"], 19)
        s = read_summary(run_alg(synth_utm(200), TARGETS=[0]))
        self.assertEqual(s["targets"][0]["neighbors"], 16)   # много точек — окно из 16

    def test_contour_levels(self):
        """Уровни изолиний: круглый шаг ≈ размах/6 внутри (min, max), 1 — всегда уровень (ручной расчёт)."""
        from soil_pollution import core
        lv = core.contour_levels
        # 0,25…0,50: размах/6 = 0,0417 → шаг 0,05
        self.assertEqual(lv(0.25, 0.5), [0.3, 0.35, 0.4, 0.45])
        # 0,2…3,0: 0,467 → шаг 0,5; 1 попадает в сетку
        self.assertEqual(lv(0.2, 3.0), [0.5, 1.0, 1.5, 2.0, 2.5])
        # 0,7…1,9: 0,2 → 0,8 1,0 1,2 1,4 1,6 1,8
        self.assertEqual(lv(0.7, 1.9), [0.8, 1.0, 1.2, 1.4, 1.6, 1.8])
        # 0,05…1,6: 0,258 → шаг 0,5: 0,5 1,0 1,5
        self.assertEqual(lv(0.05, 1.6), [0.5, 1.0, 1.5])
        # 0,93…1,13: 0,033 → шаг 0,05: 0,95 1,0 1,05 1,1
        self.assertEqual(lv(0.93, 1.13), [0.95, 1.0, 1.05, 1.1])
        # 0,5…12: 1,92 → шаг 2; 1 вне сетки шага, но добавляется
        self.assertEqual(lv(0.5, 12.0), [1.0, 2.0, 4.0, 6.0, 8.0, 10.0])
        self.assertEqual(lv(2.0, 2.0), [])

    def test_points_kc_ranges(self):
        """Интервалы точек: 1 (ПДК) — всегда граница; одно значение — один класс."""
        from soil_pollution.plugin import style_points_kc
        layer = QgsVectorLayer("Point?field=cp_X:double&field=X:string", "t", "memory")
        style_points_kc(layer, "cp_X", "X", 0.2, 3.0)
        bounds = [(r.lowerValue(), r.upperValue()) for r in layer.renderer().ranges()]
        self.assertTrue(any(abs(hi - 1.0) < 1e-12 for _, hi in bounds[:-1]), bounds)
        self.assertEqual(len(bounds), 6)        # 5 равных интервалов 0,2…3,0 (шаг 0,56) + граница 1
        style_points_kc(layer, "cp_X", "X", 0.4, 1.4)   # 0,4 + 0,6 даёт 1 с погрешностью — без лишнего класса
        self.assertEqual(len(layer.renderer().ranges()), 5)
        style_points_kc(layer, "cp_X", "X", 2.0, 2.0)
        self.assertEqual(len(layer.renderer().ranges()), 1)

    def test_component_without_pdk(self):
        """C/ПДК, у компонента нет ПДК: карта пропускается с причиной, слои добавляются без ошибки."""
        iface, plugin = self.make()
        layer = synth_utm(200)
        QgsProject.instance().addMapLayer(layer)
        comps = [dict(COMPS[0], pdk=None)] + COMPS[1:]
        params = {"INPUT": layer.id(), "COMPONENTS": json.dumps(comps), "CRS": QgsCoordinateReferenceSystem(CRS_M),
                  "OUT_DIR": os.path.join(OUT, "task_nopdk"), "TARGETS": [1], "KC_MODE": 1}
        plugin.start(params)
        self.assertTrue(wait_for(lambda: plugin._running is None), "расчёт не завершился")
        group = QgsProject.instance().layerTreeRoot().children()[0]
        sub = group.children()[-1]
        self.assertEqual(sub.name(), "Компоненты")
        self.assertEqual(len(sub.findLayers()), 4)   # Cd и Zn с изолиниями; Pb без ПДК пропущен
        self.assertTrue(any("ПДК" in str(m) for m in iface.bar.messages), iface.bar.messages)
        plugin.unload()

    def test_stop_after_finish_is_honest(self):
        """Остановка нажата, когда расчёт уже завершён: слои добавляются, окно об этом говорит."""
        from soil_pollution.plugin import _Feedback
        iface, plugin = self.make()
        QgsProject.instance().addMapLayer(synth_utm(200))
        results = run_alg(synth_utm(200), TARGETS=[0])
        feedback = _Feedback()
        feedback.cancel()
        plugin._running = (None, None, feedback, {})
        plugin.finished(False, results)   # QgsProcessingAlgRunnerTask при отмене шлёт ok = False вместе с результатом
        self.assertEqual(QgsProject.instance().layerTreeRoot().children()[0].name()[:18], "Загрязнение почв: ")
        self.assertTrue(any("Остановить не успели" in str(m) for m in iface.bar.messages), iface.bar.messages)
        plugin.unload()


class DialogTest(Base):
    def make(self, layer=None):
        from soil_pollution.dialog import SoilDialog
        iface = Iface()
        layer = layer or synth_utm(200)
        QgsProject.instance().addMapLayer(layer)
        calls = []
        dialog = SoilDialog(iface, calls.append, lambda: calls.append("stop"))
        self.addCleanup(lambda: sip.delete(dialog))
        return dialog, layer, calls

    def cells(self, dialog, row):
        table = dialog.table
        return (table.cellWidget(row, 0).currentText(), table.item(row, 2).text(), table.item(row, 3).text())

    def test_fill_components(self):
        dialog, layer, _calls = self.make()
        self.assertEqual(dialog.table.rowCount(), 3)
        rows = {self.cells(dialog, r)[0]: self.cells(dialog, r) for r in range(3)}
        # группа по умолчанию — суглинистые, pH < 5,5: ОДК Pb 65, Cd 1, Zn 110 (СанПиН табл. 4.1)
        self.assertEqual([rows[k][1] for k in ("Pb", "Cd", "Zn")], ["65", "1", "110"])
        pb = sorted(float(f["Pb"]) for f in layer.getFeatures())
        median = (pb[99] + pb[100]) / 2.0   # 200 значений: медиана — среднее 100-го и 101-го
        self.assertAlmostEqual(float(rows["Pb"][2].replace(",", ".")), median, delta=0.01)
        self.assertIn("Активных компонентов: 3", dialog.count_label.text())
        dialog.group.setCurrentIndex(0)   # песчаные и супесчаные
        rows = {self.cells(dialog, r)[0]: self.cells(dialog, r) for r in range(3)}
        self.assertEqual([rows[k][1] for k in ("Pb", "Cd", "Zn")], ["32", "0,5", "55"])

    def test_params(self):
        dialog, layer, calls = self.make()
        dialog.show()
        params, error = dialog.build_params()
        self.assertIsNone(params)
        self.assertIn("папку", error)       # проект не сохранён, папка не выбрана
        dialog.folder.setFilePath(os.path.join(OUT, "dlg"))
        params, error = dialog.build_params()
        self.assertIsNone(error)
        self.assertEqual(params["INPUT"], layer.id())
        comps = json.loads(params["COMPONENTS"])
        self.assertEqual([c["field"] for c in comps], ["Pb", "Cd", "Zn"])
        self.assertTrue(all(c["use"] and c["bg"] > 0 and c["pdk"] for c in comps))
        self.assertEqual(params["TARGETS"], [0, 1])
        self.assertEqual(params["CRS"].authid(), CRS_M)
        self.assertEqual(params["CELL"], 20.0)   # диагональ ≈ 4243 м / 250 ≈ 17 → круглое число 20
        dialog.run_button.click()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["OUT_DIR"], os.path.join(OUT, "dlg"))

    def test_no_background(self):
        dialog, _layer, _calls = self.make()
        dialog.table.item(0, 3).setText("")
        self.assertIn("фон не задан", dialog.count_label.text())
        self.assertIn("Активных компонентов: 2", dialog.count_label.text())
        dialog.table.selectRow(1)
        dialog.remove_selected()
        dialog.table.setRowCount(0)
        dialog.folder.setFilePath(os.path.join(OUT, "dlg"))
        params, error = dialog.build_params()
        self.assertIsNone(params)
        self.assertIn("Нет компонентов", error)

    def test_geographic_layer_gets_utm(self):
        dialog, _layer, _calls = self.make(synth_layer())
        self.assertEqual(dialog.crs.crs().authid(), CRS_M)
        self.assertIn("UTM", dialog.crs_note.text())

    def test_factors_list(self):
        dialog, layer, _calls = self.make()
        QgsProject.instance().addMapLayer(QgsRasterLayer(factor_raster("рельеф"), "Рельеф"))
        QgsProject.instance().addMapLayer(line_layer())
        dialog.refresh_factors()
        texts = [dialog.factors.item(i).text() for i in range(dialog.factors.count())]
        self.assertEqual(texts, ["Расстояние до объектов слоя: Дорога", "Растр: Рельеф"])   # слоя точек в списке нет
        self.assertFalse(dialog.factors.isEnabled())   # обычному кригингу факторы не нужны
        dialog.folder.setFilePath(os.path.join(OUT, "dlg"))
        dialog.method.setCurrentIndex(2)
        self.assertTrue(dialog.factors.isEnabled())
        params, error = dialog.build_params()
        self.assertIsNone(params)
        self.assertIn("фактор", error)
        for i in range(2):
            dialog.factors.item(i).setCheckState(Qt.CheckState.Checked)
        params, error = dialog.build_params()
        self.assertIsNone(error)
        self.assertEqual(len(params["FACTORS"]), 1)
        self.assertEqual(len(params["FACTOR_DIST"]), 1)
        self.assertEqual(params["METHOD"], 2)
        dialog.refresh_factors()   # отметки сохраняются при обновлении списка
        self.assertEqual(len(dialog.checked_factors("raster")) + len(dialog.checked_factors("dist")), 2)

    def test_results_match_summary(self):
        dialog, _layer, _calls = self.make()
        self.assertFalse(dialog.csv_button.isEnabled())   # до расчёта выгружать нечего
        self.assertFalse(dialog.method_text.toPlainText())
        result = run_alg(synth_layer())
        summary = read_summary(result)
        dialog.show_results(summary, result["RUN_DIR"])
        box, classes = dialog.result_tables[0]
        self.assertFalse(box.isHidden())
        self.assertEqual(classes.rowCount(), len(summary["classes"]))
        for r, c in enumerate(summary["classes"]):
            self.assertEqual(classes.item(r, 0).text(), c["name"])
            self.assertAlmostEqual(float(classes.item(r, 2).text().replace(",", ".")), c["area_ha"], delta=0.5)   # в таблице округление до целых га при площади от 1000
            self.assertEqual(classes.item(r, 4).text(), str(c["points"]))
        cv = dialog.result_tables[2][1]
        self.assertEqual(cv.rowCount(), len(summary["targets"]))
        self.assertAlmostEqual(float(cv.item(0, 7).text().replace(",", ".")), summary["targets"][0]["cv"]["rmse"],
                               delta=0.01)
        self.assertIn("Методика построения", dialog.method_text.toPlainText())
        self.assertEqual(dialog.tabs.currentIndex(), 2)
        # CSV — то же, что summary.csv алгоритма; XLSX — три листа с числами
        path = os.path.join(OUT, "сводка.csv")
        self.assertTrue(dialog.export_csv(path))
        with open(path, encoding="utf-8-sig") as fh, open(os.path.join(result["RUN_DIR"], "summary.csv"),
                                                          encoding="utf-8-sig") as ref:
            self.assertEqual(fh.read(), ref.read())
        xlsx = os.path.join(OUT, "сводка.xlsx")
        self.assertTrue(dialog.export_xlsx(xlsx))
        from osgeo import ogr
        ds = ogr.Open(xlsx)
        self.assertEqual([ds.GetLayer(i).GetName() for i in range(ds.GetLayerCount())],
                         ["Классы Zc", "Компоненты", "Карты"])
        sheet = ds.GetLayer(0)
        first = sheet.GetNextFeature()
        self.assertEqual(first.GetField("Класс"), summary["classes"][0]["name"])
        self.assertAlmostEqual(first.GetField("Площадь, га"), summary["classes"][0]["area_ha"], places=6)
        self.assertEqual(ds.GetLayer(2).GetFeatureCount(), len(summary["targets"]))

    def test_draw_polygon(self):
        dialog, _layer, _calls = self.make()
        canvas = dialog.iface.mapCanvas()
        dialog.iface.mainWindow().show()   # hideEvent приходит только у видимого окна
        dialog.show()
        self.addCleanup(dialog.iface.mainWindow().hide)

        def bands():
            return [i for i in canvas.scene().items() if isinstance(i, QgsRubberBand)]
        before = len(bands())
        dialog.start_drawing()
        self.assertIs(canvas.mapTool(), dialog._tool)
        self.assertEqual(len(bands()), before + 1)
        left, right = Qt.MouseButton.LeftButton, Qt.MouseButton.RightButton
        dialog.on_canvas_click(QgsPointXY(580000, 4815000), left)
        dialog.on_canvas_click(QgsPointXY(580000, 4815000), right)   # только одна вершина — слоя нет
        self.assertIn("трёх вершин", dialog.status.text())
        self.assertIsNone(QgsProject.instance().mapLayersByName("Область анализа (нарисована)") or None)
        dialog.on_canvas_click(QgsPointXY(581000, 4815000), left)
        dialog.on_canvas_click(QgsPointXY(580000, 4816000), left)
        dialog.on_canvas_click(QgsPointXY(580000, 4816000), right)
        layers = QgsProject.instance().mapLayersByName("Область анализа (нарисована)")
        self.assertEqual(len(layers), 1)
        # треугольник с катетами по 1000 м: 1000 · 1000 / 2 = 500 000 м²
        self.assertAlmostEqual(next(layers[0].getFeatures()).geometry().area(), 500000.0, delta=1)
        self.assertEqual(layers[0].crs().authid(), CRS_M)
        self.assertIs(dialog.area_layer.currentLayer(), layers[0])
        self.assertTrue(dialog.area_layer_radio.isChecked())
        self.assertEqual(len(bands()), before)           # лента убрана
        self.assertIsNone(canvas.mapTool())
        params, _error = dialog.build_params()           # без папки ошибка, но область уже в параметрах
        dialog.folder.setFilePath(os.path.join(OUT, "dlg"))
        params, error = dialog.build_params()
        self.assertIsNone(error)
        self.assertEqual(params["AREA"].source.staticValue(), layers[0].id())
        dialog.start_drawing()
        dialog.on_canvas_click(QgsPointXY(580000, 4815000), left)
        dialog.hide()                                    # лента убирается в hideEvent
        self.assertEqual(len(bands()), before)
        self.assertIsNone(dialog._tool)

    def test_empty_state(self):
        from soil_pollution.dialog import SoilDialog
        dialog = SoilDialog(Iface(), lambda p: None, lambda: None)
        self.addCleanup(lambda: sip.delete(dialog))
        self.assertIn("нет слоя", dialog.info.text())
        self.assertFalse(dialog.run_button.isEnabled())
        params, error = dialog.build_params()
        self.assertIsNone(params)
        self.assertIn("слой точек", error)


class StopTest(Base):
    def test_stop_button(self):
        """«Остановить» прерывает расчёт: слоёв нет, неполной папки нет, кнопка снова «Рассчитать»."""
        self.expect_log = True
        iface = Iface()
        plugin = soil_pollution.classFactory(iface)
        plugin.initGui()
        QgsProject.instance().addMapLayer(synth_utm(200))
        plugin.run()
        dialog = plugin.dialog
        out = os.path.join(OUT, "stop")
        dialog.folder.setFilePath(out)
        dialog.cell.setValue(4.0)     # ≈ 560 000 ячеек: расчёт идёт несколько секунд
        dialog.run_button.click()
        self.assertEqual(dialog.run_button.text(), "Остановить")
        self.assertIsNotNone(plugin._running)
        end = time.time() + 0.5
        while time.time() < end:
            QCoreApplication.processEvents()
            time.sleep(0.02)
        dialog.run_button.click()
        self.assertTrue(wait_for(lambda: plugin._running is None), "расчёт не остановился")
        self.assertEqual(dialog.run_button.text(), "Рассчитать карту")
        self.assertIn("остановлен", dialog.status.text())
        self.assertEqual(QgsProject.instance().layerTreeRoot().children().__len__(), 1)   # только слой точек
        self.assertEqual([d for d in os.listdir(out) if d.startswith("run_")] if os.path.isdir(out) else [], [])
        plugin.unload()


def synth_utm(n=200, seed=7):
    """200 точек в МСК-подобной СК (метры): сетка 3 × 3 км, градиенты по x и y."""
    rnd = random.Random(seed)
    layer = QgsVectorLayer("Point?crs={}&field=id:integer&field=Pb:string(50)&field=Cd:double&field=Zn:double"
                           .format(CRS_M), "Пробы 200", "memory")
    feats = []
    for i in range(n):
        u, v = rnd.random(), rnd.random()
        f = QgsFeature(layer.fields())
        f.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(580000 + 3000 * u, 4815000 + 3000 * v)))
        f.setAttributes([i, "{:.1f}".format(10 + 900 * u * u + rnd.random()), round(0.2 + 8 * v, 3),
                         round(50 + 300 * u * v, 1)])
        feats.append(f)
    layer.dataProvider().addFeatures(feats)
    return layer


if __name__ == "__main__":
    result = unittest.main(exit=False, verbosity=2).result
    app.exitQgis()
    sys.exit(0 if result.wasSuccessful() else 1)

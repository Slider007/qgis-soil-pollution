"""Карта загрязнения почв: Kc, Zc по пробам → кригинг → растры, классы, изолинии, сводка."""
import datetime
import json
import math
import os
import re
import shutil

import numpy as np
from osgeo import gdal, ogr, osr

from qgis.core import (
    Qgis,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsGeometry,
    QgsProcessingAlgorithm,
    QgsProcessingException,
    QgsProcessingOutputFile,
    QgsProcessingOutputFolder,
    QgsProcessingParameterBoolean,
    QgsProcessingParameterCrs,
    QgsProcessingParameterEnum,
    QgsProcessingParameterFeatureSource,
    QgsProcessingParameterFolderDestination,
    QgsProcessingParameterMultipleLayers,
    QgsProcessingParameterNumber,
    QgsProcessingParameterString,
    QgsVariantUtils,
    QgsVectorLayerFeatureSource,
)
from qgis.PyQt.QtCore import QCoreApplication, QDate, QDateTime, QTime, Qt

from .. import core, kriging
from ..core import fmt

NODATA = -9999.0
MIN_POINTS = 10
MAX_CELLS = 3000000
GRID_LIMIT = 25000000


def _mem_ogr():
    """Драйвер векторов в памяти: в GDAL ≥ 3.11 «MEM», раньше «Memory»."""
    return ogr.GetDriverByName("MEM" if int(gdal.VersionInfo()) >= 3110000 else "Memory")


def _wkt(crs):
    try:
        return crs.toWkt(Qgis.CrsWktVariant.PreferredGdal)
    except AttributeError:
        return crs.toWkt()


def _srs(wkt):
    srs = osr.SpatialReference()
    srs.ImportFromWkt(wkt)
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


def _mem_raster(nx, ny, gt, wkt, dtype=gdal.GDT_Byte):
    ds = gdal.GetDriverByName("MEM").Create("", nx, ny, 1, dtype)
    ds.SetGeoTransform(gt)
    ds.SetProjection(wkt)
    return ds


def _rasterize(wkbs, nx, ny, gt, wkt, touched=False):
    """Булева маска ячеек, занятых геометриями (WKB в СК расчёта): по центру ячейки или (touched) по касанию."""
    ds = _mem_raster(nx, ny, gt, wkt)
    src = _mem_ogr().CreateDataSource("")
    layer = src.CreateLayer("g", _srs(wkt), ogr.wkbUnknown)
    for wkb in wkbs:
        f = ogr.Feature(layer.GetLayerDefn())
        f.SetGeometry(ogr.CreateGeometryFromWkb(bytes(wkb)))
        layer.CreateFeature(f)
    gdal.RasterizeLayer(ds, [1], layer, burn_values=[1], options=["ALL_TOUCHED=" + ("TRUE" if touched else "FALSE")])
    return ds.GetRasterBand(1).ReadAsArray() == 1


def _distance(hit, gt, wkt):
    """Расстояние (в единицах СК) от каждой ячейки до ближайшей занятой (hit); NaN — недостижимо."""
    ny, nx = hit.shape
    src = _mem_raster(nx, ny, gt, wkt)
    src.GetRasterBand(1).WriteArray(hit.astype("uint8"))
    dst = _mem_raster(nx, ny, gt, wkt, gdal.GDT_Float32)
    gdal.ComputeProximity(src.GetRasterBand(1), dst.GetRasterBand(1), ["VALUES=1", "DISTUNITS=GEO"])
    arr = dst.GetRasterBand(1).ReadAsArray().astype(float)
    arr[arr < 0] = np.nan
    return arr


def _write_tif(path, arr, gt, wkt):
    ny, nx = arr.shape
    ds = gdal.GetDriverByName("GTiff").Create(path, nx, ny, 1, gdal.GDT_Float32,
                                              ["COMPRESS=DEFLATE", "TILED=YES"])
    if ds is None:
        raise OSError(gdal.GetLastErrorMsg())
    ds.SetGeoTransform(gt)
    ds.SetProjection(wkt)
    band = ds.GetRasterBand(1)
    band.SetNoDataValue(NODATA)
    band.WriteArray(np.where(np.isfinite(arr), arr, NODATA).astype("float32"))
    ds.FlushCache()


def _contours(ds, srs, grid, arr, table, levels, field="value"):
    """Изолинии массива arr уровнями levels — слой table (поля id и field) в открытом наборе ds."""
    fl = _mem_raster(grid["nx"], grid["ny"], grid["gt"], grid["wkt"], gdal.GDT_Float32)
    fb = fl.GetRasterBand(1)
    fb.SetNoDataValue(NODATA)
    fb.WriteArray(np.where(np.isfinite(arr), arr, NODATA).astype("float32"))
    lines = ds.CreateLayer(table, srs, ogr.wkbLineString)
    lines.CreateField(ogr.FieldDefn("id", ogr.OFTInteger))
    lines.CreateField(ogr.FieldDefn(field, ogr.OFTReal))
    if levels:
        gdal.ContourGenerateEx(fb, lines, options=[
            "FIXED_LEVELS=" + ",".join(repr(float(v)) for v in levels), "ID_FIELD=0", "ELEV_FIELD=1",
            "NODATA={:g}".format(NODATA)])
    lines = None


def _field_type(field):
    name = field.typeName().lower()
    if "int" in name:
        return ogr.OFTInteger64
    if "bool" in name:
        return ogr.OFTInteger
    return ogr.OFTReal if field.isNumeric() else ogr.OFTString


def _plain(v):
    """Значение атрибута для OGR: дата и время — ISO-строкой."""
    if isinstance(v, (QDate, QDateTime, QTime)):
        return v.toString(Qt.DateFormat.ISODate)
    return v


class SoilMapAlgorithm(QgsProcessingAlgorithm):
    INPUT = "INPUT"
    COMPONENTS = "COMPONENTS"
    KC_MODE = "KC_MODE"
    ONLY_GT1 = "ONLY_GT1"
    SCALE = "SCALE"
    AREA = "AREA"
    MARGIN_PCT = "MARGIN_PCT"
    CRS = "CRS"
    CELL = "CELL"
    METHOD = "METHOD"
    MODEL = "MODEL"
    NUGGET = "NUGGET"
    SILL = "SILL"
    RANGE = "RANGE"
    NEIGHBORS = "NEIGHBORS"
    FACTORS = "FACTORS"
    FACTOR_DIST = "FACTOR_DIST"
    TARGETS = "TARGETS"
    LOG = "LOG"
    OUT_DIR = "OUT_DIR"
    RUN_DIR = "RUN_DIR"
    SUMMARY = "SUMMARY"
    METHODS = ["ok", "rk", "ked"]
    MODELS = ["auto", "sph", "exp", "gau"]

    def tr(self, s):
        return QCoreApplication.translate("SoilMapAlgorithm", s)

    def createInstance(self):
        return SoilMapAlgorithm()

    def name(self):
        return "map"

    def displayName(self):
        return self.tr("Карта загрязнения почв (Zc и Kc)")

    def group(self):
        return ""

    def groupId(self):
        return ""

    def shortHelpString(self):
        return self.tr(
            "По точкам опробования считает Kc = C / фон по компонентам и суммарный показатель "
            "Zc = ΣKc − (n − 1), интерполирует их кригингом и сохраняет в папку расчёта растры (zc.tif, "
            "kc_<поле>.tif), GeoPackage (классы Zc, изолинии, точки), сводку и текст методики. "
            "Компоненты задаются JSON: [{\"field\": \"Pb\", \"label\": \"Свинец\", \"pdk\": 65, \"bg\": 15, "
            "\"use\": true}].")

    def initAlgorithm(self, config=None):
        add = self.addParameter
        add(QgsProcessingParameterFeatureSource(self.INPUT, self.tr("Слой точек опробования"),
                                                [Qgis.ProcessingSourceType.VectorPoint]))
        add(QgsProcessingParameterString(self.COMPONENTS, self.tr("Компоненты (JSON)"), "[]", True))
        add(QgsProcessingParameterEnum(self.KC_MODE, self.tr("Карты компонентов"),
                                       [self.tr("Kc = C / фон"), self.tr("C / ПДК (кратность ПДК)")], False, 0))
        add(QgsProcessingParameterBoolean(self.ONLY_GT1, self.tr("Включать в Zc только Kc > 1"), True))
        add(QgsProcessingParameterEnum(self.SCALE, self.tr("Шкала классов Zc"),
                                       [self.tr("4 класса (СП 502, СанПиН)"),
                                        self.tr("5 классов (МУ 2.1.7.730-99)")], False, 0))
        add(QgsProcessingParameterFeatureSource(self.AREA, self.tr("Область анализа (полигоны)"),
                                                [Qgis.ProcessingSourceType.VectorPolygon], None, True))
        add(QgsProcessingParameterNumber(self.MARGIN_PCT, self.tr("Отступ от точек, %"),
                                         Qgis.ProcessingNumberParameterType.Double, 5, False, 0, 100))
        add(QgsProcessingParameterCrs(self.CRS, self.tr("СК расчёта (в метрах)"), None, True))
        add(QgsProcessingParameterNumber(self.CELL, self.tr("Ячейка, м (0 — подобрать)"),
                                         Qgis.ProcessingNumberParameterType.Double, 0, False, 0))
        add(QgsProcessingParameterEnum(self.METHOD, self.tr("Метод"),
                                       [self.tr("Обычный кригинг"), self.tr("Регрессионный кригинг"),
                                        self.tr("Кригинг с внешним дрейфом")], False, 0))
        add(QgsProcessingParameterEnum(self.MODEL, self.tr("Модель вариограммы"),
                                       [self.tr("Авто"), self.tr("Сферическая"), self.tr("Экспоненциальная"),
                                        self.tr("Гауссова")], False, 0))
        for name, text in ((self.NUGGET, "Наггет (вручную)"), (self.SILL, "Порог (вручную, 0 — авто)"),
                           (self.RANGE, "Радиус, м (вручную, 0 — авто)")):
            add(QgsProcessingParameterNumber(name, self.tr(text), Qgis.ProcessingNumberParameterType.Double,
                                             0, False, 0))
        add(QgsProcessingParameterNumber(self.NEIGHBORS, self.tr("Соседей в окне поиска"),
                                         Qgis.ProcessingNumberParameterType.Integer, 16, False, 4, 64))
        add(QgsProcessingParameterMultipleLayers(self.FACTORS, self.tr("Факторы — растры"),
                                                 Qgis.ProcessingSourceType.Raster, None, True))
        add(QgsProcessingParameterMultipleLayers(self.FACTOR_DIST, self.tr("Факторы — расстояние до объектов слоя"),
                                                 Qgis.ProcessingSourceType.VectorAnyGeometry, None, True))
        add(QgsProcessingParameterEnum(self.TARGETS, self.tr("Что интерполировать"),
                                       [self.tr("Zc"), self.tr("Kc по компонентам")], True, [0, 1]))
        add(QgsProcessingParameterBoolean(self.LOG, self.tr("Логарифмировать значения"), False))
        add(QgsProcessingParameterFolderDestination(self.OUT_DIR, self.tr("Папка результатов")))
        self.addOutput(QgsProcessingOutputFolder(self.RUN_DIR, self.tr("Папка расчёта")))
        self.addOutput(QgsProcessingOutputFile(self.SUMMARY, self.tr("Сводка (summary.json)")))

    # ------------------------------------------------------------------ исходные данные

    def _components(self, text, names):
        try:
            raw = json.loads(text or "[]")
        except ValueError:
            raise QgsProcessingException(self.tr("Список компонентов не разобран: нужен JSON-массив. Заполните таблицу компонентов в окне модуля."))
        comps, seen = [], set()
        for c in raw:
            field = c.get("field")
            if field not in names:
                raise QgsProcessingException(self.tr("Поле «{}» не найдено в слое точек. Выберите поле из списка полей слоя.").format(field))
            if field in seen:
                raise QgsProcessingException(self.tr("Поле «{}» указано дважды. Оставьте один компонент на поле.").format(field))
            seen.add(field)
            comps.append({"field": field, "label": c.get("label") or field,
                          "pdk": self._number(c.get("pdk"), field, "ПДК/ОДК"),
                          "bg": self._number(c.get("bg"), field, "фон"), "use": bool(c.get("use", True))})
        return comps

    def _number(self, v, field, what):
        """Число из JSON: число или строка вида «0,5»; пусто и 0 — «не задано»."""
        if v is None or v == "" or v == 0:
            return None
        p = core.parse(v)
        if p is None or p[1]:
            raise QgsProcessingException(self.tr(
                "У компонента «{}» значение «{}» ({}) не число. Введите число не меньше нуля, например 0,5."
            ).format(field, v, what))
        return p[0] or None

    def _crs(self, parameters, context, source):
        crs = self.parameterAsCrs(parameters, self.CRS, context)
        if crs.isValid():
            if crs.isGeographic():
                raise QgsProcessingException(self.tr(
                    "СК расчёта «{}» задана в градусах. Выберите проекционную СК (метры), например UTM."
                ).format(crs.authid()))
            return crs
        src = source.sourceCrs()
        if src.isValid() and not src.isGeographic() and "+proj=merc" not in src.toProj():
            return src
        box = source.sourceExtent()
        if src.isValid() and not box.isEmpty():
            c = QgsCoordinateTransform(src, QgsCoordinateReferenceSystem("EPSG:4326"),
                                       context.transformContext()).transform(box.center())
            return QgsCoordinateReferenceSystem("EPSG:{}".format(core.utm_epsg(c.x(), c.y())))
        raise QgsProcessingException(self.tr("Не удалось определить СК расчёта: выберите её вручную."))

    def _points(self, source, crs, context, feedback):
        ct = QgsCoordinateTransform(source.sourceCrs(), crs, context.transformContext())
        fields = list(source.fields())
        rows, empty = [], 0
        for f in source.getFeatures():
            geom = f.geometry()
            if geom is None or geom.isNull() or geom.isEmpty():
                empty += 1
                continue
            g = QgsGeometry(geom)
            g.transform(ct)
            p = g.centroid().asPoint() if g.isMultipart() else g.asPoint()
            attrs = [None if QgsVariantUtils.isNull(v) else v for v in f.attributes()]
            rows.append((p.x(), p.y(), attrs))
        if empty:
            feedback.pushWarning(self.tr("Объектов без геометрии пропущено: {}.").format(empty))
        return fields, rows

    # ------------------------------------------------------------------ сетка и факторы

    def _grid(self, parameters, context, rows, crs, feedback):
        xs = [r[0] for r in rows]
        ys = [r[1] for r in rows]
        x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
        wkbs = []
        area = self.parameterAsSource(parameters, self.AREA, context)
        if area is not None:
            ct = QgsCoordinateTransform(area.sourceCrs(), crs, context.transformContext())
            for f in area.getFeatures():
                g = QgsGeometry(f.geometry())
                if g.isNull() or g.isEmpty():
                    continue
                g.transform(ct)
                box = g.boundingBox()
                x0, x1 = min(x0, box.xMinimum()), max(x1, box.xMaximum())
                y0, y1 = min(y0, box.yMinimum()), max(y1, box.yMaximum())
                wkbs.append(g.asWkb())
            if not wkbs:
                raise QgsProcessingException(self.tr("В слое области нет полигонов. Выберите слой с полигоном или нарисуйте область на карте."))
        side = max(x1 - x0, y1 - y0)
        if side <= 0:
            raise QgsProcessingException(self.tr(
                "Все точки в одном месте: карту построить нельзя. Проверьте координаты точек."))
        margin = self.parameterAsDouble(parameters, self.MARGIN_PCT, context) / 100.0 * side
        x0, x1, y0, y1 = x0 - margin, x1 + margin, y0 - margin, y1 + margin
        cell = self.parameterAsDouble(parameters, self.CELL, context)
        if cell <= 0:
            cell = core.nice(math.hypot(x1 - x0, y1 - y0) / 250.0)
        xmin, ymax = math.floor(x0 / cell) * cell, math.ceil(y1 / cell) * cell
        nx, ny = int(math.ceil((x1 - xmin) / cell)), int(math.ceil((ymax - y0) / cell))
        if nx * ny > GRID_LIMIT:
            raise QgsProcessingException(self.tr(
                "Сетка слишком велика ({} ячеек). Увеличьте размер ячейки (сейчас {:g} м).").format(nx * ny, cell))
        gt = (xmin, cell, 0.0, ymax, 0.0, -cell)
        wkt = _wkt(crs)
        mask = _rasterize(wkbs, nx, ny, gt, wkt) if wkbs else np.ones((ny, nx), bool)
        count = int(mask.sum())
        if not count:
            raise QgsProcessingException(self.tr("Область анализа не попала на сетку расчёта. Проверьте, что полигон лежит там же, где точки, "
                "или уменьшите отступ и ячейку."))
        if count > MAX_CELLS:
            advice = core.nice(cell * math.sqrt(count / float(MAX_CELLS)))
            raise QgsProcessingException(self.tr(
                "В расчёте {} ячеек — слишком много. Увеличьте размер ячейки: попробуйте {:g} м.")
                .format(count, advice))
        return {"gt": gt, "wkt": wkt, "nx": nx, "ny": ny, "cell": cell, "mask": mask, "count": count}

    def _factor_arrays(self, parameters, context, grid, crs, feedback):
        """Факторы на сетке расчёта: [(название, массив ny × nx с NaN где данных нет)]."""
        out = []
        nx, ny, gt, wkt = grid["nx"], grid["ny"], grid["gt"], grid["wkt"]
        bounds = (gt[0], gt[3] - ny * grid["cell"], gt[0] + nx * grid["cell"], gt[3])
        for layer in self.parameterAsLayerList(parameters, self.FACTORS, context):
            src = gdal.Open(layer.source().split("|")[0])
            if src is None:
                raise QgsProcessingException(self.tr(
                    "Растр «{}» не открывается как файл. Сохраните его на диск и повторите.").format(layer.name()))
            warped = gdal.Warp("", src, format="MEM", dstSRS=wkt, outputBounds=bounds, width=nx, height=ny,
                               resampleAlg="bilinear", outputType=gdal.GDT_Float32, dstNodata=NODATA)
            arr = warped.GetRasterBand(1).ReadAsArray().astype(float)
            arr[arr == NODATA] = np.nan
            if not np.isfinite(arr).any():
                raise QgsProcessingException(self.tr(
                    "Растр «{}» не пересекается с областью расчёта. Выберите растр, который покрывает площадку, "
                    "или уберите его из факторов.").format(layer.name()))
            out.append((layer.name(), arr))
        for layer in self.parameterAsLayerList(parameters, self.FACTOR_DIST, context):
            source = QgsVectorLayerFeatureSource(layer)
            ct = QgsCoordinateTransform(layer.crs(), crs, context.transformContext())
            wkbs, box = [], None
            for f in source.getFeatures():
                g = QgsGeometry(f.geometry())
                if g.isNull() or g.isEmpty():
                    continue
                g.transform(ct)
                wkbs.append(g.asWkb())
                if box is None:
                    box = g.boundingBox()
                else:
                    box.combineExtentWith(g.boundingBox())
            if not wkbs:
                raise QgsProcessingException(self.tr("В слое «{}» нет объектов. Выберите другой слой.").format(layer.name()))
            # объект (дорога, река) может лежать за границей области: считаем на расширенной сетке и обрезаем
            cell = grid["cell"]
            left = max(0, int(math.ceil((gt[0] - box.xMinimum()) / cell)))
            right = max(0, int(math.ceil((box.xMaximum() - (gt[0] + nx * cell)) / cell)))
            top = max(0, int(math.ceil((box.yMaximum() - gt[3]) / cell)))
            bottom = max(0, int(math.ceil((bounds[1] - box.yMinimum()) / cell)))
            if (nx + left + right) * (ny + top + bottom) > GRID_LIMIT:
                raise QgsProcessingException(self.tr(
                    "Слой «{}» лежит слишком далеко от области: расстояние до него не посчитать. "
                    "Увеличьте размер ячейки или выберите другой слой.").format(layer.name()))
            egt = (gt[0] - left * cell, cell, 0.0, gt[3] + top * cell, 0.0, -cell)
            hit = _rasterize(wkbs, nx + left + right, ny + top + bottom, egt, wkt, True)
            arr = _distance(hit, egt, wkt)[top:top + ny, left:left + nx]
            out.append((self.tr("Расстояние до «{}»").format(layer.name()), arr))
        return out

    # ------------------------------------------------------------------ расчёт одной карты

    def _map(self, title, xy, z, grid, opts, factors, fp_all, feedback, progress, floor):
        """Карта по точкам. Возвращает (массив ny × nx, запись для сводки)."""
        rec = {"title": title, "points": int(len(z)), "skipped": ""}
        method = opts["method"]
        if len(z) < MIN_POINTS:
            rec["skipped"] = self.tr("мало точек со значениями ({}), нужно не меньше {}").format(len(z), MIN_POINTS)
            return None, rec
        cols = []
        if method != "ok":
            fp = fp_all
            ok = np.all(np.isfinite(fp), axis=1)
            xy, z, fp = xy[ok], z[ok], fp[ok]
            cols = [j for j in range(fp.shape[1]) if np.std(fp[:, j]) > 0]
            if not cols:
                rec["skipped"] = self.tr("факторы не меняются на точках: регрессия невозможна")
                return None, rec
            fp = fp[:, cols]
            if len(z) <= 5 * (len(cols) + 1):
                rec["skipped"] = self.tr("для регрессии с {} факторами нужно больше {} точек, есть {}").format(
                    len(cols), 5 * (len(cols) + 1), len(z))
                return None, rec
        # совпадающие координаты — среднее значение
        uniq, inv = np.unique(np.round(xy, 6), axis=0, return_inverse=True)
        inv = np.asarray(inv).reshape(-1)
        if len(uniq) < len(z):
            cnt = np.bincount(inv)
            z = np.bincount(inv, weights=z) / cnt
            if method != "ok":
                fp = np.column_stack([np.bincount(inv, weights=fp[:, j]) / cnt for j in range(fp.shape[1])])
            xy = uniq
            feedback.pushWarning(self.tr("«{}»: точки с одинаковыми координатами усреднены ({} → {}).").format(
                title, len(inv), len(uniq)))
            if len(z) < MIN_POINTS:
                rec["skipped"] = self.tr("после усреднения совпавших точек их осталось {}, нужно не меньше {}"
                                         ).format(len(z), MIN_POINTS)
                return None, rec
        rec["points"] = int(len(z))
        z_in = z
        if opts["log"]:
            pos = z[z > 0]
            eps = pos.min() / 2.0 if len(pos) else 1.0   # не floor: тот — нижняя граница карты
            z = np.log(np.maximum(z, eps))
        mask = grid["mask"]
        rows, colsx = np.nonzero(mask)
        gx = grid["gt"][0] + (colsx + 0.5) * grid["cell"]
        gy = grid["gt"][3] - (rows + 0.5) * grid["cell"]
        valid = np.ones(len(gx), bool)
        fg = None
        if method != "ok":
            fg = np.column_stack([factors[j][1][rows, colsx] for j in cols])
            valid = np.all(np.isfinite(fg), axis=1)
            fg = fg[valid]
            if not valid.any():
                rec["skipped"] = self.tr("факторы не покрывают область расчёта")
                return None, rec
        # мало точек (не больше двух окон) — в расчёте все точки: переключение окна даёт ступеньки на карте
        k = len(z) - 1 if len(z) <= min(2 * opts["neighbors"], 64) else opts["neighbors"]
        k = int(max(3, k))
        rec["neighbors"] = k
        fixed = opts["fixed"]
        pred, vario = kriging.interpolate(xy, z, np.column_stack([gx[valid], gy[valid]]), method, opts["model"],
                                          fixed, k, fp if method != "ok" else None, fg,
                                          progress, feedback.isCanceled)
        if pred is None:
            return None, rec
        if vario.get("raised"):
            feedback.pushWarning(self.tr(
                "«{}»: наггет гауссовой модели поднят до 1 % порога — при меньшем кригинг неустойчив.").format(title))
        loo_pred = kriging.loo(xy, z, vario, method, k, fp if method != "ok" else None, feedback.isCanceled)
        if loo_pred is None:
            return None, rec
        if opts["log"]:
            pred, loo_pred = np.exp(pred), np.exp(loo_pred)
            z = z_in
        arr = np.full(mask.shape, np.nan)
        full = np.full(len(gx), np.nan)
        full[valid] = np.maximum(pred, floor)
        arr[rows, colsx] = full
        rec.update({"model": vario["model"], "nugget": vario["nugget"], "sill": vario["sill"],
                    "range": vario["range"], "cv": kriging.cv_stats(z, np.maximum(loo_pred, floor)),
                    "min": float(np.nanmin(arr)), "max": float(np.nanmax(arr)), "floor": float(floor)})
        return arr, rec

    # ------------------------------------------------------------------ основной ход

    def processAlgorithm(self, parameters, context, feedback):
        source = self.parameterAsSource(parameters, self.INPUT, context)
        if source is None:
            raise QgsProcessingException(self.invalidSourceError(parameters, self.INPUT))
        names = source.fields().names()
        comps = self._components(self.parameterAsString(parameters, self.COMPONENTS, context), names)
        only_gt1 = self.parameterAsBoolean(parameters, self.ONLY_GT1, context)
        kc_pdk = self.parameterAsEnum(parameters, self.KC_MODE, context) == 1
        scale = 4 if self.parameterAsEnum(parameters, self.SCALE, context) == 0 else 5
        method = self.METHODS[self.parameterAsEnum(parameters, self.METHOD, context)]
        out_dir = self.parameterAsString(parameters, self.OUT_DIR, context)
        if not out_dir:
            raise QgsProcessingException(self.tr("Не указана папка для результатов. Выберите её в окне или в параметре OUT_DIR."))
        crs = self._crs(parameters, context, source)
        warnings = []

        # компоненты, которые участвуют в расчёте
        active = []
        for c in comps:
            c["reason"] = ""
            if not c["use"]:
                c["reason"] = self.tr("отключён")
            elif not c["bg"] or c["bg"] <= 0:
                c["reason"] = self.tr("фон не задан или равен нулю")
                c["use"] = False
            if c["use"]:
                active.append(c)
        if not active:
            raise QgsProcessingException(self.tr(
                "Нет компонентов для расчёта: добавьте компонент и задайте фон (он не может быть нулём)."))
        new_names = ["zc", "zc_class", "miss"] + ["kc_" + c["field"] for c in active] + \
                    ["cp_" + c["field"] for c in active if c["pdk"]]
        clash = [n for n in new_names if n in names]
        if clash:
            raise QgsProcessingException(self.tr(
                "В слое точек уже есть поля {}: расчёт не будет их перезаписывать. "
                "Переименуйте их или выберите копию слоя.").format(", ".join("«{}»".format(n) for n in clash)))

        fields, rows = self._points(source, crs, context, feedback)
        if not rows:
            raise QgsProcessingException(self.tr("В слое нет точек с геометрией: карту строить не из чего. Выберите слой с точками опробования."))
        index = {n: i for i, n in enumerate(names)}

        # Kc, Zc и C/ПДК по точкам
        pts = []
        for x, y, attrs in rows:
            values = {c["field"]: attrs[index[c["field"]]] for c in comps}
            kc, zc, n, miss = core.point_kc_zc(values, active, only_gt1)
            cp = {c["field"]: core.ratio(values[c["field"]], c["pdk"]) for c in active if c["pdk"]}
            pts.append({"x": x, "y": y, "attrs": attrs, "kc": kc, "cp": cp, "zc": zc, "miss": miss,
                        "cls": None if zc is None else core.zc_class(zc, scale)})
        # статистика компонентов
        for c in comps:
            ps = [p for p in (core.parse(r[2][index[c["field"]]]) for r in rows) if p is not None]
            xs = [p[0] for p in ps]
            lod = sum(1 for p in ps if p[1])
            kcs = [p["kc"].get(c["field"]) for p in pts if p["kc"].get(c["field"]) is not None]
            lods = [p[0] for p in ps if p[1] and p[0] > 0]      # «<0» — опечатка, границу не снимает
            meas = [p[0] for p in ps if not p[1] and p[0] > 0]
            if lods and meas:   # измеренное ниже «<x» (другая лаборатория) — граница не выше факта
                lods.append(min(meas))
            c.update({"count": len(xs), "lod": lod, "lod_min": min(lods) if lods else None,
                      "min": min(xs) if xs else None, "max": max(xs) if xs else None,
                      "median": float(np.median(xs)) if xs else None, "kc_max": max(kcs) if kcs else None})

        # сетка и факторы
        grid = self._grid(parameters, context, rows, crs, feedback)
        factors = self._factor_arrays(parameters, context, grid, crs, feedback)
        if method != "ok" and not factors:
            raise QgsProcessingException(self.tr(
                "Для регрессионного кригинга и внешнего дрейфа нужен хотя бы один фактор: "
                "растр или слой объектов для расстояния. Добавьте фактор или выберите обычный кригинг."))
        fp_all = None
        if factors:
            px = np.array([p["x"] for p in pts])
            py = np.array([p["y"] for p in pts])
            col = np.clip(np.floor((px - grid["gt"][0]) / grid["cell"]).astype(int), 0, grid["nx"] - 1)
            row = np.clip(np.floor((grid["gt"][3] - py) / grid["cell"]).astype(int), 0, grid["ny"] - 1)
            fp_all = np.column_stack([f[1][row, col] for f in factors])

        want = self.parameterAsEnums(parameters, self.TARGETS, context)
        manual = (self.parameterAsDouble(parameters, self.NUGGET, context),
                  self.parameterAsDouble(parameters, self.SILL, context),
                  self.parameterAsDouble(parameters, self.RANGE, context))
        if manual[1] > 0 and manual[2] > 0 and manual[0] > manual[1]:
            raise QgsProcessingException(self.tr(
                "Наггет ({}) больше порога ({}). Порог — полная дисперсия (наггет + частичный порог): "
                "укажите наггет не больше порога.").format(fmt(manual[0]), fmt(manual[1])))
        opts = {"method": method, "model": self.MODELS[self.parameterAsEnum(parameters, self.MODEL, context)],
                "neighbors": self.parameterAsInt(parameters, self.NEIGHBORS, context),
                "log": self.parameterAsBoolean(parameters, self.LOG, context),
                "fixed": manual if manual[1] > 0 and manual[2] > 0 else None}

        todo = []   # (ключ, название, значения по точкам, нижняя граница карты)
        if 0 in want:
            todo.append(("zc", "Zc", [p["zc"] for p in pts], 1.0))   # Zc ≥ 1 по определению
        if 1 in want:
            for c in active:
                f = c["field"]
                if kc_pdk and not c["pdk"]:
                    todo.append(("kc_" + f, "{}, C/ПДК".format(c["label"]), None, 0.0))
                elif kc_pdk:   # ниже ПО не измеряли: карта не опускается под наименьший «<x» (или меньшее измеренное)
                    todo.append(("kc_" + f, "{}, C/ПДК".format(c["label"]), [p["cp"].get(f) for p in pts],
                                 c["lod_min"] / c["pdk"] if c["lod_min"] else 0.0))
                else:
                    todo.append(("kc_" + f, "{}, Kc".format(c["label"]), [p["kc"].get(f) for p in pts], 0.0))
        if not todo:
            raise QgsProcessingException(self.tr("Не выбрано, что интерполировать. Отметьте Zc или Kc по компонентам."))

        run = os.path.join(out_dir, "run_" + datetime.datetime.now().strftime("%Y%m%d_%H%M%S"))
        while os.path.exists(run):
            run += "_2"
        try:
            os.makedirs(run)
        except OSError as e:
            raise QgsProcessingException(self.tr(
                "Не удалось создать папку «{}»: {}. Выберите папку, в которую можно писать.").format(run, e))
        zc_arr, targets, iso = None, [], []
        for t, (key, title, vals, floor) in enumerate(todo):
            if feedback.isCanceled():
                shutil.rmtree(run, ignore_errors=True)   # остановили: неполный расчёт не оставляем
                return {}
            feedback.pushInfo(self.tr("Карта: {}").format(title))
            base, span = 100.0 * t / len(todo), 100.0 / len(todo)
            if vals is None:
                targets.append({"key": key, "title": title, "points": 0, "file": "",
                                "skipped": self.tr("не задана ПДК/ОДК")})
                continue
            idx = [i for i, v in enumerate(vals) if v is not None]
            xy = np.array([[pts[i]["x"], pts[i]["y"]] for i in idx]).reshape(-1, 2)
            z = np.array([vals[i] for i in idx], dtype=float)
            fp = fp_all[idx] if fp_all is not None else None
            arr, rec = self._map(title, xy, z, grid, opts, factors, fp, feedback,
                                 lambda fr, b=base, s=span: feedback.setProgress(b + fr * s), floor)
            if feedback.isCanceled():
                shutil.rmtree(run, ignore_errors=True)   # остановили: неполный расчёт не оставляем
                return {}
            rec["key"] = key
            rec["file"] = ""
            if arr is None:
                feedback.pushWarning(self.tr("Карта «{}» не построена: {}.").format(title, rec["skipped"]))
                warnings.append(self.tr("Карта «{}» не построена: {}.").format(title, rec["skipped"]))
            else:
                rec["file"] = (key if key == "zc" else "kc_" + re.sub(r"[^\w.-]", "_", key[3:])) + ".tif"
                if rec["file"].lower() in {t.get("file", "").lower() for t in targets}:
                    raise QgsProcessingException(self.tr(
                        "Поля «{}» и другого компонента дают одно имя файла «{}» (регистр и знаки не различаются). "
                        "Переименуйте одно из полей.").format(key[3:], rec["file"]))
                try:
                    _write_tif(os.path.join(run, rec["file"]), arr, grid["gt"], grid["wkt"])
                except OSError as e:
                    raise QgsProcessingException(self.tr(
                        "Не удалось записать «{}»: {}. Проверьте место на диске и права на папку.").format(
                            rec["file"], e))
                if key == "zc":
                    zc_arr = arr
                else:
                    rec["contours"] = rec["file"][:-4] + "_iso"
                    rec["levels"] = core.contour_levels(rec["min"], rec["max"])
                    iso.append((rec["contours"], arr, rec["levels"]))
            targets.append(rec)

        if feedback.isCanceled():
            shutil.rmtree(run, ignore_errors=True)
            return {}
        try:
            classes = self._write_gpkg(run, grid, fields, pts, active, zc_arr, scale, crs, iso)
        except OSError as e:
            raise QgsProcessingException(self.tr(
                "Не удалось записать result.gpkg: {}. Проверьте место на диске и права на папку.").format(e))
        feedback.setProgress(100)

        summary = {
            "version": 1, "created": datetime.datetime.now().strftime("%d.%m.%Y %H:%M"),
            "run": os.path.basename(run), "crs": crs.authid() or crs.description(),
            "cell": grid["cell"], "cells": grid["count"], "area_ha": grid["count"] * grid["cell"] ** 2 / 1e4,
            "points": len(pts), "kc_mode": "pdk" if kc_pdk else "bg", "only_gt1": only_gt1, "scale": scale,
            "method": method, "model": opts["model"], "log": opts["log"], "neighbors": opts["neighbors"],
            "variogram": "manual" if opts["fixed"] else "auto", "factors": [f[0] for f in factors],
            "components": [{k: c[k] for k in ("field", "label", "pdk", "bg", "use", "reason", "count", "lod", "lod_min", "min",
                                              "max", "median", "kc_max")} for c in comps],
            "targets": targets, "classes": classes, "warnings": warnings,
        }
        try:
            with open(os.path.join(run, "summary.json"), "w", encoding="utf-8") as fh:
                json.dump(summary, fh, ensure_ascii=False, indent=1)
            with open(os.path.join(run, "summary.csv"), "w", encoding="utf-8-sig") as fh:
                fh.write(core.summary_csv(summary))
            with open(os.path.join(run, "metodika.txt"), "w", encoding="utf-8") as fh:
                fh.write(core.methodology_text(summary))
        except OSError as e:
            raise QgsProcessingException(self.tr(
                "Не удалось записать сводку: {}. Проверьте место на диске и права на папку.").format(e))
        return {self.RUN_DIR: run, self.SUMMARY: os.path.join(run, "summary.json")}

    # ------------------------------------------------------------------ GeoPackage

    def _write_gpkg(self, run, grid, fields, pts, active, zc_arr, scale, crs, iso):
        """result.gpkg: точки, классы Zc и изолинии. Возвращает строки таблицы классов для сводки."""
        breaks, names = core.SCALES[scale]
        srs = _srs(grid["wkt"])
        ds = ogr.GetDriverByName("GPKG").CreateDataSource(os.path.join(run, "result.gpkg"))
        if ds is None:
            raise OSError(gdal.GetLastErrorMsg())
        layer = ds.CreateLayer("points", srs, ogr.wkbPoint)
        copied = []
        for i, f in enumerate(fields):
            if f.name().lower() == "fid":
                continue
            layer.CreateField(ogr.FieldDefn(f.name(), _field_type(f)))
            copied.append((i, f))
        extra = [("kc_" + c["field"], ogr.OFTReal) for c in active] + \
                [("cp_" + c["field"], ogr.OFTReal) for c in active if c["pdk"]] + \
                [("zc", ogr.OFTReal), ("zc_class", ogr.OFTString), ("miss", ogr.OFTInteger)]
        for n, t in extra:
            layer.CreateField(ogr.FieldDefn(n, t))
        layer.StartTransaction()
        for p in pts:
            feat = ogr.Feature(layer.GetLayerDefn())
            for i, f in copied:
                v = _plain(p["attrs"][i])
                if v is None:
                    continue
                t = _field_type(f)
                feat.SetField(f.name(), int(v) if t in (ogr.OFTInteger, ogr.OFTInteger64) else
                              float(v) if t == ogr.OFTReal else str(v))
            for c in active:
                v = p["kc"].get(c["field"])
                if v is not None:
                    feat.SetField("kc_" + c["field"], float(v))
                v = p["cp"].get(c["field"])
                if v is not None:
                    feat.SetField("cp_" + c["field"], float(v))
            if p["zc"] is not None:
                feat.SetField("zc", float(p["zc"]))
                feat.SetField("zc_class", names[p["cls"]])
            feat.SetField("miss", int(p["miss"]))
            geom = ogr.Geometry(ogr.wkbPoint)
            geom.AddPoint_2D(p["x"], p["y"])
            feat.SetGeometry(geom)
            layer.CreateFeature(feat)
        layer.CommitTransaction()

        classes = []
        if zc_arr is not None:
            valid = np.isfinite(zc_arr)
            # классы — по значению float32, как в zc.tif и в раскраске слоя: одна граница везде
            z = np.where(valid, zc_arr, 0.0).astype("float32").astype("float64")
            cls = (z >= breaks[0]).astype("uint8")
            for b in breaks[1:]:
                cls += (z > b).astype("uint8")
            cls[~valid] = 255
            ras = _mem_raster(grid["nx"], grid["ny"], grid["gt"], grid["wkt"])
            band = ras.GetRasterBand(1)
            band.SetNoDataValue(255)
            band.WriteArray(cls)
            poly = ds.CreateLayer("zc_classes", srs, ogr.wkbPolygon)
            poly.CreateField(ogr.FieldDefn("class", ogr.OFTInteger))
            poly.CreateField(ogr.FieldDefn("name", ogr.OFTString))
            poly.CreateField(ogr.FieldDefn("area_ha", ogr.OFTReal))
            gdal.Polygonize(band, band.GetMaskBand(), poly, 0, [])
            poly.ResetReading()
            for feat in list(poly):
                feat.SetField("name", names[feat.GetField("class")])
                feat.SetField("area_ha", feat.GetGeometryRef().GetArea() / 1e4)
                poly.SetFeature(feat)
            _contours(ds, srs, grid, zc_arr, "zc_contours", breaks, "zc")
            counts = np.bincount(cls[valid], minlength=len(names))
            # точки по классам — только в ячейках, где у карты Zc есть значение
            px = np.array([p["x"] for p in pts])
            py = np.array([p["y"] for p in pts])
            col = np.floor((px - grid["gt"][0]) / grid["cell"]).astype(int)
            row = np.floor((grid["gt"][3] - py) / grid["cell"]).astype(int)
            ok = (col >= 0) & (col < grid["nx"]) & (row >= 0) & (row < grid["ny"])
            inside = np.zeros(len(pts), bool)
            inside[ok] = np.isfinite(zc_arr[row[ok], col[ok]])
            cell_ha = grid["cell"] ** 2 / 1e4
            total = counts.sum() or 1
            for i, n in enumerate(names):
                classes.append({"index": i, "name": n, "range": core.class_range(i, scale),
                                "cells": int(counts[i]), "area_ha": float(counts[i] * cell_ha),
                                "share": float(100.0 * counts[i] / total),
                                "points": sum(1 for p, a in zip(pts, inside) if a and p["cls"] == i)})
        for table, arr, levels in iso:   # изолинии карт компонентов
            _contours(ds, srs, grid, arr, table, levels)
        layer = poly = None   # слои закрываются раньше набора данных
        ds = None
        return classes

import json
import math
import os

from qgis.core import (
    Qgis,
    QgsApplication,
    QgsCategorizedSymbolRenderer,
    QgsColorRampShader,
    QgsCoordinateTransform,
    QgsFillSymbol,
    QgsGradientColorRamp,
    QgsGraduatedSymbolRenderer,
    QgsLineSymbol,
    QgsMarkerSymbol,
    QgsPalLayerSettings,
    QgsProcessingAlgRunnerTask,
    QgsProcessingContext,
    QgsProcessingFeedback,
    QgsProject,
    QgsRasterLayer,
    QgsRasterShader,
    QgsRendererCategory,
    QgsRendererRange,
    QgsSingleBandPseudoColorRenderer,
    QgsTextFormat,
    QgsVectorLayer,
    QgsVectorLayerSimpleLabeling,
)
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QUrl, pyqtSignal
from qgis.PyQt.QtGui import QColor, QDesktopServices, QIcon
from qgis.PyQt.QtWidgets import QPushButton

from . import altan_toolbar, core

try:  # Qt6 / QGIS 4: QAction живёт в QtGui
    from qgis.PyQt.QtGui import QAction
except ImportError:  # Qt5 / QGIS 3
    from qgis.PyQt.QtWidgets import QAction

PLUGIN_DIR = os.path.dirname(__file__)
ALGORITHM = "soilpollution:map"
TITLE = "Карта загрязнения почв"
# зелёный, жёлтый, оранжевый, (красный), тёмно-красный
CLASS_COLORS = {4: ("#4caf50", "#ffeb3b", "#ff9800", "#7f0000"),
                5: ("#4caf50", "#ffeb3b", "#ff9800", "#e53935", "#7f0000")}


class _Feedback(QgsProcessingFeedback):
    """Собирает ошибки и предупреждения алгоритма и передаёт окну строки хода."""

    message = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self.warnings = []
        self.errors = []

    def pushInfo(self, info):
        self.message.emit(info)
        super().pushInfo(info)

    def pushWarning(self, text):
        self.warnings.append(text)
        super().pushWarning(text)

    def reportError(self, text, fatalError=False):
        self.errors.append(text)
        super().reportError(text, fatalError)


# ---------------------------------------------------------------- стили слоёв

def _categorized(layer, field, labels, colors, make):
    cats = [QgsRendererCategory(value, make(color), label) for (value, label), color in zip(labels, colors)]
    layer.setRenderer(QgsCategorizedSymbolRenderer(field, cats))


def style_classes(layer, scale):
    names = core.SCALES[scale][1]
    labels = [(i, "{} (Zc {})".format(n, core.class_range(i, scale))) for i, n in enumerate(names)]

    def make(color):
        symbol = QgsFillSymbol.createSimple({"color": color, "outline_style": "no"})
        symbol.setOpacity(0.65)
        return symbol

    _categorized(layer, "class", labels, CLASS_COLORS[scale], make)


def style_points(layer, scale):
    names = core.SCALES[scale][1]
    colors = list(CLASS_COLORS[scale]) + ["#9e9e9e"]
    labels = [(n, n) for n in names] + [("", "нет значения")]
    _categorized(layer, "zc_class", labels, colors, lambda color: QgsMarkerSymbol.createSimple(
        {"name": "circle", "color": color, "size": "3", "outline_color": "#333333", "outline_width": "0.3"}))


def style_contours(layer, field="zc", prefix="Zc = "):
    layer.renderer().setSymbol(QgsLineSymbol.createSimple({"color": "#5d4037", "width": "0.5"}))
    settings = QgsPalLayerSettings()
    settings.fieldName = "'{}' || replace(to_string(\"{}\"), '.', ',')".format(prefix, field)
    settings.isExpression = True
    settings.placement = Qgis.LabelPlacement.Line
    text = QgsTextFormat()
    text.setSize(8)
    text.setColor(QColor("#5d4037"))
    settings.setFormat(text)
    layer.setLabeling(QgsVectorLayerSimpleLabeling(settings))
    layer.setLabelsEnabled(True)


def _pseudocolor(layer, items, discrete):
    ramp = QgsColorRampShader()
    ramp.setColorRampType(Qgis.ShaderInterpolationMethod.Discrete if discrete
                          else Qgis.ShaderInterpolationMethod.Linear)
    ramp.setColorRampItemList([QgsColorRampShader.ColorRampItem(v, QColor(c), label) for v, c, label in items])
    shader = QgsRasterShader()
    shader.setRasterShaderFunction(ramp)
    layer.setRenderer(QgsSingleBandPseudoColorRenderer(layer.dataProvider(), 1, shader))


def style_zc_raster(layer, scale):
    breaks, names = core.SCALES[scale]
    # дискретная шкала QGIS: цвет действует до значения включительно; ровно 16 — уже «умеренно опасная»
    items = [(math.nextafter(b, 0.0) if i == 0 else b, CLASS_COLORS[scale][i], names[i]) for i, b in enumerate(breaks)]
    items.append((float("inf"), CLASS_COLORS[scale][-1], names[-1]))
    _pseudocolor(layer, items, True)


def _kc_items(lo, hi):
    """Градиент с переломом на 1 (норма): ниже — зелёный, выше — к красному."""
    green, yellow, red = "#4caf50", "#ffeb3b", "#b71c1c"
    if lo >= 1:
        return [(lo, yellow, ""), (max(hi, lo + 1e-6), red, "")]
    if hi <= 1:
        return [(lo, green, ""), (max(hi, lo + 1e-6), yellow, "")]
    return [(lo, green, ""), (1.0, yellow, "1"), (hi, red, "")]


def style_kc_raster(layer, lo, hi):
    _pseudocolor(layer, _kc_items(lo, hi), False)


def style_points_kc(layer, field, raw, lo, hi, classes=5):
    """Точки без Zc — по значению компонента той же шкалой, что и его карта, с подписью измеренного значения."""
    items = _kc_items(lo, hi)
    a, b = items[0][0], items[-1][0]
    ramp = QgsGradientColorRamp.create({"color1": items[0][1], "color2": items[-1][1], "stops": ":".join(
        "{};{}".format((v - a) / (b - a), QColor(c).name()) for v, c, _ in items[1:-1])})
    if b - a < 1e-5:   # одно значение на всей карте — один класс
        edges = [a, b]
    else:              # равные интервалы; 1 (норма) — всегда граница
        edges = [a + (b - a) * i / classes for i in range(classes + 1)]
        if a < 1 < b:
            edges = sorted([e for e in edges if abs(e - 1.0) > 1e-9] + [1.0])
    ranges = []
    n = len(edges) - 1
    for i in range(n):
        x0, x1 = edges[i], edges[i + 1]
        t = 0.5 if b - a < 1e-5 else ((x0 + x1) / 2 - a) / (b - a)
        symbol = QgsMarkerSymbol.createSimple({"name": "circle", "size": "3", "outline_color": "#333333",
                                               "outline_width": "0.6", "color": ramp.color(t).name()})
        ranges.append(QgsRendererRange(-1e300 if i == 0 else x0, 1e300 if i == n - 1 else x1, symbol,
                                       "{:.2f} – {:.2f}".format(x0, x1)))
    layer.setRenderer(QgsGraduatedSymbolRenderer(field, ranges))
    settings = QgsPalLayerSettings()
    settings.fieldName = raw
    settings.placement = Qgis.LabelPlacement.AroundPoint
    text = QgsTextFormat()
    text.setSize(8)
    buffer = text.buffer()
    buffer.setEnabled(True)
    buffer.setSize(0.8)
    settings.setFormat(text)
    layer.setLabeling(QgsVectorLayerSimpleLabeling(settings))
    layer.setLabelsEnabled(True)


class SoilPollutionPlugin:
    def __init__(self, iface):
        self.iface = iface
        self.action = None
        self.provider = None
        self.dialog = None
        self._running = None  # (задача, контекст, feedback, параметры) — пока идёт расчёт

    def initProcessing(self):
        # QGIS вызывает initProcessing() сам и ещё раз из initGui(): второй провайдер не нужен
        if self.provider is not None:
            return
        from .processing.provider import SoilPollutionProvider

        provider = SoilPollutionProvider()
        if QgsApplication.processingRegistry().addProvider(provider):
            self.provider = provider

    def initGui(self):
        self.initProcessing()
        self.action = QAction(QIcon(os.path.join(PLUGIN_DIR, "icon.svg")), TITLE, self.iface.mainWindow())
        self.action.setToolTip("Карта суммарного загрязнения почв (Zc) и загрязнения по компонентам (Kc) "
                               "по точкам опробования: кригинг, классы, изолинии")
        self.action.triggered.connect(self.run)
        altan_toolbar.add_action(self.iface, self.action)
        altan_toolbar.add_to_menu(self.iface, self.action)

    def unload(self):
        if self._running is not None:
            self._running[0].cancel()
            self._running = None
        if self.dialog is not None:
            self.dialog.cleanup()
            self.iface.removeDockWidget(self.dialog)
            sip.delete(self.dialog)
            self.dialog = None
        if self.action:
            altan_toolbar.remove_from_menu(self.iface, self.action)
            altan_toolbar.remove_action(self.iface, self.action)
            self.action.deleteLater()
            self.action = None
        if self.provider:
            QgsApplication.processingRegistry().removeProvider(self.provider)
            self.provider = None

    # ---------------------------------------------------------------- окно и расчёт

    def message(self, text, level=Qgis.MessageLevel.Info, duration=6):
        self.iface.messageBar().pushMessage(TITLE, text, level, duration)

    def run(self):
        if self.dialog is None:
            from qgis.PyQt.QtCore import Qt

            from .dialog import SoilDialog

            self.dialog = SoilDialog(self.iface, self.start, self.stop)
            self.iface.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.dialog)
        self.dialog.show()
        self.dialog.raise_()

    def start(self, params):
        if self._running is not None:
            self.message("Расчёт ещё идёт: ход виден внизу окна модуля.")
            return
        algorithm = QgsApplication.processingRegistry().createAlgorithmById(ALGORITHM)
        context = QgsProcessingContext()
        context.setProject(QgsProject.instance())
        feedback = _Feedback()
        task = QgsProcessingAlgRunnerTask(algorithm, params, context, feedback)
        task.setDescription(TITLE)
        self._running = (task, context, feedback, params)
        task.executed.connect(self.finished)
        if self.dialog is not None:
            feedback.progressChanged.connect(self.dialog.set_progress)
            feedback.message.connect(self.dialog.set_status)
            self.dialog.set_running(True)
        QgsApplication.taskManager().addTask(task)

    def stop(self):
        if self._running is not None:
            self._running[2].cancel()
            self._running[0].cancel()
            if self.dialog is not None:
                self.dialog.set_status("Останавливаю расчёт…")

    def finished(self, ok, results):
        running, self._running = self._running, None
        if running is None:
            return
        task, context, feedback, params = running
        if self.dialog is not None:
            self.dialog.set_running(False)
        if feedback.isCanceled() and not (results or {}).get("RUN_DIR"):
            self.message("Расчёт остановлен.", Qgis.MessageLevel.Warning)
            if self.dialog is not None:
                self.dialog.set_status("Расчёт остановлен.")
            return
        if not ok and not (results or {}).get("RUN_DIR"):   # отмена после конца расчёта шлёт ok = False с результатом
            text = feedback.errors[-1] if feedback.errors else "Не удалось построить карту."
            self.message(text, Qgis.MessageLevel.Critical, 0)
            if self.dialog is not None:
                self.dialog.set_status(text)
            return
        run_dir = results["RUN_DIR"]
        with open(os.path.join(run_dir, "summary.json"), encoding="utf-8") as fh:
            summary = json.load(fh)
        group = self.add_layers(run_dir, summary)
        built = sum(1 for t in summary["targets"] if t["file"])
        text = ("Остановить не успели: расчёт уже завершён, карты добавлены. " if feedback.isCanceled() else "") + \
            "Готово: карт построено {} из {}, точек {}, ячеек {}.".format(
            built, len(summary["targets"]), summary["points"], summary["cells"])
        skipped = [t for t in summary["targets"] if t["skipped"]]
        if self.dialog is not None:
            self.dialog.set_status(text)
            self.dialog.show_results(summary, run_dir)
        widget = self.iface.messageBar().createMessage(TITLE, text + " Папка «{}».".format(summary["run"]))
        button = QPushButton("Открыть папку")
        button.clicked.connect(lambda _=False, p=run_dir: QDesktopServices.openUrl(QUrl.fromLocalFile(p)))
        widget.layout().addWidget(button)
        self.iface.messageBar().pushWidget(widget, Qgis.MessageLevel.Success, 0)
        if skipped or feedback.warnings:
            self.message(" ".join(["Карта «{}» не построена: {}.".format(t["title"], t["skipped"])
                                   for t in skipped] + feedback.warnings), Qgis.MessageLevel.Warning, 0)
        return group

    # ---------------------------------------------------------------- слои

    def add_layers(self, run_dir, summary):
        """Группа «Загрязнение почв: дд.мм.гггг чч:мм» со слоями расчёта (в главном потоке)."""
        project = QgsProject.instance()
        scale = summary["scale"]
        gpkg = os.path.join(run_dir, "result.gpkg")
        root = project.layerTreeRoot()
        group = root.insertGroup(0, "Загрязнение почв: " + summary["created"])

        def add(layer, parent, name):
            layer.setName(name)
            project.addMapLayer(layer, False)
            parent.addLayer(layer)
            return layer

        def vector(table):
            layer = QgsVectorLayer("{}|layername={}".format(gpkg, table), table, "ogr")
            return layer if layer.isValid() else None

        built = [t for t in summary["targets"] if t["file"]]
        has_zc = any(t["key"] == "zc" for t in built)
        points = vector("points")
        if points is not None:
            if has_zc or not built:
                style_points(points, scale)
                add(points, group, "Точки: Zc и Kc")
            else:   # только карты компонентов: Zc-классы точкам ни к чему
                first = built[0]
                prefix = "cp_" if summary.get("kc_mode") == "pdk" else "kc_"
                style_points_kc(points, prefix + first["key"][3:], first["key"][3:], first["min"], first["max"])
                add(points, group, "Точки: " + first["title"])
        contours = vector("zc_contours")
        if contours is not None:
            style_contours(contours)
            add(contours, group, "Zc: изолинии")
        classes = vector("zc_classes")
        if classes is not None:
            style_classes(classes, scale)
            add(classes, group, "Zc: классы")
        zc_layer = None
        subgroup = None
        for t in summary["targets"]:
            if not t["file"]:
                continue
            layer = QgsRasterLayer(os.path.join(run_dir, t["file"]), t["title"])
            if not layer.isValid():
                continue
            if t["key"] == "zc":
                style_zc_raster(layer, scale)
                zc_layer = add(layer, group, "Zc: карта")
            else:
                if subgroup is None:
                    subgroup = group.addGroup("Компоненты")
                iso = vector(t["contours"]) if t.get("contours") else None
                if iso is not None:
                    style_contours(iso, "value", "")
                    add(iso, subgroup, t["title"] + ": изолинии")
                style_kc_raster(layer, t["min"], t["max"])
                add(layer, subgroup, t["title"])
        if subgroup is not None:
            if zc_layer is not None:
                subgroup.setItemVisibilityChecked(False)
                subgroup.setExpanded(False)
            else:   # без Zc карты компонентов — главный результат: видна первая (с её изолиниями)
                first = built[0]["title"]
                for node in subgroup.findLayers():
                    node.setItemVisibilityChecked(node.name() in (first, first + ": изолинии"))
        rasters = [n.layer() for n in subgroup.findLayers()
                   if isinstance(n.layer(), QgsRasterLayer)] if subgroup is not None else []
        base = zc_layer or (rasters[0] if rasters else points)
        if base is not None:
            canvas = self.iface.mapCanvas()
            extent = QgsCoordinateTransform(base.crs(), canvas.mapSettings().destinationCrs(),
                                            project).transformBoundingBox(base.extent())
            extent.scale(1.05)
            canvas.setExtent(extent)
            canvas.refresh()
        return group

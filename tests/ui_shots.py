"""Окна модуля для scripts/ui_snap.py из навыка qgis-plugin: панель в состояниях «со слоем», «пустая»,
«кригинг», «результаты», «методика»."""
import json
import os
import random
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_ROOT = os.path.dirname(HERE)
sys.path.insert(0, PLUGIN_ROOT)

from qgis.core import (  # noqa: E402
    QgsCoordinateReferenceSystem,
    QgsFeature,
    QgsGeometry,
    QgsPointXY,
    QgsProject,
    QgsRasterLayer,
    QgsVectorLayer,
)
from qgis.gui import QgsMapCanvas, QgsMessageBar  # noqa: E402
from qgis.PyQt.QtWidgets import QMainWindow  # noqa: E402

CRS = "EPSG:32637"


class Iface:
    """Минимальный iface: окно модуля берёт у него главное окно и панель сообщений."""

    def __init__(self):
        self.window = QMainWindow()
        self.canvas = QgsMapCanvas(self.window)
        self.canvas.setDestinationCrs(QgsCoordinateReferenceSystem(CRS))
        self.bar = QgsMessageBar(self.window)

    def mainWindow(self):
        return self.window

    def mapCanvas(self):
        return self.canvas

    def messageBar(self):
        return self.bar


def _layers():
    """Слой точек опробования в проекте (200 точек, 3 × 3 км) и два слоя для факторов."""
    project = QgsProject.instance()
    project.clear()
    rnd = random.Random(7)
    layer = QgsVectorLayer("Point?crs={}&field=id:integer&field=Pb:string(50)&field=Cd:double&field=Zn:double"
                           .format(CRS), "Пробы почв", "memory")
    feats = []
    for i in range(200):
        u, v = rnd.random(), rnd.random()
        f = QgsFeature(layer.fields())
        f.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(580000 + 3000 * u, 4815000 + 3000 * v)))
        f.setAttributes([i, "{:.1f}".format(10 + 900 * u * u), round(0.2 + 8 * v, 3), round(50 + 300 * u * v, 1)])
        feats.append(f)
    layer.dataProvider().addFeatures(feats)
    project.addMapLayer(layer)
    _layers.keep = layer


def _dialog(with_layer=True, tab=0):
    from soil_pollution.dialog import SoilDialog
    project = QgsProject.instance()
    project.clear()
    if with_layer:
        _layers()
    dialog = SoilDialog(Iface(), lambda p: None, lambda: None)
    dialog.setParent(None)
    dialog.setFloating(True)
    dialog.resize(520, 720)
    dialog.tabs.setCurrentIndex(tab)
    return dialog


def _results(tab):
    dialog = _dialog(True, tab)
    with open(os.path.join(HERE, "data", "summary_example.json"), encoding="utf-8") as fh:
        dialog.show_results(json.load(fh), HERE)
    dialog.tabs.setCurrentIndex(tab)
    return dialog


def windows():
    wins = [("панель_со_слоем", lambda: _dialog(True)), ("панель_пустая", lambda: _dialog(False)),
            ("панель_кригинг", lambda: _dialog(True, 1))]
    wins += [("панель_результаты", lambda: _results(2)), ("панель_методика", lambda: _results(3))]
    return wins

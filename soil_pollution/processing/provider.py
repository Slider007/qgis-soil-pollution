import os

from qgis.core import QgsProcessingProvider
from qgis.PyQt.QtGui import QIcon

from .algorithm import SoilMapAlgorithm

PLUGIN_DIR = os.path.dirname(os.path.dirname(__file__))


class SoilPollutionProvider(QgsProcessingProvider):
    def id(self):
        return "soilpollution"

    def name(self):
        return "Карта загрязнения почв"

    def icon(self):
        return QIcon(os.path.join(PLUGIN_DIR, "icon.svg"))

    def loadAlgorithms(self):
        self.addAlgorithm(SoilMapAlgorithm())

def classFactory(iface):
    from .plugin import SoilPollutionPlugin
    return SoilPollutionPlugin(iface)

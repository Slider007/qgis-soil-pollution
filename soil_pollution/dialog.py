"""Окно модуля: панель справа от карты. Собирает параметры алгоритма soilpollution:map."""
import json
import os

from qgis.core import (
    Qgis,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsFeature,
    QgsFeatureRequest,
    QgsField,
    QgsProcessingFeatureSourceDefinition,
    QgsGeometry,
    QgsProject,
    QgsRasterLayer,
    QgsVectorFileWriter,
    QgsVectorLayer,
)
from qgis.gui import (
    QgsDoubleSpinBox,
    QgsFileWidget,
    QgsMapLayerComboBox,
    QgsMapToolEmitPoint,
    QgsProjectionSelectionWidget,
    QgsRubberBand,
    QgsSpinBox,
)
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QMetaType, QSize, Qt, QUrl
from qgis.PyQt.QtGui import QColor, QDesktopServices
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDockWidget,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from . import core

TITLE = "Карта загрязнения почв"
KC_MODES = ("Kc = C / фон", "C / ПДК (кратность ПДК)")
SCALE_NAMES = ("4 класса (СП 502, СанПиН)", "5 классов (МУ 2.1.7.730-99, не из действующих норм)")
MODEL_KEYS = ("auto", "sph", "exp", "gau")
METHOD_KEYS = ("ok", "rk", "ked")
COLUMNS = ("Поле", "Подпись", "ПДК/ОДК", "Фон", "Исп.")


def _layer_filter(name):
    return Qgis.LayerFilters(getattr(Qgis.LayerFilter, name))


class WrapLabel(QLabel):
    """Подпись с переносом: при сжатии окна высота пересчитывается, соседи не наезжают."""

    def __init__(self, text=""):
        super().__init__(text)
        self.setWordWrap(True)
        policy = self.sizePolicy()
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)

    def minimumSizeHint(self):
        hint = super().minimumSizeHint()
        return QSize(hint.width(), self.heightForWidth(self.width()) if self.width() > 0 else hint.height())


def _combo(items=()):
    """Список, который сжимается вместе с окном (иначе длинный пункт растягивает всю панель)."""
    combo = QComboBox()
    combo.addItems(items)
    combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    combo.setMinimumContentsLength(8)
    return combo


def _form(widget_rows):
    form = QFormLayout()
    for text, widget in widget_rows:
        label = QLabel(text)
        label.setBuddy(widget)
        form.addRow(label, widget)
    return form


class SoilDialog(QDockWidget):
    def __init__(self, iface, start_callback, stop_callback):
        super().__init__(TITLE, iface.mainWindow())
        self.iface = iface
        self.start_callback = start_callback
        self.stop_callback = stop_callback
        self.running = False
        self._filling = False
        self.summary = None
        self.run_dir = None
        self._band = None
        self._tool = None
        self._previous_tool = None
        self.setObjectName("SoilPollutionDock")
        self.setWindowTitle(TITLE)

        body = QWidget()
        self.setWidget(body)
        outer = QVBoxLayout(body)
        title = QLabel("<b>Карта суммарного загрязнения и загрязнения по компонентам</b>")
        title.setWordWrap(True)
        subtitle = WrapLabel("Kc = C / норма · Zc = ΣKc − (n−1) · кригинг / регрессионный кригинг / внешний дрейф")
        outer.addWidget(title)
        outer.addWidget(subtitle)
        self.tabs = QTabWidget()
        self.tabs.setUsesScrollButtons(False)   # четыре вкладки целиком: без стрелок прокрутки
        outer.addWidget(self.tabs, 1)
        self.tabs.addTab(self._data_tab(), "Данные")
        self.tabs.addTab(self._kriging_tab(), "Кригинг")
        self.tabs.addTab(self._results_tab(), "Результаты")
        self.tabs.addTab(self._method_tab(), "Методика")

        self.status = WrapLabel("")
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setVisible(False)
        self.run_button = QPushButton("Рассчитать карту")
        self.run_button.setDefault(True)
        self.close_button = QPushButton("Закрыть")
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(self.run_button)
        buttons.addWidget(self.close_button)
        outer.addWidget(self.status)
        outer.addWidget(self.progress)
        outer.addLayout(buttons)

        self.run_button.clicked.connect(self._run_clicked)
        self.close_button.clicked.connect(self.close)
        self.layer.layerChanged.connect(self.on_layer_changed)
        self.crs.crsChanged.connect(self.update_cell)
        self.on_layer_changed()

    # ------------------------------------------------------------------ вкладка «Данные»

    def _data_tab(self):
        page = QWidget()
        lay = QVBoxLayout(page)

        box = QGroupBox("Слой точек")
        vbox = QVBoxLayout(box)
        row = QHBoxLayout()
        self.layer = QgsMapLayerComboBox()
        self.layer.setFilters(_layer_filter("PointLayer"))
        self.refresh_button = QPushButton("Обновить")
        self.refresh_button.setToolTip("Перечитать слой: поля, число объектов и фон по медиане")
        self.refresh_button.clicked.connect(self.on_layer_changed)
        row.addWidget(self.layer, 1)
        row.addWidget(self.refresh_button)
        vbox.addLayout(row)
        self.info = WrapLabel("")
        vbox.addWidget(self.info)
        lay.addWidget(box)

        box = QGroupBox("Компоненты")
        vbox = QVBoxLayout(box)
        self.kc_mode = _combo(KC_MODES)
        self.kc_mode.setToolTip("Влияет только на карты компонентов; Zc всегда считается от фона")
        self.only_gt1 = QCheckBox("Включать в Zc только Kc > 1")
        self.only_gt1.setChecked(True)
        self.form = _combo(core.FORMS)
        self.group = _combo([name for _key, name in core.GROUPS])
        self.group.setCurrentIndex(1)
        vbox.addLayout(_form([("&Нормирование:", self.kc_mode), ("&Форма:", self.form),
                              ("&Группа почв:", self.group)]))
        vbox.addWidget(self.only_gt1)
        row = QHBoxLayout()
        self.autofill = QCheckBox("Автозаполнять ПДК/фон")
        self.autofill.setChecked(True)
        self.fill_button = QPushButton("Заполнить")
        self.fill_button.setToolTip("Добавить компоненты по именам полей (Pb, Cd, Zn…): ПДК/ОДК из СанПиН "
                                    "табл. 4.1, фон — медиана по точкам")
        row.addWidget(self.autofill, 1)
        row.addWidget(self.fill_button)
        vbox.addLayout(row)
        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setMinimumHeight(150)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        vbox.addWidget(self.table)
        row = QHBoxLayout()
        self.add_button = QPushButton("Добавить компонент")
        self.remove_button = QPushButton("Удалить выбранные")
        row.addWidget(self.add_button)
        row.addWidget(self.remove_button)
        row.addStretch(1)
        vbox.addLayout(row)
        self.count_label = WrapLabel("")
        vbox.addWidget(self.count_label)
        lay.addWidget(box)
        self.fill_button.clicked.connect(self.fill_components)
        self.add_button.clicked.connect(lambda: self.add_row())
        self.remove_button.clicked.connect(self.remove_selected)
        self.table.itemChanged.connect(self.update_count)
        self.form.currentIndexChanged.connect(self.renorm)
        self.group.currentIndexChanged.connect(self.renorm)

        box = QGroupBox("Область")
        vbox = QVBoxLayout(box)
        self.area_points = QRadioButton("Охват точек с отступом")
        self.area_points.setChecked(True)
        self.margin = QgsDoubleSpinBox()
        self.margin.setRange(0, 100)
        self.margin.setValue(5)
        self.margin.setSuffix(" %")
        row = QHBoxLayout()
        row.addWidget(self.area_points, 1)
        row.addWidget(self.margin)
        vbox.addLayout(row)
        self.area_layer_radio = QRadioButton("Полигон из слоя")
        self.area_layer = QgsMapLayerComboBox()
        self.area_layer.setFilters(_layer_filter("PolygonLayer"))
        self.area_selected = QCheckBox("Только выбранные")
        row = QHBoxLayout()
        row.addWidget(self.area_layer_radio)
        row.addWidget(self.area_layer, 1)
        vbox.addLayout(row)
        vbox.addWidget(self.area_selected)
        row = QHBoxLayout()
        self.draw_button = QPushButton("Нарисовать полигон")
        self.draw_button.setToolTip("Левая кнопка мыши — вершины, правая — закончить. Полигон станет слоем "
                                    "«Область анализа (нарисована)»")
        row.addWidget(self.draw_button)
        row.addStretch(1)
        vbox.addLayout(row)
        self.draw_button.clicked.connect(self.start_drawing)
        lay.addWidget(box)
        for radio in (self.area_points, self.area_layer_radio):
            radio.toggled.connect(self.update_area)
        self.update_area()

        box = QGroupBox("Расчёт")
        vbox = QVBoxLayout(box)
        self.crs = QgsProjectionSelectionWidget()
        self.crs_note = WrapLabel("")
        self.cell = QgsDoubleSpinBox()
        self.cell.setRange(0, 100000)
        self.cell.setDecimals(1)
        self.cell.setSuffix(" м")
        self.cell.setSpecialValueText("подобрать автоматически")
        self.scale = _combo(SCALE_NAMES)
        self.folder = QgsFileWidget()
        self.folder.setStorageMode(QgsFileWidget.StorageMode.GetDirectory)
        vbox.addLayout(_form([("&СК расчёта:", self.crs), ("&Ячейка:", self.cell), ("&Шкала классов:", self.scale),
                              ("&Папка результатов:", self.folder)]))
        vbox.addWidget(self.crs_note)
        lay.addWidget(box)
        lay.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(page)
        return scroll

    # ------------------------------------------------------------------ вкладка «Кригинг»

    def _kriging_tab(self):
        page = QWidget()
        lay = QVBoxLayout(page)

        box = QGroupBox("Интерполяция")
        vbox = QVBoxLayout(box)
        self.method = _combo(["Обычный кригинг", "Регрессионный кригинг", "Кригинг с внешним дрейфом"])
        self.model = _combo(["Авто", "Сферическая", "Экспоненциальная", "Гауссова"])
        self.neighbors = QgsSpinBox()
        self.neighbors.setRange(4, 64)
        self.neighbors.setValue(16)
        vbox.addLayout(_form([("&Метод:", self.method), ("&Модель вариограммы:", self.model),
                              ("&Соседей:", self.neighbors)]))
        self.manual = QCheckBox("Задать наггет, порог и радиус вручную")
        self.nugget = QgsDoubleSpinBox()
        self.sill = QgsDoubleSpinBox()
        self.range = QgsDoubleSpinBox()
        for spin in (self.nugget, self.sill, self.range):
            spin.setRange(0, 1e9)
            spin.setDecimals(3)
        self.range.setSuffix(" м")
        vbox.addWidget(self.manual)
        vbox.addLayout(_form([("&Наггет:", self.nugget), ("&Порог:", self.sill), ("&Радиус:", self.range)]))
        self.log = QCheckBox("Логарифмировать значения (обратно — exp)")
        vbox.addWidget(self.log)
        lay.addWidget(box)
        self.manual.toggled.connect(self.update_manual)
        self.update_manual()

        box = QGroupBox("Что интерполировать")
        vbox = QVBoxLayout(box)
        self.want_zc = QCheckBox("Суммарный показатель Zc")
        self.want_zc.setChecked(True)
        self.want_kc = QCheckBox("Kc по компонентам")
        self.want_kc.setChecked(True)
        vbox.addWidget(self.want_zc)
        vbox.addWidget(self.want_kc)
        lay.addWidget(box)

        box = QGroupBox("Факторы")
        vbox = QVBoxLayout(box)
        self.factors_hint = WrapLabel("")
        self.factors = QListWidget()
        self.factors.setMinimumHeight(90)
        self.factors.setToolTip("Растр — значения берутся из него; слой объектов (дорога, река, источник) — "
                                "считается расстояние до него в метрах")
        self.refresh_factors_button = QPushButton("Обновить список")
        vbox.addWidget(self.factors_hint)
        vbox.addWidget(self.factors)
        vbox.addWidget(self.refresh_factors_button)
        lay.addWidget(box)
        lay.addStretch(1)
        self.refresh_factors_button.clicked.connect(self.refresh_factors)
        self.method.currentIndexChanged.connect(self.update_factors)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(page)
        return scroll

    def refresh_factors(self, *_):
        """Список растров и слоёв объектов проекта; отмеченное прежде остаётся отмеченным."""
        checked = {self.factors.item(i).data(Qt.ItemDataRole.UserRole)[0] for i in range(self.factors.count())
                   if self.factors.item(i).checkState() == Qt.CheckState.Checked}
        self.factors.clear()
        current = self.layer.currentLayer()
        for layer in sorted(QgsProject.instance().mapLayers().values(), key=lambda l: l.name()):
            if isinstance(layer, QgsRasterLayer):
                kind, text = "raster", "Растр: {}".format(layer.name())
            elif isinstance(layer, QgsVectorLayer) and layer is not current and layer.isSpatial():
                kind, text = "dist", "Расстояние до объектов слоя: {}".format(layer.name())
            else:
                continue
            item = QListWidgetItem(text)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if layer.id() in checked else Qt.CheckState.Unchecked)
            item.setData(Qt.ItemDataRole.UserRole, (layer.id(), kind))
            self.factors.addItem(item)
        self.update_factors()

    def update_factors(self, *_):
        need = self.method.currentIndex() != 0
        self.factors.setEnabled(need)
        if not need:
            self.factors_hint.setText("Факторы нужны для регрессионного кригинга и кригинга с внешним дрейфом.")
        elif self.factors.count() == 0:
            self.factors_hint.setText("В проекте нет растров и слоёв объектов. Добавьте растр (например, рельеф) "
                                      "или слой дорог, рек, источников.")
        else:
            self.factors_hint.setText("Отметьте растры и слои объектов, от которых зависит загрязнение.")

    def checked_factors(self, kind):
        return [self.factors.item(i).data(Qt.ItemDataRole.UserRole)[0] for i in range(self.factors.count())
                if self.factors.item(i).checkState() == Qt.CheckState.Checked
                and self.factors.item(i).data(Qt.ItemDataRole.UserRole)[1] == kind]

    # ------------------------------------------------------------------ вкладки «Результаты» и «Методика»

    def _table(self, headers):
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        table.horizontalHeader().setStretchLastSection(True)
        table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        return table

    def _results_tab(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        self.results_hint = WrapLabel("Пока нет результатов. Рассчитайте карту: здесь появятся площади классов, "
                                      "статистика компонентов и проверка карт.")
        lay.addWidget(self.results_hint)
        self.result_tables = []
        for title in ("Классы Zc", "Компоненты", "Карты и кросс-валидация"):
            box = QGroupBox(title)
            vbox = QVBoxLayout(box)
            table = self._table([""])
            vbox.addWidget(table)
            lay.addWidget(box)
            self.result_tables.append((box, table))
        row = QHBoxLayout()
        self.open_button = QPushButton("Открыть папку")
        self.csv_button = QPushButton("Выгрузить CSV")
        self.xlsx_button = QPushButton("Выгрузить XLSX")
        for b in (self.open_button, self.csv_button, self.xlsx_button):
            b.setEnabled(False)
            row.addWidget(b)
        row.addStretch(1)
        lay.addLayout(row)
        lay.addStretch(1)
        self.open_button.clicked.connect(self.open_folder)
        self.csv_button.clicked.connect(self.save_csv)
        self.xlsx_button.clicked.connect(self.save_xlsx)
        for box, _table in self.result_tables:
            box.setVisible(False)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(page)
        return scroll

    def _method_tab(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        self.method_text = QTextBrowser()
        self.method_text.setPlaceholderText("Методика появится после расчёта: в ней будут метод, вариограмма, "
                                            "фон и шкала с фактическими значениями.")
        self.copy_button = QPushButton("Копировать")
        self.copy_button.setEnabled(False)
        self.copy_button.clicked.connect(lambda: QApplication.clipboard().setText(self.method_text.toPlainText()))
        lay.addWidget(self.method_text, 1)
        row = QHBoxLayout()
        row.addWidget(self.copy_button)
        row.addStretch(1)
        lay.addLayout(row)
        return page

    def show_results(self, summary, run_dir):
        """Заполняет «Результаты» и «Методику» по сводке расчёта (summary.json)."""
        self.summary = summary
        self.run_dir = run_dir
        self.results_hint.setVisible(False)
        for (box, table), (title, header, rows) in zip(self.result_tables, core.summary_tables(summary)):
            table.clear()
            table.setColumnCount(len(header))
            table.setHorizontalHeaderLabels(header)
            table.setRowCount(len(rows))
            for r, row in enumerate(rows):
                for c, value in enumerate(row):
                    item = QTableWidgetItem(core.cell_text(value))
                    if isinstance(value, (int, float)):
                        item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                    table.setItem(r, c, item)
            table.setFixedHeight(table.horizontalHeader().height() + table.verticalHeader().length()
                                 + table.horizontalScrollBar().sizeHint().height() + 2 * table.frameWidth() + 2)
            box.setVisible(True)
        self.method_text.setPlainText(core.methodology_text(summary))
        for b in (self.open_button, self.csv_button, self.xlsx_button, self.copy_button):
            b.setEnabled(True)
        self.tabs.setCurrentIndex(2)

    def open_folder(self):
        if self.run_dir:
            QDesktopServices.openUrl(QUrl.fromLocalFile(self.run_dir))

    def _save_dialog(self, title, mask, name):
        folder = self.run_dir or self.default_folder()
        path, _filter = QFileDialog.getSaveFileName(self, title, os.path.join(folder, name), mask)
        return path

    def save_csv(self):
        path = self._save_dialog("Выгрузить CSV", "CSV (*.csv)", "сводка.csv")
        if path:
            self.export_csv(path)

    def save_xlsx(self):
        path = self._save_dialog("Выгрузить XLSX", "Excel (*.xlsx)", "сводка.xlsx")
        if path:
            self.export_xlsx(path)

    def export_csv(self, path):
        try:
            with open(path, "w", encoding="utf-8-sig") as fh:
                fh.write(core.summary_csv(self.summary))
        except OSError as exc:
            self.iface.messageBar().pushMessage(TITLE, "Не удалось записать «{}»: закройте файл, если он открыт, "
                                                "и повторите ({}).".format(os.path.basename(path), exc.strerror),
                                                Qgis.MessageLevel.Critical, 0)
            return False
        self.iface.messageBar().pushMessage(TITLE, "Сводка записана: «{}».".format(os.path.basename(path)),
                                            Qgis.MessageLevel.Success, 6)
        return True

    def export_xlsx(self, path):
        """Три листа (классы, компоненты, карты) через QgsVectorFileWriter, драйвер XLSX."""
        problem = ""
        try:
            if os.path.exists(path):
                os.remove(path)
            for i, (title, header, rows) in enumerate(core.summary_tables(self.summary)):
                table = QgsVectorLayer("none", title, "memory")
                numeric = [all(isinstance(r[c], (int, float)) or r[c] is None for r in rows)
                           and any(r[c] is not None for r in rows) for c in range(len(header))]
                table.dataProvider().addAttributes([
                    QgsField(h, QMetaType.Type.Double if numeric[c] else QMetaType.Type.QString)
                    for c, h in enumerate(header)])
                table.updateFields()
                feats = []
                for r in rows:
                    f = QgsFeature(table.fields())
                    f.setAttributes([v if numeric[c] else core.cell_text(v) for c, v in enumerate(r)])
                    feats.append(f)
                table.dataProvider().addFeatures(feats)
                options = QgsVectorFileWriter.SaveVectorOptions()
                options.driverName = "XLSX"
                options.layerName = title
                options.actionOnExistingFile = (QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteLayer if i
                                                else QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteFile)
                result = QgsVectorFileWriter.writeAsVectorFormatV3(table, path, QgsProject.instance().transformContext(),
                                                                   options)
                if result[0] != QgsVectorFileWriter.WriterError.NoError:
                    problem = result[1]
                    break
        except OSError as exc:
            problem = exc.strerror or str(exc)
        if problem:
            self.iface.messageBar().pushMessage(TITLE, "Не удалось записать «{}»: {}. Закройте файл, если он "
                                                "открыт, или выберите другую папку.".format(
                                                    os.path.basename(path), problem), Qgis.MessageLevel.Critical, 0)
            return False
        self.iface.messageBar().pushMessage(TITLE, "Сводка записана: «{}».".format(os.path.basename(path)),
                                            Qgis.MessageLevel.Success, 6)
        return True

    # ------------------------------------------------------------------ полигон области на карте

    def start_drawing(self):
        canvas = self.iface.mapCanvas()
        self.stop_drawing()
        self._previous_tool = canvas.mapTool()
        self._tool = QgsMapToolEmitPoint(canvas)
        self._tool.canvasClicked.connect(self.on_canvas_click)
        self._tool.deactivated.connect(self.stop_drawing)
        self._band = QgsRubberBand(canvas, Qgis.GeometryType.Polygon)
        self._band.setColor(QColor(214, 39, 40, 110))
        self._band.setWidth(2)
        canvas.setMapTool(self._tool)
        self.status.setText("Рисуйте область: левая кнопка мыши — вершины, правая — закончить.")

    def on_canvas_click(self, point, button):
        if self._band is None:
            return
        if button == Qt.MouseButton.LeftButton:
            self._band.addPoint(point)
            return
        geometry = self._band.asGeometry()
        if self._band.numberOfVertices() < 3 or geometry is None or geometry.isEmpty():
            self.status.setText("Для области нужно не меньше трёх вершин. Продолжайте рисовать левой кнопкой мыши.")
            return
        self._finish_drawing(geometry)

    def _finish_drawing(self, geometry):
        crs = self.iface.mapCanvas().mapSettings().destinationCrs()
        layer = QgsVectorLayer("Polygon", "Область анализа (нарисована)", "memory")
        layer.setCrs(crs)
        feature = QgsFeature(layer.fields())
        feature.setGeometry(QgsGeometry(geometry))
        layer.dataProvider().addFeatures([feature])
        QgsProject.instance().addMapLayer(layer)
        self.area_layer.setLayer(layer)
        self.area_layer_radio.setChecked(True)
        self.area_selected.setChecked(False)
        self.stop_drawing()
        self.status.setText("Область нарисована: слой «{}» выбран.".format(layer.name()))

    def stop_drawing(self, *_):
        """Убирает ленту и возвращает прежний инструмент карты."""
        tool, band = self._tool, self._band
        self._tool = self._band = None
        if band is not None:
            band.reset(Qgis.GeometryType.Polygon)
            canvas = self.iface.mapCanvas()
            canvas.scene().removeItem(band)
            sip.delete(band)
        if tool is not None:
            canvas = self.iface.mapCanvas()
            if canvas.mapTool() is tool:
                canvas.unsetMapTool(tool)
                if self._previous_tool is not None:
                    canvas.setMapTool(self._previous_tool)
            tool.deleteLater()

    def hideEvent(self, event):
        self.stop_drawing()
        super().hideEvent(event)

    def update_manual(self, *_):
        for w in (self.nugget, self.sill, self.range):
            w.setEnabled(self.manual.isChecked())

    def update_area(self, *_):
        self.margin.setEnabled(self.area_points.isChecked())
        self.area_layer.setEnabled(self.area_layer_radio.isChecked())
        self.area_selected.setEnabled(self.area_layer_radio.isChecked())

    # ------------------------------------------------------------------ слой, СК, ячейка

    def on_layer_changed(self, *_):
        layer = self.layer.currentLayer()
        if layer is None:
            self.info.setText("В проекте нет слоя с точками. Добавьте слой точек опробования.")
            self.run_button.setEnabled(False)
            self.table.setRowCount(0)
            self.update_count()
            self.refresh_factors()
            return
        numeric = sum(1 for f in layer.fields() if f.isNumeric())
        self.info.setText("Объектов: {} · числовых полей: {} · СК: {}".format(
            layer.featureCount(), numeric, layer.crs().authid() or layer.crs().description()))
        self.run_button.setEnabled(not self.running)
        self.suggest_crs(layer)
        self.table.setRowCount(0)
        if self.autofill.isChecked():
            self.fill_components()
        self.update_count()
        self.refresh_factors()

    def suggest_crs(self, layer):
        crs = layer.crs()
        note = ""
        if not crs.isValid() or crs.isGeographic() or "+proj=merc" in crs.toProj():
            box = layer.extent()
            wgs = QgsCoordinateReferenceSystem("EPSG:4326")
            if crs.isValid() and not box.isEmpty():
                c = QgsCoordinateTransform(crs, wgs, QgsProject.instance()).transform(box.center())
                crs = QgsCoordinateReferenceSystem("EPSG:{}".format(core.utm_epsg(c.x(), c.y())))
                note = "СК слоя в градусах или Меркатора: для расчёта в метрах предложена {} ({}).".format(
                    crs.description(), crs.authid())
            else:
                note = "У слоя нет СК: выберите СК расчёта в метрах."
        self.crs.setCrs(crs)
        self.crs_note.setText(note)
        self.crs_note.setVisible(bool(note))
        self.update_cell()

    def update_cell(self, *_):
        """Ячейка по умолчанию — круглое число около 1/250 диагонали охвата точек."""
        layer = self.layer.currentLayer()
        crs = self.crs.crs()
        if layer is None or not crs.isValid() or crs.isGeographic():
            return
        box = layer.extent()
        if box.isEmpty() and box.width() == 0 and box.height() == 0:
            return
        if layer.crs() != crs:
            box = QgsCoordinateTransform(layer.crs(), crs, QgsProject.instance()).transformBoundingBox(box)
        diag = (box.width() ** 2 + box.height() ** 2) ** 0.5
        if diag > 0:
            self.cell.setValue(core.nice(diag / 250.0))

    # ------------------------------------------------------------------ компоненты

    def _values(self, field):
        layer = self.layer.currentLayer()
        request = QgsFeatureRequest().setSubsetOfAttributes([field], layer.fields())
        request.setFlags(QgsFeatureRequest.Flag.NoGeometry)
        out = []
        for f in layer.getFeatures(request):
            p = core.parse(f[field])
            if p is not None:
                out.append(p[0])
        return out

    def median(self, field):
        values = sorted(self._values(field))
        if not values:
            return None
        mid = len(values) // 2
        return values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2.0

    def _group_key(self):
        return core.GROUPS[self.group.currentIndex()][0]

    def add_row(self, field=None, label="", pdk=None, bg=None, use=True):
        layer = self.layer.currentLayer()
        if layer is None:
            return
        self._filling = True
        try:
            row = self.table.rowCount()
            self.table.insertRow(row)
            combo = _combo(layer.fields().names())
            if field is not None:
                combo.setCurrentText(field)
            combo.currentTextChanged.connect(self.update_count)
            self.table.setCellWidget(row, 0, combo)
            for col, text in ((1, label or combo.currentText()), (2, core.fmt(pdk)), (3, core.fmt(bg))):
                self.table.setItem(row, col, QTableWidgetItem(text))
            check = QTableWidgetItem()
            check.setFlags(check.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            check.setCheckState(Qt.CheckState.Checked if use else Qt.CheckState.Unchecked)
            self.table.setItem(row, 4, check)
        finally:
            self._filling = False
        self.update_count()

    def fill_components(self, *_):
        """Добавляет компоненты по именам полей, которых ещё нет в таблице."""
        layer = self.layer.currentLayer()
        if layer is None:
            return
        have = {self.table.cellWidget(r, 0).currentText() for r in range(self.table.rowCount())}
        matches = core.match_fields(layer.fields().names(), core.FORMS[self.form.currentIndex()])
        for name, item in matches.items():
            if name not in have:
                self.add_row(name, item["sym"] or name, core.norm_for(item, self._group_key()), self.median(name))
        if not matches and not have:
            self.count_label.setText("Поля слоя не похожи на элементы (Pb, Cd, Zn…). Добавьте компоненты кнопкой "
                                     "«Добавить компонент» и задайте ПДК и фон.")

    def renorm(self, *_):
        """Сменили форму или группу почв — ПДК/ОДК перечитываются из справочника."""
        layer = self.layer.currentLayer()
        if layer is None or not self.autofill.isChecked():
            return
        matches = core.match_fields(layer.fields().names(), core.FORMS[self.form.currentIndex()])
        self._filling = True
        try:
            for r in range(self.table.rowCount()):
                item = matches.get(self.table.cellWidget(r, 0).currentText())
                if item is not None:
                    self.table.item(r, 2).setText(core.fmt(core.norm_for(item, self._group_key())))
        finally:
            self._filling = False
        self.update_count()

    def remove_selected(self):
        for r in sorted({i.row() for i in self.table.selectedIndexes()}, reverse=True):
            self.table.removeRow(r)
        self.update_count()

    def components(self):
        out = []
        for r in range(self.table.rowCount()):
            def num(col):
                p = core.parse(self.table.item(r, col).text())
                return p[0] if p is not None and not p[1] else None
            out.append({"field": self.table.cellWidget(r, 0).currentText(),
                        "label": self.table.item(r, 1).text().strip(),
                        "pdk": num(2), "bg": num(3),
                        "use": self.table.item(r, 4).checkState() == Qt.CheckState.Checked})
        return out

    def update_count(self, *_):
        if self._filling:
            return
        comps = self.components()
        active = [c for c in comps if c["use"] and c["bg"]]
        text = "Активных компонентов: {}".format(len(active))
        reasons = ["{}: фон не задан или равен нулю — в расчёт не войдёт".format(c["field"])
                   for c in comps if c["use"] and not c["bg"]]
        if self.layer.currentLayer() is not None and not comps:
            text += ". Нажмите «Заполнить» или «Добавить компонент»."
        self.count_label.setText("\n".join([text] + reasons))

    # ------------------------------------------------------------------ запуск

    def build_params(self):
        """(параметры алгоритма, None) или (None, текст ошибки для пользователя)."""
        layer = self.layer.currentLayer()
        if layer is None:
            return None, "Выберите слой точек: в проекте нет подходящего слоя."
        comps = self.components()
        if not any(c["use"] and c["bg"] for c in comps):
            return None, "Нет компонентов для расчёта: добавьте компонент и задайте фон."
        targets = [i for i, w in enumerate((self.want_zc, self.want_kc)) if w.isChecked()]
        if not targets:
            return None, "Отметьте, что интерполировать: Zc или Kc по компонентам."
        folder = self.folder.filePath().strip()
        if not folder:
            return None, "Проект не сохранён. Выберите папку для результатов."
        crs = self.crs.crs()
        if not crs.isValid() or crs.isGeographic():
            return None, "Выберите СК расчёта в метрах, например UTM."
        rasters, dists = self.checked_factors("raster"), self.checked_factors("dist")
        if self.method.currentIndex() != 0 and not (rasters or dists):
            return None, "Для этого метода отметьте хотя бы один фактор на вкладке «Кригинг»."
        params = {
            "INPUT": layer.id(), "COMPONENTS": json.dumps(comps, ensure_ascii=False),
            "KC_MODE": self.kc_mode.currentIndex(), "ONLY_GT1": self.only_gt1.isChecked(),
            "SCALE": self.scale.currentIndex(), "MARGIN_PCT": self.margin.value(), "CRS": crs,
            "CELL": self.cell.value(), "METHOD": self.method.currentIndex(), "MODEL": self.model.currentIndex(),
            "NEIGHBORS": self.neighbors.value(), "TARGETS": targets, "LOG": self.log.isChecked(),
            "OUT_DIR": folder, "NUGGET": 0, "SILL": 0, "RANGE": 0,
        }
        if self.method.currentIndex() != 0:
            params.update({"FACTORS": rasters, "FACTOR_DIST": dists})
        if self.manual.isChecked():
            params.update({"NUGGET": self.nugget.value(), "SILL": self.sill.value(), "RANGE": self.range.value()})
        if self.area_layer_radio.isChecked():
            area = self.area_layer.currentLayer()
            if area is None:
                return None, "Выберите слой с полигоном области или переключитесь на охват точек."
            params["AREA"] = QgsProcessingFeatureSourceDefinition(area.id(), self.area_selected.isChecked())
        return params, None

    def _run_clicked(self):
        if self.running:
            self.stop_callback()
            return
        params, error = self.build_params()
        if error:
            self.status.setText(error)
            self.iface.messageBar().pushMessage(TITLE, error, Qgis.MessageLevel.Warning, 8)
            return
        self.status.setText("")
        self.start_callback(params)

    def set_running(self, running):
        self.running = running
        self.run_button.setText("Остановить" if running else "Рассчитать карту")
        self.run_button.setEnabled(running or self.layer.currentLayer() is not None)
        self.progress.setVisible(running)
        if running:
            self.progress.setValue(0)

    def set_status(self, text):
        self.status.setText(text)

    def set_progress(self, value):
        self.progress.setValue(int(value))

    def default_folder(self):
        base = QgsProject.instance().absolutePath()
        return os.path.join(base, "Загрязнение почв") if base else ""

    def showEvent(self, event):
        if not self.folder.filePath():
            self.folder.setFilePath(self.default_folder())
        self.refresh_factors()
        super().showEvent(event)

    def cleanup(self):
        self.stop_drawing()

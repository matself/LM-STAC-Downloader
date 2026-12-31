"""Main dock widget: pick auth, service and area, search, select and download."""

from __future__ import annotations

from pathlib import Path

from qgis.core import (
    Qgis,
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsGeometry,
    QgsMessageLog,
    QgsPointCloudLayer,
    QgsPointXY,
    QgsProject,
    QgsRasterLayer,
    QgsRectangle,
    QgsSettings,
)
from qgis.gui import (
    QgsAuthConfigSelect,
    QgsFileWidget,
    QgsMapToolEmitPoint,
    QgsMapToolExtent,
    QgsRubberBand,
)
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QCursor
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDockWidget,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..config import (
    DEFAULT_SERVICE,
    MAX_RESULTS,
    MAX_SHOWN,
    PLUGIN_NAME,
    SEARCH_CRS,
    SERVICES,
    SETTINGS_PREFIX,
    WARN_BYTES,
    search_base_url,
)
from ..core import filters
from ..core.auth import authcfg_exists
from ..core.clip import ClipTask, clip_bounds, covered_fraction
from ..core.downloader import DownloadQueue
from ..core.items import StacItem
from ..core.metadata import MetadataTask, seamline_layer
from ..core.task import SearchTask
from .auth_dialog import CreateAuthDialog

COL_NAME, COL_COLLECTION, COL_TYPE, COL_YEAR, COL_RES, COL_CHANGED, COL_SIZE = range(7)

RASTER_HEADERS = ["Ruta", "Kollektion", "Typ", "År", "Upplösning", "Ändrad", "Storlek"]
# Point clouds: the resolution column holds the number of points.
POINT_CLOUD_HEADERS = ["Ruta", "Kollektion", "Typ", "Skannat", "Punkter", "Ändrad", "Storlek"]


FILTER_TITLES = {filters.RESOLUTION: "Upplösning", filters.IMAGE_TYPE: "Bildtyp", filters.SERIES: "Serie"}
# Label per value; the order here is the order of the checkboxes (resolutions are sorted by size).
FILTER_LABELS = {
    filters.IMAGE_TYPE: {filters.COLOUR: "Färg", filters.INFRARED: "Infraröd", filters.PANCHROMATIC: "Svartvit"},
    filters.SERIES: {filters.AREA: "Område", filters.TOWN: "Tätort", filters.HISTORICAL: "Historiska"},
}
FILTERS_PER_ROW = 4


def _format_count(count: int | None) -> str:
    """Number of points with thousands separated by a space, e.g. "27,7 milj."."""
    if count is None:
        return ""
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}".replace(".", ",") + " milj."
    return f"{count:,}".replace(",", " ")


def _format_bytes(size: int | None) -> str:
    if size is None:
        return "?"
    for unit in ("B", "kB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return ""


class _SortableItem(QTreeWidgetItem):
    """Tree item that sorts numeric columns by their value, not their text."""

    def __lt__(self, other) -> bool:
        column = self.treeWidget().sortColumn()
        a, b = self.data(column, Qt.ItemDataRole.UserRole), other.data(column, Qt.ItemDataRole.UserRole)
        if a is not None and b is not None:
            return a < b
        return super().__lt__(other)


class StacDock(QDockWidget):
    def __init__(self, iface, parent=None):
        super().__init__(PLUGIN_NAME, parent)
        self.iface = iface
        self.canvas = iface.mapCanvas()
        self.settings = QgsSettings()
        self.items: list[StacItem] = []
        self.area: QgsRectangle | None = None  # WGS 84
        self._search_task: SearchTask | None = None
        self._queue: DownloadQueue | None = None
        self._clip_task: ClipTask | None = None
        self._point_cloud_run = False  # the running download is point clouds
        self._metadata_job: tuple[list[StacItem], Path] | None = None  # seamline files to fetch after the images
        self._metadata_task: MetadataTask | None = None
        self._geometries: dict[tuple[str, str], QgsGeometry] = {}
        # Ticked filter values per dimension; kept between searches.
        self._filter_selection: dict[str, set] = {dimension: set() for dimension in FILTER_TITLES}
        self._previous_tool = None

        self._tool = QgsMapToolExtent(self.canvas)
        self._tool.extentChanged.connect(self._on_extent_drawn)
        self._tool.deactivated.connect(self._on_tool_deactivated)
        self._pick_tool = QgsMapToolEmitPoint(self.canvas)
        self._pick_tool.canvasClicked.connect(self._on_map_clicked)
        self._pick_tool.deactivated.connect(lambda: self.pick_btn.setChecked(False))
        self._rows: dict[tuple[str, str], QTreeWidgetItem] = {}
        self._band = QgsRubberBand(self.canvas, Qgis.GeometryType.Polygon)
        self._band.setColor(QColor(200, 40, 40, 200))
        self._band.setFillColor(QColor(200, 40, 40, 40))
        self._band.setWidth(2)
        self._hits_band = QgsRubberBand(self.canvas, Qgis.GeometryType.Polygon)
        self._hits_band.setColor(QColor(40, 90, 200, 220))
        self._hits_band.setFillColor(QColor(0, 0, 0, 0))
        self._hits_band.setWidth(1)
        self._selected_band = QgsRubberBand(self.canvas, Qgis.GeometryType.Polygon)
        self._selected_band.setColor(QColor(230, 120, 0, 240))
        self._selected_band.setFillColor(QColor(230, 120, 0, 70))
        self._selected_band.setWidth(2)

        body = QWidget()
        layout = QVBoxLayout(body)
        layout.addWidget(self._build_connection_group())
        layout.addWidget(self._build_search_group())
        layout.addWidget(self._build_results_group())
        layout.addWidget(self._build_output_group())
        note = QLabel("Fristående plugin, inte utvecklat av Lantmäteriet.")
        note.setWordWrap(True)
        note.setEnabled(False)
        layout.addWidget(note)
        layout.addStretch()

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(body)
        self.setWidget(scroll)

        self._restore_settings()
        self._on_service_changed()

    def cleanup(self) -> None:
        if self._queue:
            self._queue.cancel()
        if self._search_task:
            self._search_task.cancel()
        for band in (self._band, self._hits_band, self._selected_band):
            band.reset(Qgis.GeometryType.Polygon)
        for tool in (self._tool, self._pick_tool):
            if self.canvas.mapTool() is tool:
                self.canvas.unsetMapTool(tool)
        self._save_settings()

    # --- UI construction -------------------------------------------------

    def _build_connection_group(self) -> QGroupBox:
        group = QGroupBox("Anslutning")
        form = QFormLayout(group)
        # QGIS' own auth config picker: users can also create/edit configs here.
        self.auth_select = QgsAuthConfigSelect(self)
        form.addRow("Autentisering", self.auth_select)
        new_auth_btn = QPushButton("Ny Lantmäteriet-inloggning…")
        new_auth_btn.clicked.connect(self._create_auth)
        form.addRow("", new_auth_btn)
        return group

    def _build_search_group(self) -> QGroupBox:
        group = QGroupBox("Sökning")
        layout = QVBoxLayout(group)

        form = QFormLayout()
        self.service_combo = QComboBox()
        for service in SERVICES.values():
            self.service_combo.addItem(service.label, service.key)
        self.service_combo.currentIndexChanged.connect(self._on_service_changed)
        form.addRow("Tjänst", self.service_combo)

        self.year_from = QSpinBox()
        self.year_from.setRange(1950, 2100)
        self.year_to = QSpinBox()
        self.year_to.setRange(1950, 2100)
        year_row = QHBoxLayout()
        year_row.addWidget(self.year_from)
        year_row.addWidget(QLabel("–"))
        year_row.addWidget(self.year_to)
        self.year_widget = QWidget()
        self.year_widget.setLayout(year_row)
        year_row.setContentsMargins(0, 0, 0, 0)
        self.year_label = QLabel("Flygår")
        form.addRow(self.year_label, self.year_widget)
        layout.addLayout(form)

        self.paid_check = QCheckBox("Visa avgiftsbelagda produkter (kräver avtal)")
        self.paid_check.setToolTip(
            "Tar med ytmodellen (höjddata) och sant ortofoto (ortofoto) i sökningen. Pluginet "
            "kontrollerar inte ditt konto: utan avtal nekas nedladdningen (HTTP 403)."
        )
        # The hits of the previous search no longer match what is asked for.
        self.paid_check.toggled.connect(lambda _on: self._clear_hits())
        layout.addWidget(self.paid_check)

        row = QHBoxLayout()
        view_btn = QPushButton("Använd kartvyn")
        view_btn.clicked.connect(self._use_canvas_extent)
        draw_btn = QPushButton("Rita ruta")
        draw_btn.clicked.connect(self._draw_area)
        row.addWidget(view_btn)
        row.addWidget(draw_btn)
        layout.addLayout(row)

        self.area_label = QLabel("Inget område valt")
        layout.addWidget(self.area_label)

        self.search_btn = QPushButton("Sök")
        self.search_btn.clicked.connect(self._start_search)
        layout.addWidget(self.search_btn)
        self.search_status = QLabel("")
        self.search_status.setWordWrap(True)
        layout.addWidget(self.search_status)

        clear_btn = QPushButton("Rensa sökområde och träffar")
        clear_btn.setToolTip("Tar bort sökrutan och de blå och orange rutorna från kartan")
        clear_btn.clicked.connect(self._clear)
        layout.addWidget(clear_btn)
        return group

    def _build_results_group(self) -> QGroupBox:
        group = QGroupBox("Träffar")
        layout = QVBoxLayout(group)

        # Orthophoto filters: nothing ticked in a row means no restriction.
        self.filter_widget = QWidget()
        filter_form = QFormLayout(self.filter_widget)
        filter_form.setContentsMargins(0, 0, 0, 0)
        self._filter_grids: dict[str, QGridLayout] = {}
        for dimension, title in FILTER_TITLES.items():
            holder = QWidget()
            grid = QGridLayout(holder)
            grid.setContentsMargins(0, 0, 0, 0)
            self._filter_grids[dimension] = grid
            filter_form.addRow(title, holder)
        self.filter_widget.setToolTip("Inget kryss i en rad visar allt. Flera kryss i en rad läggs ihop.")
        self.filter_widget.setVisible(False)
        layout.addWidget(self.filter_widget)
        # Outside the filter widget: the elevation service has no filters but the same limit.
        self.hits_status = QLabel("")
        self.hits_status.setWordWrap(True)
        self.hits_status.setVisible(False)
        layout.addWidget(self.hits_status)

        self.tree = QTreeWidget()
        self.tree.setRootIsDecorated(False)
        self.tree.setSortingEnabled(True)
        self.tree.setMinimumHeight(200)
        self.tree.setHeaderLabels(RASTER_HEADERS)
        self.tree.itemChanged.connect(self._update_summary)
        layout.addWidget(self.tree)

        self.pick_btn = QPushButton("Välj rutor i kartan")
        self.pick_btn.setCheckable(True)
        self.pick_btn.setToolTip("Klicka på en ruta i kartan för att markera eller avmarkera den")
        self.pick_btn.toggled.connect(self._toggle_pick_tool)
        layout.addWidget(self.pick_btn)

        row = QHBoxLayout()
        all_btn = QPushButton("Markera alla")
        all_btn.clicked.connect(lambda: self._set_all_checked(True))
        none_btn = QPushButton("Avmarkera alla")
        none_btn.clicked.connect(lambda: self._set_all_checked(False))
        row.addWidget(all_btn)
        row.addWidget(none_btn)
        layout.addLayout(row)

        self.summary_label = QLabel("")
        layout.addWidget(self.summary_label)
        return group

    def _build_output_group(self) -> QGroupBox:
        group = QGroupBox("Hämta")
        layout = QVBoxLayout(group)

        self.output_widget = QgsFileWidget()
        self.output_widget.setStorageMode(QgsFileWidget.StorageMode.GetDirectory)
        layout.addWidget(self.output_widget)

        self.clip_check = QCheckBox("Hämta bara det valda området (utsnitt)")
        self.clip_check.setToolTip(
            "Hämtar bara de delar av filerna som täcker området du valt, i stället för hela filen. "
            "Fungerar eftersom filerna är Cloud Optimized GeoTIFF."
        )
        layout.addWidget(self.clip_check)

        self.metadata_check = QCheckBox("Hämta även metadatafil med sömlinjer (.json)")
        self.metadata_check.setToolTip(
            "Sparar en GeoJSON-fil per ruta bredvid bilden, med en polygon för varje flygbild i "
            "ortofotot, bildens id och exakt tidpunkt. Finns inte för alla år."
        )
        layout.addWidget(self.metadata_check)

        self.license_label = QLabel(
            "Laserdata: © Lantmäteriet, licens CC BY 4.0. Ange Lantmäteriet som källa när du använder datat."
        )
        self.license_label.setWordWrap(True)
        layout.addWidget(self.license_label)

        self.add_to_project = QCheckBox("Lägg till i projektet när klart")
        self.add_to_project.setChecked(True)
        layout.addWidget(self.add_to_project)

        self.download_btn = QPushButton("Hämta valda")
        self.download_btn.clicked.connect(self._start_download)
        layout.addWidget(self.download_btn)

        self.cancel_btn = QPushButton("Avbryt")
        self.cancel_btn.clicked.connect(self._cancel)
        self.cancel_btn.setVisible(False)
        layout.addWidget(self.cancel_btn)

        self.progress = QProgressBar()
        self.progress.setVisible(False)
        layout.addWidget(self.progress)
        self.progress_label = QLabel("")
        self.progress_label.setWordWrap(True)
        layout.addWidget(self.progress_label)
        return group

    # --- settings --------------------------------------------------------

    def _key(self, name: str) -> str:
        return f"{SETTINGS_PREFIX}/{name}"

    def _restore_settings(self) -> None:
        self.auth_select.setConfigId(self.settings.value(self._key("authcfg"), ""))
        service = self.settings.value(self._key("service"), DEFAULT_SERVICE)
        self.service_combo.setCurrentIndex(max(0, self.service_combo.findData(service)))
        self.year_from.setValue(int(self.settings.value(self._key("year_from"), 2020)))
        self.year_to.setValue(int(self.settings.value(self._key("year_to"), 2026)))
        self.clip_check.setChecked(str(self.settings.value(self._key("clip"), "false")).lower() == "true")
        self.metadata_check.setChecked(str(self.settings.value(self._key("metadata"), "false")).lower() == "true")
        self.paid_check.setChecked(str(self.settings.value(self._key("paid"), "false")).lower() == "true")
        self.output_widget.setFilePath(self.settings.value(self._key("output"), str(Path.home())))

    def _save_settings(self) -> None:
        self.settings.setValue(self._key("authcfg"), self.auth_select.configId())
        self.settings.setValue(self._key("service"), self.service_combo.currentData())
        self.settings.setValue(self._key("year_from"), self.year_from.value())
        self.settings.setValue(self._key("year_to"), self.year_to.value())
        self.settings.setValue(self._key("clip"), self.clip_check.isChecked())
        self.settings.setValue(self._key("metadata"), self.metadata_check.isChecked())
        self.settings.setValue(self._key("paid"), self.paid_check.isChecked())
        self.settings.setValue(self._key("output"), self.output_widget.filePath())

    # --- helpers ---------------------------------------------------------

    def _message(self, text: str, level=Qgis.MessageLevel.Info, duration: int = 8) -> None:
        """Show a message in the QGIS message bar; `duration` 0 keeps it until it is closed."""
        self.iface.messageBar().pushMessage(PLUGIN_NAME, text, level, duration)

    def _authcfg_or_warn(self) -> str | None:
        authcfg = self.auth_select.configId()
        if not authcfg_exists(authcfg):
            self._message(
                "Välj eller skapa en autentisering först.", Qgis.MessageLevel.Warning
            )
            return None
        return authcfg

    def _create_auth(self) -> None:
        dlg = CreateAuthDialog(self)
        if dlg.exec() and dlg.authcfg:
            self.auth_select.setConfigId(dlg.authcfg)
            self._save_settings()

    def _on_service_changed(self) -> None:
        service = SERVICES[self.service_combo.currentData()]
        self.year_widget.setVisible(service.has_years)
        self.year_label.setVisible(service.has_years)
        self.paid_check.setVisible(bool(service.paid_collections))
        self.license_label.setVisible(service.point_cloud)
        # Point clouds are always downloaded as whole files.
        self.clip_check.setVisible(not service.point_cloud)
        # Only orthophotos (the service with flight years) have seamline metadata.
        self.metadata_check.setVisible(service.has_years)
        self.tree.setHeaderLabels(POINT_CLOUD_HEADERS if service.point_cloud else RASTER_HEADERS)
        self._clear_hits()

    # --- area ------------------------------------------------------------

    def _set_area(self, rect: QgsRectangle, crs: QgsCoordinateReferenceSystem) -> None:
        target = QgsCoordinateReferenceSystem(SEARCH_CRS)
        transform = QgsCoordinateTransform(crs, target, QgsProject.instance())
        self.area = transform.transformBoundingBox(rect)
        self._band.reset(Qgis.GeometryType.Polygon)
        self._band.setToGeometry(QgsGeometry.fromRect(rect), crs)
        a = self.area
        self.area_label.setText(
            f"Område: {a.xMinimum():.4f}, {a.yMinimum():.4f} – {a.xMaximum():.4f}, {a.yMaximum():.4f}"
        )

    def _use_canvas_extent(self) -> None:
        self._set_area(self.canvas.extent(), self.canvas.mapSettings().destinationCrs())

    def _draw_area(self) -> None:
        self._previous_tool = self.canvas.mapTool()
        self.canvas.setMapTool(self._tool)
        self._message("Dra en ruta i kartan.")

    def _on_extent_drawn(self, rect: QgsRectangle) -> None:
        if rect.isEmpty():
            return
        self._set_area(rect, self.canvas.mapSettings().destinationCrs())
        self._restore_tool()

    def _on_tool_deactivated(self) -> None:
        self._previous_tool = None

    def _restore_tool(self) -> None:
        if self._previous_tool is not None:
            self.canvas.setMapTool(self._previous_tool)
        else:
            self.canvas.unsetMapTool(self._tool)

    def _clear(self) -> None:
        """Remove the search area, the hits and their outlines from map and list."""
        self._band.reset(Qgis.GeometryType.Polygon)
        self.area = None
        self.area_label.setText("Inget område valt")
        self._clear_hits()

    def _clear_hits(self) -> None:
        """Remove the hits and their outlines, keeping the search area."""
        for band in (self._hits_band, self._selected_band):
            band.reset(Qgis.GeometryType.Polygon)
        self.items = []
        self._geometries = {}
        self._rows = {}
        self.tree.clear()
        self.filter_widget.setVisible(False)
        self.hits_status.setVisible(False)
        self.search_status.setText("")
        self._update_summary()
        self.pick_btn.setChecked(False)
        self.canvas.refresh()

    # --- search ----------------------------------------------------------

    def _search_body(self) -> dict | None:
        if self.area is None:
            self._message("Välj ett område först.", Qgis.MessageLevel.Warning)
            return None
        a = self.area
        body: dict = {"bbox": [a.xMinimum(), a.yMinimum(), a.xMaximum(), a.yMaximum()]}
        service = SERVICES[self.service_combo.currentData()]
        collections = service.search_collections(self.paid_check.isChecked())
        if collections:
            body["collections"] = collections
        if service.has_years:
            first, last = self.year_from.value(), self.year_to.value()
            if first > last:
                self._message("Första året är senare än sista året.", Qgis.MessageLevel.Warning)
                return None
            body["datetime"] = f"{first}-01-01T00:00:00Z/{last}-12-31T23:59:59Z"
        return body

    def _start_search(self) -> None:
        if self._search_task:
            return
        authcfg = self._authcfg_or_warn()
        body = self._search_body()
        if not authcfg or body is None:
            return
        self._save_settings()

        key = self.service_combo.currentData()
        service = SERVICES[key]
        task = SearchTask(
            search_base_url(key), authcfg, body, service.point_cloud,
            service.excluded_collections(self.paid_check.isChecked()),
        )
        task.status.connect(self.search_status.setText)
        task.completed.connect(self._on_search_completed)
        task.failed.connect(self._on_search_failed)
        task.taskTerminated.connect(self._clear_search)
        task.taskCompleted.connect(self._clear_search)
        self._search_task = task
        self.search_btn.setEnabled(False)
        QgsApplication.taskManager().addTask(task)

    def _clear_search(self) -> None:
        self._search_task = None
        self.search_btn.setEnabled(True)

    def _on_search_failed(self, error: str) -> None:
        self.search_status.setText("")
        self._message(error, Qgis.MessageLevel.Critical)

    def _on_search_completed(self, items: list, truncated: bool) -> None:
        self.items = items
        text = f"{len(items)} träffar."
        if truncated:  # too many to fetch: the task hands over no hits at all
            text = f"Fler än {MAX_RESULTS} träffar, inga visas. {self._narrow_advice()}."
        self.search_status.setText(text)
        self._fill_results()
        self._show_footprints()
        self._build_filters()

    # --- filters ---------------------------------------------------------

    def _build_filters(self) -> None:
        """Offer the values present among the hits (orthophotos only)."""
        show = bool(self.items) and SERVICES[self.service_combo.currentData()].has_years
        self.filter_widget.setVisible(show)
        for dimension, grid in self._filter_grids.items():
            while grid.count():
                grid.takeAt(0).widget().deleteLater()
            if not show:
                continue
            present = filters.available(self.items, dimension)
            # A value that is no longer offered must not keep filtering unseen.
            self._filter_selection[dimension] &= present
            if dimension == filters.RESOLUTION:
                options = [(v, f"{v:g}".replace(".", ",") + " m") for v in sorted(present)]
            else:
                options = [(v, label) for v, label in FILTER_LABELS[dimension].items() if v in present]
            for number, (value, label) in enumerate(options):
                box = QCheckBox(label)
                box.setChecked(value in self._filter_selection[dimension])
                box.toggled.connect(
                    lambda on, dimension=dimension, value=value: self._on_filter_toggled(dimension, value, on)
                )
                grid.addWidget(box, number // FILTERS_PER_ROW, number % FILTERS_PER_ROW)
        self._apply_filters()

    def _on_filter_toggled(self, dimension: str, value, on: bool) -> None:
        if on:
            self._filter_selection[dimension].add(value)
        else:
            self._filter_selection[dimension].discard(value)
        self._apply_filters()

    def _apply_filters(self) -> None:
        """Hide the rows, outlines and map picks of hits that are not to be shown.

        That is the hits the filters leave out, or every hit while more than
        MAX_SHOWN remain: a cut-off list would not tell what is missing.
        """
        active = self.filter_widget.isVisibleTo(self)
        shown, count = filters.select(self.items, self._filter_selection if active else {}, MAX_SHOWN)
        keys = {(item.collection, item.id) for item in shown}
        for key, row in self._rows.items():
            row.setHidden(key not in keys)
        total = len(self.items)
        found = f"{count} av {total} träffar matchar filtren" if count < total else f"{total} träffar"
        if count > MAX_SHOWN:
            text = f"{found}. {self._narrow_advice()}, så att högst {MAX_SHOWN} återstår."
        else:
            text = f"Visar {count} av {total} träffar." if count < total else ""
        self.hits_status.setText(text)
        self.hits_status.setVisible(bool(text))
        self._update_hits_band()
        self._update_summary()

    def _narrow_advice(self) -> str:
        """What the user can change to get fewer hits from the current service."""
        if SERVICES[self.service_combo.currentData()].has_years:
            return "Välj filter eller minska området eller åren" if self.items else "Minska området eller åren"
        return "Minska området"

    def _visible_keys(self) -> list[tuple[str, str]]:
        return [key for key, row in self._rows.items() if not row.isHidden()]

    # --- results ---------------------------------------------------------

    def _fill_results(self) -> None:
        self.tree.blockSignals(True)
        self.tree.setSortingEnabled(False)
        self.tree.clear()
        self._rows = {}
        for item in self.items:
            row = _SortableItem(
                [
                    item.id,
                    item.collection,
                    item.kind,
                    str(item.year or ""),
                    _format_count(item.points)
                    if item.point_cloud
                    else (f"{item.resolution:g} m" if item.resolution else ""),
                    item.changed or "",
                    _format_bytes(item.size),
                ]
            )
            row.setFlags(row.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            row.setCheckState(COL_NAME, Qt.CheckState.Unchecked)
            row.setData(COL_NAME, Qt.ItemDataRole.UserRole + 1, item)
            row.setData(COL_YEAR, Qt.ItemDataRole.UserRole, item.year or 0)
            row.setData(COL_RES, Qt.ItemDataRole.UserRole, (item.points if item.point_cloud else item.resolution) or 0)
            row.setData(COL_SIZE, Qt.ItemDataRole.UserRole, item.size or 0)
            self.tree.addTopLevelItem(row)
            self._rows[(item.collection, item.id)] = row
        self.tree.setSortingEnabled(True)
        self.tree.blockSignals(False)
        for column in range(self.tree.columnCount()):
            self.tree.resizeColumnToContents(column)
        self._update_summary()

    def _checked_items(self, hidden: bool = False) -> list[StacItem]:
        """The ticked hits that are shown; with `hidden`, the ticked ones that are not."""
        checked = []
        for i in range(self.tree.topLevelItemCount()):
            row = self.tree.topLevelItem(i)
            if row.checkState(COL_NAME) == Qt.CheckState.Checked and row.isHidden() == hidden:
                checked.append(row.data(COL_NAME, Qt.ItemDataRole.UserRole + 1))
        return checked

    def _set_all_checked(self, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        self.tree.blockSignals(True)
        for i in range(self.tree.topLevelItemCount()):
            row = self.tree.topLevelItem(i)
            if not (checked and row.isHidden()):  # "all" means all that are shown
                row.setCheckState(COL_NAME, state)
        self.tree.blockSignals(False)
        self._update_summary()

    def _update_summary(self, *_args) -> None:
        checked = self._checked_items()
        known = sum(i.size for i in checked if i.size)
        unknown = sum(1 for i in checked if not i.size)
        text = f"{len(checked)} av {len(self._visible_keys())} valda, {_format_bytes(known)}"
        points = sum(i.points for i in checked if i.points)
        if points:
            text += f", {_format_count(points)} punkter"
        if unknown:
            text += f" (+{unknown} med okänd storlek)"
        hidden = len(self._checked_items(hidden=True))
        if hidden:
            text += f". {hidden} markerade visas inte och hämtas inte"
        self.summary_label.setText(text)
        self._update_selected_band()

    def _show_footprints(self) -> None:
        """Draw the hits as outlines on the canvas.

        Rubber bands are used instead of a project layer: they never touch the
        project's layer list, which crashed QGIS when a layer was added from
        the search task's completion slot.
        """
        self._geometries = {(i.collection, i.id): _item_geometry(i) for i in self.items}
        self._update_hits_band()
        self._update_selected_band()

    def _update_hits_band(self) -> None:
        self._hits_band.reset(Qgis.GeometryType.Polygon)
        geometries = [self._geometries[key] for key in self._visible_keys() if key in self._geometries]
        if geometries:
            self._hits_band.setToGeometry(
                QgsGeometry.collectGeometry(geometries),
                QgsCoordinateReferenceSystem(SEARCH_CRS),
            )

    def _update_selected_band(self) -> None:
        self._selected_band.reset(Qgis.GeometryType.Polygon)
        geometries = [
            self._geometries[(i.collection, i.id)]
            for i in self._checked_items()
            if (i.collection, i.id) in self._geometries
        ]
        if geometries:
            self._selected_band.setToGeometry(
                QgsGeometry.collectGeometry(geometries),
                QgsCoordinateReferenceSystem(SEARCH_CRS),
            )

    # --- picking in the map ----------------------------------------------

    def _toggle_pick_tool(self, on: bool) -> None:
        if on:
            self.canvas.setMapTool(self._pick_tool)
        elif self.canvas.mapTool() is self._pick_tool:
            self.canvas.unsetMapTool(self._pick_tool)

    def _on_map_clicked(self, point: QgsPointXY, _button) -> None:
        if not self._geometries:
            self._message("Sök först, så visas rutorna i kartan.", Qgis.MessageLevel.Warning)
            return
        transform = QgsCoordinateTransform(
            self.canvas.mapSettings().destinationCrs(),
            QgsCoordinateReferenceSystem(SEARCH_CRS),
            QgsProject.instance(),
        )
        click = QgsGeometry.fromPointXY(transform.transform(point))
        hits = [
            key
            for key, geometry in self._geometries.items()
            if key in self._rows and not self._rows[key].isHidden() and geometry.contains(click)
        ]
        if not hits:
            return
        if len(hits) == 1:
            self._toggle_row(hits[0])
            return
        # Several tiles overlap here (e.g. different years): let the user choose.
        menu = QMenu(self)
        for key in hits:
            row = self._rows[key]
            parts = [row.text(COL_COLLECTION), row.text(COL_TYPE), row.text(COL_YEAR), row.text(COL_NAME)]
            action = menu.addAction(" · ".join(part for part in parts if part))
            action.setCheckable(True)
            action.setChecked(row.checkState(COL_NAME) == Qt.CheckState.Checked)
            action.triggered.connect(lambda _checked, key=key: self._toggle_row(key))
        menu.exec(QCursor.pos())

    def _toggle_row(self, key: tuple[str, str]) -> None:
        row = self._rows[key]
        checked = row.checkState(COL_NAME) == Qt.CheckState.Checked
        row.setCheckState(COL_NAME, Qt.CheckState.Unchecked if checked else Qt.CheckState.Checked)
        self.tree.scrollToItem(row)

    # --- download --------------------------------------------------------

    def _start_download(self) -> None:
        if self._queue:
            return
        authcfg = self._authcfg_or_warn()
        if not authcfg:
            return
        items = self._checked_items()
        if not items:
            self._message("Markera minst en ruta att hämta.", Qgis.MessageLevel.Warning)
            return
        output = self.output_widget.filePath()
        if not output:
            self._message("Välj en målmapp.", Qgis.MessageLevel.Warning)
            return

        self._point_cloud_run = items[0].point_cloud
        jobs = None
        if self.clip_check.isChecked() and not self._point_cloud_run:
            jobs = self._clip_jobs(items)
            if jobs is None:
                return
            total = sum(int(item.size * covered_fraction(item, bounds)) for item, bounds in jobs if item.size)
            count = len(jobs)
        else:
            total = sum(i.size for i in items if i.size)
            count = len(items)

        if total > WARN_BYTES:
            answer = QMessageBox.question(
                self,
                PLUGIN_NAME,
                f"Du är på väg att hämta {count} filer, ungefär {_format_bytes(total)}. Fortsätta?",
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        self._save_settings()
        # The seamline files are always the whole tile's, never clipped to the area. They follow
        # the images that are actually fetched (a tile outside the clip area is skipped).
        fetched = [item for item, _ in jobs] if jobs is not None else items
        self._metadata_job = (
            (fetched, Path(output))
            if self.metadata_check.isVisible() and self.metadata_check.isChecked()
            else None
        )

        if jobs is not None:
            task = ClipTask(jobs, authcfg, Path(output))
            task.progress_info.connect(self._on_clip_progress)
            task.completed.connect(self._on_download_finished)
            self._clip_task = task
            self._begin_download_ui()
            QgsApplication.taskManager().addTask(task)
            return

        queue = DownloadQueue(items, authcfg, Path(output), self)
        queue.progress.connect(self._on_download_progress)
        queue.finished.connect(self._on_download_finished)
        self._queue = queue
        self._begin_download_ui()
        queue.start()

    def _clip_jobs(self, items: list[StacItem]) -> list | None:
        """(item, bounds) for the items the chosen area touches; None if nothing to do."""
        if self.area is None:
            self._message("Välj ett område först för att hämta utsnitt.", Qgis.MessageLevel.Warning)
            return None
        jobs, missed = [], []
        not_cog = [i for i in items if not i.cog]
        for item in items:
            if not item.cog:
                continue  # partial reads only pay off for Cloud Optimized GeoTIFF
            bounds = clip_bounds(item, self.area)
            (jobs if bounds else missed).append((item, bounds) if bounds else item)
        if not_cog:
            self._message(
                f"{len(not_cog)} valda rutor är inte Cloud Optimized GeoTIFF och kan inte klippas. "
                "Avmarkera utsnitt för att hämta dem som hela filer.",
                Qgis.MessageLevel.Warning,
            )
        if missed:
            self._message(
                f"{len(missed)} valda rutor ligger utanför området och hoppas över.",
                Qgis.MessageLevel.Warning,
            )
        if not jobs:
            return None
        return jobs

    def _begin_download_ui(self) -> None:
        self.download_btn.setVisible(False)
        self.cancel_btn.setVisible(True)
        self.progress.setVisible(True)
        self.progress.setRange(0, 0)

    def _on_clip_progress(self, index: int, count: int, name: str, percent: int) -> None:
        self.progress.setRange(0, 100)
        self.progress.setValue(percent)
        self.progress_label.setText(f"Utsnitt {index} av {count}: {name} ({percent} %)")

    def _cancel(self) -> None:
        self.progress_label.setText("Avbryter…")
        if self._queue:
            self._queue.cancel()
        if self._clip_task:
            self._clip_task.cancel()

    def _on_download_progress(self, index: int, count: int, name: str, received: int, total: int) -> None:
        if total > 0:
            self.progress.setRange(0, 1000)
            self.progress.setValue(int(1000 * received / total))
        else:
            self.progress.setRange(0, 0)
        self.progress_label.setText(
            f"Fil {index} av {count}: {name} ({_format_bytes(received)} av {_format_bytes(total or None)})"
        )

    def _on_download_finished(self, paths: list, failures: list, cancelled: bool) -> None:
        queue, self._queue = self._queue, None
        if queue:
            queue.deleteLater()
        self._clip_task = None
        point_cloud_run, self._point_cloud_run = self._point_cloud_run, False
        self.download_btn.setVisible(True)
        self.cancel_btn.setVisible(False)
        self.progress.setVisible(False)
        self.progress_label.setText("")

        if self.add_to_project.isChecked():
            for path in paths:
                if path.lower().endswith((".laz", ".las")):
                    # COPC files are read natively; plain LAZ/LAS goes through PDAL.
                    provider = "copc" if path.lower().endswith(".copc.laz") else "pdal"
                    layer = QgsPointCloudLayer(path, Path(path).name.split(".")[0], provider)
                    kind = "punktmoln"
                else:
                    layer = QgsRasterLayer(path, Path(path).stem)
                    kind = "raster"
                if layer.isValid():
                    QgsProject.instance().addMapLayer(layer)
                else:
                    failures.append(f"{Path(path).name}: kunde inte öppnas som {kind}")

        # A point cloud download can take a long time, so its result stays until it is closed.
        duration = 0 if point_cloud_run else 8
        if failures:
            text = f"{len(paths)} filer hämtade, {len(failures)} misslyckades: " + "; ".join(failures[:3])
            level = Qgis.MessageLevel.Warning
        elif cancelled:
            text = f"Avbrutet. {len(paths)} filer hann hämtas."
            level = Qgis.MessageLevel.Warning
        else:
            text = f"{len(paths)} filer hämtade."
            level = Qgis.MessageLevel.Success
        if point_cloud_run:
            QgsMessageLog.logMessage(
                f"{text} Alla fel: " + "; ".join(failures) if failures else text, PLUGIN_NAME, level
            )
        job, self._metadata_job = self._metadata_job, None
        if job and not cancelled:
            self._fetch_metadata(job[0], job[1], text, level, duration)
            return
        self._message(text, level, duration)

    def _fetch_metadata(self, items: list[StacItem], output: Path, text: str, level, duration: int) -> None:
        """Save the seamline files once the images are done, then show one combined message."""
        task = MetadataTask(items, output)

        def done(paths: list, failures: list) -> None:
            self._metadata_task = None
            missing = sum(1 for i in items if not i.metadata_href)
            if self.add_to_project.isChecked():
                for path in paths:
                    layer = seamline_layer(path)
                    if layer.isValid():
                        QgsProject.instance().addMapLayer(layer)
                    else:
                        failures.append(f"{Path(path).name}: kunde inte öppnas som lager")
            note = f"{len(paths)} metadatafiler (sömlinjer) hämtade."
            if failures:
                note += f" {len(failures)} misslyckades: " + "; ".join(failures[:2])
            if missing:
                note += f" {missing} rutor saknar metadatafil."
            warn = bool(failures or missing)
            self._message(f"{text} {note}", Qgis.MessageLevel.Warning if warn else level, duration)

        task.completed.connect(done)
        self._metadata_task = task
        QgsApplication.taskManager().addTask(task)


def _item_geometry(item: StacItem) -> QgsGeometry:
    if item.geometry:
        geometry = QgsGeometry.fromWkt(_geojson_to_wkt(item.geometry))
        if not geometry.isNull():
            return geometry
    return QgsGeometry.fromRect(QgsRectangle(*item.bbox))


def _geojson_to_wkt(geometry: dict) -> str:
    """WKT for the simple polygon geometries STAC items use here."""
    if geometry.get("type") != "Polygon":
        return ""
    rings = [
        "(" + ", ".join(f"{x} {y}" for x, y, *_ in ring) + ")"
        for ring in geometry.get("coordinates", [])
    ]
    return f"POLYGON({', '.join(rings)})"

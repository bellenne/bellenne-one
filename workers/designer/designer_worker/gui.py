import base64
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAction, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QStyle,
    QSystemTrayIcon,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from . import VERSION
from .search import confirm, search
from .security import directory
from .state import State

STAGES = {
    "connecting": "Подключение",
    "idle": "Ожидание",
    "search": "Поиск",
    "indexing": "Индексация",
    "render": "Подготовка макетов",
    "publication": "Запрос публикации",
    "publishing": "Сохранение файлов",
    "complete": "Подтверждение результата",
    "success": "Макеты готовы",
    "partial": "Часть макетов готова",
    "manual": "Требуется ручная проверка",
    "paused": "Пауза выдачи",
    "checked": "Проверка завершена",
    "failed": "Техническая ошибка",
    "lease_lost": "Аренда истекла",
    "recovery": "Ожидание сверки",
    "connection_error": "Ошибка подключения",
    "heartbeat_error": "Ошибка heartbeat",
    "nas_unavailable": "Нет доступа к источнику",
    "index_ready": "Индекс обновлён",
    "stopped": "Служба остановлена",
}
REASONS = {
    None: "Найдено",
    "source_missing": "Совпадений нет",
    "source_ambiguous": "Требуется выбор",
    "source_conflict": "Артикул и название расходятся",
    "source_corrupt": "Файл повреждён",
    "dimensions": "Некорректные размеры",
    "quality": "Превышено увеличение",
    "color_profile": "Ошибка цветового профиля",
    "crop": "Проверьте кадрирование",
    "unsupported_file": "Формат не поддержан",
}
METHODS = {
    "direct": "проверка в корне",
    "exact": "точное имя",
    "sku": "артикул",
    "sku_title": "артикул и название",
    "keyboard": "раскладка",
    "alias": "подтверждённое имя",
    "fuzzy": "похожие названия",
    "title": "название",
    "none": "поиск",
}


def stamp(value):
    return datetime.fromtimestamp(value).strftime("%d.%m.%Y %H:%M:%S") if value else "—"


def table(headers):
    widget = QTableWidget(0, len(headers))
    widget.setHorizontalHeaderLabels(headers)
    widget.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    widget.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    widget.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
    widget.verticalHeader().hide()
    widget.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    widget.horizontalHeader().setSectionResizeMode(len(headers) - 1, QHeaderView.ResizeMode.Stretch)
    return widget


def fill(widget, rows):
    widget.setRowCount(len(rows))
    for i, values in enumerate(rows):
        for j, value in enumerate(values):
            cell = QTableWidgetItem(str(value))
            cell.setToolTip(str(value))
            widget.setItem(i, j, cell)


class Monitor(QMainWindow):
    def __init__(self, state):
        super().__init__()
        self.state = state
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.future = None
        self.request = ""
        self.method = ""
        self.previous_job = None
        self.setWindowTitle(f"BellenneDesigner · Воркер {VERSION}")
        self.resize(1020, 640)
        self.setMinimumSize(780, 480)
        self.setWindowIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_ComputerIcon))
        container = QWidget()
        self.setCentralWidget(container)
        page = QVBoxLayout(container)
        page.setContentsMargins(24, 22, 24, 22)
        page.setSpacing(14)
        top = QHBoxLayout()
        title = QLabel("Автодизайн")
        title.setObjectName("title")
        top.addWidget(title)
        top.addStretch()
        self.connection = QLabel()
        top.addWidget(self.connection)
        self.pause = QPushButton()
        self.pause.clicked.connect(self.toggle)
        top.addWidget(self.pause)
        self.reindex = QPushButton("Обновить индекс")
        self.reindex.clicked.connect(self.request_index)
        top.addWidget(self.reindex)
        page.addLayout(top)
        self.summary = QLabel()
        self.summary.setObjectName("panel")
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        page.addWidget(self.summary)
        self.tabs = QTabWidget()
        page.addWidget(self.tabs)
        finder = QWidget()
        layout = QVBoxLayout(finder)
        row = QHBoxLayout()
        self.query = QLineEdit()
        self.query.setPlaceholderText("Артикул или название исходника")
        self.query.returnPressed.connect(self.find)
        row.addWidget(self.query, 1)
        self.sizes = []
        for label in ("Ширина", "Высота"):
            box = QDoubleSpinBox()
            box.setRange(0, 100000)
            box.setSpecialValueText(label)
            box.setSuffix(" см")
            self.sizes.append(box)
            row.addWidget(box)
        self.submit = QPushButton("Найти")
        self.submit.setObjectName("primary")
        self.submit.clicked.connect(self.find)
        row.addWidget(self.submit)
        layout.addLayout(row)
        if self.state.get("mode") == "test":
            controls = QHBoxLayout()
            self.crop = QComboBox()
            for name, code in (
                ("Автокадр", "auto"),
                ("По центру", "center"),
                ("Убрать слева", "left"),
                ("Убрать справа", "right"),
                ("Убрать сверху", "top"),
                ("Убрать снизу", "bottom"),
                ("Вместить с искажением", None),
            ):
                self.crop.addItem(name, code)
            self.mirror = QCheckBox("Зеркало")
            self.markup = QCheckBox("Разметка")
            self.panel = QDoubleSpinBox()
            self.panel.setRange(0.01, 100000)
            self.panel.setValue(100)
            self.panel.setSuffix(" см")
            self.panel.setEnabled(False)
            self.markup.toggled.connect(self.panel.setEnabled)
            self.trial = QPushButton("Тестовый макет")
            self.trial.clicked.connect(self.request_trial)
            for control in (self.crop, self.mirror, self.markup, self.panel, self.trial):
                controls.addWidget(control)
            layout.addLayout(controls)
            self.trial_result = QLabel()
            self.trial_result.setTextFormat(Qt.TextFormat.PlainText)
            self.trial_result.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.trial_result.setWordWrap(True)
            layout.addWidget(self.trial_result)
        self.hits = table(["Сходство", "Размер, px", "Путь от корня"])
        layout.addWidget(self.hits)
        line = QHBoxLayout()
        self.message = QLabel("Поиск по локальному индексу")
        line.addWidget(self.message, 1)
        self.alias = QPushButton("Подтвердить псевдоним")
        self.alias.clicked.connect(self.confirm_alias)
        self.alias.setEnabled(False)
        self.hits.itemSelectionChanged.connect(self.validate_selection)
        self.query.textChanged.connect(self.validate_selection)
        line.addWidget(self.alias)
        layout.addLayout(line)
        self.tabs.addTab(finder, "Поиск")
        self.reports = table(["Строка", "Результат", "Метод", "Первый кандидат"])
        self.tabs.addTab(self.reports, "Последнее задание")
        if self.state.get("mode") == "test":
            proofs = QWidget()
            column = QVBoxLayout(proofs)
            self.proof_kind = QComboBox()
            self.proof_kind.currentIndexChanged.connect(self.show_proof)
            column.addWidget(self.proof_kind)
            self.proof_image = QLabel("Запустите тестовый макет")
            self.proof_image.setAlignment(Qt.AlignmentFlag.AlignCenter)
            column.addWidget(self.proof_image, 1)
            self.tabs.addTab(proofs, "Кадр и фрагменты")
        self.log = table(["Время", "Событие", "Подробности"])
        self.tabs.addTab(self.log, "Журнал")
        self.tray = QSystemTrayIcon(self.windowIcon(), self)
        menu = QMenu(self)
        for label, action in (("Открыть", self.restore), ("Закрыть монитор", self.quit_monitor)):
            option = QAction(label, self)
            option.triggered.connect(action)
            menu.addAction(option)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(
            lambda reason: self.restore() if reason == QSystemTrayIcon.ActivationReason.Trigger else None
        )
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray.show()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(1000)
        self.refresh()

    def restore(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def quit_monitor(self):
        self.tray.hide()
        self.timer.stop()
        self.pool.shutdown(wait=False, cancel_futures=True)
        QApplication.quit()

    def closeEvent(self, event):
        if self.tray.isVisible():
            self.hide()
            event.ignore()
        else:
            self.timer.stop()
            self.pool.shutdown(wait=False, cancel_futures=True)
            event.accept()

    def request_index(self):
        self.state.request_index()
        self.refresh()

    def request_trial(self):
        width, height = (box.value() for box in self.sizes)
        query = self.query.text().strip()
        if not query or not width or not height:
            self.message.setText("Укажите запрос и оба размера")
            return
        crop = self.crop.currentData()
        queued = self.state.request_trial(
            {
                "query": query,
                "width": width,
                "height": height,
                "crop_position": crop,
                "fit_all": crop is None,
                "mirror": self.mirror.isChecked(),
                "panel_markup": self.markup.isChecked(),
                "panel_width": self.panel.value() if self.markup.isChecked() else None,
            }
        )
        self.message.setText("Тест в очереди" if queued else "Тест уже ожидает запуска")

    def toggle(self):
        self.state.put(paused=not self.state.get("paused", False))
        self.refresh()

    def validate_selection(self):
        self.alias.setEnabled(
            self.hits.currentRow() >= 0
            and self.request == self.query.text().strip()
            and self.future is None
            and self.method == "fuzzy"
        )

    def confirm_alias(self):
        relative = self.hits.item(self.hits.currentRow(), 2).text()
        if (
            QMessageBox.question(self, "Подтверждение", f"Связать «{self.request}» с файлом {relative}?")
            == QMessageBox.StandardButton.Yes
        ):
            try:
                confirm(self.state, self.request, relative)
            except ValueError:
                self.message.setText("Индекс изменился. Повторите поиск.")
            else:
                self.find()

    def find(self):
        if self.future or not self.query.text().strip():
            return
        w, h = (box.value() for box in self.sizes)
        if bool(w) != bool(h):
            self.message.setText("Укажите обе стороны макета.")
            return
        self.request = self.query.text().strip()
        self.submit.setEnabled(False)
        self.alias.setEnabled(False)
        self.message.setText("Поиск…")
        self.future = self.pool.submit(search, self.state, self.request, w or 1, h or 1)
        QTimer.singleShot(40, self.collect)

    def collect(self):
        if not self.future.done():
            QTimer.singleShot(80, self.collect)
            return
        future, self.future = self.future, None
        self.submit.setEnabled(True)
        self.method = ""
        self.hits.setRowCount(0)
        try:
            result = future.result()
        except LookupError:
            self.message.setText("Ожидание первого полного обхода")
            return
        self.method = result["method"]
        self.message.setText(REASONS[result["reason"]] + " · " + METHODS[self.method])
        fill(
            self.hits,
            [(f"{r['score']:g}", f"{r['width']} × {r['height']}", r["path"]) for r in result["candidates"]],
        )

    def show_proof(self):
        value = self.proof_kind.currentData()
        if not value:
            self.proof_image.clear()
            return
        pix = QPixmap()
        pix.loadFromData(base64.b64decode(value))
        self.proof_image.setPixmap(
            pix.scaled(
                680, 330, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
            )
        )

    def refresh(self):
        index = self.state.get("index", {})
        stage = self.state.get("stage", "stopped")
        last = self.state.get("heartbeat")
        online = (
            self.state.get("connected")
            and last
            and time.time() - last < self.state.get("offline_seconds", 300)
        )
        mode = {"test": "Тест", "production": "Производство"}.get(self.state.get("mode"), "Профиль")
        self.connection.setText(f"{mode}  ·  " + ("One на связи" if online else "Нет связи с One"))
        self.pause.setText("Продолжить" if self.state.get("paused") else "Приостановить")
        self.reindex.setEnabled(not self.state.commands("pending") and stage != "indexing")
        if hasattr(self, "trial_result"):
            self.trial_result.setText(self.state.get("trial_result") or "")
        detail = STAGES.get(stage, stage)
        if stage == "indexing":
            detail += f" · {self.state.get('scanned', 0)} файлов"
        if job := self.state.get("job"):
            detail += f" · задание {job} · строка {self.state.get('row', 0)}"
        schedule = self.state.get("schedule")
        plan = ""
        if schedule:
            day, hour, zone = schedule
            plan = f"   ·   {['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс'][day]} {hour:02d}:00 ({zone})"
        self.summary.setText(
            f"{detail}    ·    Heartbeat  {stamp(last)}\n"
            f"Индекс  {index.get('count', 0)} файлов    ·    Ошибки чтения  {index.get('bad', 0)}    ·    {stamp(index.get('updated'))}{plan}\n"
            f"{index.get('root', 'Источник пока не задан')}"
        )
        self.tray.setToolTip("BellenneDesigner · " + detail)
        if self.tabs.currentWidget() == self.log:
            fill(
                self.log,
                [
                    (stamp(r["created"]), STAGES.get(r["code"], r["code"]), r["detail"])
                    for r in self.state.events()
                ],
            )
        if self.state.get("last_job") != self.previous_job:
            self.previous_job = self.state.get("last_job")
            if hasattr(self, "proof_kind"):
                self.proof_kind.clear()
                names = {
                    "source": "Исходник",
                    "crop": "Обрезка",
                    "result": "Результат",
                    "markup": "Разметка",
                    "fragments": "Фрагменты",
                }
                for role, image in self.state.get("trial_images", {}).items():
                    self.proof_kind.addItem(names[role], image)
            fill(
                self.reports,
                [
                    (
                        r["position"],
                        REASONS[r["reason"]],
                        METHODS[r["method"]],
                        r["candidates"][0]["path"] if r["candidates"] else "—",
                    )
                    for r in self.state.get("results", [])
                ],
            )


STYLE = """
QWidget {background:#0F1420;color:#F8FAFC;font:10pt 'Segoe UI';}
QLabel#title {font-size:21pt;font-weight:600;}
QLabel#panel {background:#1A2233;border-radius:10px;padding:16px;color:#CBD5E1;}
QPushButton,QLineEdit,QDoubleSpinBox,QTabBar::tab,QMenu::item {background:#1A2233;padding:9px 13px;border:1px solid #334055;border-radius:6px;}
QPushButton:hover,QMenu::item:selected,QTabBar::tab:selected {background:#2A3346;}
QPushButton:disabled {color:#73829B;}
QPushButton#primary {background:#2563EB;}
QLineEdit:focus,QDoubleSpinBox:focus,QPushButton:focus {border:1px solid #A855F7;}
QTableWidget,QTabWidget::pane {border:1px solid #2A3346;gridline-color:#2A3346;selection-background-color:#253951;}
QHeaderView::section {background:#1A2233;color:#AAB3C2;border:none;padding:9px;}
"""


def main():
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE)
    root = directory()
    try:
        profile = json.loads((root / "profile.json").read_text(encoding="utf-8"))
        state = State(root / profile["database"])
    except (OSError, ValueError, KeyError):
        QMessageBox.warning(None, "BellenneDesigner", "Сначала настройте профиль службы и доступ к нему.")
        return 1
    monitor = Monitor(state)
    monitor.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())

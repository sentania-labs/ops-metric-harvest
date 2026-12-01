"""Small Lattice-backed native widgets shared by the three areas."""
from PySide6.QtCore import Qt, QPointF
from PySide6.QtGui import QPainter, QPen
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
                             QGroupBox, QTableWidget, QTableWidgetItem, QHeaderView, QAbstractItemView)


def label(text='', title=False):
    widget = QLabel(text)
    widget.setTextFormat(Qt.PlainText)
    widget.setWordWrap(True)
    widget.setAlignment(Qt.AlignTop | Qt.AlignLeft)
    widget.setTextInteractionFlags(Qt.TextSelectableByMouse)
    if title:
        widget.setProperty("heading", True)
        font = widget.font()
        font.setBold(True)
        font.setPointSize(14)
        widget.setFont(font)
    return widget


def button(text, callback):
    widget = QPushButton(text)
    widget.clicked.connect(callback)
    return widget


def pane(title):
    widget = QGroupBox(title)
    layout = QVBoxLayout(widget)
    layout.setContentsMargins(14, 20, 14, 14)
    layout.setSpacing(10)
    return widget, layout


def table(headers):
    widget = QTableWidget(0, len(headers))
    widget.setHorizontalHeaderLabels(headers)
    widget.verticalHeader().hide()
    widget.setAlternatingRowColors(True)
    widget.setSelectionBehavior(QAbstractItemView.SelectRows)
    widget.setSelectionMode(QAbstractItemView.SingleSelection)
    widget.setEditTriggers(QAbstractItemView.NoEditTriggers)
    widget.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
    widget.horizontalHeader().setStretchLastSection(True)
    widget.setSortingEnabled(False)
    return widget


def fill_table(widget, rows):
    widget.blockSignals(True)
    widget.setRowCount(len(rows))
    for r, row in enumerate(rows):
        for c, text in enumerate(row):
            item = QTableWidgetItem(str(text) if text is not None else '')
            item.setToolTip(item.text())
            widget.setItem(r, c, item)
    widget.resizeColumnsToContents()
    for c in range(widget.columnCount()):
        widget.setColumnWidth(c, min(360, widget.columnWidth(c)))
    widget.blockSignals(False)


class QueryBar(QWidget):
    def __init__(self):
        super().__init__()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.message = label()
        self.cancel = QPushButton('Cancel query')
        self.retry = QPushButton('Retry')
        layout.addWidget(self.message, 1)
        layout.addWidget(self.cancel)
        layout.addWidget(self.retry)
        self.cancel.hide()
        self.retry.hide()
        self.hide()
        self.retry_action = None
        self.cancel_action = None
        self.cancel.clicked.connect(lambda: self.cancel_action and self.cancel_action())
        self.retry.clicked.connect(lambda: self.retry_action and self.retry_action())

    def running(self, text, cancel):
        self.show()
        self.message.setText(text)
        def request_cancel():
            cancel()
            self.message.setText('Cancelling query. Waiting for the current request.')
        self.cancel_action = request_cancel
        self.cancel.show()
        self.retry.hide()

    def finish(self, text='', retry=None):
        self.setVisible(bool(text) or retry is not None)
        self.message.setText(text)
        self.cancel.hide()
        self.retry_action = retry
        self.retry.setVisible(retry is not None)


class Sparkline(QWidget):
    """Timestamp-spaced preview, using the active Lattice palette."""
    def __init__(self):
        super().__init__()
        self.points = []
        self.setFixedHeight(80)

    def set_points(self, points):
        self.points = points
        self.update()

    def paintEvent(self, event):
        if len(self.points) < 2:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(self.palette().highlight().color(), 2))
        xmin, xmax = self.points[0][0], self.points[-1][0]
        ymin, ymax = min(p[1] for p in self.points), max(p[1] for p in self.points)
        points = [QPointF(4 + (x-xmin)/max(1, xmax-xmin)*(self.width()-8),
                          self.height()-4 - (y-ymin)/(ymax-ymin or 1)*(self.height()-8)) for x,y in self.points]
        for a,b in zip(points, points[1:]):
            painter.drawLine(a,b)

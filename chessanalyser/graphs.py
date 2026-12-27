"""Evaluation graph and time-usage graph. Click a point to jump to that ply."""
from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QToolTip, QWidget

from .analysis import COLOR, format_clock
from .theme import side_colors


class _PlyGraph(QWidget):
    ply_clicked = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.current = 0
        self.count = 0  # number of plies (positions = count + 1)
        self.labels: list[str] = []  # tooltip prefix per ply, e.g. '12. Nf3'
        self.setMinimumHeight(110)
        self.setMouseTracking(True)

    def set_current(self, ply: int) -> None:
        self.current = ply
        self.update()

    def _x(self, ply: int) -> float:
        n = max(1, self.count)
        return 2 + (self.width() - 4) * ply / n

    def _ply_at(self, x: float) -> int:
        n = max(1, self.count)
        return max(0, min(self.count, round((x - 2) / max(1, self.width() - 4) * n)))

    def mousePressEvent(self, event) -> None:
        if self.count and event.button() == Qt.MouseButton.LeftButton:
            self.ply_clicked.emit(self._ply_at(event.position().x()))

    def mouseMoveEvent(self, event) -> None:
        if not self.count:
            return
        ply = self._ply_at(event.position().x())
        text = self.tooltip(ply)
        if text:
            QToolTip.showText(event.globalPosition().toPoint(), text, self)

    def tooltip(self, ply: int) -> str:
        return ""

    def _bg(self, p: QPainter) -> None:
        pal = self.palette()
        p.fillRect(self.rect(), pal.base())

    def _cursor(self, p: QPainter) -> None:
        if self.count:
            p.setPen(QPen(QColor(220, 120, 20), 1.5))
            x = self._x(self.current)
            p.drawLine(QPointF(x, 0), QPointF(x, self.height()))


class EvalGraph(_PlyGraph):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.wins: list[float | None] = []  # White's win chance per position
        self.scores: list[str] = []
        self.marks: dict[int, str] = {}  # ply -> classification

    def set_data(self, wins: list[float | None], scores: list[str], marks: dict[int, str],
                 labels: list[str]) -> None:
        self.wins, self.scores, self.marks, self.labels = wins, scores, marks, labels
        self.count = len(wins) - 1 if wins else 0
        self.update()

    def tooltip(self, ply: int) -> str:
        if ply >= len(self.wins):
            return ""
        label = self.labels[ply] if ply < len(self.labels) else ""
        score = self.scores[ply] if ply < len(self.scores) else ""
        return f"{label}  {score}".strip()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        paint_eval(p, QRectF(self.rect()), self.wins, self.marks)
        self._cursor(p)
        if not self.count or all(w is None for w in self.wins):
            p.setPen(side_colors(self.palette())[2])
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "No analysis yet")
        p.end()


def paint_eval(p: QPainter, rect: QRectF, wins: list[float | None], marks: dict[int, str],
               dot: float = 4.0) -> None:
    """Draw an eval graph (White's win chance per ply) into rect. Shared by the big and mini graphs."""
    dark, _mid, light = side_colors()
    p.fillRect(rect, dark)
    n = max(1, len(wins) - 1)

    def x(i: int) -> float:
        return rect.left() + 2 + (rect.width() - 4) * i / n

    def y(w: float) -> float:
        return rect.top() + 2 + (rect.height() - 4) * (1 - w / 100)

    mid = y(50)
    if len(wins) > 1 and any(w is not None for w in wins):
        path = QPainterPath(QPointF(x(0), rect.bottom()))
        last_y = mid
        for i, w in enumerate(wins):
            last_y = y(w) if w is not None else last_y
            path.lineTo(QPointF(x(i), last_y))
        path.lineTo(QPointF(x(len(wins) - 1), rect.bottom()))
        path.closeSubpath()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(light)
        p.drawPath(path)
        for ply, cls in marks.items():
            w = wins[ply] if ply < len(wins) else None
            if w is None:
                continue
            p.setPen(QPen(QColor("white"), 1))
            p.setBrush(QColor(COLOR[cls]))
            p.drawEllipse(QPointF(x(ply), y(w)), dot, dot)
    p.setPen(QPen(QColor(128, 128, 128, 160), 1, Qt.PenStyle.DashLine))
    p.drawLine(QPointF(rect.left(), mid), QPointF(rect.right(), mid))


class TimeGraph(_PlyGraph):
    """Bars: time spent per move. White moves point up, Black moves down."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.spent: list[float | None] = []
        self.clocks: list[float | None] = []

    def set_data(self, spent: list[float | None], clocks: list[float | None], labels: list[str]) -> None:
        self.spent, self.clocks, self.labels = spent, clocks, labels
        self.count = len(spent) - 1 if spent else 0
        self.update()

    def tooltip(self, ply: int) -> str:
        if ply == 0 or ply >= len(self.spent) or self.spent[ply] is None:
            return ""
        label = self.labels[ply] if ply < len(self.labels) else ""
        return f"{label}  spent {self.spent[ply]:.1f}s, left {format_clock(self.clocks[ply])}"

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        dark, grey, light = side_colors(self.palette())
        p.fillRect(self.rect(), dark)
        mid = self.height() / 2
        values = [s for s in self.spent if s is not None]
        if values and self.count:
            top = max(values) or 1
            bar_w = max(1.0, (self.width() - 8) / max(1, self.count) * 0.7)
            for ply in range(1, len(self.spent)):
                s = self.spent[ply]
                if s is None:
                    continue
                h = (mid - 4) * s / top
                x = self._x(ply) - bar_w / 2
                white = ply % 2 == 1
                rect = QRectF(x, mid - h, bar_w, h) if white else QRectF(x, mid, bar_w, h)
                p.fillRect(rect, light if white else grey)
        else:
            p.setPen(light)
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "No clock data")
        p.setPen(QPen(QColor(128, 128, 128, 160), 1))
        p.drawLine(QPointF(0, mid), QPointF(self.width(), mid))
        self._cursor(p)
        p.end()

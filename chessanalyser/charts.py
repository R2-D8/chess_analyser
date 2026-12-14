"""Charts for the stats page: lines, columns and rows with bars. Hover for details, click to see the games."""
from __future__ import annotations

import math
from bisect import bisect_left
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFontMetricsF, QPainter, QPainterPath, QPalette, QPen
from PySide6.QtWidgets import QSizePolicy, QToolTip, QWidget

# Chart colours for light and dark themes (checked for colour blindness)
SERIES = {"blue": ("#257de0", "#338ced"), "orange": ("#f47230", "#e76624"),
          "aqua": ("#00b894", "#00a888"), "yellow": ("#f2a600", "#d28e05")}
CLASS_COLOR = {"rapid": "blue", "blitz": "orange", "bullet": "aqua", "daily": "yellow"}


MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def month_name(when: datetime) -> str:
    """Not strftime's %b: that follows the system language, and the app is in English."""
    return MONTHS[when.month - 1]


class Chart(QWidget):
    """Colours from the app theme; `clicked` gives what the clicked mark stands for."""
    clicked = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self._hover: Any = None

    def dark(self) -> bool:
        return self.palette().color(QPalette.ColorRole.Base).lightness() < 128

    def ink(self, strength: float = 1.0) -> QColor:
        """Text colour mixed with the background: 1 = text, 0 = invisible."""
        a, b = self.palette().color(QPalette.ColorRole.Text), self.palette().color(QPalette.ColorRole.Base)
        return QColor(*(round(x * strength + y * (1 - strength))
                        for x, y in zip(a.getRgb()[:3], b.getRgb()[:3])))

    def color(self, name: str) -> QColor:
        return QColor(SERIES[name][self.dark()] if name in SERIES else name)

    # --- hover and click ---
    def hit(self, pos: QPointF) -> tuple[Any, str, Any] | None:
        """(mark, tooltip, payload for `clicked` or None) under the mouse."""
        return None

    def mouseMoveEvent(self, event) -> None:
        found = self.hit(event.position())
        mark = found[0] if found else None
        if mark != self._hover:
            self._hover = mark
            self.update()
        self.setCursor(Qt.CursorShape.PointingHandCursor if found and found[2] else Qt.CursorShape.ArrowCursor)
        if found and found[1]:
            QToolTip.showText(event.globalPosition().toPoint(), found[1], self)
        else:
            QToolTip.hideText()

    def leaveEvent(self, _event) -> None:
        self._hover = None
        self.update()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            found = self.hit(event.position())
            if found and found[2]:
                self.clicked.emit(found[2])

    def _empty(self, p: QPainter, text: str) -> None:
        p.setPen(self.ink(0.6))
        p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, text)


def nice_ticks(lo: float, hi: float, n: int = 4) -> list[float]:
    """Round numbers covering lo..hi."""
    least = max(hi - lo, 1e-9) / n
    power = 10.0 ** math.floor(math.log10(least))
    sizes = (1, 2, 2.5, 5, 10) if power >= 10 else (1, 2, 5, 10)
    step = next(m * power for m in sizes if m * power >= least * 0.999)
    first = int(lo // step)
    ticks = [first * step]
    while ticks[-1] < hi - 1e-9:
        ticks.append(ticks[-1] + step)
    return ticks


@dataclass
class Series:
    name: str
    color: str
    points: list[tuple[float, float, str, Any]] = field(default_factory=list)  # x, y, tooltip, payload


class LineChart(Chart):
    """x is a timestamp, or with `dates` a position 0, 1, 2… whose date is given there."""

    def __init__(self, height: int = 220, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(height)
        self.series: list[Series] = []
        self.dates: list[float] | None = None
        self.fmt = "{:,.0f}"
        self.floor: float | None = None
        self.empty = "No games"

    def set_data(self, series: list[Series], dates: list[float] | None = None, fmt: str = "{:,.0f}",
                 floor: float | None = None, empty: str = "No games") -> None:
        """floor: the lowest value the axis must show (None: fit the data)."""
        self.series = [s for s in series if s.points]
        self.dates, self.fmt, self.floor, self.empty = dates, fmt, floor, empty
        self._hover = None
        self.update()

    def _layout(self) -> None:
        ys = [pt[1] for s in self.series for pt in s.points]
        xs = [pt[0] for s in self.series for pt in (s.points[0], s.points[-1])]
        lo, hi = min(ys), max(ys)
        if self.floor is not None:
            lo = min(lo, self.floor)
        if hi - lo < 1e-6:
            lo, hi = (lo - 1, hi + 1) if self.floor is None else (lo, lo + 1)
        self.ticks = nice_ticks(lo, hi)
        self.y0, self.y1 = self.ticks[0], self.ticks[-1]
        self.x0, self.x1 = min(xs), max(xs)
        fm = QFontMetricsF(self.font())
        left = max(fm.horizontalAdvance(self._tick(t)) for t in self.ticks) + 10
        top = fm.height() + 10 if len(self.series) > 1 else 8
        right = fm.horizontalAdvance(self.fmt.format(max(ys))) + 14
        self.plot = QRectF(left, top, max(10, self.width() - left - right), self.height() - top - fm.height() - 8)

    def _tick(self, v: float) -> str:
        return f"{v:,.0f}" if self.ticks[-1] - self.ticks[0] >= 3 else f"{v:.2f}".rstrip("0").rstrip(".")

    def _pos(self, x: float, y: float) -> QPointF:
        w = (x - self.x0) / (self.x1 - self.x0) if self.x1 > self.x0 else 0.5
        h = (y - self.y0) / (self.y1 - self.y0)
        return QPointF(self.plot.left() + w * self.plot.width(), self.plot.bottom() - h * self.plot.height())

    def hit(self, pos: QPointF):
        if not self.series:
            return None
        self._layout()
        if not self.plot.adjusted(-8, -8, 8, 8).contains(pos):
            return None
        x = self.x0 + (pos.x() - self.plot.left()) / self.plot.width() * (self.x1 - self.x0)
        best = None
        for i, s in enumerate(self.series):
            k = bisect_left(s.points, x, key=lambda pt: pt[0])
            for j in range(max(0, k - 2), min(len(s.points), k + 2)):
                d = self._pos(*s.points[j][:2]) - pos
                dist = d.x() ** 2 + 0.15 * d.y() ** 2  # mostly the nearest in x, then the nearest line
                if best is None or dist < best[0]:
                    best = (dist, (i, j))
        i, j = best[1]
        return (i, j), self.series[i].points[j][2], self.series[i].points[j][3]

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if not self.series:
            self._empty(p, self.empty)
            return
        self._layout()
        fm = QFontMetricsF(self.font())
        base = self.palette().color(QPalette.ColorRole.Base)
        for t in self.ticks:
            y = self._pos(self.x0, t).y()
            p.setPen(QPen(self.ink(0.14), 1))
            p.drawLine(QPointF(self.plot.left(), y), QPointF(self.plot.right(), y))
            p.setPen(self.ink(0.65))
            p.drawText(QRectF(0, y - 10, self.plot.left() - 8, 20),
                       Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, self._tick(t))
        self._draw_dates(p, fm)
        if len(self.series) > 1:
            x = self.plot.left()
            for s in self.series:
                p.setPen(QPen(self.color(s.color), 2))
                p.drawLine(QPointF(x, fm.height() / 2 + 1), QPointF(x + 14, fm.height() / 2 + 1))
                p.setPen(self.ink(0.85))
                p.drawText(QPointF(x + 19, fm.ascent() + 1), s.name)
                x += 36 + fm.horizontalAdvance(s.name)
        ends: list[float] = []
        for s in self.series:
            color = self.color(s.color)
            path = QPainterPath(self._pos(*s.points[0][:2]))
            for pt in s.points[1:]:
                path.lineTo(self._pos(*pt[:2]))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(color, 2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            p.drawPath(path)
            end = self._pos(*s.points[-1][:2])
            self._dot(p, end, color, base)
            if all(abs(end.y() - y) >= fm.height() for y in ends):  # no overlapping numbers: the tooltip has them
                ends.append(end.y())
                p.setPen(self.ink())
                p.drawText(QPointF(end.x() + 9, end.y() + fm.ascent() / 2 - 1), self.fmt.format(s.points[-1][1]))
        if self._hover is not None:
            i, j = self._hover
            at = self._pos(*self.series[i].points[j][:2])
            p.setPen(QPen(self.ink(0.4), 1))
            p.drawLine(QPointF(at.x(), self.plot.top()), QPointF(at.x(), self.plot.bottom()))
            self._dot(p, at, self.color(self.series[i].color), base)

    def _dot(self, p: QPainter, at: QPointF, color: QColor, ring: QColor) -> None:
        p.setPen(QPen(ring, 2))
        p.setBrush(color)
        p.drawEllipse(at, 5, 5)

    def _draw_dates(self, p: QPainter, fm: QFontMetricsF) -> None:
        n = max(2, min(7, int(self.plot.width() // 110)))
        if self.x1 == self.x0:
            xs = [self.x0]
        elif self.dates is not None:
            n = min(n, len(self.dates))
            xs = [round(self.x0 + (self.x1 - self.x0) * i / (n - 1)) for i in range(n)]
        else:
            xs = [self.x0 + (self.x1 - self.x0) * i / (n - 1) for i in range(n)]
        times = xs if self.dates is None else [self.dates[int(x)] for x in xs]
        long = times[-1] - times[0] > 200 * 86400
        p.setPen(self.ink(0.65))
        last = ""
        for x, t in zip(xs, times):
            when = datetime.fromtimestamp(t)
            text = f"{month_name(when)} {when.year}" if long else f"{when.day} {month_name(when)}"
            if text == last:
                continue
            last = text
            w = fm.horizontalAdvance(text)
            at = min(max(0.0, self._pos(x, self.y0).x() - w / 2), self.width() - w)
            p.drawText(QPointF(at, self.height() - fm.descent() - 1), text)


@dataclass
class Column:
    label: str
    parts: list[tuple[float, str]]  # (value, colour), from the bottom up
    tip: str
    payload: Any = None
    weak: bool = False  # drawn faded: too few games to mean much


class ColumnChart(Chart):
    def __init__(self, height: int = 180, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(height)
        self.columns: list[Column] = []
        self.legend: list[tuple[str, str]] = []
        self.percent = False

    def set_data(self, columns: list[Column], percent: bool = False,
                 legend: list[tuple[str, str]] | None = None) -> None:
        """percent: the axis is 0–100% with a line at 50%."""
        self.columns, self.percent, self.legend = columns, percent, legend or []
        self._hover = None
        self.update()

    def _layout(self) -> None:
        top = max((sum(v for v, _ in c.parts) for c in self.columns), default=0)
        self.ticks = [0, 50, 100] if self.percent else [t for t in nice_ticks(0, max(top, 1)) if t == int(t)]
        fm = QFontMetricsF(self.font())
        left = max(fm.horizontalAdvance(self._tick(t)) for t in self.ticks) + 10
        head = fm.height() + 10 if self.legend else 8
        self.plot = QRectF(left, head, max(10, self.width() - left - 4), self.height() - head - fm.height() - 8)

    def _tick(self, t: float) -> str:
        return f"{t:,.0f}{'%' if self.percent else ''}"

    def hit(self, pos: QPointF):
        if not self.columns:
            return None
        self._layout()
        if not self.plot.adjusted(0, 0, 0, 24).contains(pos):
            return None
        i = min(len(self.columns) - 1, int((pos.x() - self.plot.left()) / self.plot.width() * len(self.columns)))
        return i, self.columns[i].tip, self.columns[i].payload

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if not any(sum(v for v, _ in c.parts) or c.payload for c in self.columns):
            self._empty(p, "No games")
            return
        self._layout()
        fm = QFontMetricsF(self.font())
        plot, high = self.plot, self.ticks[-1]
        if self.legend:
            draw_legend(self, p, plot.left(), fm.height() / 2 + 1, self.legend)
        for t in self.ticks:
            y = plot.bottom() - plot.height() * t / high
            p.setPen(QPen(self.ink(0.14), 1))
            p.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            p.setPen(self.ink(0.65))
            p.drawText(QRectF(0, y - 10, plot.left() - 8, 20),
                       Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, self._tick(t))
        slot = plot.width() / len(self.columns)
        width = max(1.0, min(24.0, slot * 0.7))
        free = 0.0  # where the next label may start
        for i, c in enumerate(self.columns):
            x = plot.left() + slot * (i + 0.5)
            if i == self._hover:
                p.fillRect(QRectF(x - slot / 2, plot.top(), slot, plot.height()), self.ink(0.08))
            p.setOpacity(0.4 if c.weak else 1.0)
            y = plot.bottom()
            parts = [(v, col) for v, col in c.parts if v > 0]
            if not parts and c.payload is not None:
                p.fillRect(QRectF(x - width / 2, y - 2, width, 2), self.color(c.parts[0][1]))  # games, but 0%
            for k, (v, col) in enumerate(parts):
                h = plot.height() * v / high
                gap = 2 if k < len(parts) - 1 and h > 4 else 0
                bar(p, QRectF(x - width / 2, y - h + gap, width, h - gap), self.color(col),
                    "top" if k == len(parts) - 1 else "")
                y -= h
            p.setOpacity(1.0)
            half = fm.horizontalAdvance(c.label) / 2
            if c.label and x - half >= free:
                free = x + half + 8
                p.setPen(self.ink(0.65))
                p.drawText(QRectF(x - 60, plot.bottom() + 4, 120, fm.height() + 2), Qt.AlignmentFlag.AlignHCenter,
                           c.label)
        if self.percent:
            y = plot.center().y()
            p.setPen(QPen(self.ink(0.6), 1.5, Qt.PenStyle.DashLine))
            p.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))


def bar(p: QPainter, rect: QRectF, color: QColor, round_end: str) -> None:
    """A bar whose data end ('top' or 'right') has round corners."""
    path = QPainterPath()
    if round_end:
        r = min(4.0, rect.width() / 2, rect.height() / 2)
        path.addRoundedRect(rect, r, r)
        square = QRectF(rect)
        if round_end == "top":
            square.setTop(rect.bottom() - rect.height() / 2)
        else:
            square.setWidth(rect.width() / 2)
        other = QPainterPath()
        other.addRect(square)
        path = path.united(other)
    else:
        path.addRect(rect)
    p.fillPath(path, color)


def draw_legend(chart: Chart, p: QPainter, x: float, y: float, items: list[tuple[str, str]]) -> None:
    fm = QFontMetricsF(chart.font())
    for name, color in items:
        bar(p, QRectF(x, y - 5, 10, 10), chart.color(color), "")
        p.setPen(chart.ink(0.75))
        p.drawText(QPointF(x + 15, y + fm.ascent() / 2 - 1), name)
        x += 30 + fm.horizontalAdvance(name)


@dataclass
class BarRow:
    label: str
    parts: list[tuple[float, str]]  # (value, colour) from left to right
    cells: list[str]  # numbers in the columns on the right
    tip: str = ""
    payload: Any = None
    weak: bool = False


class RowsChart(Chart):
    """A small table: label, bar, numbers. Bars are shares of a whole, or lengths on one scale."""
    ROW = 26

    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows: list[BarRow] = []
        self.heads: list[str] = []
        self.legend: list[tuple[str, str]] = []
        self.shares = True
        self.empty = "No games"
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_data(self, rows: list[BarRow], heads: list[str], legend: list[tuple[str, str]] | None = None,
                 shares: bool = True, empty: str = "No games") -> None:
        """shares: every bar is as long as the others and split into its parts."""
        self.rows, self.heads, self.legend, self.shares, self.empty = rows, heads, legend or [], shares, empty
        self._hover = None
        self.updateGeometry()
        self.update()

    def sizeHint(self) -> QSize:
        return QSize(420, self.ROW * (max(1, len(self.rows)) + 1))

    def minimumSizeHint(self) -> QSize:
        return QSize(320, self.sizeHint().height())

    def hit(self, pos: QPointF):
        i = int(pos.y() // self.ROW) - 1
        if 0 <= i < len(self.rows):
            return i, self.rows[i].tip, self.rows[i].payload
        return None

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if not self.rows:
            self._empty(p, self.empty)
            return
        fm = QFontMetricsF(self.font())
        widths = [max(fm.horizontalAdvance(t) for t in (h, *(r.cells[i] for r in self.rows))) + 14
                  for i, h in enumerate(self.heads)]
        left = min(max(fm.horizontalAdvance(r.label) for r in self.rows) + 14, self.width() * 0.42)
        right = self.width() - sum(widths)
        space = max(20.0, right - left - 4)
        if self.legend:
            draw_legend(self, p, left, self.ROW / 2, self.legend)
        p.setPen(self.ink(0.65))
        x = right
        for w, h in zip(widths, self.heads):
            p.drawText(QRectF(x, 0, w, self.ROW), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, h)
            x += w
        longest = max((sum(v for v, _ in r.parts) for r in self.rows), default=0) or 1
        for i, r in enumerate(self.rows):
            y = self.ROW * (i + 1)
            if i == self._hover and r.payload:
                p.fillRect(QRectF(0, y, self.width(), self.ROW), self.ink(0.08))
            p.setPen(self.ink(0.6 if r.weak else 1.0))
            p.drawText(QRectF(2, y, left - 10, self.ROW), Qt.AlignmentFlag.AlignVCenter,
                       fm.elidedText(r.label, Qt.TextElideMode.ElideRight, left - 12))
            x = right
            for w, c in zip(widths, r.cells):
                p.drawText(QRectF(x, y, w, self.ROW), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, c)
                x += w
            total = sum(v for v, _ in r.parts)
            parts = [(v, c) for v, c in r.parts if v > 0]
            p.setOpacity(0.5 if r.weak else 1.0)
            x = left
            for k, (v, c) in enumerate(parts):
                w = space * v / (total if self.shares else longest)
                gap = 2 if k < len(parts) - 1 and w > 3 else 0
                bar(p, QRectF(x, y + 7, max(1.0, w - gap), self.ROW - 14), self.color(c),
                    "right" if k == len(parts) - 1 else "")
                x += w
            p.setOpacity(1.0)

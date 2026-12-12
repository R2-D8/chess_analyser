"""Classification badges: coloured circle with a white glyph (chess.com-like)."""
from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPainterPath, QPen, QPixmap

from . import analysis as an

# monochrome symbol fonts first, so glyphs like 👍 draw in white instead of as colour emoji
_SYMBOL_FAMILIES = ["Noto Sans Symbols 2", "Noto Sans Symbols", "DejaVu Sans", "Noto Sans"]


def paint_badge(p: QPainter, center: QPointF, r: float, cls: str, outline: bool = True) -> None:
    p.save()
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(QPen(QColor("white"), max(1.0, r * 0.12)) if outline else Qt.PenStyle.NoPen)
    p.setBrush(QColor(an.COLOR.get(cls, "#888888")))
    p.drawEllipse(center, r, r)
    if cls == an.BOOK:
        _paint_book(p, center, r)
    elif cls == an.EXCELLENT and an.STYLE == "chesscom":
        _paint_thumb(p, center, r)
    else:
        symbol = an.SYMBOL.get(cls, "")
        font = QFont()
        font.setFamilies(_SYMBOL_FAMILIES + [QFont().family()])
        font.setBold(True)
        size = r * (1.05 if len(symbol) == 1 else 0.95)
        font.setPixelSize(max(6, int(size)))
        p.setFont(font)
        p.setPen(QColor("white"))
        p.drawText(QRectF(center.x() - r, center.y() - r, 2 * r, 2 * r), Qt.AlignmentFlag.AlignCenter, symbol)
    p.restore()


def _paint_book(p: QPainter, c: QPointF, r: float) -> None:
    """A small open book."""
    w, h = r * 0.62, r * 0.55
    path = QPainterPath()
    # left page
    path.moveTo(c.x(), c.y() - h * 0.75)
    path.lineTo(c.x() - w, c.y() - h)
    path.lineTo(c.x() - w, c.y() + h * 0.8)
    path.lineTo(c.x(), c.y() + h)
    path.closeSubpath()
    # right page
    path.moveTo(c.x(), c.y() - h * 0.75)
    path.lineTo(c.x() + w, c.y() - h)
    path.lineTo(c.x() + w, c.y() + h * 0.8)
    path.lineTo(c.x(), c.y() + h)
    path.closeSubpath()
    p.setPen(QPen(QColor(an.COLOR.get(an.BOOK, "#888")), max(1.0, r * 0.1)))
    p.setBrush(QColor("white"))
    p.drawPath(path)


def _paint_thumb(p: QPainter, c: QPointF, r: float) -> None:
    """A small white thumbs-up (drawn, so it doesn't depend on emoji fonts)."""
    x, y = c.x(), c.y()
    path = QPainterPath()
    path.addRoundedRect(QRectF(x - r * 0.58, y - r * 0.08, r * 0.24, r * 0.62), r * 0.05, r * 0.05)  # cuff
    path.addRoundedRect(QRectF(x - r * 0.28, y - r * 0.12, r * 0.80, r * 0.66), r * 0.16, r * 0.16)  # fist
    thumb = QPainterPath()
    thumb.moveTo(x - r * 0.26, y - r * 0.02)
    thumb.lineTo(x - r * 0.02, y - r * 0.62)
    thumb.quadTo(x + r * 0.16, y - r * 0.70, x + r * 0.16, y - r * 0.48)
    thumb.lineTo(x + r * 0.08, y - r * 0.10)
    thumb.closeSubpath()
    path = path.united(thumb)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("white"))
    p.drawPath(path)


def badge_icon(cls: str, size: int = 16) -> QIcon:
    pm = QPixmap(size * 2, size * 2)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    paint_badge(p, QPointF(size, size), size * 0.95, cls, outline=False)
    p.end()
    pm.setDevicePixelRatio(2)
    return QIcon(pm)

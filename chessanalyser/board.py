"""Chess board widget (drag & click moves, engine arrows, move markers) and eval bar."""
from __future__ import annotations

import math
from dataclasses import dataclass

import chess
import chess.svg
from PySide6.QtCore import QByteArray, QEasingCurve, QPoint, QPointF, QPropertyAnimation, QRectF, Qt, \
    QVariantAnimation, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPainterPath, QPixmap, QPolygonF
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QHBoxLayout, QLabel, QMenu, QSizePolicy, QVBoxLayout, QWidget

ARROW_COLOR = QColor(0, 48, 136, 170)
LAST_MOVE = QColor(155, 199, 0, 105)
SELECTED = QColor(20, 85, 30, 120)
DOT = QColor(20, 85, 30, 110)

SLIDE_MS = 180  # how long a piece takes to slide to its new square

_svg_cache: dict[str, QSvgRenderer] = {}


@dataclass
class _Slide:
    """A piece on its way to a square. start: (file, rank), fractional if it was already moving."""
    start: tuple[float, float]
    piece: chess.Piece  # as drawn on the way: a promoting pawn is still a pawn
    captured: chess.Piece | None = None  # stays on the target square until the piece arrives


def piece_pixmap(piece: chess.Piece, size: int, dpr: float) -> QPixmap:
    sym = piece.symbol()
    renderer = _svg_cache.get(sym)
    if renderer is None:
        renderer = QSvgRenderer(QByteArray(chess.svg.piece(piece).encode()))
        _svg_cache[sym] = renderer
    px = max(1, int(size * dpr))
    pm = QPixmap(px, px)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    renderer.render(p, QRectF(0, 0, px, px))
    p.end()
    pm.setDevicePixelRatio(dpr)
    return pm


class BoardWidget(QWidget):
    move_made = Signal(object)  # chess.Move
    edited = Signal(object)  # chess.Board (edit mode: pieces placed, moved or removed)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.board = chess.Board()
        self.flipped = False
        self.last_move: chess.Move | None = None
        self.arrows: list[tuple[chess.Square, chess.Square, float]] = []  # from, to, width 0..1
        self.marker: tuple[chess.Square, str] | None = None  # square, classification
        self.show_coords = True
        self.show_eval_bar = True
        self.eval_win: float | None = None  # White's win chance, for the eval bar
        self.eval_label = ""
        self.light = QColor("#f0d9b5")
        self.dark = QColor("#b58863")
        self.selected: chess.Square | None = None
        self._drag_from: chess.Square | None = None
        self._drag_pos: QPointF | None = None
        self._pix: dict[tuple[str, int], QPixmap] = {}
        # pieces slide to their new squares when the position changes
        self.animate = True
        self._slides: dict[chess.Square, _Slide] = {}  # by target square
        self._dropped_on: chess.Square | None = None  # a piece dragged here by hand doesn't slide again
        self._slide_anim = QVariantAnimation(self)
        self._slide_anim.setDuration(SLIDE_MS)
        self._slide_anim.setStartValue(0.0)
        self._slide_anim.setEndValue(1.0)
        self._slide_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._slide_anim.valueChanged.connect(lambda _value: self.update())
        self._slide_anim.finished.connect(self._slides_done)
        # edit mode (analysis board): place pieces freely
        self.edit_mode = False
        self.edit_piece: chess.Piece | None = None  # piece chosen in the palette (None = only move pieces)
        self.setMinimumSize(240, 240)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    # --- public API ---------------------------------------------------------------
    def set_position(self, board: chess.Board, last_move: chess.Move | None) -> None:
        if not self.edit_mode and last_move == self.last_move and board.fen() == self.board.fen():
            return  # only a refresh (new engine results): keep a running slide, the selection or a drag
        if self.animate and self.isVisible() and not self.edit_mode:
            slides = self._find_slides(self.board, board, self.last_move, last_move)
        else:
            slides = {}
        self._slide_anim.stop()
        self._slides = slides
        if slides:
            self._slide_anim.start()
        self.board = board.copy(stack=False)
        self.last_move = last_move
        self.selected = None
        self._drag_from = None
        self.update()

    def _find_slides(self, old: chess.Board, new: chess.Board, old_move: chess.Move | None,
                     new_move: chess.Move | None) -> dict[chess.Square, _Slide]:
        """Which pieces went where between two positions: one move (either way) or a jump of several."""
        before, after = old.piece_map(), new.piece_map()
        left = {s: pc for s, pc in before.items() if after.get(s) != pc}
        came = {s: pc for s, pc in after.items() if before.get(s) != pc}
        pairs = sorted((chess.square_distance(a, b), a, b) for b, pc in came.items()
                       for a, old_pc in left.items() if old_pc == pc)
        source: dict[chess.Square, chess.Square] = {}  # target -> where it came from
        for _dist, a, b in pairs:  # nearest first
            if b not in source and a not in source.values():
                source[b] = a
        # promotions: the piece changes, so it isn't matched above
        if new_move and new_move.promotion and before.get(new_move.from_square) == \
                chess.Piece(chess.PAWN, old.turn) and new_move.to_square in came:
            source.setdefault(new_move.to_square, new_move.from_square)
        if old_move and old_move.promotion and after.get(old_move.from_square) == \
                chess.Piece(chess.PAWN, new.turn) and old_move.from_square in came:
            source.setdefault(old_move.from_square, old_move.to_square)  # taken back

        slides = {}
        for b, a in source.items():
            if b == self._dropped_on:
                continue
            piece = chess.Piece(chess.PAWN, after[b].color) if before[a].piece_type == chess.PAWN else after[b]
            there = before.get(b)
            captured = there if there and there.color != piece.color and b not in source.values() else None
            slides[b] = _Slide(self._slide_pos(a), piece, captured)
        return slides

    def _slide_pos(self, square: chess.Square) -> tuple[float, float]:
        """(file, rank) where the piece of this square is drawn now."""
        f, r = chess.square_file(square), chess.square_rank(square)
        slide = self._slides.get(square)
        if slide is None:
            return f, r
        t = self._slide_anim.currentValue()
        return slide.start[0] + (f - slide.start[0]) * t, slide.start[1] + (r - slide.start[1]) * t

    def _slides_done(self) -> None:
        self._slides = {}
        self.update()

    def set_colors(self, light: str, dark: str) -> None:
        self.light, self.dark = QColor(light), QColor(dark)
        self.update()

    def set_flipped(self, flipped: bool) -> None:
        self.flipped = flipped
        self.update()

    def set_arrows(self, arrows: list[tuple[chess.Square, chess.Square, float]]) -> None:
        self.arrows = arrows
        self.update()

    def set_eval(self, win: float | None, label: str) -> None:
        self.eval_win, self.eval_label = win, label
        self.update()

    def set_marker(self, marker: tuple[chess.Square, str] | None) -> None:
        self.marker = marker
        self.update()

    # --- geometry ---------------------------------------------------------------------
    BAR_W, BAR_GAP = 20, 6

    def _geom(self) -> tuple[int, int, int]:
        """Square size and top-left corner of the board (eval bar sits to its left)."""
        extra = self.BAR_W + self.BAR_GAP if self.show_eval_bar else 0
        sq = max(1, min(self.width() - extra, self.height()) // 8)
        x0 = (self.width() - 8 * sq - extra) // 2 + extra
        return sq, x0, (self.height() - 8 * sq) // 2

    def _square_rect(self, square: chess.Square) -> QRectF:
        return self._rect_at(chess.square_file(square), chess.square_rank(square))

    def _rect_at(self, f: float, r: float) -> QRectF:
        sq, x0, y0 = self._geom()
        col, row = (7 - f, r) if self.flipped else (f, 7 - r)
        return QRectF(x0 + col * sq, y0 + row * sq, sq, sq)

    def _square_at(self, pos: QPointF) -> chess.Square | None:
        sq, x0, y0 = self._geom()
        col = math.floor((pos.x() - x0) / sq)
        row = math.floor((pos.y() - y0) / sq)
        if not (0 <= col < 8 and 0 <= row < 8):
            return None
        f, r = (7 - col, row) if self.flipped else (col, 7 - row)
        return chess.square(f, r)

    def _pixmap(self, piece: chess.Piece, size: int) -> QPixmap:
        key = (piece.symbol(), size)
        pm = self._pix.get(key)
        if pm is None:
            pm = piece_pixmap(piece, size, self.devicePixelRatioF())
            self._pix[key] = pm
        return pm

    # --- painting --------------------------------------------------------------------
    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        sq, _, _ = self._geom()

        for square in chess.SQUARES:
            rect = self._square_rect(square)
            light = (chess.square_file(square) + chess.square_rank(square)) % 2 == 1
            p.fillRect(rect, self.light if light else self.dark)
            if self.last_move and square in (self.last_move.from_square, self.last_move.to_square):
                p.fillRect(rect, LAST_MOVE)
            if square == self.selected:
                p.fillRect(rect, SELECTED)

        if self.show_eval_bar:
            self._paint_eval_bar(p)

        if self.board.is_check():
            king = self.board.king(self.board.turn)
            if king is not None:
                rect = self._square_rect(king)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(230, 30, 30, 140))
                p.drawEllipse(rect.adjusted(sq * 0.05, sq * 0.05, -sq * 0.05, -sq * 0.05))

        if self.show_coords:
            self._paint_coords(p, sq)

        for square, piece in self.board.piece_map().items():
            if square == self._drag_from and self._drag_pos is not None:
                continue
            slide = self._slides.get(square)
            if slide is None:
                p.drawPixmap(self._square_rect(square).topLeft(), self._pixmap(piece, sq))
            elif slide.captured:
                p.drawPixmap(self._square_rect(square).topLeft(), self._pixmap(slide.captured, sq))
        for square, slide in self._slides.items():  # moving pieces pass over the others
            if square != self._drag_from or self._drag_pos is None:
                p.drawPixmap(self._rect_at(*self._slide_pos(square)).topLeft(), self._pixmap(slide.piece, sq))

        if self.selected is not None and not self.edit_mode:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(DOT)
            for move in self.board.legal_moves:
                if move.from_square != self.selected:
                    continue
                rect = self._square_rect(move.to_square)
                if self.board.piece_at(move.to_square):
                    path = QPainterPath()
                    path.addRect(rect)
                    inner = QPainterPath()
                    inner.addEllipse(rect.center(), sq * 0.5, sq * 0.5)
                    p.drawPath(path.subtracted(inner))
                else:
                    p.drawEllipse(rect.center(), sq * 0.15, sq * 0.15)

        for frm, to, width in reversed(self.arrows):
            self._paint_arrow(p, frm, to, width, sq)

        if self.marker and self.marker[0] not in self._slides:  # the badge appears when the piece arrives
            self._paint_marker(p, sq)

        if self._drag_from is not None and self._drag_pos is not None:
            piece = self.board.piece_at(self._drag_from)
            if piece:
                p.drawPixmap(QPointF(self._drag_pos.x() - sq / 2, self._drag_pos.y() - sq / 2),
                             self._pixmap(piece, sq))
        p.end()

    def _paint_eval_bar(self, p: QPainter) -> None:
        sq, x0, y0 = self._geom()
        h = 8 * sq
        bar = QRectF(x0 - self.BAR_GAP - self.BAR_W, y0, self.BAR_W, h)
        p.fillRect(bar, QColor("#403d39"))
        if self.eval_win is None:
            return
        white_h = h * self.eval_win / 100
        if self.flipped:
            p.fillRect(QRectF(bar.left(), bar.top(), bar.width(), white_h), QColor("#f2f2f2"))
        else:
            p.fillRect(QRectF(bar.left(), bar.bottom() - white_h, bar.width(), white_h), QColor("#f2f2f2"))
        p.setPen(QColor(128, 128, 128, 140))
        p.drawLine(QPointF(bar.left(), bar.center().y()), QPointF(bar.right(), bar.center().y()))
        font = QFont(self.font())
        font.setPixelSize(9)
        font.setBold(True)
        p.setFont(font)
        white_ahead = self.eval_win >= 50
        at_bottom = white_ahead != self.flipped
        p.setPen(QColor("#403d39") if white_ahead else QColor("#f2f2f2"))
        rect = QRectF(bar.left(), bar.bottom() - 18, bar.width(), 16) if at_bottom \
            else QRectF(bar.left(), bar.top() + 2, bar.width(), 16)
        p.drawText(rect, Qt.AlignmentFlag.AlignCenter, self.eval_label)

    def _paint_coords(self, p: QPainter, sq: int) -> None:
        font = QFont(self.font())
        font.setPixelSize(max(8, int(sq * 0.18)))
        font.setBold(True)
        p.setFont(font)
        pad = sq * 0.05
        for i in range(8):
            # rank numbers on the left edge
            rank_sq = chess.square(7 if self.flipped else 0, i)
            rect = self._square_rect(rank_sq)
            light = (chess.square_file(rank_sq) + i) % 2 == 1
            p.setPen(self.dark if light else self.light)
            p.drawText(rect.adjusted(pad, pad * 0.5, 0, 0),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop, str(i + 1))
            # file letters on the bottom edge
            file_sq = chess.square(i, 7 if self.flipped else 0)
            rect = self._square_rect(file_sq)
            light = (i + chess.square_rank(file_sq)) % 2 == 1
            p.setPen(self.dark if light else self.light)
            p.drawText(rect.adjusted(0, 0, -pad, -pad * 0.3),
                       Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom, chess.FILE_NAMES[i])

    def _paint_arrow(self, p: QPainter, frm: chess.Square, to: chess.Square, width: float, sq: int) -> None:
        a = self._square_rect(frm).center()
        b = self._square_rect(to).center()
        dx, dy = b.x() - a.x(), b.y() - a.y()
        length = math.hypot(dx, dy)
        if length < 1:
            return
        ux, uy = dx / length, dy / length
        nx, ny = -uy, ux
        shaft = sq * 0.20 * max(0.25, width)
        head_w = max(shaft * 2.4, sq * 0.28)
        head_l = min(sq * 0.45, length * 0.6)
        start = QPointF(a.x() + ux * sq * 0.15, a.y() + uy * sq * 0.15)
        base = QPointF(b.x() - ux * head_l, b.y() - uy * head_l)
        poly = QPolygonF([
            QPointF(start.x() + nx * shaft / 2, start.y() + ny * shaft / 2),
            QPointF(base.x() + nx * shaft / 2, base.y() + ny * shaft / 2),
            QPointF(base.x() + nx * head_w / 2, base.y() + ny * head_w / 2),
            b,
            QPointF(base.x() - nx * head_w / 2, base.y() - ny * head_w / 2),
            QPointF(base.x() - nx * shaft / 2, base.y() - ny * shaft / 2),
            QPointF(start.x() - nx * shaft / 2, start.y() - ny * shaft / 2),
        ])
        color = QColor(ARROW_COLOR)
        color.setAlpha(int(90 + 90 * max(0.0, min(1.0, width))))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(color)
        p.drawPolygon(poly)

    def _paint_marker(self, p: QPainter, sq: int) -> None:
        from .badges import paint_badge
        square, cls = self.marker
        rect = self._square_rect(square)
        r = sq * 0.2
        paint_badge(p, QPointF(rect.right() - r * 0.8, rect.top() + r * 0.8), r, cls)

    # --- mouse -----------------------------------------------------------------------
    def mousePressEvent(self, event) -> None:
        pos = event.position()
        if self.edit_mode:
            self._edit_press(event.button(), pos)
            return
        if event.button() == Qt.MouseButton.RightButton:
            self.selected = None
            self.update()
            return
        if event.button() != Qt.MouseButton.LeftButton:
            return
        square = self._square_at(pos)
        if square is None:
            self.selected = None
            self.update()
            return
        if self.selected is not None and square != self.selected and self._try_move(self.selected, square):
            return
        piece = self.board.piece_at(square)
        if piece and piece.color == self.board.turn and not self.board.is_game_over():
            self.selected = square
            self._drag_from = square
            self._drag_pos = pos
        else:
            self.selected = None
        self.update()

    def mouseMoveEvent(self, event) -> None:
        if self._drag_from is not None:
            self._drag_pos = event.position()
            self.update()

    def mouseReleaseEvent(self, event) -> None:
        if self._drag_from is None:
            return
        src = self._drag_from
        target = self._square_at(event.position())
        self._drag_from = None
        self._drag_pos = None
        if self.edit_mode:
            self._edit_release(src, target)
        elif target is not None and target != src:
            self._dropped_on = target
            try:
                self._try_move(src, target)
            finally:
                self._dropped_on = None
        self.update()

    # --- edit mode -------------------------------------------------------------------
    @staticmethod
    def _allowed(piece: chess.Piece, square: chess.Square) -> bool:
        return piece.piece_type != chess.PAWN or chess.square_rank(square) not in (0, 7)

    def _edit_press(self, button, pos: QPointF) -> None:
        square = self._square_at(pos)
        if square is None:
            return
        if button == Qt.MouseButton.RightButton:
            if self.board.piece_at(square):
                self.board.remove_piece_at(square)
                self._edited()
            return
        if button != Qt.MouseButton.LeftButton:
            return
        if self.board.piece_at(square):
            self._drag_from, self._drag_pos = square, pos  # drag it; a plain click places/removes
        elif self.edit_piece and self._allowed(self.edit_piece, square):
            self.board.set_piece_at(square, self.edit_piece)
            self._edited()

    def _edit_release(self, src: chess.Square, target: chess.Square | None) -> None:
        piece = self.board.piece_at(src)
        if piece is None:
            return
        if target is None:  # dragged off the board: remove it
            self.board.remove_piece_at(src)
        elif target != src:
            if not self._allowed(piece, target):
                return
            self.board.remove_piece_at(src)
            self.board.set_piece_at(target, piece)
        elif self.edit_piece:  # clicked an occupied square: same piece removes, another replaces
            if piece == self.edit_piece:
                self.board.remove_piece_at(src)
            else:
                self.board.set_piece_at(src, self.edit_piece)
        else:
            return
        self._edited()

    def _edited(self) -> None:
        self.update()
        self.edited.emit(self.board.copy(stack=False))

    def _try_move(self, src: chess.Square, dst: chess.Square) -> bool:
        move = chess.Move(src, dst)
        if chess.Move(src, dst, promotion=chess.QUEEN) in self.board.legal_moves:
            promo = self._ask_promotion()
            if promo is None:
                return False
            move = chess.Move(src, dst, promotion=promo)
        if move not in self.board.legal_moves:
            return False
        self.selected = None
        self.move_made.emit(move)
        return True

    def _ask_promotion(self) -> chess.PieceType | None:
        menu = QMenu(self)
        sq, _, _ = self._geom()
        size = max(24, sq // 2)
        actions = {}
        for pt in (chess.QUEEN, chess.ROOK, chess.BISHOP, chess.KNIGHT):
            piece = chess.Piece(pt, self.board.turn)
            act = menu.addAction(QIcon(piece_pixmap(piece, size, self.devicePixelRatioF())),
                                 chess.piece_name(pt).capitalize())
            actions[act] = pt
        menu.setStyleSheet(f"QMenu {{ icon-size: {size}px; }}")
        chosen = menu.exec(self.cursor().pos())
        return actions.get(chosen)


class BoardPopup(QWidget):
    """Small floating board (like chess.com's hover preview of engine lines)."""

    SIZE = 232

    def __init__(self, parent=None):
        super().__init__(parent, Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowTransparentForInput)  # never steals the mouse
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.board = BoardWidget(self)
        self.board.show_eval_bar = False
        self.board.show_coords = False
        self.board.animate = False  # the popup itself glides
        self.board.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.board.setMinimumSize(self.SIZE, self.SIZE)
        self.board.setGeometry(0, 0, self.SIZE, self.SIZE)
        self.setFixedSize(self.SIZE, self.SIZE)
        self._slide = QPropertyAnimation(self, b"pos", self)
        self._slide.setDuration(140)
        self._slide.setEasingCurve(QEasingCurve.Type.OutCubic)

    def show_position(self, board: chess.Board, last_move: chess.Move | None, flipped: bool,
                      light: QColor, dark: QColor, global_pos) -> None:
        self.board.light, self.board.dark = light, dark
        self.board.flipped = flipped
        self.board.set_position(board, last_move)
        screen = self.screen().availableGeometry() if self.screen() else None
        x, y = global_pos.x() + 16, global_pos.y() + 16
        if screen is not None:
            if x + self.SIZE > screen.right():
                x = global_pos.x() - self.SIZE - 16
            if y + self.SIZE > screen.bottom():
                y = global_pos.y() - self.SIZE - 16
        target = QPoint(int(x), int(y))
        if self.isVisible():
            # already showing: glide to the new spot instead of jumping
            self._slide.stop()
            self._slide.setStartValue(self.pos())
            self._slide.setEndValue(target)
            self._slide.start()
        else:
            self._slide.stop()
            self.move(target)
            self.show()
            self.raise_()


PIECE_VALUES = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9}
_START_COUNT = {chess.PAWN: 8, chess.KNIGHT: 2, chess.BISHOP: 2, chess.ROOK: 2, chess.QUEEN: 1}


def captured_pieces(board: chess.Board, color: chess.Color) -> dict[chess.PieceType, int]:
    """Pieces of `color` taken by the opponent (missing compared to the start; promotions accounted for)."""
    have = {pt: len(board.pieces(pt, color)) for pt in _START_COUNT}
    promoted = sum(max(0, have[pt] - n) for pt, n in _START_COUNT.items() if pt != chess.PAWN)
    out = {pt: max(0, n - have[pt]) for pt, n in _START_COUNT.items()}
    out[chess.PAWN] = max(0, 8 - have[chess.PAWN] - promoted)
    return out


def material(board: chess.Board, color: chess.Color) -> int:
    return sum(v * len(board.pieces(pt, color)) for pt, v in PIECE_VALUES.items())


class CapturedPieces(QWidget):
    """Row of captured pieces with the material lead (+N), like chess.com under the player names."""

    ICON = 20

    def __init__(self, parent=None):
        super().__init__(parent)
        self.pieces: list[chess.Piece] = []
        self.lead = 0
        self._pix: dict[str, QPixmap] = {}
        self.setFixedHeight(self.ICON + 2)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_data(self, captured_color: chess.Color | None, counts: dict[chess.PieceType, int], lead: int) -> None:
        """counts: pieces of `captured_color` taken by this player; lead: material advantage (shown if > 0)."""
        self.pieces = [] if captured_color is None else [
            chess.Piece(pt, captured_color) for pt in (chess.PAWN, chess.BISHOP, chess.KNIGHT, chess.ROOK, chess.QUEEN)
            for _ in range(counts.get(pt, 0))]
        self.lead = lead
        self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        size, x, prev = self.ICON, 0.0, None
        for piece in self.pieces:
            if prev is not None:
                x += size * (0.45 if piece.piece_type == prev else 0.85)  # same type overlaps
            pm = self._pix.get(piece.symbol())
            if pm is None:
                pm = self._pix[piece.symbol()] = piece_pixmap(piece, size, self.devicePixelRatioF())
            p.drawPixmap(QPointF(x, 1), pm)
            prev = piece.piece_type
        if self.lead > 0:
            if self.pieces:
                x += size + 4
            font = QFont(self.font())
            font.setBold(True)
            p.setFont(font)
            p.setPen(self.palette().color(self.foregroundRole()))
            p.drawText(QRectF(x, 0, 60, self.height()), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                       f"+{self.lead}")
        p.end()


class PlayerBar(QWidget):
    """Name, captured pieces (+ material lead) and clock of one side."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.name = QLabel()
        self.name.setStyleSheet("font-weight: 600;")
        self.clock = QLabel()
        self.clock.setStyleSheet("font-family: monospace; font-size: 120%; font-weight: 600;")
        self.captured = CapturedPieces()
        left = QVBoxLayout()
        left.setContentsMargins(0, 0, 0, 0)
        left.setSpacing(0)
        left.addWidget(self.name)
        left.addWidget(self.captured)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 2, 0, 2)
        layout.addLayout(left, 1)
        layout.addWidget(self.clock)

    def set_player(self, text: str) -> None:
        self.name.setText(text)
        self.name.setVisible(bool(text))

    def set_clock(self, text: str) -> None:
        self.clock.setText(text)

    def set_captured(self, captured_color: chess.Color | None, counts: dict, lead: int) -> None:
        self.captured.set_data(captured_color, counts, lead)


class BoardArea(QWidget):
    """Board with a player bar right above and below it, lined up with the board's edges."""

    def __init__(self, board: BoardWidget, parent=None):
        super().__init__(parent)
        self.board = board
        self.top_bar = PlayerBar(self)
        self.bottom_bar = PlayerBar(self)
        board.setParent(self)
        self.setMinimumSize(240, 300)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def bars(self, flipped: bool) -> tuple[PlayerBar, PlayerBar]:
        """(White's bar, Black's bar)."""
        return (self.top_bar, self.bottom_bar) if flipped else (self.bottom_bar, self.top_bar)

    def show_material(self, board: chess.Board | None, flipped: bool) -> None:
        white_bar, black_bar = self.bars(flipped)
        if board is None:
            white_bar.set_captured(None, {}, 0)
            black_bar.set_captured(None, {}, 0)
            return
        lead = material(board, chess.WHITE) - material(board, chess.BLACK)
        white_bar.set_captured(chess.BLACK, captured_pieces(board, chess.BLACK), lead)
        black_bar.set_captured(chess.WHITE, captured_pieces(board, chess.WHITE), -lead)

    def relayout(self) -> None:
        w, h = self.width(), self.height()
        th, bh = self.top_bar.sizeHint().height(), self.bottom_bar.sizeHint().height()
        extra = BoardWidget.BAR_W + BoardWidget.BAR_GAP if self.board.show_eval_bar else 0
        sq = max(1, min(w - extra, h - th - bh) // 8)
        y = (h - 8 * sq - th - bh) // 2
        self.board.setGeometry(0, y + th, w, 8 * sq)
        x0 = (w - 8 * sq - extra) // 2 + extra
        self.top_bar.setGeometry(x0, y, 8 * sq, th)
        self.bottom_bar.setGeometry(x0, y + th + 8 * sq, 8 * sq, bh)
        self.board.update()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.relayout()

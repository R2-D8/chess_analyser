"""Move list: fixed columns (no. | White | Black | time spent), variations as indented blocks.

Custom-painted so columns line up and each move shows the time spent with a bar (like chess.com).
"""
from __future__ import annotations

import chess
import chess.pgn
from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QPainter, QPalette
from PySide6.QtWidgets import QMenu, QScrollArea, QWidget

from .analysis import format_spent
from .badges import paint_badge
from .theme import side_colors

ROW_H = 28
NUM_W = 38
TIME_W = 104
VAR_INDENT = 22
VAR_LINE_H = 21
PAD = 6


class _Canvas(QWidget):
    def __init__(self, owner: "MoveList"):
        super().__init__()
        self.owner = owner
        self.setMouseTracking(True)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.owner._paint(p)
        p.end()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            node = self.owner._hit(event.position())
            if node is not None:
                self.owner.node_clicked.emit(node)

    def mouseMoveEvent(self, event) -> None:
        over = self.owner._hit(event.position()) is not None
        self.setCursor(Qt.CursorShape.PointingHandCursor if over else Qt.CursorShape.ArrowCursor)

    def contextMenuEvent(self, event) -> None:
        node = self.owner._hit(QPointF(event.pos()))
        if node is None or node.parent is None or (self.owner.is_game_move(node)
                                                          and not self.owner.delete_mainline):
            return
        menu = QMenu(self)
        delete = menu.addAction("Delete from here" if self.owner.is_game_move(node) else "Delete variation from here")
        if menu.exec(event.globalPos()) is delete:
            self.owner.delete_requested.emit(node)


class MoveList(QScrollArea):
    node_clicked = Signal(object)  # chess.pgn.GameNode
    delete_requested = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.canvas = _Canvas(self)
        self.setWidget(self.canvas)
        self.setWidgetResizable(False)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.items: list[dict] = []
        self.hits: list[tuple[QRectF, chess.pgn.GameNode]] = []
        self.current: chess.pgn.GameNode | None = None
        self.classes: dict[int, str] = {}
        self.max_spent = 1.0
        self.footer = ""
        self.show_times = True  # time-spent column (games only)
        self.last_ply: int | None = None  # end of the game as played; moves after it are shown as variations
        self.delete_mainline = False  # may right-click delete main-line moves too (analysis board)
        self.move_font = QFont(self.font())
        self.move_font.setPointSizeF(self.font().pointSizeF() * 1.05)
        self.move_font.setWeight(QFont.Weight.DemiBold)
        self.small_font = QFont(self.font())
        self.small_font.setPointSizeF(self.font().pointSizeF() * 0.85)
        self.var_font = QFont(self.font())
        self.var_font.setPointSizeF(self.font().pointSizeF() * 0.95)

    # ------------------------------------------------------------------ model
    def is_game_move(self, node: chess.pgn.GameNode) -> bool:
        return node.is_mainline() and (self.last_ply is None or node.ply() <= self.last_ply)

    def render(self, game: chess.pgn.Game | None, current: chess.pgn.GameNode | None,
               classes: dict[int, str], spent: list[float | None]) -> None:
        self.items = []
        self.current = current
        self.classes = classes
        self.footer = ""
        if game is not None:
            self._build(game, spent)
        values = [s for s in spent if s is not None]
        self.max_spent = max(values) if values else 1.0
        self._layout()
        self._ensure_current_visible()

    def _build(self, game: chess.pgn.Game, spent: list[float | None]) -> None:
        board = game.board()
        node: chess.pgn.GameNode = game
        row: dict | None = None
        while node.variations:
            if self.last_ply is not None and node.ply() >= self.last_ply:
                for own in node.variations:
                    tokens = []
                    self._line_tokens(own, board.copy(stack=False), tokens)
                    self.items.append({"kind": "var", "tokens": tokens})
                break
            main = node.variations[0]
            before = board.copy(stack=False)
            ply = main.ply()
            cell = {"node": main, "san": board.san(main.move),
                    "spent": spent[ply] if ply < len(spent) else None}
            if board.turn == chess.WHITE or row is None:
                row = {"kind": "row", "num": board.fullmove_number, "w": None, "b": None}
                self.items.append(row)
            row["w" if board.turn == chess.WHITE else "b"] = cell
            board.push(main.move)
            alternatives = node.variations[1:]
            if alternatives:
                for alt in alternatives:
                    tokens: list[dict] = []
                    self._line_tokens(alt, before.copy(stack=False), tokens)
                    self.items.append({"kind": "var", "tokens": tokens})
                row = None  # the reply continues on a new row ("12. … Nc6")
            node = main
        result = game.headers.get("Result", "*")
        term = game.headers.get("Termination", "")
        if result != "*":
            self.footer = f"{result}   {term}".strip()

    def _line_tokens(self, start: chess.pgn.ChildNode, board: chess.Board, out: list[dict]) -> None:
        """Tokens of a variation; nested variations in parentheses."""
        out.append(self._token(start, board, force_number=True))
        board.push(start.move)
        node = start
        force = False
        while node.variations:
            main = node.variations[0]
            before = board.copy(stack=False)
            out.append(self._token(main, board, force))
            force = False
            board.push(main.move)
            for alt in node.variations[1:]:
                out.append({"text": "(", "node": None, "glue_after": True})
                self._line_tokens(alt, before.copy(stack=False), out)
                out.append({"text": ")", "node": None, "glue_before": True})
                force = True
            node = main

    @staticmethod
    def _token(node: chess.pgn.ChildNode, board: chess.Board, force_number: bool) -> dict:
        if board.turn == chess.WHITE:
            num = f"{board.fullmove_number}. "
        elif force_number:
            num = f"{board.fullmove_number}… "
        else:
            num = ""
        return {"text": num + board.san(node.move), "node": node}

    def _time_w(self) -> int:
        return TIME_W if self.show_times else 0

    # ------------------------------------------------------------------ layout
    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._layout()

    def _layout(self) -> None:
        width = max(200, self.viewport().width())
        self.hits = []
        y = 0.0
        fm_var = QFontMetricsF(self.var_font)
        cell_w = (width - NUM_W - self._time_w()) / 2
        for item in self.items:
            if item["kind"] == "row":
                item["rect"] = QRectF(0, y, width, ROW_H)
                for i, key in enumerate(("w", "b")):
                    rect = QRectF(NUM_W + i * cell_w, y, cell_w, ROW_H)
                    cell = item[key]
                    if cell:
                        cell["rect"] = rect
                        self.hits.append((rect.adjusted(1, 2, -1, -2), cell["node"]))
                y += ROW_H
            elif item["kind"] == "var":
                top = y
                x = float(VAR_INDENT + PAD)
                y += 4
                space = fm_var.horizontalAdvance(" ")
                for i, tok in enumerate(item["tokens"]):
                    w = fm_var.horizontalAdvance(tok["text"]) + 6
                    gap = 0 if (tok.get("glue_before") or i == 0 or item["tokens"][i - 1].get("glue_after")) else space
                    if x + gap + w > width - PAD and x > VAR_INDENT + PAD:
                        x = float(VAR_INDENT + PAD)
                        y += VAR_LINE_H
                        gap = 0
                    tok["rect"] = QRectF(x + gap, y, w, VAR_LINE_H)
                    if tok["node"] is not None:
                        self.hits.append((tok["rect"], tok["node"]))
                    x += gap + w
                y += VAR_LINE_H + 4
                item["rect"] = QRectF(VAR_INDENT, top, width - VAR_INDENT, y - top)
        if self.footer:
            y += ROW_H + 4
        self.canvas.resize(int(width), int(max(y, self.viewport().height())))
        self.canvas.update()

    def _ensure_current_visible(self) -> None:
        for rect, node in self.hits:
            if node is self.current:
                self.ensureVisible(int(rect.center().x()), int(rect.center().y()), 0, int(ROW_H * 1.5))
                return

    def _hit(self, pos: QPointF) -> chess.pgn.GameNode | None:
        for rect, node in self.hits:
            if rect.contains(pos):
                return node
        return None

    # ------------------------------------------------------------------ painting
    def _paint(self, p: QPainter) -> None:
        pal = self.palette()
        base, alt = pal.base().color(), pal.alternateBase().color()
        text, dim = pal.text().color(), pal.placeholderText().color()
        hl, hl_text = pal.highlight().color(), pal.highlightedText().color()
        p.fillRect(self.canvas.rect(), base)
        width = self.canvas.width()
        row_index = 0
        for item in self.items:
            if item["kind"] == "row":
                rect = item["rect"]
                if row_index % 2:
                    p.fillRect(rect, alt)
                row_index += 1
                p.setFont(self.small_font)
                p.setPen(dim)
                p.drawText(QRectF(PAD, rect.top(), NUM_W - PAD, ROW_H),
                           Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, f"{item['num']}.")
                for key in ("w", "b"):
                    cell = item[key]
                    if cell is None:
                        if key == "w":
                            p.setFont(self.move_font)
                            p.setPen(dim)
                            r = QRectF(NUM_W, rect.top(), (width - NUM_W - self._time_w()) / 2, ROW_H)
                            p.drawText(r.adjusted(PAD, 0, 0, 0), Qt.AlignmentFlag.AlignVCenter, "…")
                        continue
                    self._paint_move(p, cell, text, hl, hl_text)
                if self.show_times:
                    self._paint_times(p, item, rect, width, dim)
            else:
                rect = item["rect"]
                p.fillRect(rect, alt)
                p.fillRect(QRectF(rect.left(), rect.top(), 2, rect.height()), dim)
                p.setFont(self.var_font)
                for tok in item["tokens"]:
                    node = tok["node"]
                    r = tok["rect"]
                    if node is not None and node is self.current:
                        p.setPen(Qt.PenStyle.NoPen)
                        p.setBrush(hl)
                        p.drawRoundedRect(r.adjusted(0, 1, 0, -1), 3, 3)
                        p.setPen(hl_text)
                    else:
                        p.setPen(text if node is not None else dim)
                    p.drawText(r, Qt.AlignmentFlag.AlignCenter, tok["text"])
                    cls = self.classes.get(id(node)) if node is not None else None
                    if cls:
                        paint_badge(p, QPointF(r.right() - 2, r.top() + 4), 5, cls, outline=False)
                        p.setFont(self.var_font)
        if self.footer:
            p.setFont(self.move_font)
            p.setPen(text)
            y = self.items[-1]["rect"].bottom() + 4 if self.items else 4
            p.drawText(QRectF(PAD, y, width - 2 * PAD, ROW_H),
                       Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignHCenter, self.footer)

    def _paint_move(self, p: QPainter, cell: dict, text: QColor, hl: QColor, hl_text: QColor) -> None:
        rect = cell["rect"]
        fm = QFontMetricsF(self.move_font)
        san_w = fm.horizontalAdvance(cell["san"])
        box = QRectF(rect.left() + PAD - 4, rect.top() + 3, san_w + 8, ROW_H - 6)
        if cell["node"] is self.current:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(hl)
            p.drawRoundedRect(box, 3, 3)
            p.setPen(hl_text)
        else:
            p.setPen(text)
        p.setFont(self.move_font)
        p.drawText(QRectF(rect.left() + PAD, rect.top(), san_w + 2, ROW_H), Qt.AlignmentFlag.AlignVCenter,
                   cell["san"])
        cls = self.classes.get(id(cell["node"]))
        if cls:
            paint_badge(p, QPointF(box.right() + 11, rect.center().y()), 8, cls, outline=False)

    def _paint_times(self, p: QPainter, item: dict, rect: QRectF, width: int, dim: QColor) -> None:
        """Two stacked bars (White on top, Black below) with the seconds spent, like chess.com."""
        left = width - TIME_W
        label_w = 38
        bar_max = TIME_W - label_w - PAD - 4
        p.setFont(self.small_font)
        dark, _mid, light = side_colors()
        if light.lightness() - self.palette().color(QPalette.ColorRole.Base).lightness() < 25:
            light = light.darker(112)  # stays visible on a light list
        for i, key in enumerate(("w", "b")):
            cell = item[key]
            if cell is None or cell["spent"] is None:
                continue
            spent = cell["spent"]
            y = rect.top() + 3 + i * (ROW_H - 6) / 2
            h = (ROW_H - 6) / 2 - 1
            length = max(2.0, bar_max * spent / max(self.max_spent, 0.1))
            bar = QRectF(left + 4 + bar_max - length, y + 1, length, h - 2)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(light if key == "w" else dark)
            p.drawRoundedRect(bar, 2, 2)
            p.setPen(dim)
            p.drawText(QRectF(left + 4 + bar_max + 3, y - 1, label_w, h + 2),
                       Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, format_spent(spent))

"""Engine lines text (hover a move: a small board slides along; click: go there), arrows and eval-bar label.

Shared by the game analysis screen and the analysis board.
"""
from __future__ import annotations

import chess
from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtGui import QCursor, QMouseEvent
from PySide6.QtWidgets import QLabel

from . import analysis as an
from .board import BoardPopup, BoardWidget
from .theme import hint_color


def engine_arrows(board: chess.Board, lines: list[dict], count: int) -> list[tuple[int, int, float]]:
    """Top `count` moves as arrows; thicker = better (by win-chance loss vs. the best move)."""
    arrows = []
    if count <= 0 or an.game_over(board):
        return arrows
    best = None
    for line in lines[:count]:
        w = an.line_win_pct(line)
        mover = w if board.turn == chess.WHITE else 100 - w
        best = mover if best is None else best
        loss = max(0.0, best - mover)
        move = chess.Move.from_uci(line["move"])
        arrows.append((move.from_square, move.to_square, 1.0 - min(loss, 20.0) / 20.0 * 0.75))
    return arrows


def eval_label(board: chess.Board, entry: tuple[int, list[dict]] | None) -> str:
    if an.game_over(board):
        return an.result(board).replace("1/2-1/2", "½")
    if entry and entry[1]:
        top = entry[1][0]
        return f"M{abs(top['mate'])}" if top.get("mate") is not None else f"{abs(top['cp']) / 100:.1f}"
    return ""


class EngineLines(QLabel):
    """Engine lines; hovering a move shows the position after it on a small floating board,
    clicking it plays the line up to there."""

    line_clicked = Signal(list)  # moves from the shown position up to and including the clicked one

    def __init__(self, board_widget: BoardWidget, parent=None):
        super().__init__(parent)
        self.board_widget = board_widget  # orientation and colours for the hover board
        self.setTextFormat(Qt.TextFormat.RichText)
        self.setWordWrap(True)
        self.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.setMinimumHeight(80)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        self.linkHovered.connect(self._hovered)
        self.linkActivated.connect(self._activated)
        self.popup = BoardPopup()
        # Gaps between moves (spaces, move numbers, scores) aren't links: hide the hover board only
        # after the mouse has stayed off a move for a moment, so moving along a line doesn't flicker.
        self._hide = QTimer(self)
        self._hide.setSingleShot(True)
        self._hide.setInterval(400)
        self._hide.timeout.connect(self.popup.hide)
        self._positions: dict[str, tuple[chess.Board, list[chess.Move]]] = {}  # link -> position, moves to it
        self._clicked: list[chess.Move] | None = None

    def set_message(self, html: str) -> None:
        self._positions.clear()
        self.setText(html)

    def show_lines(self, board: chess.Board, lines: list[dict], header: str) -> None:
        self._positions.clear()
        text_color = self.palette().text().color().name()
        html = [f"<span style='color:{hint_color()}'>{header} · hover a move to see the position, "
                "click to go there</span>"]
        for i, line in enumerate(lines):
            b = board.copy(stack=False)
            parts, path = [], []
            for j, uci in enumerate(line["pv"][:10]):
                mv = chess.Move.from_uci(uci)
                if mv not in b.legal_moves:
                    break
                prefix = f"{b.fullmove_number}." if b.turn == chess.WHITE else \
                    (f"{b.fullmove_number}…" if not parts else "")
                san = b.san(mv)
                b.push(mv)
                path.append(mv)
                key = f"pv:{i}:{j}"
                self._positions[key] = (b.copy(stack=False), path.copy())
                parts.append(f"{prefix}<a href='{key}' style='color:{text_color}; text-decoration:none'>{san}</a>")
            html.append(f"<b>{an.score_text(line)}</b>&nbsp; {' '.join(parts)}")
        self.setText("<br>".join(html))

    def hide_popup(self) -> None:
        self._hide.stop()
        self.popup.hide()

    def event(self, e) -> bool:
        if e.type() == QEvent.Type.Leave:
            self.hide_popup()  # mouse left the engine lines: hide right away
        return super().event(e)

    def mousePressEvent(self, e) -> None:
        super().mousePressEvent(e)
        if e.button() != Qt.MouseButton.LeftButton:
            return
        # Act on the press: a thinking engine replaces the text many times a second, and Qt forgets
        # a pressed link when that happens before the button is released.
        self._clicked = None
        super().mouseReleaseEvent(QMouseEvent(QEvent.Type.MouseButtonRelease, e.position(), e.globalPosition(),
                                              e.button(), Qt.MouseButton.NoButton, e.modifiers()))
        if self._clicked:
            self.hide_popup()
            self.line_clicked.emit(self._clicked)

    def _activated(self, key: str) -> None:
        if key in self._positions:
            self._clicked = self._positions[key][1]

    def _hovered(self, key: str) -> None:
        pos = self._positions.get(key)
        if pos is None:
            if self.popup.isVisible():
                self._hide.start()
            return
        self._hide.stop()
        board, path = pos
        bw = self.board_widget
        self.popup.show_position(board, path[-1], bw.flipped, bw, QCursor.pos())

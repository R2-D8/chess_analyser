"""The board as a picture: copied to the clipboard and/or saved as PNG (see Settings → Image)."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QStandardPaths
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QApplication

from .board import BoardWidget
from .config import Settings


class _ImageBoard(BoardWidget):
    """Never shown, only painted into an image."""

    def devicePixelRatioF(self) -> float:
        return 1.0  # image pixels, whatever the screen's scaling


def default_folder() -> str:
    return QStandardPaths.writableLocation(QStandardPaths.StandardLocation.PicturesLocation) or str(Path.home())


def board_image(source: BoardWidget, s: Settings) -> QImage:
    """Picture of the position on `source`, with what the image settings ask for.

    Engine arrows, badge and eval bar are left out while they're hidden on `source`.
    """
    board = _ImageBoard()
    board.apply_settings(s)
    board.board = source.board.copy(stack=False)
    board.flipped = source.flipped
    board.last_move = source.last_move
    board.engine_hidden = source.engine_hidden
    if s.image_drawings:
        board.set_drawings(source._visible_drawings())
    board.arrows, board.arrow_count = source.arrows, s.image_arrows
    board.marker = source.marker if s.image_badge else None
    board.eval_win, board.eval_label = source.eval_win, source.eval_label
    # no bar without an evaluation: an empty one would look like Black is winning
    board.show_eval_bar = s.image_eval_bar and not source.engine_hidden and source.eval_win is not None
    board.show_eval_number = s.image_eval_number

    size = max(1, s.image_size // 8) * 8
    board.bar_w = max(BoardWidget.BAR_W, round(size / 30))
    board.bar_gap = 0  # nothing but board and bar in the picture
    board.setMinimumSize(0, 0)
    board.resize(size + board.bar_space(), size)
    image = QImage(board.size(), QImage.Format.Format_RGB32)
    painter = QPainter(image)
    board.paint(painter)
    painter.end()
    return image


def export_board(source: BoardWidget, s: Settings) -> str:
    """Copy and/or save the picture, as set. Returns a message for the user; OSError if it can't be saved."""
    image = board_image(source, s)
    done = []
    if s.image_to in ("clipboard", "both"):
        QApplication.clipboard().setImage(image)
        done.append("copied to the clipboard")
    if s.image_to in ("folder", "both"):
        folder = Path(s.image_folder or default_folder()).expanduser()
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"chess-{datetime.now():%Y-%m-%d-%H%M%S-%f}.png"
        if not image.save(str(path)):
            raise OSError(f"could not write {path}")
        done.append(f"saved as {path}")
    return f"Board image {' and '.join(done)}"

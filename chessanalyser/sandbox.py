"""Analysis board: free analysis from the start position or a position you set up.

Moves form a variation tree (like the game screen). The live engine thinks to the live depth;
results are cached in memory only (until the app closes), never written to the database.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

import chess
import chess.pgn
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QGuiApplication, QIcon, QImage, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QCheckBox, QComboBox, QFileDialog, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
    QMenu, QMessageBox, QPushButton, QRadioButton, QSplitter, QStackedWidget, QToolButton, QVBoxLayout, QWidget,
)

from . import analysis as an
from .board import BoardArea, BoardWidget, piece_pixmap
from .config import MULTIPV, PIECE_SETS, Settings
from .enginelines import EngineLines, engine_arrows, eval_label
from .log import timed
from .movelist import MoveList

log = logging.getLogger(__name__)

OWNER = "board"  # tag for this screen's live-engine requests

_PROBLEMS = [  # python-chess status flag -> message
    ("STATUS_EMPTY_BOARD", "The board is empty."),
    ("STATUS_MISSING_KING", "Each side needs a king."),
    ("STATUS_TOO_MANY_KINGS", "Each side can have only one king."),
    ("STATUS_TOO_MUCH_MATERIAL", "Too many pieces or pawns for one side."),
    ("STATUS_PAWNS_ON_BACKRANK", "Pawns can't stand on the first or last rank."),
    ("STATUS_OPPOSITE_CHECK", "The side not to move is in check."),
    ("STATUS_IMPOSSIBLE_CHECK", "This check can't happen in a real game."),
]


def position_problems(board: chess.Board) -> list[str]:
    status = board.status()
    out = [msg for flag, msg in _PROBLEMS if status & getattr(chess, flag, 0)]
    if board.king(chess.WHITE) is None and board.king(chess.BLACK) is not None:
        out[out.index("Each side needs a king.")] = "White has no king."
    elif board.king(chess.BLACK) is None and board.king(chess.WHITE) is not None:
        out[out.index("Each side needs a king.")] = "Black has no king."
    if status and not out:
        out.append("This position isn't legal.")
    return out


def en_passant_squares(board: chess.Board) -> list[chess.Square]:
    """Squares where the side to move could take en passant, if the pawn had just moved two squares."""
    board = board.copy(stack=False)
    out = []
    for sq in chess.SquareSet(chess.BB_RANK_6 if board.turn == chess.WHITE else chess.BB_RANK_3):
        board.ep_square = sq
        if not board.status() & chess.STATUS_INVALID_EP_SQUARE and board.has_legal_en_passant():
            out.append(sq)
    return out


@dataclass
class _Info:
    board: chess.Board
    epd: str
    win: float | None = None


class _EditPanel(QWidget):
    """Piece palette, side to move, castling and en passant rights, start/clear, FEN."""

    changed = Signal()  # side to move / castling / en passant changed

    def __init__(self, page: "AnalysisBoardPage"):
        super().__init__()
        self.page = page
        grid = QGridLayout()
        grid.setSpacing(4)
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        hand = QToolButton()
        hand.setText("Move\nonly")
        hand.setToolTip("No piece picked: only drag pieces around")
        hand.setCheckable(True)
        hand.setFixedSize(56, 100)
        self.group.addButton(hand)
        grid.addWidget(hand, 0, 0, 2, 1)
        self.pieces: dict[QToolButton, chess.Piece | None] = {hand: None}
        for row, color in enumerate((chess.WHITE, chess.BLACK)):
            for col, pt in enumerate((chess.KING, chess.QUEEN, chess.ROOK, chess.BISHOP, chess.KNIGHT, chess.PAWN)):
                piece = chess.Piece(pt, color)
                b = QToolButton()
                b.setCheckable(True)
                b.setFixedSize(48, 48)
                b.setIconSize(b.size() * 0.8)
                b.setToolTip(f"{'White' if color else 'Black'} {chess.piece_name(pt)}")
                self.group.addButton(b)
                self.pieces[b] = piece
                grid.addWidget(b, row, col + 1)
        self.set_piece_set(PIECE_SETS[0])
        hand.setChecked(True)
        self.group.buttonToggled.connect(self._picked)

        self.white = QRadioButton("White to move")
        self.black = QRadioButton("Black to move")
        self.white.setChecked(True)
        for r in (self.white, self.black):
            r.toggled.connect(lambda _on: self.changed.emit())
        side = QHBoxLayout()
        side.addWidget(self.white)
        side.addWidget(self.black)
        side.addStretch(1)

        self.castle = {
            "K": QCheckBox("White O-O"), "Q": QCheckBox("White O-O-O"),
            "k": QCheckBox("Black O-O"), "q": QCheckBox("Black O-O-O"),
        }
        castle = QGridLayout()
        for i, key in enumerate("KQkq"):
            self.castle[key].toggled.connect(lambda _on: self.changed.emit())
            castle.addWidget(self.castle[key], i // 2, i % 2)

        self.ep = QComboBox()
        self.ep.setToolTip("The square a pawn can take en passant on. Lists the captures possible in this position,\n"
                           "for the side to move.")
        self.ep.currentIndexChanged.connect(lambda _i: self.changed.emit())
        self._offer_ep([], None)
        ep = QHBoxLayout()
        ep.addWidget(QLabel("En passant"))
        ep.addWidget(self.ep)
        ep.addStretch(1)

        start = QPushButton("Start position")
        start.clicked.connect(lambda: page.set_edit_board(chess.Board()))
        clear = QPushButton("Clear board")
        clear.clicked.connect(lambda: page.set_edit_board(chess.Board(None)))
        buttons = QHBoxLayout()
        buttons.addWidget(start)
        buttons.addWidget(clear)
        buttons.addStretch(1)

        self.fen = QLineEdit()
        self.fen.setPlaceholderText("FEN")
        self.fen.setToolTip("Paste a FEN and press Enter to load it")
        self.fen.returnPressed.connect(self._fen_entered)
        self.notes = QLabel()  # what an image import found and guessed
        self.notes.setWordWrap(True)
        self.notes.setStyleSheet("color: #5c8bb0;")
        self.problems = QLabel()
        self.problems.setWordWrap(True)
        self.problems.setStyleSheet("color: #d9534f;")

        help_ = QLabel("Pick a piece, then click squares to place it (click it again to remove it). "
                       "Drag pieces to move them; drag off the board or right-click to remove.")
        help_.setWordWrap(True)
        help_.setStyleSheet("color: palette(placeholder-text);")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(QLabel("<b>Edit position</b>"))
        layout.addWidget(help_)
        layout.addLayout(grid)
        layout.addSpacing(6)
        layout.addLayout(side)
        layout.addLayout(castle)
        layout.addLayout(ep)
        layout.addLayout(buttons)
        layout.addWidget(QLabel("FEN"))
        layout.addWidget(self.fen)
        layout.addWidget(self.notes)
        layout.addWidget(self.problems)
        layout.addStretch(1)

    def set_piece_set(self, piece_set: str) -> None:
        for button, piece in self.pieces.items():
            if piece is not None:
                button.setIcon(QIcon(piece_pixmap(piece, 40, self.devicePixelRatioF(), piece_set)))

    def _picked(self, button, checked: bool) -> None:
        if checked:
            self.page.board.edit_piece = self.pieces.get(button)

    def _fen_entered(self) -> None:
        try:
            board = chess.Board(self.fen.text().strip())
        except ValueError as e:
            self.problems.setText(f"Not a valid FEN: {e}")
            return
        self.page.set_edit_board(board)

    def _offer_ep(self, squares: list[chess.Square], selected: chess.Square | None) -> None:
        """List these en passant squares; `selected` falls back to none if it isn't one of them."""
        self.ep.blockSignals(True)
        self.ep.clear()
        self.ep.addItem("None", None)
        for sq in squares:
            self.ep.addItem(chess.square_name(sq), sq)
        self.ep.setCurrentIndex(squares.index(selected) + 1 if selected in squares else 0)
        self.ep.setEnabled(bool(squares))
        self.ep.blockSignals(False)

    def load(self, board: chess.Board) -> None:
        """Show side to move, castling and en passant rights of `board` (signals blocked)."""
        widgets = [self.white, self.black, *self.castle.values()]
        for w in widgets:
            w.blockSignals(True)
        (self.white if board.turn == chess.WHITE else self.black).setChecked(True)
        fen_castling = board.castling_xfen()
        for key, box in self.castle.items():
            box.setChecked(key in fen_castling)
        for w in widgets:
            w.blockSignals(False)
        self._offer_ep(en_passant_squares(board), board.ep_square)

    def apply_to(self, board: chess.Board) -> None:
        """Set side to move, castling and en passant rights on `board` (only the rights that are possible)."""
        board.turn = chess.WHITE if self.white.isChecked() else chess.BLACK
        self._offer_ep(en_passant_squares(board), self.ep.currentData())
        board.ep_square = self.ep.currentData()
        rights = "".join(k for k, box in self.castle.items() if box.isChecked())
        board.set_castling_fen(rights or "-")
        board.castling_rights = board.clean_castling_rights()
        for key, box in self.castle.items():
            # only offer rights the king and rook placement allows
            king_sq, rook_sq = {"K": (chess.E1, chess.H1), "Q": (chess.E1, chess.A1),
                                "k": (chess.E8, chess.H8), "q": (chess.E8, chess.A8)}[key]
            color = chess.WHITE if key.isupper() else chess.BLACK
            possible = board.piece_at(king_sq) == chess.Piece(chess.KING, color) and \
                board.piece_at(rook_sq) == chess.Piece(chess.ROOK, color)
            box.setEnabled(possible)

    def show_state(self, board: chess.Board) -> None:
        self.fen.setText(board.fen())
        self.problems.setText("<br>".join(position_problems(board)))


class AnalysisBoardPage(QWidget):
    back_requested = Signal()
    hide_engine = Signal(bool)
    image_requested = Signal()

    def __init__(self, settings: Settings, engine, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.engine = engine
        self.active = False  # on screen (only then the engine is used)
        self.game = chess.pgn.Game()
        self.current: chess.pgn.GameNode = self.game
        self.info: dict[int, _Info] = {}
        self.classes: dict[int, str] = {}
        self.cache: dict[str, tuple[int, list[dict]]] = {}  # epd -> (depth, lines); memory only
        self.live: dict[str, tuple[int, list[dict]]] = {}  # in-progress results
        self.flipped = False
        self.editing = False

        # top bar
        self.back = QPushButton("← Games")
        self.back.clicked.connect(self.back_requested)
        title = QLabel("<b>Analysis board</b>")
        self.edit_btn = QPushButton("✎ Edit position")
        self.edit_btn.setToolTip("Set up a position: place, move and remove pieces")
        self.edit_btn.clicked.connect(self._edit_clicked)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setToolTip("Leave edit mode without changing the position")
        self.cancel_btn.clicked.connect(self.cancel_edit)
        self.cancel_btn.setVisible(False)
        self.reset_btn = QPushButton("New board")
        self.reset_btn.setToolTip("Start over from the initial position")
        self.reset_btn.clicked.connect(lambda: self.load_position(chess.Board()))
        top = QHBoxLayout()
        top.addWidget(self.back)
        top.addWidget(title, 1)
        self.import_btn = QToolButton()
        self.import_btn.setText("Import image")
        self.import_btn.setToolTip("Read a position from a screenshot in the clipboard (Ctrl+V)")
        self.import_btn.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.import_btn.clicked.connect(self.paste_image)
        menu = QMenu(self.import_btn)
        menu.addAction("Paste screenshot from clipboard\tCtrl+V", self.paste_image)
        menu.addAction("Open image file…", self.open_image_file)
        self.import_btn.setMenu(menu)
        self._import: tuple[dict, chess.Board] | None = None  # features + recognised board, to learn from fixes
        top.addWidget(self.import_btn)
        top.addWidget(self.reset_btn)
        top.addWidget(self.cancel_btn)
        top.addWidget(self.edit_btn)

        # board + navigation
        self.board = BoardWidget()
        self.board.move_made.connect(self._on_board_move)
        self.board.edited.connect(self._board_edited)
        self.board.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.board_area = BoardArea(self.board)
        for bar in (self.board_area.top_bar, self.board_area.bottom_bar):
            bar.set_player("")
        nav = QHBoxLayout()
        nav.addStretch(1)
        for text, tip, fn in (("⏮", "First move (Home)", self.go_first), ("◀", "Previous (←)", self.go_prev),
                              ("▶", "Next (→)", self.go_next), ("⏭", "Last move (End)", self.go_last),
                              ("⇅", "Flip board (F)", self.flip)):
            b = QToolButton()
            b.setText(text)
            b.setToolTip(tip)
            b.setMinimumWidth(40)
            b.clicked.connect(fn)
            nav.addWidget(b)
        nav.addSpacing(12)
        self.hide_btn = QToolButton()
        self.hide_btn.setText("Hide engine")
        self.hide_btn.setToolTip("Hide the engine arrows, move badge and evaluation bar on the board")
        self.hide_btn.setCheckable(True)
        self.hide_btn.toggled.connect(self.hide_engine)
        nav.addWidget(self.hide_btn)
        image_btn = QToolButton()
        image_btn.setText("Board image")
        image_btn.setToolTip("Copy or save the board as an image (Settings → Image)")
        image_btn.clicked.connect(self.image_requested)
        nav.addWidget(image_btn)
        nav.addStretch(1)
        self.turn_label = QLabel()
        self.turn_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        centre = QWidget()
        cl = QVBoxLayout(centre)
        cl.setContentsMargins(4, 0, 4, 0)
        cl.addWidget(self.board_area, 1)
        cl.addWidget(self.turn_label)
        cl.addLayout(nav)

        # right: engine lines + moves, or the edit panel
        self.lines = EngineLines(self.board)
        self.lines.line_clicked.connect(self._play_moves)
        self.moves = MoveList()
        self.moves.show_times = False
        self.moves.delete_mainline = True
        self.moves.node_clicked.connect(self.go_to)
        self.moves.delete_requested.connect(self._delete_from)
        analysis = QWidget()
        al = QVBoxLayout(analysis)
        al.setContentsMargins(0, 0, 0, 0)
        al.addWidget(self.lines)
        al.addWidget(self.moves, 1)
        self.edit_panel = _EditPanel(self)
        self.edit_panel.changed.connect(self._edit_options_changed)
        self.right = QStackedWidget()
        self.right.addWidget(analysis)
        self.right.addWidget(self.edit_panel)

        self.splitter = QSplitter()
        self.splitter.addWidget(centre)
        self.splitter.addWidget(self.right)
        self.splitter.setStretchFactor(0, 3)
        self.splitter.setStretchFactor(1, 2)
        self.splitter.setSizes([820, 480])

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 0)
        layout.addLayout(top)
        layout.addWidget(self.splitter, 1)

        for key, fn in ((Qt.Key.Key_Left, self.go_prev), (Qt.Key.Key_Right, self.go_next),
                        (Qt.Key.Key_Home, self.go_first), (Qt.Key.Key_End, self.go_last),
                        (Qt.Key.Key_F, self.flip), (Qt.Key.Key_Escape, self.back_requested.emit),
                        (QKeySequence.StandardKey.Paste, self.paste_image)):
            sc = QShortcut(QKeySequence(key), self)
            sc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            sc.activated.connect(fn)

        self._rebuild()

    # ================================================================ screen
    def set_active(self, active: bool) -> None:
        self.active = active
        if active:
            self.refresh()
            self.board.setFocus()
        else:
            self.lines.hide_popup()
            self.engine.stop_analysis()

    def apply_settings(self, settings: Settings) -> None:
        self.settings = settings
        self.board_area.apply_settings(settings)
        self.edit_panel.set_piece_set(self.board.piece_set)
        if self.active:
            self.refresh()

    def load_position(self, board: chess.Board, flipped: bool | None = None) -> None:
        """Start a new tree from `board` (e.g. a game's current position)."""
        if self.editing:
            self._leave_edit()
        game = chess.pgn.Game()
        if board.fen() != chess.STARTING_FEN:
            game.setup(board)
        self.game = game
        self.current = game
        self.board.clear_drawings()
        if flipped is not None:
            self.flipped = flipped
        self._rebuild()
        self.refresh()

    # ================================================================ tree + evaluations
    def _rebuild(self) -> None:
        self.info.clear()
        stack: list[tuple[chess.pgn.GameNode, chess.Board]] = [(self.game, self.game.board())]
        while stack:
            node, board = stack.pop()
            self.info[id(node)] = _Info(board, board.epd())
            for child in node.variations:
                b = board.copy()  # with the moves before it, to see repetitions
                b.push(child.move)
                stack.append((child, b))

    def _entry(self, epd: str) -> tuple[int, list[dict]] | None:
        cached, live = self.cache.get(epd), self.live.get(epd)
        if live and (not cached or live[0] > cached[0]):
            return live
        return cached

    def _recompute(self) -> None:
        self.classes.clear()
        for info in self.info.values():
            info.win = an.position_win_pct(info.board, self._entry(info.epd))
        thresholds = (self.settings.inaccuracy, self.settings.mistake, self.settings.blunder)
        root = self.info[id(self.game)]
        book = {id(self.game): root.epd == chess.Board().epd() or an.in_book(root.epd)}
        stack: list[chess.pgn.GameNode] = [self.game]
        while stack:  # parents before children
            node = stack.pop()
            stack.extend(node.variations)
            if node.parent is None:
                continue
            parent, here = self.info[id(node.parent)], self.info[id(node)]
            book[id(node)] = book[id(node.parent)] and an.in_book(here.epd)
            cls = an.classify_full(parent.board, node.move, parent.win, here.win,
                                   self._entry(parent.epd), self._entry(here.epd),
                                   node.parent.move if node.parent.parent is not None else None,
                                   self.classes.get(id(node.parent)), book[id(node)], thresholds,
                                   an.drawn_by_rule(here.board))
            if cls:
                self.classes[id(node)] = cls

    # ================================================================ display
    def refresh(self) -> None:
        if self.editing:
            return
        self._recompute()
        self._show_position()
        self.moves.render(self.game, self.current, self.classes, [])

    def _wanted_lines(self, board: chess.Board) -> int:
        return max(1, min(self.settings.wanted_lines, board.legal_moves.count()))

    def _show_position(self) -> None:
        node = self.current
        info = self.info[id(node)]
        board = info.board
        self.board.set_flipped(self.flipped)
        self.board.set_position(board, node.move if node.parent else None)
        cls = self.classes.get(id(node))
        self.board.set_marker((node.move.to_square, cls) if cls else None)
        self.turn_label.setText("White to move" if board.turn == chess.WHITE else "Black to move")
        self.board_area.show_material(board, self.flipped)

        thinking = False
        if self.active and not an.game_over(board):
            cached = self.cache.get(info.epd)
            want = self._wanted_lines(board)
            if not (cached and cached[0] >= self.settings.live_depth and len(cached[1]) >= want):
                self.engine.analyse(board.fen(), self.settings.live_depth, want, owner=OWNER)
                thinking = True
        if not thinking:
            self.engine.stop_analysis()
        self._show_engine(info, thinking)

    def _show_engine(self, info: _Info, thinking: bool) -> None:
        board = info.board
        entry = self._entry(info.epd)
        self.board.set_eval(info.win, eval_label(board, entry) if info.win is not None else "")
        self.board.set_arrows(engine_arrows(board, entry[1], MULTIPV) if entry else [])
        if board.is_checkmate():
            self.lines.set_message("<b>Checkmate</b>")
        elif an.game_over(board):
            self.lines.set_message("<b>Draw</b>")
        elif not entry or not entry[1]:
            self.lines.set_message("<i>Live engine thinking…</i>" if thinking else "")
        else:
            state = "thinking…" if thinking else "done"
            self.lines.show_lines(board, entry[1], f"Depth {entry[0]}/{self.settings.live_depth} · {state}")

    # ================================================================ live engine (from the main window)
    def live_update(self, epd: str, depth: int, lines: list) -> None:
        self.live[epd] = (depth, lines)
        info = self.info.get(id(self.current))
        if self.active and not self.editing and info and info.epd == epd:
            info.win = an.position_win_pct(info.board, self._entry(epd))
            self._show_engine(info, True)

    def live_done(self, epd: str, depth: int, lines: list) -> None:
        self.live.pop(epd, None)
        old = self.cache.get(epd)
        if not old or depth > old[0] or (depth == old[0] and len(lines) >= len(old[1])):
            self.cache[epd] = (depth, lines)
        if self.active and not self.editing:
            self._recompute()
            self.moves.render(self.game, self.current, self.classes, [])
            info = self.info[id(self.current)]
            if info.epd == epd:
                self._show_engine(info, False)

    # ================================================================ navigation + moves
    def go_to(self, node: chess.pgn.GameNode) -> None:
        if self.editing:
            return
        self.current = node
        self._show_position()
        self.moves.render(self.game, self.current, self.classes, [])

    def go_prev(self) -> None:
        if self.current.parent is not None:
            self.go_to(self.current.parent)

    def go_next(self) -> None:
        if self.current.variations:
            self.go_to(self.current.variations[0])

    def go_first(self) -> None:
        self.go_to(self.game)

    def go_last(self) -> None:
        self.go_to(self.current.end())

    def flip(self) -> None:
        self.flipped = not self.flipped
        self.board.set_flipped(self.flipped)
        self.board_area.show_material(self.board.board, self.flipped)

    def _on_board_move(self, move: chess.Move) -> None:
        self._play_moves([move])

    def _play_moves(self, moves: list[chess.Move]) -> None:
        """Go to the position after these moves, adding the ones that aren't in the tree yet."""
        node = self.current
        added = False
        for move in moves:
            child = next((c for c in node.variations if c.move == move), None)
            if child is None:
                child = node.add_variation(move)
                b = self.info[id(node)].board.copy()
                b.push(move)
                self.info[id(child)] = _Info(b, b.epd())
                added = True
            node = child
        if added:
            self.current = node
            self.refresh()
        else:
            self.go_to(node)

    def _delete_from(self, node: chess.pgn.GameNode) -> None:
        if node.parent is None:
            return
        cur = self.current
        while cur is not None:
            if cur is node:
                self.current = node.parent
                break
            cur = cur.parent
        node.parent.remove_variation(node)
        self._rebuild()
        self.refresh()

    # ================================================================ edit mode
    def _edit_clicked(self) -> None:
        if self.editing:
            self.finish_edit()
        else:
            self.start_edit()

    def start_edit(self, board: chess.Board | None = None) -> None:
        self.editing = True
        self.engine.stop_analysis()
        self.lines.hide_popup()
        if board is None:
            board = self.info[id(self.current)].board.copy(stack=False)
            self._import = None
            self.edit_panel.notes.setText("")
        self.board.edit_mode = True
        self.board.set_position(board, None)
        self.board.set_arrows([])
        self.board.set_marker(None)
        self.board.set_eval(None, "")
        self.edit_panel.load(board)
        self.edit_panel.apply_to(self.board.board)
        self.edit_panel.show_state(self.board.board)
        self.board_area.show_material(self.board.board, self.flipped)
        self.right.setCurrentIndex(1)
        self.turn_label.setText("")
        self.edit_btn.setText("✓ Done")
        self.edit_btn.setToolTip("Analyse this position")
        self.cancel_btn.setVisible(True)
        self.reset_btn.setEnabled(False)
        self.board.setFocus()

    def set_edit_board(self, board: chess.Board) -> None:
        self.board.set_position(board, None)
        self.edit_panel.load(board)
        self.edit_panel.apply_to(self.board.board)
        self.edit_panel.show_state(self.board.board)
        self.board_area.show_material(self.board.board, self.flipped)

    def _board_edited(self, _board: chess.Board) -> None:
        self.edit_panel.apply_to(self.board.board)  # castling / en passant may no longer be possible
        self.edit_panel.show_state(self.board.board)
        self.board_area.show_material(self.board.board, self.flipped)

    def _edit_options_changed(self) -> None:
        self.edit_panel.apply_to(self.board.board)
        self.edit_panel.show_state(self.board.board)
        self.board_area.show_material(self.board.board, self.flipped)
        self.board.update()

    def finish_edit(self) -> None:
        board = self.board.board.copy(stack=False)
        self.edit_panel.apply_to(board)
        problems = position_problems(board)
        if problems:
            self.edit_panel.problems.setText("Can't analyse this position:<br>" + "<br>".join(problems))
            return
        before = self.info[id(self.current)].board
        self._learn_from_import(board)
        self._leave_edit()
        if board.fen() != before.fen():  # unchanged: keep the moves
            self.load_position(board)
        else:
            self.refresh()

    def cancel_edit(self) -> None:
        self._import = None
        self._leave_edit()
        self.refresh()

    def _leave_edit(self) -> None:
        self.editing = False
        self.board.edit_mode = False
        self.board._drag_from = None
        self.right.setCurrentIndex(0)
        self.edit_btn.setText("✎ Edit position")
        self.edit_btn.setToolTip("Set up a position: place, move and remove pieces")
        self.cancel_btn.setVisible(False)
        self.reset_btn.setEnabled(True)

    # ================================================================ import from image
    def paste_image(self) -> None:
        data = QGuiApplication.clipboard().mimeData()
        image = QImage()
        if data is not None and data.hasImage():
            image = QImage(QGuiApplication.clipboard().image())
        elif data is not None and data.hasUrls():  # an image file copied in the file manager
            for url in data.urls():
                if url.isLocalFile() and image.load(url.toLocalFile()):
                    break
        if image.isNull():
            QMessageBox.information(self, "Import image", "The clipboard has no image. Take a screenshot of a "
                                    "board (the whole window is fine) and copy it, then paste again.")
            return
        self.import_image(image)

    def open_image_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Open image", "", "Images (*.png *.jpg *.jpeg *.webp *.bmp)")
        if not path:
            return
        image = QImage(path)
        if image.isNull():
            QMessageBox.warning(self, "Import image", "Could not read that image.")
            return
        self.import_image(image)

    def import_image(self, image: QImage) -> None:
        from . import imagepos  # numpy is loaded only when needed
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            with timed(log, f"Reading a position from a {image.width()}×{image.height()} image", logging.INFO):
                result = imagepos.recognise(image)
        except imagepos.NotFound as e:
            QApplication.restoreOverrideCursor()
            QMessageBox.information(self, "Import image", f"{e}\n\nIt works with screenshots of digital boards "
                                    "(cropped, or the whole window).")
            return
        QApplication.restoreOverrideCursor()
        if self.editing:
            self._leave_edit()
        self.flipped = result.flipped
        self.board.set_flipped(self.flipped)
        self.start_edit(result.board)
        self._import = (result.features, result.board.copy())
        count = len(result.board.piece_map())
        log.info("Image import: %d pieces, %s, %s", count, result.board.fen(), "; ".join(result.notes))
        self.edit_panel.notes.setText(
            f"Read {count} pieces from the image. Check them, fix anything wrong and click Done; "
            "the app remembers your fixes for next time.<br>" + "<br>".join(result.notes))

    def _learn_from_import(self, final: chess.Board) -> None:
        """After Done: remember how this site's pieces look, if the position is still the imported one
        (only fixed here and there, not set up anew)."""
        if self._import is None:
            return
        features, recognised = self._import
        self._import = None
        changed = sum(final.piece_at(sq) != recognised.piece_at(sq) for sq in chess.SQUARES)
        log.info("Image import: %d square(s) fixed by hand%s", changed,
                 ", learning from them" if changed <= max(4, len(recognised.piece_map()) // 3) else "")
        if changed <= max(4, len(recognised.piece_map()) // 3):
            from . import imagepos
            imagepos.learn(features, final)

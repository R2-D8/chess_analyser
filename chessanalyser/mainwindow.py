"""Main window: game list | board + graphs | analysis summary, engine lines, move list."""
from __future__ import annotations

import gc
import io
import logging
from dataclasses import asdict, dataclass

import chess
import chess.engine
import chess.pgn
from PySide6.QtCore import QEvent, QSettings, Qt, QTimer, QUrl
from PySide6.QtGui import QAction, QDesktopServices, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMainWindow, QMessageBox, QProgressBar, QPushButton,
    QSplitter, QStackedWidget, QTabWidget, QToolButton, QVBoxLayout, QWidget,
)

from . import analysis as an
from .board import BoardArea, BoardWidget
from .boardimage import export_board
from .chesscom import result_for, time_label
from .batch import LIVE, MANUAL, BatchManager, alt_limit, deep_limit, describe, plan_game
from .config import APP_ID, APP_NAME, MULTIPV, Settings
from .db import Database
from .engine import GameAnalysisWorker, LiveEngine
from .enginelines import EngineLines, engine_arrows, eval_label
from .gamelist import GameListPanel
from .graphs import EvalGraph, TimeGraph
from .log import LOG_FILE
from .movelist import MoveList
from .preview import game_header, player_name, summary_table
from .sandbox import OWNER as BOARD_OWNER, AnalysisBoardPage
from .settings_dialog import SettingsDialog
from .sounds import Sounds
from .statspage import StatsPage
from .theme import apply_theme, hint_color

log = logging.getLogger(__name__)

STATS = 3  # the statistics' place in the stack of screens
HISTORY = 50  # screens remembered for the mouse's Back / Forward buttons
PARTIAL_MIN_DEPTH = 12  # shallower unfinished live lines are not worth keeping


@dataclass
class NodeInfo:
    board: chess.Board  # position after the node's move
    epd: str
    win: float | None  # White's win chance (None = not evaluated)


class MainWindow(QMainWindow):
    def __init__(self, settings: Settings, db: Database):
        super().__init__()
        self.settings = settings
        self.db = db
        self.setWindowTitle(APP_NAME)

        # Python's garbage collector runs in whatever thread happens to allocate, e.g. python-chess's
        # engine thread, and freeing Qt objects outside the GUI thread crashes. Collect here instead.
        gc.disable()
        self._gc_ticks = 0
        self._gc_timer = QTimer(self)
        self._gc_timer.setInterval(1000)
        self._gc_timer.timeout.connect(self._collect_garbage)
        self._gc_timer.start()

        # game state
        self.game_info: dict | None = None
        self.game: chess.pgn.Game | None = None
        self.current: chess.pgn.GameNode | None = None
        self.mainline: list[chess.pgn.GameNode] = []
        # The game as played (chess.com's PGN), never with your own moves: accuracy, graphs and analysis
        # use this one. self.game also gets your variations, kept only while the game is open.
        self.original: chess.pgn.Game | None = None
        self._last_ply = 0  # of the game as played; your own moves can continue after it
        self._game_epds: set[str] = set()  # its positions: only their evaluations are stored
        self.info: dict[int, NodeInfo] = {}  # id(node) -> info
        self.classes: dict[int, str] = {}  # id(node) -> classification
        self.evals: dict[str, tuple[int, list[dict]]] = {}  # epd -> (depth, lines)
        self.live: dict[str, tuple[int, list[dict]]] = {}  # in-progress live results
        # Live searches left before their target depth, kept for arrows and lines only: they never
        # count for accuracy or badges. Also in the database, until a full result replaces them.
        self.partial: dict[str, tuple[int, list[dict]]] = {}
        self._unsaved: set[str] = set()  # epds with live results not yet kept or finished
        self.clocks: list[float | None] = []
        self.spent: list[float | None] = []
        self.flipped = False
        self.worker: GameAnalysisWorker | None = None
        self._old_workers: set[GameAnalysisWorker] = set()
        # Engine results arrive faster than a long game can be redrawn: they are gathered and shown at most
        # a few times a second, so the window stays responsive.
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(250)
        self._refresh_timer.timeout.connect(self._refresh_all)

        self.engine = LiveEngine(settings)
        # one Stockfish for both screens; each request says who asked
        self.engine.update.connect(lambda owner, *a: self.sandbox.live_update(*a) if owner == BOARD_OWNER
                                   else self._live_update(*a))
        self.engine.finished_position.connect(lambda owner, *a: self.sandbox.live_done(*a)
                                              if owner == BOARD_OWNER else self._live_done(*a))
        self.engine.failed.connect(self._engine_failed)
        # the batch pauses while the live engine thinks; resumes a few seconds after it stops
        self.engine.busy.connect(lambda busy: self.batch.pause(LIVE) if busy
                                 else self.batch.resume(LIVE, delay_ms=3000))
        self.engine.start()

        self.batch = BatchManager(db, settings, self)
        self.batch.position_stored.connect(self._batch_position)
        self.batch.failed.connect(lambda msg: self.statusBar().showMessage(
            f"Batch paused: {msg}", 15000))

        self._build_ui()
        self._apply_settings()
        self._restore_window()
        self._refresh_all()

        # Back / Forward mouse buttons move through the screens visited, like a web browser. An entry is
        # {"screen": stack index}, for a game also "game" (chess.com game), "ply" and "from_stats".
        self._history: list[dict] = [{"screen": 0}]
        self._history_pos = 0
        self._navigating = False  # the screen change being recorded comes from Back / Forward
        self.stack.currentChanged.connect(self._screen_changed)
        QApplication.instance().installEventFilter(self)  # the buttons work wherever the mouse is

    def _collect_garbage(self) -> None:
        self._gc_ticks += 1
        gc.collect(2 if self._gc_ticks % 30 == 0 else 0)  # young objects every second, all every 30 s

    # ================================================================ UI
    def _build_ui(self) -> None:
        menu = self.menuBar().addMenu("&File")
        act = QAction("&Analysis board", self)
        act.setShortcut(QKeySequence("Ctrl+B"))
        act.triggered.connect(lambda: self.show_board())
        menu.addAction(act)
        act = QAction("S&tats", self)
        act.setShortcut(QKeySequence("Ctrl+T"))
        act.triggered.connect(self.show_stats)
        menu.addAction(act)
        act = QAction("&Settings…", self)
        act.setShortcut(QKeySequence("Ctrl+,"))
        act.triggered.connect(self.open_settings)
        menu.addAction(act)
        act = QAction("&Quit", self)
        act.setShortcut(QKeySequence.StandardKey.Quit)
        act.triggered.connect(self.close)
        menu.addAction(act)
        menu = self.menuBar().addMenu("&Help")
        act = QAction("Open &log folder", self)
        act.setStatusTip(f"The folder with {LOG_FILE.name}: send that file along when you report a problem")
        act.triggered.connect(self._open_log_folder)
        menu.addAction(act)

        # ---- screen 1: game list (each row shows accuracy + a small eval graph)
        self.games = GameListPanel(self.db, self.settings.username, self.batch)
        self.games.new_games.connect(self._new_games)
        self.games.game_selected.connect(self.open_game)
        self.games.open_at.connect(self.open_game)
        self.games.board_requested.connect(lambda: self.show_board())
        self.games.account_chosen.connect(self.switch_account)
        self.games.add_account.connect(self.add_account)
        self.games.stats_requested.connect(self.show_stats)

        # ---- screen 4: statistics
        self.stats = StatsPage(self.db)
        self.stats.back_requested.connect(self.show_list)
        self.stats.account_chosen.connect(self.switch_account)
        self.stats.game_chosen.connect(self._open_from_stats)
        self.batch.game_done.connect(self.stats.game_analysed)
        self._sync_accounts()
        self.games.check_others()

        # ---- screen 2: analysis

        # centre: players, board, navigation, graphs
        self.board = BoardWidget()
        self.board.move_made.connect(self._on_board_move)
        self.board_area = BoardArea(self.board)
        self.top_bar, self.bottom_bar = self.board_area.top_bar, self.board_area.bottom_bar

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
        self.hide_btn.toggled.connect(self._hide_engine)
        nav.addWidget(self.hide_btn)
        image_btn = QToolButton()
        image_btn.setText("Board image")
        image_btn.setToolTip("Copy or save the board as an image (Settings → Image)")
        image_btn.clicked.connect(lambda: self._export_image(self.board))
        nav.addWidget(image_btn)
        nav.addStretch(1)

        self.eval_graph = EvalGraph()
        self.time_graph = TimeGraph()
        self.eval_graph.ply_clicked.connect(self._goto_ply)
        self.time_graph.ply_clicked.connect(self._goto_ply)
        graphs = QTabWidget()
        graphs.addTab(self.eval_graph, "Evaluation")
        graphs.addTab(self.time_graph, "Time per move")
        graphs.setMaximumHeight(170)

        centre = QWidget()
        cl = QVBoxLayout(centre)
        cl.setContentsMargins(4, 0, 4, 0)
        cl.addWidget(self.board_area, 1)
        cl.addLayout(nav)
        cl.addWidget(graphs)

        # right: summary, analysis control, engine lines, move list
        self.summary = QLabel()
        self.summary.setTextFormat(Qt.TextFormat.RichText)
        self.analyse_btn = QPushButton("Analyse game")
        self.analyse_btn.clicked.connect(self._analyse_clicked)
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        self.progress.setFormat("%v / %m positions")
        self.lines = EngineLines(self.board)
        self.lines.line_clicked.connect(self._play_moves)
        self.moves = MoveList()
        self.moves.node_clicked.connect(self.go_to)
        self.moves.delete_requested.connect(self._delete_variation)

        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(4, 0, 0, 0)
        rl.addWidget(self.summary)
        row = QHBoxLayout()
        row.addWidget(self.analyse_btn)
        row.addWidget(self.progress, 1)
        rl.addLayout(row)
        rl.addWidget(self.lines)
        rl.addWidget(self.moves, 1)

        self.splitter = QSplitter()
        self.splitter.addWidget(centre)
        self.splitter.addWidget(right)
        self.splitter.setStretchFactor(0, 3)
        self.splitter.setStretchFactor(1, 2)
        self.splitter.setSizes([820, 480])

        self.back = QPushButton()
        self.back.clicked.connect(self._game_back)
        self._set_game_return(False)
        self.game_title = QLabel()
        self.game_title.setTextFormat(Qt.TextFormat.RichText)
        to_board = QPushButton("Analysis board")
        to_board.setToolTip("Open this position on the analysis board (edit it, play from it)")
        to_board.clicked.connect(self._open_position_on_board)
        top = QHBoxLayout()
        top.addWidget(self.back)
        top.addWidget(self.game_title, 1)
        top.addWidget(to_board)
        self.analysis_page = QWidget()
        al = QVBoxLayout(self.analysis_page)
        al.setContentsMargins(4, 4, 4, 0)
        al.addLayout(top)
        al.addWidget(self.splitter, 1)

        self.stack = QStackedWidget()
        self.stack.addWidget(self.games)
        self.stack.addWidget(self.analysis_page)
        # ---- screen 3: analysis board (free analysis, set up positions)
        self.sandbox = AnalysisBoardPage(self.settings, self.engine)
        self.sandbox.back_requested.connect(self._board_back)
        self.sandbox.hide_engine.connect(self._hide_engine)
        self.sandbox.image_requested.connect(lambda: self._export_image(self.sandbox.board))
        self._board_return = 0  # screen to go back to
        self.stack.addWidget(self.sandbox)
        self.stack.addWidget(self.stats)
        self.setCentralWidget(self.stack)
        self.sounds = Sounds(self)
        for board in (self.board, self.sandbox.board):
            board.move_shown.connect(self.sounds.play)

        # keyboard shortcuts only on the analysis screen
        self.board.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        for key, fn in ((Qt.Key.Key_Left, self.go_prev), (Qt.Key.Key_Right, self.go_next),
                        (Qt.Key.Key_Home, self.go_first), (Qt.Key.Key_End, self.go_last),
                        (Qt.Key.Key_F, self.flip), (Qt.Key.Key_Escape, self._game_back)):
            sc = QShortcut(QKeySequence(key), self.analysis_page)
            sc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            sc.activated.connect(fn)

        self.statusBar()

    # ================================================================ back / forward
    def eventFilter(self, obj, event) -> bool:
        if event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick) and \
                event.button() in (Qt.MouseButton.BackButton, Qt.MouseButton.ForwardButton):
            window = obj.window() if isinstance(obj, QWidget) else None
            if window is self or (window is None and QApplication.activeWindow() is self):
                self.navigate(-1 if event.button() == Qt.MouseButton.BackButton else 1)
                return True
        return super().eventFilter(obj, event)

    def navigate(self, step: int) -> None:
        """Go back (-1) or forward (+1) in the history of screens."""
        target = self._history_pos + step
        if not 0 <= target < len(self._history):
            return
        self._remember_ply()
        entry = self._history[target]
        log.debug("Mouse %s to %s", "back" if step < 0 else "forward", self._describe(entry))
        self._history_pos = target
        self._navigating = True
        screen = entry["screen"]
        if screen == 0:
            self.show_list()
        elif screen == 1:
            self.open_game(entry["game"], entry.get("ply"))
            self._set_game_return(entry.get("from_stats", False))
        elif screen == 2:
            self.show_board()  # the board keeps its position while you're elsewhere
        elif screen == STATS:
            if self.stack.currentIndex() != STATS:
                self._leave_boards()
                self.stack.setCurrentIndex(STATS)
                self._forget_variations()
                if self.stats.all_rows:
                    self.stats.resume()  # as it was: a list of games stays open
                else:
                    self.stats.open()
                self.stats.setFocus()
        # after _record, which the screen change queued: later changes are new steps again
        QTimer.singleShot(0, lambda: setattr(self, "_navigating", False))

    def _screen_changed(self, _index: int) -> None:
        if not self._navigating:  # else navigate() did it, for the entry that was being left
            self._remember_ply()
        QTimer.singleShot(0, self._record)  # once the new screen is set up (open_game, return button)

    def _remember_ply(self) -> None:
        """The game entry being left keeps the move you were on."""
        entry = self._history[self._history_pos]
        if entry["screen"] == 1 and self.current is not None and self.game_info is not None \
                and self.game_info["url"] == entry["game"]["url"]:
            entry["ply"] = self._mainline_ply(self.current)

    def _record(self) -> None:
        screen = self.stack.currentIndex()
        entry = {"screen": screen}
        if screen == 1:
            if self.game_info is None:
                return
            entry.update(game=self.game_info, ply=self._mainline_ply(self.current) if self.current else 0,
                         from_stats=self._game_from_stats)
        if self._navigating:
            self._history[self._history_pos] = entry  # the same step, as it is now
            return
        here = self._history[self._history_pos]
        if here["screen"] == screen and (screen != 1 or here["game"]["url"] == entry["game"]["url"]):
            return
        # a new step: what was ahead of it is forgotten, as in a browser
        self._history = self._history[:self._history_pos + 1] + [entry]
        self._history = self._history[-HISTORY:]
        self._history_pos = len(self._history) - 1

    @staticmethod
    def _describe(entry: dict) -> str:
        names = {0: "game list", 1: "game", 2: "analysis board", STATS: "stats"}
        name = names.get(entry["screen"], str(entry["screen"]))
        return f"{name} {entry['game']['url']} at ply {entry.get('ply')}" if entry["screen"] == 1 else name

    def _open_log_folder(self) -> None:
        log.info("Opening the log folder")
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(LOG_FILE.parent))):
            QMessageBox.information(self, APP_NAME, f"The log is here:\n{LOG_FILE}")

    def _restore_window(self) -> None:
        qs = QSettings(APP_ID, "window")
        geo = qs.value("geometry")
        if geo is not None:
            self.restoreGeometry(geo)
        else:
            self.resize(1400, 860)
        state = qs.value("analysis_splitter")
        if state is not None:
            self.splitter.restoreState(state)

    def closeEvent(self, event) -> None:
        log.info("Closing")
        # Stop the batch first, so nothing (a finished worker, the live engine going idle)
        # can start a new background thread while the app is quitting.
        self.batch.shutdown()
        self.games.refresh_timer.stop()
        self.stats.shutdown()
        qs = QSettings(APP_ID, "window")
        qs.setValue("geometry", self.saveGeometry())
        qs.setValue("analysis_splitter", self.splitter.saveState())
        self.lines.hide_popup()
        self.sandbox.lines.hide_popup()
        if self.worker:
            self.worker.cancel()
        for w in [self.worker, *self._old_workers]:
            if w:
                w.wait(10000)
        self.engine.shutdown()
        self._keep_partials()
        self.batch.shutdown()
        super().closeEvent(event)

    # ================================================================ settings
    def open_settings(self) -> None:
        dlg = SettingsDialog(self.settings, self)
        if not dlg.exec():
            return
        new = dlg.result_settings()
        new.normalise_accounts()
        old_values, new_values = asdict(self.settings), asdict(new)
        changes = [f"{k} {old_values.get(k)!r} -> {v!r}" for k, v in new_values.items() if old_values.get(k) != v]
        log.info("Settings changed: %s", ", ".join(changes) or "nothing")
        engine_changed = (new.stockfish_path, new.threads, new.hash_mb) != \
            (self.settings.stockfish_path, self.settings.threads, self.settings.hash_mb)
        for a in new.auto_queue_accounts:
            if not self.settings.auto_queues(a):
                self.games.ignore_games_until_now(a)
        self.settings = new
        new.save()
        self._apply_settings()
        if engine_changed:
            self.engine.apply_settings(new)
        self.batch.apply_settings(new)
        self.batch.set_account(new.username)
        self._sync_accounts()
        self.games.set_username(new.username)
        self.games.invalidate_summaries()  # badge style / thresholds may have changed
        self._refresh_all()

    def _apply_settings(self) -> None:
        s = self.settings
        an.apply_style(s.classification_style)
        apply_theme(s.app_theme)
        self.board_area.apply_settings(s)
        self.sounds.sound_set = s.sounds
        self.games.set_thresholds((s.inaccuracy, s.mistake, s.blunder))
        self.stats.set_classification((s.inaccuracy, s.mistake, s.blunder))
        self.sandbox.apply_settings(s)
        self.games.set_auto_refresh(s.auto_refresh_min)

    # ================================================================ opening games
    def show_list(self) -> None:
        self._leave_boards()
        self.games.invalidate_summaries()  # analysis may have changed
        self.stack.setCurrentIndex(0)
        self._forget_variations()
        self.games.tree.setFocus()

    def _leave_boards(self) -> None:
        self.lines.hide_popup()
        self.sandbox.set_active(False)
        self.engine.stop_analysis()
        self._keep_partials()

    def show_stats(self) -> None:
        if self.stack.currentIndex() == STATS:
            return
        self._leave_boards()
        self.stack.setCurrentIndex(STATS)
        self._forget_variations()
        self.stats.open()
        self.stats.setFocus()

    def _open_from_stats(self, g: dict) -> None:
        self.open_game(g)
        self._set_game_return(True)

    def _set_game_return(self, stats: bool) -> None:
        """Where "back" goes from the game: the statistics or the game list."""
        self._game_from_stats = stats
        self.back.setText("← Stats" if stats else "← Games")
        self.back.setToolTip(f"Back to the {'statistics' if stats else 'game list'} (Esc)")

    def _game_back(self) -> None:
        if not self._game_from_stats:
            self.show_list()
            return
        self._leave_boards()
        self.stack.setCurrentIndex(STATS)
        self._forget_variations()
        self.stats.resume()  # keeps the list of games that was open
        self.stats.setFocus()

    def _show_analysis(self) -> None:
        self.sandbox.set_active(False)
        self.stack.setCurrentIndex(1)
        self.board.setFocus()

    def show_board(self, board: chess.Board | None = None, flipped: bool | None = None) -> None:
        """Go to the analysis board; with `board`, start a new analysis from that position."""
        index = self.stack.currentIndex()
        if index != 2:
            self._board_return = index
        if index == STATS:  # the list is where the analysis board goes back to
            self._board_return = 0
        self.lines.hide_popup()
        self.engine.stop_analysis()
        self._keep_partials()
        self.sandbox.back.setText("← Game" if self._board_return == 1 else "← Games")
        self.sandbox.back.setToolTip(f"Back to the {'game' if self._board_return == 1 else 'game list'} (Esc)")
        if board is not None:
            self.sandbox.load_position(board, flipped)
        self.stack.setCurrentIndex(2)
        self.sandbox.set_active(True)

    def _open_position_on_board(self) -> None:
        if self.current is not None:
            self.show_board(self.info[id(self.current)].board, self.flipped)

    def _board_back(self) -> None:
        if self._board_return == 1 and self.game is not None:
            self._show_analysis()
            self._refresh_position()  # restarts the live engine here if needed
        else:
            self.show_list()

    def open_game(self, g: dict, ply: int | None = None) -> None:
        self._set_game_return(False)
        if self.game_info and self.game_info["url"] == g["url"]:
            self._show_analysis()
            # same game: keep it (and any running analysis), but start from the initial position
            self._goto_ply(ply if ply is not None else 0)
            return
        self._stop_game_analysis()
        game = chess.pgn.read_game(io.StringIO(g["pgn"]))
        if game is None:
            log.warning("Could not read the PGN of %s", g["url"])
            QMessageBox.warning(self, APP_NAME, "Could not read this game's PGN.")
            return
        log.info("Opening %s (%s – %s)", g["url"], g["white"]["username"], g["black"]["username"])
        self.game_info = g
        self.game = game
        self.board.clear_drawings()
        self.mainline = [game, *game.mainline()]
        self.original = chess.pgn.read_game(io.StringIO(g["pgn"]))
        self._last_ply = self.moves.last_ply = self.mainline[-1].ply()
        self.clocks, self.spent = an.clock_data(game)
        self._keep_partials()
        self.live.clear()
        colour = "white"
        if self.settings.username:
            colour, _ = result_for(g, self.settings.username)
        self.flipped = self.settings.auto_flip and colour == "black"
        self.current = game
        if ply is not None and 0 <= ply < len(self.mainline):
            self.current = self.mainline[ply]
        self.game_title.setText(game_header(g, game).replace("<br>", " &nbsp;·&nbsp; ", 1).split("<br>")[0]
                                + f" &nbsp;·&nbsp; <span style='color:{hint_color()}'>{time_label(g)}</span>")
        self._rebuild_tree()
        self._game_epds = {i.epd for i in self.info.values()}
        epds = list(self._game_epds)
        self.evals = self.db.get_evals(epds)
        self.partial = self.db.get_partials(epds)
        self._refresh_all()
        self._show_analysis()
        if self.settings.auto_analyse:
            self.start_game_analysis()

    def _rebuild_tree(self) -> None:
        """Recompute board/epd for every node in the game tree."""
        self.info.clear()
        if self.game is None:
            return
        stack: list[tuple[chess.pgn.GameNode, chess.Board]] = [(self.game, self.game.board())]
        while stack:
            node, board = stack.pop()
            self.info[id(node)] = NodeInfo(board, board.epd(), None)
            for child in node.variations:
                b = board.copy()  # with the moves before it, to see repetitions
                b.push(child.move)
                stack.append((child, b))

    def _is_game_move(self, node: chess.pgn.GameNode) -> bool:
        """Part of the game as played (or its start), not one of your own moves."""
        return node.is_mainline() and node.ply() <= self._last_ply

    def _forget_variations(self) -> None:
        """The game was closed: back to the moves as played. A running analysis goes on."""
        self.board.clear_drawings()
        if self.game is None:
            return
        if self.current is not None:
            self.current = self.mainline[self._mainline_ply(self.current)]
        for node, following in zip(self.mainline, [*self.mainline[1:], None]):
            node.variations = [following] if following is not None else []
        self._rebuild_tree()
        self.live.clear()
        self.evals = {e: v for e, v in self.evals.items() if e in self._game_epds}
        self.partial = {e: v for e, v in self.partial.items() if e in self._game_epds}
        self._refresh_all()

    # ================================================================ analysis state
    def _recompute(self) -> None:
        """Win chances, classifications, graph data and summary from cached evals."""
        self.classes.clear()
        if self.game is None:
            return
        for info in self.info.values():
            info.win = an.position_win_pct(info.board, self._entry(info.epd))
        thresholds = (self.settings.inaccuracy, self.settings.mistake, self.settings.blunder)
        book: dict[int, bool] = {id(self.game): True}  # still in the opening book along this line?
        stack: list[chess.pgn.GameNode] = [self.game]
        while stack:  # parents are always handled before their children
            node = stack.pop()
            stack.extend(node.variations)
            if node.parent is None:
                continue
            parent = self.info[id(node.parent)]
            here = self.info[id(node)]
            book[id(node)] = book[id(node.parent)] and an.in_book(here.epd)
            cls = an.classify_full(parent.board, node.move, parent.win, here.win,
                                   self._entry(parent.epd), self._entry(here.epd),
                                   node.parent.move if node.parent.parent is not None else None,
                                   self.classes.get(id(node.parent)), book[id(node)], thresholds,
                                   an.drawn_by_rule(here.board))
            if cls:
                self.classes[id(node)] = cls

    def _entry(self, epd: str) -> tuple[int, list[dict]] | None:
        """Best available evaluation: cached, or a deeper in-progress live result."""
        cached = self.evals.get(epd)
        live = self.live.get(epd)
        if live and (not cached or live[0] > cached[0]):
            return live
        return cached

    # ================================================================ refresh
    def _refresh_soon(self) -> None:
        if not self._refresh_timer.isActive():  # not restarted: a steady stream still shows up
            self._refresh_timer.start()

    def _refresh_all(self) -> None:
        self._refresh_timer.stop()  # done now
        self._recompute()
        self._refresh_summary()
        self._refresh_graphs()
        self._refresh_position()
        self.moves.render(self.game, self.current, self.classes, self.spent)

    def _refresh_summary(self) -> None:
        g = self.game_info
        if g is None or self.game is None:
            self.summary.setText("<b>No game open.</b>")
            self.analyse_btn.setEnabled(False)
            self.top_bar.set_player("")
            self.bottom_bar.set_player("")
            self._summary = None
            return
        self._update_analyse_button()
        s = an.mainline_summary(self.original, self._entry,
                                (self.settings.inaccuracy, self.settings.mistake, self.settings.blunder))
        self._summary = s
        status = "" if s["evaluated"] == s["positions"] else \
            f"<br><i>{s['evaluated']} of {s['positions']} positions evaluated</i>"
        self.summary.setText(summary_table(g, s) + status)
        white_bar, black_bar = (self.top_bar, self.bottom_bar) if self.flipped else (self.bottom_bar, self.top_bar)
        white_bar.set_player(f"⚪ {player_name(g, 'white')}")
        black_bar.set_player(f"⚫ {player_name(g, 'black')}")

    def _refresh_graphs(self) -> None:
        s = getattr(self, "_summary", None)
        if self.game is None or s is None:
            self.eval_graph.set_data([], [], {}, [])
            self.time_graph.set_data([], [], [])
            return
        self.eval_graph.set_data(s["wins"], s["scores"], s["marks"], s["labels"])
        self.time_graph.set_data(self.spent, self.clocks, s["labels"])

    def _mainline_ply(self, node: chess.pgn.GameNode) -> int:
        """Ply of the node, or of the mainline position a variation branches from."""
        while not self._is_game_move(node):
            node = node.parent
        return node.ply()

    def _refresh_position(self) -> None:
        if self.game is None or self.current is None:
            self.board.set_position(chess.Board(), None)
            self.board.set_arrows([])
            self.board.set_marker(None)
            self.board.set_eval(None, "")
            self.board_area.show_material(None, self.flipped)
            self.lines.setText("")
            self.engine.stop_analysis()
            return
        node = self.current
        info = self.info[id(node)]
        board = info.board
        self._keep_partials(except_epd=info.epd)
        self.board.set_flipped(self.flipped)
        self.board.set_position(board, node.move if node.parent else None)

        # classification marker on the moved piece
        cls = self.classes.get(id(node))
        self.board.set_marker((node.move.to_square, cls) if cls else None)

        # clocks at this point of the game
        ply = self._mainline_ply(node)
        white_clock = black_clock = None
        for i in range(ply + 1):
            if i < len(self.clocks) and self.clocks[i] is not None:
                if i == 0:
                    white_clock = black_clock = self.clocks[0]
                elif i % 2 == 1:
                    white_clock = self.clocks[i]
                else:
                    black_clock = self.clocks[i]
        white_bar, black_bar = (self.top_bar, self.bottom_bar) if self.flipped else (self.bottom_bar, self.top_bar)
        white_bar.set_clock(an.format_clock(white_clock))
        black_bar.set_clock(an.format_clock(black_clock))

        # captured pieces and material lead
        self.board_area.show_material(board, self.flipped)

        self.eval_graph.set_current(ply)
        self.time_graph.set_current(ply)

        # live engine:
        # - in your own variations (also moves after the game's end): think to the live depth (with as
        #   many lines as arrows), also while "Analyse game" runs (that has its own Stockfish, so both go on side by side)
        # - on game moves: stored analysis has only the best line; extra lines for the arrows are
        #   computed live to the same depth, then stored (not while "Analyse game" runs)
        live_running = False
        on_screen = self.stack.currentIndex() == 1
        if on_screen and not an.game_over(board):
            want = max(1, min(self.settings.wanted_lines, board.legal_moves.count()))
            cached = self.evals.get(info.epd)
            target = 0
            if not self._is_game_move(node):
                target = max(self.settings.live_depth, cached[0] if cached else 0)
                if cached and cached[0] >= target and len(cached[1]) >= want:
                    target = 0
            elif self.worker is None and cached and len(cached[1]) < want:
                target = cached[0]
            if target:
                self.engine.analyse(board.fen(), target, want)
                live_running = True
        if not live_running:
            self.engine.stop_analysis()
        self._show_engine(board, info, live_running)

    def _display_entry(self, epd: str) -> tuple[int, list[dict]] | None:
        """For arrows/lines: stored best line plus extra lines from a live search (running or left early)."""
        cached = self.evals.get(epd)
        live = self._deepest_live(epd)
        if cached and live and len(live[1]) > len(cached[1]) and live[0] >= min(cached[0], 12):
            best = cached[1][0]
            return cached[0], [best] + [ln for ln in live[1] if ln["move"] != best["move"]][:MULTIPV - 1]
        entry = self._entry(epd)
        return live if live and (not entry or live[0] > entry[0]) else entry

    def _deepest_live(self, epd: str) -> tuple[int, list[dict]] | None:
        """The running search's lines, or the ones kept from an earlier visit while those are deeper."""
        live, partial = self.live.get(epd), self.partial.get(epd)
        return partial if partial and (not live or partial[0] > live[0]) else live

    def _keep_partials(self, except_epd: str | None = None) -> None:
        """Keep the lines of live searches left before their target depth, to show them next time."""
        for epd in [e for e in self._unsaved if e != except_epd]:
            self._unsaved.discard(epd)
            live, cached, old = self.live.get(epd), self.evals.get(epd), self.partial.get(epd)
            if not live or live[0] < PARTIAL_MIN_DEPTH or len(live[1]) < 2:
                continue
            if cached and cached[0] >= live[0] and len(cached[1]) >= len(live[1]):
                continue
            if old and (old[0], len(old[1])) >= (live[0], len(live[1])):
                continue
            self.partial[epd] = live
            if epd in self._game_epds:
                self.db.put_partial(epd, *live)

    def _show_engine(self, board: chess.Board, info: NodeInfo, live_running: bool) -> None:
        entry = self._entry(info.epd)
        self.board.set_eval(info.win, eval_label(board, entry) if info.win is not None else "")

        entry = self._display_entry(info.epd)
        self.board.set_arrows(engine_arrows(board, entry[1], MULTIPV) if entry else [])
        if board.is_checkmate():
            self.lines.set_message("<b>Checkmate</b>")
        elif an.game_over(board):
            self.lines.set_message("<b>Draw</b>")
        elif not entry or not entry[1]:
            self.lines.set_message("<i>Live engine thinking…</i>" if live_running else
                                   "<i>Not analysed yet. Click “Analyse game”, or play a move on the "
                                   "board to start the live engine.</i>")
        else:
            source = "live, thinking…" if live_running else "stored"
            cached, extra = self.evals.get(info.epd), self._deepest_live(info.epd)
            # extra lines may come from a shallower search than the best line: say so
            more = f" (other lines: {extra[0]})" if cached and extra and entry[0] == cached[0] \
                and len(entry[1]) > len(cached[1]) and extra[0] < cached[0] else ""
            self.lines.show_lines(board, entry[1], f"Depth {entry[0]}{more} · {source}")

    # ================================================================ navigation
    def go_to(self, node: chess.pgn.GameNode) -> None:
        if self.game is None:
            return
        self.current = node
        self._refresh_position()
        self.moves.render(self.game, self.current, self.classes, self.spent)

    def go_prev(self) -> None:
        if self.current is not None and self.current.parent is not None:
            self.go_to(self.current.parent)

    def go_next(self) -> None:
        if self.current is not None and self.current.variations:
            self.go_to(self.current.variations[0])

    def go_first(self) -> None:
        if self.game is not None:
            self.go_to(self.game)

    def go_last(self) -> None:
        if self.current is not None:
            # in the game: its last move, not your own moves after it
            self.go_to(self.mainline[-1] if self._is_game_move(self.current) else self.current.end())

    def flip(self) -> None:
        self.flipped = not self.flipped
        self._refresh_summary()
        self._refresh_position()

    def _hide_engine(self, hidden: bool) -> None:
        """Hide or show again what the engine draws on the board, on both screens."""
        for page in (self, self.sandbox):
            page.board.set_engine_hidden(hidden)
            page.hide_btn.setChecked(hidden)

    def _export_image(self, board: BoardWidget) -> None:
        try:
            message = export_board(board, self.settings)
        except OSError as e:
            log.warning("Board image could not be saved: %s", e)
            QMessageBox.warning(self, "Board image", f"The image could not be saved:\n{e}")
            return
        log.info("Board image: %s", message)
        self.statusBar().showMessage(message, 8000)

    def _goto_ply(self, ply: int) -> None:
        if 0 <= ply < len(self.mainline):
            self.go_to(self.mainline[ply])

    # ================================================================ variations
    def _on_board_move(self, move: chess.Move) -> None:
        self._play_moves([move])

    def _play_moves(self, moves: list[chess.Move]) -> None:
        """Go to the position after these moves, adding the ones that aren't in the tree yet."""
        node = self.current
        if node is None:
            return
        added = False
        for move in moves:
            child = next((c for c in node.variations if c.move == move), None)
            if child is None:
                child = node.add_variation(move)
                b = self.info[id(node)].board.copy()
                b.push(move)
                self.info[id(child)] = NodeInfo(b, b.epd(), None)
                cached = self.db.get_eval(b.epd())
                if cached:
                    self.evals[b.epd()] = cached
                self.partial.update(self.db.get_partials([b.epd()]))
                added = True
            node = child
        if added:
            self.current = node
            self._refresh_all()
        else:
            self.go_to(node)

    def _delete_variation(self, node: chess.pgn.GameNode) -> None:
        if self._is_game_move(node):
            return
        cur = self.current
        while cur is not None:
            if cur is node:
                self.current = node.parent
                break
            cur = cur.parent
        node.parent.remove_variation(node)
        self._rebuild_tree()
        self._refresh_all()

    # ================================================================ game analysis
    def _analyse_clicked(self) -> None:
        if self.worker is not None:
            log.info("Game analysis cancelled")
            self._stop_game_analysis()
            self.statusBar().showMessage("Analysis cancelled.", 4000)
        else:
            self.start_game_analysis()

    def start_game_analysis(self) -> None:
        if self.game is None or self.game_info is None:
            return
        s = self.settings
        items, quick = self._positions_to_analyse()
        passes = []
        if quick and (s.analysis_mode == "time" or s.quick_depth < s.analysis_depth):
            passes.append(("Quick pass", chess.engine.Limit(depth=s.quick_depth), quick))
        passes.append(("Deep pass", deep_limit(s), items))
        url = self.game_info["url"]
        desc = describe(s)
        if not items:
            self._game_fully_analysed(url, desc)
            self.statusBar().showMessage("All positions are already analysed.", 4000)
            return
        log.info("Analyse game: %s", url)
        self.batch.pause(MANUAL)  # the batch waits; it resumes when this analysis ends
        worker = GameAnalysisWorker(s, passes, multipv=1, alt_limit=alt_limit(s), name="game-analysis")
        worker.alt_done.connect(self._alt_done)
        state = {"failed": False}
        worker.position_done.connect(self._position_done)
        worker.progress.connect(self._analysis_progress)
        worker.failed.connect(lambda e: (state.__setitem__("failed", True), self._engine_failed(e)))
        worker.finished.connect(lambda: self._analysis_finished(worker, url, desc, state["failed"]))
        self.worker = worker
        self._show_progress(passes[0][0], 0, len(passes[0][2]))
        self.progress.setVisible(True)
        self.analyse_btn.setText("Cancel")
        worker.start()
        self._refresh_position()  # the live engine goes on in a variation, stops on a game move

    def _positions_to_analyse(self) -> tuple[list[dict], list[str]]:
        """Deep-pass items still to do (incl. 2nd-best checks), and FENs needing the quick pass."""
        boards = [self.info[id(n)].board for n in self.mainline]
        return plan_game(boards, self.evals, self.settings)

    def _update_analyse_button(self) -> None:
        """'Analyse game' only when there is something to do at the current settings."""
        if self.game is None:
            self.analyse_btn.setEnabled(False)
            return
        if self.worker is not None:
            self.analyse_btn.setText("Cancel")
            self.analyse_btn.setEnabled(True)
            return
        items, _ = self._positions_to_analyse()
        if items:
            deep = sum(not i.get("alt_only") for i in items)
            checks = len(items) - deep
            todo = [f"{deep} positions to analyse at {describe(self.settings)}"] if deep else []
            if checks:
                todo.append(f"{checks} quick checks for Great moves")
            self.analyse_btn.setText("Analyse game")
            self.analyse_btn.setToolTip(", ".join(todo))
            self.analyse_btn.setEnabled(True)
        else:
            self.analyse_btn.setText(f"✓ Analysed ({describe(self.settings)})")
            self.analyse_btn.setToolTip("Every position is analysed at the current settings. "
                                        "Raise the depth in Settings to analyse deeper.")
            self.analyse_btn.setEnabled(False)

    def _stop_game_analysis(self) -> None:
        if self.worker is not None:
            self.worker.cancel()
            self._old_workers.add(self.worker)
            self.worker = None
        self.progress.setVisible(False)
        self.batch.resume(MANUAL)
        self._update_analyse_button()

    def _game_fully_analysed(self, url: str, desc: str) -> None:
        self.db.set_analysed(url, desc)
        self.games.mark_analysed(url)
        if self.batch.contains(url):
            self.batch.remove([url])

    def _position_done(self, epd: str, depth: int, lines: list) -> None:
        self.db.put_eval(epd, depth, lines)
        stored = self.db.get_eval(epd)
        if stored:
            self.evals[epd] = stored
        if self.game is not None:
            self._refresh_soon()

    def _alt_done(self, epd: str, line: dict) -> None:
        if self.db.add_alt_line(epd, line):
            stored = self.db.get_eval(epd)
            if stored:
                self.evals[epd] = stored
            if self.game is not None:
                self._refresh_soon()

    def _analysis_progress(self, name: str, done: int, total: int) -> None:
        if self.sender() is self.worker:
            self._show_progress(name, done, total)

    def _show_progress(self, name: str, done: int, todo: int) -> None:
        """Counts over the whole game, like the batch panel: positions analysed earlier (e.g. by the queue) are
        skipped, and counting only the rest looked like starting over."""
        total = max(todo, sum(not self.info[id(n)].board.is_game_over() for n in self.mainline))
        self.progress.setRange(0, total)
        self.progress.setValue(total - todo + done)
        self.progress.setFormat(f"{name}: %v / %m")

    def _analysis_finished(self, worker: GameAnalysisWorker, url: str, desc: str, failed: bool) -> None:
        worker.wait()  # "finished" fires just before the thread ends: don't drop a QThread still exiting
        self._old_workers.discard(worker)
        if worker is not self.worker:
            return  # cancelled
        self.worker = None
        self.progress.setVisible(False)
        log.info("Game analysis of %s %s", url, "failed" if failed else "complete")
        self.batch.resume(MANUAL)
        if not failed:
            self._game_fully_analysed(url, desc)
            self.statusBar().showMessage("Analysis complete.", 4000)
            self._refresh_position()  # restart the live engine if we're in a variation
        self._update_analyse_button()

    # ================================================================ live engine
    def _live_update(self, epd: str, depth: int, lines: list) -> None:
        self.live[epd] = (depth, lines)
        self._unsaved.add(epd)
        if self.current is not None and self.info[id(self.current)].epd == epd:
            info = self.info[id(self.current)]
            info.win = an.position_win_pct(info.board, self._entry(epd))
            self._show_engine(info.board, info, True)

    def _live_done(self, epd: str, depth: int, lines: list) -> None:
        self.live.pop(epd, None)
        self._unsaved.discard(epd)
        self.partial.pop(epd, None)  # the full result replaces it
        if epd in self._game_epds:
            self.db.delete_partial(epd)
            self.db.put_eval(epd, depth, lines)
            stored = self.db.get_eval(epd)
            if stored:
                self.evals[epd] = stored
        else:  # a variation: only remembered while the game is open
            old = self.evals.get(epd)
            if not old or (depth, len(lines)) > (old[0], len(old[1])):
                self.evals[epd] = (depth, lines)
        if self.game is not None:
            self._recompute()
            self.moves.render(self.game, self.current, self.classes, self.spent)
            if self.current is not None:
                info = self.info[id(self.current)]
                if info.epd == epd:
                    self._show_engine(info.board, info, False)

    # ================================================================ accounts
    def _sync_accounts(self) -> None:
        s = self.settings
        self.games.set_accounts(s.accounts, s.username, s.main_account)
        self.games.auto_queue = list(s.auto_queue_accounts)
        self.stats.set_accounts(s.accounts, s.username)

    def switch_account(self, name: str) -> None:
        """Show another account's games and run its queue. Nothing is deleted: months, analysis,
        and each account's queue stay in the database."""
        log.info("Switching to account %r", name)
        self.settings.username = name
        self.settings.save()
        self.batch.set_account(name)
        self._sync_accounts()
        self.games.set_username(name)

    def add_account(self) -> None:
        name, ok = QInputDialog.getText(self, "Add account", "chess.com username:", QLineEdit.EchoMode.Normal)
        name = name.strip()
        if not ok or not name:
            return
        if any(c.isspace() for c in name):
            QMessageBox.warning(self, "Add account", "A chess.com username has no spaces.")
            return
        existing = next((a for a in self.settings.accounts if a.lower() == name.lower()), None)
        if existing is None:
            log.info("Account %r added", name)
            if not self.settings.accounts:
                self.settings.auto_queue_accounts = [name]
            self.settings.accounts.append(name)  # the first account added becomes the main one
            existing = name
        self.switch_account(existing)

    # ================================================================ batch
    def _new_games(self, account: str, games: list[dict]) -> None:
        """account isn't always the active one: the others are checked in the background."""
        if not self.settings.auto_queues(account):
            return
        self.batch.add_for(account, games)
        whose = "" if account.lower() == self.settings.username.lower() else f" of {account}"
        self.statusBar().showMessage(f"{len(games)} new game(s){whose} queued for analysis.", 6000)

    def _batch_position(self, url: str, epd: str) -> None:
        """The batch stored a position of the game that is open: show it."""
        if self.game_info is None or self.game_info["url"] != url:
            return
        stored = self.db.get_eval(epd)
        if stored:
            self.evals[epd] = stored
            self._refresh_soon()

    def _engine_failed(self, message: str) -> None:
        log.error("Engine failed: %s", message)
        self.statusBar().showMessage(message, 10000)
        QMessageBox.warning(self, APP_NAME, message + "\n\nCheck the Stockfish path in Settings.")

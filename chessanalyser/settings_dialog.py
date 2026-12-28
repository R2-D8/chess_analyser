"""Settings page."""
from __future__ import annotations

import logging
import os
import shutil
from dataclasses import replace

import chess
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPixmap
from PySide6.QtWidgets import (
    QCheckBox, QColorDialog, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFormLayout,
    QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPushButton,
    QSpinBox, QTabWidget, QVBoxLayout, QWidget,
)

from .board import DRAW_ARROWS, BoardWidget
from .boardimage import board_image, default_folder
from .config import ANIMATIONS, BOARD_IMAGES, BOARD_THEMES, MULTIPV, PIECE_SETS, SOUND_SETS, Settings
from .engine import start_engine
from .sounds import Sounds
from .theme import APP_THEMES, SEPARATE_AFTER

log = logging.getLogger(__name__)


def _note(text: str) -> QLabel:
    label = QLabel(text)
    label.setWordWrap(True)
    label.setStyleSheet("color: palette(placeholder-text); font-size: 90%;")
    return label


class ColorButton(QPushButton):
    """Shows a colour; click to choose another. value is "" while the default is used."""
    changed = Signal()

    def __init__(self, value: str, default: str):
        super().__init__()
        self.value = "" if value == default else value
        self.default = default
        self.clicked.connect(self._choose)
        self._show()

    def color(self) -> str:
        return self.value or self.default

    def set_default(self, default: str) -> None:
        self.default = default
        self._show()

    def reset(self) -> None:
        self.value = ""
        self._show()
        self.changed.emit()

    def _choose(self) -> None:
        color = QColorDialog.getColor(QColor(self.color()), self, "Choose a colour")
        if color.isValid():
            self.value = color.name()
            self._show()
            self.changed.emit()

    def _show(self) -> None:
        pm = QPixmap(32, 16)
        pm.fill(QColor(self.color()))
        self.setIcon(QIcon(pm))
        self.setIconSize(pm.size())
        self.setText(self.value or "Default")


class SettingsDialog(QDialog):
    def __init__(self, settings: Settings, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.setMinimumWidth(760)
        s = settings
        tabs = QTabWidget()

        # --- Account ---------------------------------------------------------------
        page = QWidget()
        form = QFormLayout(page)
        self.active = s.username
        self.accounts = QListWidget()
        self.accounts.setMaximumHeight(110)
        self._accounts = list(s.accounts)
        self._auto_queue = {a.lower() for a in s.auto_queue_accounts}
        self.accounts.itemChanged.connect(self._account_ticked)
        self._fill_accounts()
        add = QPushButton("Add…")
        add.clicked.connect(self._add_account)
        remove = QPushButton("Remove")
        remove.clicked.connect(self._remove_account)
        main = QPushButton("Make main")
        main.clicked.connect(self._make_main)
        btns = QVBoxLayout()
        for b in (add, remove, main):
            btns.addWidget(b)
        btns.addStretch(1)
        row = QHBoxLayout()
        row.addWidget(self.accounts, 1)
        row.addLayout(btns)
        form.addRow("chess.com accounts", row)
        form.addRow(_note(
            "Tick an account to queue its new games for analysis automatically (at the front of its queue), also "
            "while another account is active. Only games that end after you tick it are queued."))
        form.addRow(_note(
            "Switch account with the drop-down above the game list. Each account keeps its games, "
            "analysis and batch queue; removing an account here keeps them too, so "
            "adding it back restores everything. The active account's queue runs first, then the others' in "
            "this order. Games are read from chess.com's public API; no password needed."))
        self.refresh_min = QSpinBox()
        self.refresh_min.setRange(0, 240)
        self.refresh_min.setSuffix(" min")
        self.refresh_min.setSpecialValueText("off")
        self.refresh_min.setValue(s.auto_refresh_min)
        form.addRow("Check for new games every", self.refresh_min)
        tabs.addTab(page, "Account")

        # --- Engine -----------------------------------------------------------------
        page = QWidget()
        form = QFormLayout(page)
        path_row = QHBoxLayout()
        self.sf_path = QLineEdit(s.stockfish_path)
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse)
        test = QPushButton("Test")
        test.clicked.connect(self._test_engine)
        path_row.addWidget(self.sf_path, 1)
        path_row.addWidget(browse)
        path_row.addWidget(test)
        form.addRow("Stockfish binary", path_row)

        self.threads = QSpinBox()
        self.threads.setRange(1, os.cpu_count() or 64)
        self.threads.setValue(s.threads)
        form.addRow("Threads", self.threads)
        form.addRow(_note(
            f"This computer has {os.cpu_count()} logical CPUs. In a benchmark here, 8 threads "
            "were no faster than 4: the extra 4 are hyperthreads, which don't help Stockfish."))

        self.hash = QSpinBox()
        self.hash.setRange(16, 8192)
        self.hash.setSingleStep(64)
        self.hash.setSuffix(" MB")
        self.hash.setValue(s.hash_mb)
        form.addRow("Hash memory", self.hash)

        self.mode = QComboBox()
        self.mode.addItem("Fixed depth", "depth")
        self.mode.addItem("Fixed time per position", "time")
        self.mode.setCurrentIndex(0 if s.analysis_mode == "depth" else 1)
        self.mode.currentIndexChanged.connect(self._mode_changed)
        form.addRow("Game analysis limit", self.mode)
        self.depth = QSpinBox()
        self.depth.setRange(6, 40)
        self.depth.setValue(s.analysis_depth)
        form.addRow("Depth", self.depth)
        self.time = QDoubleSpinBox()
        self.time.setRange(0.05, 30)
        self.time.setSingleStep(0.1)
        self.time.setSuffix(" s")
        self.time.setValue(s.analysis_time)
        form.addRow("Time per position", self.time)
        self._mode_changed()

        self.quick_depth = QSpinBox()
        self.quick_depth.setRange(0, 20)
        self.quick_depth.setValue(s.quick_depth)
        self.quick_depth.setSpecialValueText("off")
        form.addRow("Quick first pass depth", self.quick_depth)
        form.addRow(_note("“Analyse game” first runs this fast, shallow pass over the whole game for a "
                          "first picture, then the deep pass refines each move as it goes."))

        self.live_depth = QSpinBox()
        self.live_depth.setRange(10, 50)
        self.live_depth.setValue(s.live_depth)
        form.addRow("Live engine depth", self.live_depth)
        form.addRow(_note("In your own variations the live engine thinks until this depth, then "
                          "stores the result, so revisiting the position needs no new search."))

        self.auto_analyse = QCheckBox("Analyse a game automatically when it is opened")
        self.auto_analyse.setChecked(s.auto_analyse)
        form.addRow(self.auto_analyse)

        self.batch_low = QCheckBox("Run the batch queue at low priority")
        self.batch_low.setChecked(s.batch_low_priority)
        form.addRow(self.batch_low)
        form.addRow(_note("The batch's Stockfish then only uses CPU time no other program wants: full speed "
                          "when the PC is idle, out of the way when you use it. “Analyse game” and the "
                          "live engine always run at normal priority. Applies from the next game."))
        tabs.addTab(page, "Engine")

        # --- Board ------------------------------------------------------------------------
        self._previews: list[BoardWidget] = []
        self.sounds = Sounds(self)  # to hear a sound set when choosing it
        page, form = self._page_with_preview()
        self.board_theme = QComboBox()
        self.board_theme.addItems([*BOARD_THEMES, *BOARD_IMAGES])
        self.board_theme.insertSeparator(len(BOARD_THEMES))
        self.board_theme.setCurrentText(s.board_theme)
        form.addRow("Board", self.board_theme)
        self.piece_set = self._combo({p: p.capitalize() for p in PIECE_SETS}, s.piece_set)
        form.addRow("Pieces", self.piece_set)
        self.animation = self._combo({a: a.capitalize() for a in ANIMATIONS}, s.animation)
        form.addRow("Piece animation", self.animation)
        self.sound_set = self._combo(SOUND_SETS, s.sounds)
        self.sound_set.activated.connect(self._test_sound)
        form.addRow("Move sounds", self.sound_set)
        self.app_theme = self._combo(APP_THEMES, s.app_theme)
        for after in reversed(SEPARATE_AFTER):  # light schemes, then dark ones
            self.app_theme.insertSeparator(self.app_theme.findData(after) + 1)
        form.addRow("App theme", self.app_theme)
        self.eval_bar = QCheckBox("Show evaluation bar")
        self.eval_bar.setChecked(s.show_eval_bar)
        form.addRow(self.eval_bar)
        self.coords = QCheckBox("Show coordinates")
        self.coords.setChecked(s.show_coords)
        form.addRow(self.coords)
        self.legal_moves = QCheckBox("Show where the selected piece can go")
        self.legal_moves.setChecked(s.show_legal_moves)
        form.addRow(self.legal_moves)
        self.auto_flip = QCheckBox("Put my colour at the bottom when opening a game")
        self.auto_flip.setChecked(s.auto_flip)
        form.addRow(self.auto_flip)
        tabs.addTab(page, "Board")

        # --- Arrows and highlights ------------------------------------------------------------
        page, form = self._page_with_preview(
            "Right-drag on the board draws an arrow, right-click highlights a square. "
            "Left-click the board to clear them. A colour you choose here is used for both.")
        self.arrows = QSpinBox()
        self.arrows.setRange(0, MULTIPV)
        self.arrows.setValue(s.arrows)
        self.arrows.setSpecialValueText("off")
        form.addRow("Engine arrows (top moves)", self.arrows)
        self.arrow_color = ColorButton(s.engine_arrow_color, Settings.engine_arrow_color)
        form.addRow("Engine arrow colour", self.arrow_color)
        self.last_move = QCheckBox("Highlight the last move")
        self.last_move.setChecked(s.show_last_move)
        form.addRow(self.last_move)
        self.last_move_color = ColorButton(s.last_move_color, Settings.last_move_color)
        self.last_move_color.setEnabled(s.show_last_move)
        self.last_move.toggled.connect(self.last_move_color.setEnabled)
        form.addRow("Last move colour", self.last_move_color)
        self.draw_style = self._combo({"chesscom": "Chess.com style: filled squares",
                                       "lichess": "Lichess style: circles"}, s.draw_style)
        form.addRow("Right-click drawings", self.draw_style)
        self.draw_colors = [ColorButton(c, "") for c in (list(s.draw_colors) + [""] * 5)[:5]]
        for label, button in zip(("Right-click", "Shift", "Ctrl", "Alt", "Shift+Alt"), self.draw_colors):
            form.addRow(f"{label} colour", button)
        self.draw_style.currentIndexChanged.connect(self._draw_style_changed)
        self._draw_style_changed()
        reset = QPushButton("Reset colours")
        reset.clicked.connect(self._reset_colors)
        form.addRow(reset)
        tabs.addTab(page, "Arrows")

        # --- Board image ----------------------------------------------------------------------
        page = QWidget()
        form = QFormLayout()
        self.image_to = self._combo({"clipboard": "Copy to the clipboard", "folder": "Save in a folder",
                                     "both": "Copy and save"}, s.image_to)
        form.addRow("“Board image” button", self.image_to)
        self.image_folder = QLineEdit(s.image_folder)
        self.image_folder.setPlaceholderText(default_folder())
        self.image_browse = QPushButton("Browse…")
        self.image_browse.clicked.connect(self._browse_image_folder)
        folder_row = QHBoxLayout()
        folder_row.addWidget(self.image_folder, 1)
        folder_row.addWidget(self.image_browse)
        form.addRow("Folder", folder_row)
        self.image_to.currentIndexChanged.connect(self._image_to_changed)
        self._image_to_changed()
        self.image_size = QSpinBox()
        self.image_size.setRange(240, 4000)
        self.image_size.setSingleStep(80)
        self.image_size.setSuffix(" px")
        self.image_size.setValue(s.image_size)
        form.addRow("Board size", self.image_size)
        self.image_drawings = QCheckBox("My arrows and highlighted squares")
        self.image_drawings.setChecked(s.image_drawings)
        form.addRow(self.image_drawings)
        self.image_badge = QCheckBox("Move badge (!!, ?, ??, …)")
        self.image_badge.setChecked(s.image_badge)
        form.addRow(self.image_badge)
        self.image_eval_bar = QCheckBox("Evaluation bar")
        self.image_eval_bar.setChecked(s.image_eval_bar)
        form.addRow(self.image_eval_bar)
        self.image_eval_number = QCheckBox("Number in the evaluation bar")
        self.image_eval_number.setChecked(s.image_eval_number)
        self.image_eval_number.setEnabled(s.image_eval_bar)
        self.image_eval_bar.toggled.connect(self.image_eval_number.setEnabled)
        form.addRow(self.image_eval_number)
        self.image_arrows = QSpinBox()
        self.image_arrows.setRange(0, MULTIPV)
        self.image_arrows.setValue(s.image_arrows)
        self.image_arrows.setSpecialValueText("off")
        form.addRow("Engine arrows (top moves)", self.image_arrows)
        form.addRow(_note("What “Hide engine” hides on the board is left out of the image too. Board, pieces, "
                          "coordinates, last move and colours are as on the Board and Arrows tabs."))
        self._image_source = BoardWidget()  # position for the preview
        board = chess.Board()
        for san in ("e4", "e5", "Nf3"):
            move = board.push_san(san)
        self._image_source.set_position(board, move)
        self._image_source.set_eval(54, "0.4")
        self._image_source.set_marker((move.to_square, "inaccuracy"))
        self._image_source.set_drawings({(chess.F1, chess.B5): 0, (chess.D4, chess.D4): 0})
        self._image_preview = QLabel()
        self._image_preview.setFixedSize(346, 320)
        self._image_preview.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)
        row = QHBoxLayout(page)
        row.setSpacing(16)
        row.addLayout(form, 1)
        row.addWidget(self._image_preview, 0, Qt.AlignmentFlag.AlignTop)
        tabs.addTab(page, "Image")

        for combo in (self.board_theme, self.piece_set, self.draw_style):
            combo.currentIndexChanged.connect(self._update_previews)
        for box in (self.eval_bar, self.coords, self.last_move, self.image_drawings, self.image_badge,
                    self.image_eval_bar, self.image_eval_number):
            box.toggled.connect(self._update_previews)
        for spin in (self.arrows, self.image_arrows):
            spin.valueChanged.connect(self._update_previews)
        for button in (self.arrow_color, self.last_move_color, *self.draw_colors):
            button.changed.connect(self._update_previews)

        # --- Classification -------------------------------------------------------------------
        page = QWidget()
        form = QFormLayout(page)
        form.addRow(_note(
            "A move is classified by how much it lowers the mover's chance of winning "
            "(0–100 %, Lichess formula). Lichess defaults: 5 / 10 / 15 percentage points."))
        self.style = QComboBox()
        self.style.addItem("Chess.com style: all badges (Brilliant, Great, Best, … Blunder)", "chesscom")
        self.style.addItem("Lichess style: only inaccuracies, mistakes, blunders", "lichess")
        self.style.setCurrentIndex(0 if s.classification_style == "chesscom" else 1)
        form.addRow("Move badges", self.style)
        form.addRow(_note("Chess.com style marks only mistakes, misses, blunders, great and brilliant "
                          "moves on the graphs; Lichess style marks inaccuracies, mistakes and blunders. "
                          "Great moves need a short extra check per position, done during analysis."))
        self.inacc = self._pct_spin(s.inaccuracy)
        self.mistake = self._pct_spin(s.mistake)
        self.blunder = self._pct_spin(s.blunder)
        form.addRow("Inaccuracy (?!) from", self.inacc)
        form.addRow("Mistake (?) from", self.mistake)
        form.addRow("Blunder (??) from", self.blunder)
        reset = QPushButton("Reset to Lichess defaults")
        reset.clicked.connect(lambda: (self.inacc.setValue(5), self.mistake.setValue(10),
                                       self.blunder.setValue(15)))
        form.addRow(reset)
        tabs.addTab(page, "Classification")

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(tabs)
        layout.addWidget(buttons)
        self._update_previews()

    # --- board look -----------------------------------------------------------------
    @staticmethod
    def _combo(items: dict[str, str], current: str) -> QComboBox:
        """Drop-down of value -> text."""
        combo = QComboBox()
        for value, text in items.items():
            combo.addItem(text, value)
        combo.setCurrentIndex(max(0, combo.findData(current)))
        return combo

    def _page_with_preview(self, note: str = "") -> tuple[QWidget, QFormLayout]:
        """Tab page: form on the left, a small board showing the chosen look on the right."""
        page = QWidget()
        form = QFormLayout()
        board = chess.Board()
        for san in ("e4", "e5", "Nf3"):
            move = board.push_san(san)
        preview = BoardWidget()
        preview.set_position(board, move)
        preview.set_eval(54, "0.4")
        preview.setFixedSize(346, 320)
        preview.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._previews.append(preview)
        row = QHBoxLayout(page)
        row.setSpacing(16)
        row.addLayout(form, 1)
        side = QVBoxLayout()
        side.addWidget(preview)
        if note:
            label = _note(note)
            label.setFixedWidth(preview.width())
            side.addWidget(label)
        side.addStretch(1)
        row.addLayout(side)
        return page, form

    def _update_previews(self) -> None:
        s = self.result_settings()
        engine = [(chess.B8, chess.C6, 1.0), (chess.G8, chess.F6, 0.6), (chess.D7, chess.D6, 0.3)]
        for preview in self._previews:
            preview.apply_settings(s)
            preview.set_arrows(engine)
        # on the Arrows tab also one drawing per colour: an arrow and a square, then arrows
        self._previews[1].set_drawings({(chess.F1, chess.B5): 0, (chess.G5, chess.G5): 0, (chess.D2, chess.D4): 1,
                                        (chess.C2, chess.C3): 2, (chess.H2, chess.H4): 3, (chess.A2, chess.A4): 4})

        self._image_source.set_arrows(engine)
        self._image_preview.setPixmap(QPixmap.fromImage(board_image(self._image_source, replace(s, image_size=320))))

    def _image_to_changed(self) -> None:
        saves = self.image_to.currentData() != "clipboard"
        self.image_folder.setEnabled(saves)
        self.image_browse.setEnabled(saves)

    def _browse_image_folder(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Folder for board images",
                                                self.image_folder.text() or default_folder())
        if path:
            self.image_folder.setText(path)

    def _draw_style_changed(self) -> None:
        for button, color in zip(self.draw_colors, DRAW_ARROWS[self.draw_style.currentData()]):
            button.set_default(color.name())

    def _reset_colors(self) -> None:
        for button in (self.arrow_color, self.last_move_color, *self.draw_colors):
            button.reset()

    def _test_sound(self) -> None:
        self.sounds.sound_set = self.sound_set.currentData()
        self.sounds.play("move")

    @staticmethod
    def _pct_spin(value: float) -> QDoubleSpinBox:
        spin = QDoubleSpinBox()
        spin.setRange(0.5, 100)
        spin.setSingleStep(0.5)
        spin.setSuffix(" points")
        spin.setValue(value)
        return spin

    def _mode_changed(self) -> None:
        depth_mode = self.mode.currentData() == "depth"
        self.depth.setEnabled(depth_mode)
        self.time.setEnabled(not depth_mode)

    def _browse(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Stockfish binary", os.path.dirname(self.sf_path.text()))
        if path:
            self.sf_path.setText(path)

    # --- accounts -----------------------------------------------------------------
    def _fill_accounts(self) -> None:
        self.accounts.blockSignals(True)  # filling isn't ticking
        self.accounts.clear()
        for i, a in enumerate(self._accounts):
            tags = [t for t, on in (("main", i == 0), ("active", a.lower() == self.active.lower())) if on]
            item = QListWidgetItem(f"{a}  ({', '.join(tags)})" if tags else a)
            item.setToolTip("Ticked: new games are queued for analysis automatically")
            item.setCheckState(Qt.CheckState.Checked if a.lower() in self._auto_queue else Qt.CheckState.Unchecked)
            self.accounts.addItem(item)
        self.accounts.blockSignals(False)

    def _account_ticked(self, item: QListWidgetItem) -> None:
        name = self._accounts[self.accounts.row(item)].lower()
        if item.checkState() == Qt.CheckState.Checked:
            self._auto_queue.add(name)
        else:
            self._auto_queue.discard(name)

    def _add_account(self) -> None:
        name, ok = QInputDialog.getText(self, "Add account", "chess.com username:")
        name = name.strip()
        if not ok or not name:
            return
        if any(c.isspace() for c in name):
            QMessageBox.warning(self, "Add account", "A chess.com username has no spaces.")
            return
        if not any(a.lower() == name.lower() for a in self._accounts):
            if not self._accounts:
                self._auto_queue.add(name.lower())
            self._accounts.append(name)
        if not self.active:
            self.active = name
        self._fill_accounts()

    def _remove_account(self) -> None:
        row = self.accounts.currentRow()
        if row < 0:
            return
        removed = self._accounts.pop(row)
        self._auto_queue.discard(removed.lower())
        if removed.lower() == self.active.lower():
            self.active = self._accounts[0] if self._accounts else ""
        self._fill_accounts()

    def _make_main(self) -> None:
        row = self.accounts.currentRow()
        if row > 0:
            self._accounts.insert(0, self._accounts.pop(row))
            self._fill_accounts()
            self.accounts.setCurrentRow(0)

    def _test_engine(self) -> None:
        path = self.sf_path.text().strip()
        try:
            engine = start_engine(path)
            name = engine.id.get("name", "unknown engine")
            engine.quit()
            log.info("Engine test OK: %s at %r", name, path)
            QMessageBox.information(self, "Stockfish", f"OK: {name}")
        except Exception as e:  # noqa: BLE001
            log.warning("Engine test failed for %r", path, exc_info=True)
            found = shutil.which("stockfish")
            hint = f"\n\nFound one at {found}" if found else ""
            QMessageBox.warning(self, "Stockfish", f"Could not start '{path}':\n{e}{hint}")

    def _accept(self) -> None:
        if not (self.inacc.value() < self.mistake.value() < self.blunder.value()):
            QMessageBox.warning(self, "Settings",
                                "Thresholds must increase: inaccuracy < mistake < blunder.")
            return
        self.accept()

    def result_settings(self) -> Settings:
        return Settings(
            accounts=list(self._accounts),
            username=self.active,
            auto_refresh_min=self.refresh_min.value(),
            auto_queue_accounts=[a for a in self._accounts if a.lower() in self._auto_queue],
            stockfish_path=self.sf_path.text().strip(),
            threads=self.threads.value(),
            hash_mb=self.hash.value(),
            analysis_mode=self.mode.currentData(),
            analysis_depth=self.depth.value(),
            analysis_time=self.time.value(),
            quick_depth=self.quick_depth.value(),
            live_depth=self.live_depth.value(),
            auto_analyse=self.auto_analyse.isChecked(),
            batch_low_priority=self.batch_low.isChecked(),
            arrows=self.arrows.value(),
            show_eval_bar=self.eval_bar.isChecked(),
            show_coords=self.coords.isChecked(),
            auto_flip=self.auto_flip.isChecked(),
            draw_style=self.draw_style.currentData(),
            draw_colors=[b.value for b in self.draw_colors],
            engine_arrow_color=self.arrow_color.color(),
            show_last_move=self.last_move.isChecked(),
            last_move_color=self.last_move_color.color(),
            show_legal_moves=self.legal_moves.isChecked(),
            piece_set=self.piece_set.currentData(),
            animation=self.animation.currentData(),
            sounds=self.sound_set.currentData(),
            board_theme=self.board_theme.currentText(),
            image_to=self.image_to.currentData(),
            image_folder=self.image_folder.text().strip(),
            image_size=self.image_size.value(),
            image_drawings=self.image_drawings.isChecked(),
            image_arrows=self.image_arrows.value(),
            image_badge=self.image_badge.isChecked(),
            image_eval_bar=self.image_eval_bar.isChecked(),
            image_eval_number=self.image_eval_number.isChecked(),
            app_theme=self.app_theme.currentData(),
            classification_style=self.style.currentData(),
            inaccuracy=self.inacc.value(),
            mistake=self.mistake.value(),
            blunder=self.blunder.value(),
        )

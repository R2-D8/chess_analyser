"""Settings page."""
from __future__ import annotations

import os
import shutil

import chess.engine
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFormLayout,
    QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget, QMessageBox, QPushButton, QSpinBox, QTabWidget, QVBoxLayout,
    QWidget,
)

from .config import APP_THEMES, BOARD_THEMES, MULTIPV, Settings


def _note(text: str) -> QLabel:
    label = QLabel(text)
    label.setWordWrap(True)
    label.setStyleSheet("color: palette(placeholder-text); font-size: 90%;")
    return label


class SettingsDialog(QDialog):
    def __init__(self, settings: Settings, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.setMinimumWidth(520)
        s = settings
        tabs = QTabWidget()

        # --- Account ---------------------------------------------------------------
        page = QWidget()
        form = QFormLayout(page)
        self.active = s.username
        self.accounts = QListWidget()
        self.accounts.setMaximumHeight(110)
        self._accounts = list(s.accounts)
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
            "Switch account with the drop-down above the game list. Each account keeps its games, "
            "analysis, variations and batch queue; removing an account here keeps them too, so "
            "adding it back restores everything. Only the main account's new games are queued "
            "automatically. Games are read from chess.com's public API; no password needed."))
        self.refresh_min = QSpinBox()
        self.refresh_min.setRange(0, 240)
        self.refresh_min.setSuffix(" min")
        self.refresh_min.setSpecialValueText("off")
        self.refresh_min.setValue(s.auto_refresh_min)
        form.addRow("Check for new games every", self.refresh_min)
        self.auto_queue = QCheckBox("Queue the main account's new games for analysis automatically (at the front)")
        self.auto_queue.setChecked(s.auto_queue_new)
        form.addRow(self.auto_queue)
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
        page = QWidget()
        form = QFormLayout(page)
        self.arrows = QSpinBox()
        self.arrows.setRange(0, MULTIPV)
        self.arrows.setValue(s.arrows)
        self.arrows.setSpecialValueText("off")
        form.addRow("Engine arrows (top moves)", self.arrows)
        self.eval_bar = QCheckBox("Show evaluation bar")
        self.eval_bar.setChecked(s.show_eval_bar)
        form.addRow(self.eval_bar)
        self.coords = QCheckBox("Show coordinates")
        self.coords.setChecked(s.show_coords)
        form.addRow(self.coords)
        self.auto_flip = QCheckBox("Put my colour at the bottom when opening a game")
        self.auto_flip.setChecked(s.auto_flip)
        form.addRow(self.auto_flip)
        self.board_theme = QComboBox()
        self.board_theme.addItems(list(BOARD_THEMES))
        self.board_theme.setCurrentText(s.board_theme)
        form.addRow("Board colours", self.board_theme)
        self.app_theme = QComboBox()
        for t in APP_THEMES:
            self.app_theme.addItem(t.capitalize(), t)
        self.app_theme.setCurrentIndex(APP_THEMES.index(s.app_theme) if s.app_theme in APP_THEMES else 0)
        form.addRow("App theme", self.app_theme)
        tabs.addTab(page, "Board")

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
        self.accounts.clear()
        for i, a in enumerate(self._accounts):
            tags = [t for t, on in (("main", i == 0), ("active", a.lower() == self.active.lower())) if on]
            self.accounts.addItem(f"{a}  ({', '.join(tags)})" if tags else a)

    def _add_account(self) -> None:
        name, ok = QInputDialog.getText(self, "Add account", "chess.com username:")
        name = name.strip()
        if not ok or not name:
            return
        if any(c.isspace() for c in name):
            QMessageBox.warning(self, "Add account", "A chess.com username has no spaces.")
            return
        if not any(a.lower() == name.lower() for a in self._accounts):
            self._accounts.append(name)
        if not self.active:
            self.active = name
        self._fill_accounts()

    def _remove_account(self) -> None:
        row = self.accounts.currentRow()
        if row < 0:
            return
        removed = self._accounts.pop(row)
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
            engine = chess.engine.SimpleEngine.popen_uci(path)
            name = engine.id.get("name", "unknown engine")
            engine.quit()
            QMessageBox.information(self, "Stockfish", f"OK: {name}")
        except Exception as e:  # noqa: BLE001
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
            auto_queue_new=self.auto_queue.isChecked(),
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
            board_theme=self.board_theme.currentText(),
            app_theme=self.app_theme.currentData(),
            classification_style=self.style.currentData(),
            inaccuracy=self.inacc.value(),
            mistake=self.mistake.value(),
            blunder=self.blunder.value(),
        )

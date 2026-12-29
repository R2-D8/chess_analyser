"""List of the user's recent chess.com games (current + previous month, 'load older')."""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable

from PySide6.QtCore import QObject, QRectF, QSettings, QSize, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QMenu, QProgressBar, QPushButton,
    QSplitter, QStyle, QStyledItemDelegate, QToolButton, QVBoxLayout, QWidget,
)

from . import chesscom
from .db import Database
from .batch import ERROR, USER, BatchManager
from .config import APP_ID
from .graphs import paint_eval
from .preview import stored_summary

log = logging.getLogger(__name__)

UNRATED_COLOR = QColor("#8a63b8")
RESULT_COLOR = {"win": "#4caf50", "loss": "#e05555", "draw": "#9e9e9e"}


class Task(QObject):
    """Runs a blocking function (network request) on a daemon thread; results arrive as Qt signals.

    Plain daemon threads (not QThread) so that quitting during a slow request can't crash the app:
    the thread is simply abandoned.
    """
    done = Signal(object)
    failed = Signal(str)
    ended = Signal()

    def __init__(self, fn: Callable[[], Any], what: str = "task"):
        super().__init__()
        self.fn = fn
        self.what = what  # for the log

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True, name=f"task: {self.what}").start()

    def _run(self) -> None:
        try:
            try:
                self.done.emit(self.fn())
            except Exception as e:  # noqa: BLE001
                log.warning("%s failed: %s", self.what, e, exc_info=True)
                self.failed.emit(str(e))
            self.ended.emit()
        except RuntimeError:
            pass  # the app was closed meanwhile


def _month_of(g: dict) -> str:
    return datetime.fromtimestamp(g.get("end_time", 0)).strftime("%Y/%m")


def _seen_key(user: str) -> str:
    """Database key: end time of the account's newest game at the last check for new ones."""
    return f"seen_until:{user.lower()}"


class GameListPanel(QWidget):
    game_selected = Signal(dict)  # click / Enter: open for analysis
    open_at = Signal(dict, int)  # click on a row's eval graph: open at that ply
    new_games = Signal(str, list)  # account, its games played since the last check (newest first)
    board_requested = Signal()  # "Analysis board" button
    stats_requested = Signal()  # "Stats" button
    account_chosen = Signal(str)  # account drop-down: switch to this account
    add_account = Signal()  # account drop-down: "Add account…"

    def __init__(self, db: Database, username: str, batch: BatchManager, parent=None):
        super().__init__(parent)
        self.db = db
        self.batch = batch
        self.username = username
        self.archives: list[str] = []  # months with games, oldest first
        self.loaded: list[str] = []  # months shown
        self.month_queue: list[str] = []
        self.games: dict[str, dict] = {}  # url -> game
        self.offline = False
        self._tasks: set[Task] = set()
        self.auto_queue: list[str] = []  # accounts to check for new games even when another one is shown
        self._other_checks: dict[str, Task] = {}  # running checks of accounts that aren't shown
        self._generation = 0  # bumps on reload so stale replies are ignored

        self.title = QLabel()
        self.title.setStyleSheet("font-weight: 600;")
        self.account_box = QComboBox()
        self.account_box.setToolTip("Switch chess.com account (each keeps its games, analysis and queue)")
        self.account_box.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.account_box.activated.connect(self._account_activated)
        refresh = QPushButton("Refresh")
        refresh.setToolTip("Check chess.com for new games")
        refresh.clicked.connect(self.refresh)
        self.queue_toggle = QToolButton()
        self.queue_toggle.setCheckable(True)
        self.queue_toggle.toggled.connect(self._toggle_queue_panel)
        settings = QSettings(APP_ID, "window")
        self.filters: dict[bool, QToolButton] = {}  # rated? -> its button
        for rated, name in ((True, "Rated"), (False, "Unrated")):
            b = self.filters[rated] = QToolButton()
            b.setText(name)
            b.setCheckable(True)
            b.setToolTip(f"Show {name.lower()} games")
            b.setChecked(settings.value(f"show_{name.lower()}", "true") == "true")
        if not any(b.isChecked() for b in self.filters.values()):
            self.filters[True].setChecked(True)
        for rated, b in self.filters.items():
            b.toggled.connect(lambda on, rated=rated: self._filter_changed(rated, on))
        board_btn = QPushButton("Analysis board")
        board_btn.setToolTip("Free analysis: from the start position or a position you set up (Ctrl+B)")
        board_btn.clicked.connect(self.board_requested)
        stats_btn = QPushButton("Stats")
        stats_btn.setToolTip("Rating, results, openings, habits and move quality (Ctrl+T)")
        stats_btn.clicked.connect(self.stats_requested)
        top = QHBoxLayout()
        top.addWidget(self.account_box)
        top.addWidget(self.title)
        for b in self.filters.values():
            top.addWidget(b)
        top.addStretch(1)  # not on the title: it's hidden when there are accounts, and the buttons would stretch
        top.addWidget(stats_btn)
        top.addWidget(board_btn)
        top.addWidget(self.queue_toggle)
        top.addWidget(refresh)

        self.thresholds = (5.0, 10.0, 15.0)
        self._analysed: set[str] = set(self.db.analysed_urls())
        self._summaries: dict[str, dict | None] = {}
        self.tree = GameListView(self)
        self.tree.setItemDelegate(GameRowDelegate(self))
        self.queue_panel = QueuePanel(self)
        self.body = QSplitter()
        self.body.addWidget(self.tree)
        self.body.addWidget(self.queue_panel)
        self.body.setStretchFactor(0, 3)
        self.body.setStretchFactor(1, 1)
        self.body.setSizes([1000, 380])
        self.batch.changed.connect(self._batch_changed)
        self.batch.game_done.connect(self.mark_analysed)
        self.batch.position_stored.connect(lambda url, _epd: self._summary_changed(url))

        self.refresh_timer = QTimer(self)
        self.refresh_timer.timeout.connect(self.refresh)

        self.status = QLabel()
        self.status.setWordWrap(True)
        self.more = QPushButton("Load older month")
        self.more.clicked.connect(self.load_older)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(top)
        layout.addWidget(self.body, 1)
        layout.addWidget(self.status)
        layout.addWidget(self.more)
        show_queue = QSettings(APP_ID, "window").value("queue_panel", "true") == "true"
        self.queue_toggle.setChecked(show_queue)
        self._toggle_queue_panel(show_queue)
        self._batch_changed()
        self.reload()

    # --- accounts -----------------------------------------------------------------
    def set_accounts(self, accounts: list[str], active: str, main: str) -> None:
        box = self.account_box
        box.blockSignals(True)
        box.clear()
        for a in accounts:
            box.addItem(f"{a}  (main)" if a.lower() == main.lower() else a, a)
        if accounts:
            box.insertSeparator(box.count())
        box.addItem("Add account…", None)
        idx = next((i for i, a in enumerate(accounts) if a.lower() == active.lower()), -1)
        box.setCurrentIndex(idx if idx >= 0 else box.count() - 1)
        box.blockSignals(False)
        self.title.setVisible(not accounts)

    def _account_activated(self, index: int) -> None:
        name = self.account_box.itemData(index)
        if name is None:
            # put the selection back on the active account; the main window adds and switches
            i = self.account_box.findData(self.username)
            if i >= 0:
                self.account_box.setCurrentIndex(i)
            self.add_account.emit()
        elif name.lower() != self.username.lower():
            self.account_chosen.emit(name)

    # --- loading ------------------------------------------------------------------
    def set_username(self, username: str) -> None:
        if username.lower() != self.username.lower():
            self.username = username
            self.reload()

    def reload(self) -> None:
        self._generation += 1
        self.tree.clear()
        self._analysed = set(self.db.analysed_urls())
        self._summaries.clear()
        self.games.clear()
        self.loaded.clear()
        self.month_queue.clear()
        self.archives = []
        self.offline = False
        self.more.setEnabled(False)
        if not self.username:
            self.title.setText("No account")
            self.status.setText("Add your chess.com username: “Add account…” in the drop-down, "
                                "or Settings (Ctrl+,).")
            return
        self.title.setText(self.username)
        user = self.username
        # the stored games show at once; chess.com, which can take seconds, then only adds to them
        cur = chesscom.current_month()
        for ym in (cur, chesscom.previous_month(cur)):
            cached = self.db.get_month(user, ym)
            if cached:
                self._add_month(ym, cached[0])
        log.info("Loading the game list of %r (%d stored game(s) shown meanwhile)", user, len(self.games))
        self._loading_status("Loading games…")
        self._run(lambda: chesscom.list_archives(user), self._got_archives, self._archives_failed,
                  f"month list of {user}")

    def _run(self, fn, on_done, on_fail, what: str) -> None:
        gen = self._generation
        task = Task(fn, what)
        task.done.connect(lambda r: gen == self._generation and on_done(r))
        task.failed.connect(lambda e: gen == self._generation and on_fail(e))
        task.ended.connect(lambda: self._tasks.discard(task))
        self._tasks.add(task)
        task.start()

    def _loading_status(self, text: str) -> None:
        """While loading; if stored games are shown already, chess.com is only checked for more."""
        self.status.setText(f"{len(self.games)} games — checking for new games…" if self.games else text)

    def _got_archives(self, archives: list[str]) -> None:
        self.archives = archives
        cur = chesscom.current_month()
        self.month_queue = [m for m in (cur, chesscom.previous_month(cur)) if m in archives]
        if not self.month_queue:
            self._update_status()
        self._next()

    def _archives_failed(self, error: str) -> None:
        cached = self.db.cached_months(self.username)
        if not cached:
            log.warning("Could not load the games of %r, and none are stored", self.username)
            self.status.setText(f"Could not load games: {error}")
            return
        log.info("Offline: showing the %d stored month(s) of %r", len(cached), self.username)
        self.offline = True
        self.archives = cached
        self.month_queue = cached[-2:][::-1]
        self._next()

    def load_older(self) -> None:
        older = self._older_month()
        if older:
            self.month_queue.append(older)
            self.more.setEnabled(False)
            self._next()

    def _older_month(self) -> str | None:
        candidates = [m for m in self.archives if m not in self.loaded and m not in self.month_queue]
        if self.loaded:
            candidates = [m for m in candidates if m < min(self.loaded)]
        return candidates[-1] if candidates else None

    def _next(self) -> None:
        if not self.month_queue:
            self._update_status()
            self._check_new(self.username, list(self.games.values()))
            return
        ym = self.month_queue.pop(0)
        cached = self.db.get_month(self.username, ym)
        if cached and (self.offline or chesscom.month_is_final(ym, cached[1])):
            if ym not in self.loaded:
                self._add_month(ym, cached[0])
            self._next()
            return
        if ym in self.loaded:
            self._loading_status(f"Loading {ym}…")
        else:
            self.status.setText(f"Loading {ym}…")
        user = self.username

        def done(games: list[dict]) -> None:
            games = self.db.put_month(user, ym, games)
            if self.loaded and ym >= min(self.loaded):
                self._merge_month(ym, games)
            else:
                self._add_month(ym, games)
            self._next()

        def failed(error: str) -> None:
            if cached:
                log.info("Using the stored copy of %s", ym)
                if ym not in self.loaded:
                    self._add_month(ym, cached[0])
            else:
                self.status.setText(f"Could not load {ym}: {error}")
            self._next()

        self._run(lambda: chesscom.fetch_month(user, ym), done, failed, f"games of {user} in {ym}")

    def _update_status(self) -> None:
        n = len(self.games)
        months = ", ".join(sorted(self.loaded, reverse=True)) or "none"
        shown = self.tree.count()
        text = f"{n} games (months: {months})" if shown == n else f"{shown} of {n} games shown (months: {months})"
        if self.offline:
            text += " — offline, showing cached games"
        if not n and self.loaded in ([], [chesscom.current_month()]):
            text = "No games this month or last month."
        self.status.setText(text)
        self.more.setEnabled(self._older_month() is not None)

    # --- new games ------------------------------------------------------------------
    def set_auto_refresh(self, minutes: int) -> None:
        log.debug("Automatic check for new games: %s", f"every {minutes} min" if minutes > 0 else "off")
        if minutes > 0:
            self.refresh_timer.start(minutes * 60_000)
        else:
            self.refresh_timer.stop()

    def refresh(self) -> None:
        """Fetch the current month again and add games that aren't listed yet; check the other accounts too."""
        self.check_others()
        if not self.username:
            return
        if not self.loaded or self._tasks:
            if not self._tasks:
                self.reload()
            else:
                log.debug("Not checking for new games: still loading (%d request(s))", len(self._tasks))
            return
        ym = chesscom.current_month()
        user = self.username
        log.info("Checking for new games of %r", user)
        self.status.setText("Checking for new games…")

        def done(games: list[dict]) -> None:
            self._merge_month(ym, self.db.put_month(user, ym, games))
            self._update_status()
            self._check_new(self.username, list(self.games.values()))

        def failed(error: str) -> None:
            self._update_status()
            self.status.setText(self.status.text() + f" — refresh failed: {error}")

        self._run(lambda: chesscom.fetch_month(user, ym), done, failed, f"new games of {user}")

    def _merge_month(self, ym: str, games: list[dict]) -> None:
        """Add a newly fetched month's games that aren't listed yet."""
        if ym not in self.loaded:
            self.loaded.append(ym)
        newest = max((g.get("end_time", 0) for g in self.games.values()), default=0)
        fresh = sorted((g for g in games if g["url"] not in self.games and g.get("rules") == "chess"
                        and "pgn" in g), key=lambda g: g.get("end_time", 0))
        log.info("%s: %d game(s) not listed yet", ym, len(fresh))
        # games first taken from the PGN download: the list has their full record now
        complete = [g for g in games if not g.get("from_pgn") and self.games.get(g["url"], {}).get("from_pgn")]
        if complete:
            log.info("Full record arrived for %s", [g["url"] for g in complete])
        self.games.update((g["url"], g) for g in fresh + complete)
        # a completed game may turn out to be unrated, which can be filtered out; older games belong further down
        if complete or (fresh and fresh[0].get("end_time", 0) < newest):
            self._fill_tree()
            return
        for g in fresh:  # oldest first, each inserted at the top -> newest ends up first
            if self._shown(g):
                self.tree.insertItem(0, self._make_item(g))

    def check_others(self) -> None:
        """Look for new games of the auto-queue accounts that aren't shown (the list checks the one that is)."""
        for user in self.auto_queue:
            if user.lower() != self.username.lower() and user.lower() not in self._other_checks:
                self._check_other(user)

    def _check_other(self, user: str) -> None:
        cur = chesscom.current_month()
        months, games = [cur], []
        mark = self.db.get_meta(_seen_key(user))
        if mark is not None and datetime.fromtimestamp(float(mark), timezone.utc).strftime("%Y/%m") < cur:
            # last month may have had more games after the last check
            prev = chesscom.previous_month(cur)
            cached = self.db.get_month(user, prev)
            if cached and chesscom.month_is_final(prev, cached[1]):
                games += cached[0]
            else:
                months.insert(0, prev)
        log.info("Checking for new games of %r (not shown)", user)

        def done(fetched: list[tuple[str, list[dict]]]) -> None:
            for ym, month in fetched:
                games.extend(self.db.put_month(user, ym, month))
            self._check_new(user, [g for g in games if g.get("rules") == "chess" and "pgn" in g])

        # not _run: these must survive an account switch, and not hold up the list's own refresh
        task = Task(lambda: [(ym, chesscom.fetch_month(user, ym)) for ym in months], f"new games of {user}")
        task.done.connect(done)  # after a failure (logged by the task) the next check tries again
        task.ended.connect(lambda: self._other_checks.pop(user.lower(), None))
        self._other_checks[user.lower()] = task
        task.start()

    def ignore_games_until_now(self, user: str) -> None:
        """Auto-queue was just turned on: only games that end from now on count as new."""
        log.info("Games of %r count as new from now on", user)
        self.db.set_meta(_seen_key(user), str(time.time()))

    def _check_new(self, user: str, games: list[dict]) -> None:
        """Games newer than the last check go to new_games. The very first check only sets the mark."""
        if not games:
            return
        key = _seen_key(user)
        newest = max(g.get("end_time", 0) for g in games)
        mark = self.db.get_meta(key)
        if mark is not None:
            new = [g for g in games if g.get("end_time", 0) > float(mark)]
            new.sort(key=lambda g: g.get("end_time", 0), reverse=True)
            if new:
                log.info("%d new game(s) of %r since the last check", len(new), user)
                self.new_games.emit(user, new)
        if mark is None or newest > float(mark):
            self.db.set_meta(key, str(newest))

    # --- queue helpers -------------------------------------------------------------
    def _toggle_queue_panel(self, show: bool) -> None:
        self.queue_panel.setVisible(show)
        QSettings(APP_ID, "window").setValue("queue_panel", "true" if show else "false")
        self.tree.viewport().update()

    def queue_visible(self) -> bool:
        return self.queue_panel.isVisible()

    def is_done(self, url: str) -> bool:
        return url in self._analysed

    def toggle_queued(self, g: dict) -> None:
        if self.batch.contains(g["url"]):
            self.batch.remove([g["url"]])
        elif not self.is_done(g["url"]):
            self.batch.add([g])

    def unanalysed(self, month: str | None = None) -> list[dict]:
        """Games in the list (so not the filtered out ones) without a finished analysis, newest first;
        optionally of one month 'YYYY/MM'."""
        out = []
        for g in self.games.values():
            if not self._shown(g) or self.is_done(g["url"]) or self.batch.contains(g["url"]):
                continue
            if month and _month_of(g) != month:
                continue
            out.append(g)
        return sorted(out, key=lambda g: g.get("end_time", 0), reverse=True)

    def _batch_changed(self) -> None:
        n = len(self.batch.queue)
        self.queue_toggle.setText(f"Queue ({n})")
        self.queue_panel.refresh()
        self.tree.viewport().update()

    def _summary_changed(self, url: str) -> None:
        self._summaries.pop(url, None)
        self.tree.viewport().update()

    # --- display --------------------------------------------------------------------
    def _add_month(self, ym: str, games: list[dict]) -> None:
        """Months arrive newest first, so each month's games are appended in date order."""
        self.loaded.append(ym)
        for g in sorted(games, key=lambda g: g.get("end_time", 0), reverse=True):
            if g.get("rules") != "chess" or "pgn" not in g:
                continue  # variants (Chess960, etc.) are skipped
            self.games[g["url"]] = g
            if self._shown(g):
                self.tree.addItem(self._make_item(g))

    def _shown(self, g: dict) -> bool:
        return self.filters[bool(g.get("rated", True))].isChecked()

    def _filter_changed(self, rated: bool, on: bool) -> None:
        if not on and not self.filters[not rated].isChecked():
            self.filters[not rated].setChecked(True)  # never hide everything: switch to the other kind
            return
        settings = QSettings(APP_ID, "window")
        settings.setValue("show_rated", "true" if self.filters[True].isChecked() else "false")
        settings.setValue("show_unrated", "true" if self.filters[False].isChecked() else "false")
        self._fill_tree()
        if self.loaded and not self._tasks:  # otherwise it says what is loading
            self._update_status()

    def _fill_tree(self) -> None:
        self.tree.clear()
        for g in sorted(self.games.values(), key=lambda g: g.get("end_time", 0), reverse=True):
            if self._shown(g):
                self.tree.addItem(self._make_item(g))

    def _make_item(self, g: dict) -> QListWidgetItem:
        item = QListWidgetItem()
        item.setData(Qt.ItemDataRole.UserRole, g["url"])
        item.setToolTip(chesscom.opening_name(g))
        return item

    def summary_for(self, url: str) -> dict | None:
        """Summary from whatever analysis is stored (quick or deep; computed once, then cached)."""
        if url not in self._summaries:
            summary = stored_summary(self.db, self.games[url], self.thresholds)
            # opening positions are shared between games, so a few stored positions mean nothing:
            # show the graph once the game is analysed or mostly evaluated (e.g. after a quick pass)
            if summary and url not in self._analysed and summary["evaluated"] < 0.6 * summary["positions"]:
                summary = None
            self._summaries[url] = summary
        return self._summaries[url]

    def set_thresholds(self, thresholds: tuple[float, float, float]) -> None:
        if thresholds != self.thresholds:
            self.thresholds = thresholds
            self.invalidate_summaries()

    def invalidate_summaries(self) -> None:
        self._summaries.clear()
        self.tree.viewport().update()

    def mark_analysed(self, url: str) -> None:
        self._analysed.add(url)
        self._summaries.pop(url, None)
        self.tree.viewport().update()


class GameListView(QListWidget):
    """Full-width rows; click opens the game, click on the row's graph opens it at that move."""

    def __init__(self, panel: GameListPanel):
        super().__init__()
        self.panel = panel
        self.setUniformItemSizes(True)
        self.setMouseTracking(True)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.verticalScrollBar().setSingleStep(24)

    def _game(self, index) -> dict | None:
        return self.panel.games.get(index.data(Qt.ItemDataRole.UserRole)) if index.isValid() else None

    def mouseReleaseEvent(self, event) -> None:
        super().mouseReleaseEvent(event)
        if event.button() != Qt.MouseButton.LeftButton:
            return
        index = self.indexAt(event.position().toPoint())
        g = self._game(index)
        if g is None:
            return
        row_rect = QRectF(self.visualRect(index))
        pos = event.position()
        if self.panel.queue_visible() and GameRowDelegate.checkbox_rect(row_rect).adjusted(-6, -12, 6, 12).contains(pos):
            self.panel.toggle_queued(g)
            return
        graph = GameRowDelegate.graph_rect(row_rect)
        summary = self.panel.summary_for(g["url"])
        if summary and graph.contains(pos):
            n = max(1, len(summary["wins"]) - 1)
            ply = round((pos.x() - graph.left() - 2) / max(1.0, graph.width() - 4) * n)
            self.panel.open_at.emit(g, max(0, min(n, ply)))
        else:
            self.panel.game_selected.emit(g)

    def contextMenuEvent(self, event) -> None:
        g = self._game(self.indexAt(event.pos()))
        if g is None:
            return
        panel, batch = self.panel, self.panel.batch
        menu = QMenu(self)
        url = g["url"]
        if batch.contains(url):
            remove = menu.addAction("Remove from queue")
            front = menu.addAction("Analyse next (move to front)")
            add = None
        else:
            add = menu.addAction("Re-queue (already analysed)" if panel.is_done(url) else "Add to queue")
            front = menu.addAction("Add and analyse next")
            remove = None
            if panel.is_done(url):
                add.setEnabled(False)
                front.setEnabled(False)
        menu.addSeparator()
        month = _month_of(g)
        n_month = len(panel.unanalysed(month))
        n_all = len(panel.unanalysed())
        add_month = menu.addAction(f"Add all unanalysed games of {month} ({n_month})")
        add_month.setEnabled(n_month > 0)
        add_all = menu.addAction(f"Add all unanalysed games in the list ({n_all})")
        add_all.setEnabled(n_all > 0)
        chosen = menu.exec(event.globalPos())
        if chosen is None:
            return
        if chosen is remove:
            batch.remove([url])
        elif chosen is add:
            batch.add([g])
        elif chosen is front:
            batch.add([g], front=True)
        elif chosen is add_month:
            batch.add(panel.unanalysed(month))
        elif chosen is add_all:
            batch.add(panel.unanalysed())

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            g = self._game(self.currentIndex())
            if g:
                self.panel.game_selected.emit(g)
                return
        super().keyPressEvent(event)


class GameRowDelegate(QStyledItemDelegate):
    ROW_H = 82

    def __init__(self, panel: GameListPanel):
        super().__init__(panel)
        self.panel = panel

    def sizeHint(self, option, index) -> QSize:
        return QSize(400, self.ROW_H)

    @staticmethod
    def checkbox_rect(rect: QRectF) -> QRectF:
        return QRectF(rect.left() + 14, rect.center().y() - 8, 16, 16)

    @staticmethod
    def graph_rect(rect: QRectF) -> QRectF:
        w = min(380.0, max(160.0, rect.width() * 0.3))
        return QRectF(rect.right() - w - 10, rect.top() + 8, w, rect.height() - 16)

    def paint(self, p: QPainter, option, index) -> None:
        g = self.panel.games.get(index.data(Qt.ItemDataRole.UserRole))
        if g is None:
            return
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(option.rect)
        pal = option.palette
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        if selected:
            bg = pal.highlight().color()
        elif hovered:
            bg = pal.alternateBase().color().darker(104)
        elif index.row() % 2:
            bg = pal.alternateBase().color()
        else:
            bg = pal.base().color()
        p.fillRect(rect, bg)
        text = pal.highlightedText().color() if selected else pal.text().color()
        dim = QColor(text)
        dim.setAlpha(150)

        colour, outcome = chesscom.result_for(g, self.panel.username)
        p.fillRect(QRectF(rect.left(), rect.top(), 5, rect.height()), QColor(RESULT_COLOR[outcome]))

        base = QFont(option.font)
        bold = QFont(base)
        bold.setWeight(QFont.Weight.DemiBold)
        bold.setPointSizeF(base.pointSizeF() * 1.08)
        small = QFont(base)
        small.setPointSizeF(base.pointSizeF() * 0.9)
        top = QRectF(0, rect.top() + 9, 0, 22)
        bottom = QRectF(0, rect.top() + 33, 0, 20)
        third = QRectF(0, rect.top() + 54, 0, 20)
        left_v = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter

        def text_at(x: float, w: float, row: QRectF, font: QFont, color: QColor, s: str) -> None:
            p.setFont(font)
            p.setPen(color)
            elided = QFontMetricsF(font).elidedText(s, Qt.TextElideMode.ElideRight, w)
            p.drawText(QRectF(x, row.top(), w, row.height()), left_v, elided)

        graph = self.graph_rect(rect)
        x = rect.left() + 16
        url = g["url"]
        batch = self.panel.batch
        queued = batch.contains(url)
        if self.panel.queue_visible():
            box = self.checkbox_rect(rect)
            done = self.panel.is_done(url) and not queued
            p.setPen(QColor(128, 128, 128) if not done else QColor(128, 128, 128, 90))
            p.setBrush(QColor("#4a7fc1") if queued else Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(box, 3, 3)
            if queued or done:
                p.setPen(QColor("white") if queued else QColor(76, 175, 80))
                p.setFont(QFont(option.font))
                p.drawText(box, Qt.AlignmentFlag.AlignCenter, "✓")
            x += 28
        when = datetime.fromtimestamp(g.get("end_time", 0))
        text_at(x, 125, top, bold, text, when.strftime("%d %b %Y"))
        text_at(x, 125, bottom, small, dim, f"{when.strftime('%H:%M')} · {chesscom.time_label(g)}")
        if not g.get("rated", True):
            p.setFont(small)
            tag = QRectF(x, third.top() + 1, QFontMetricsF(small).horizontalAdvance("Unrated") + 14, 18)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(UNRATED_COLOR)
            p.drawRoundedRect(tag, 9, 9)
            p.setPen(QColor("white"))
            p.drawText(tag, Qt.AlignmentFlag.AlignCenter, "Unrated")
        x += 135

        acc_w, res_w = 150.0, 70.0
        opp_w = max(80.0, graph.left() - 20 - acc_w - res_w - x)
        opp = g["black"] if colour == "white" else g["white"]
        me = g[colour]
        # dot = the colour you played
        p.setPen(QColor(120, 120, 120))
        p.setBrush(QColor("#f4f4f4") if colour == "white" else QColor("#222222"))
        p.drawEllipse(QRectF(x, top.center().y() - 6, 12, 12))
        text_at(x + 18, opp_w - 18, top, bold, text, f"vs {opp['username']} ({opp.get('rating', '?')})")
        text_at(x, opp_w, bottom, small, dim, chesscom.opening_name(g) or "—")
        moves = chesscom.move_count(g)
        text_at(x, graph.left() - 10 - x, third, small, text, f"{chesscom.ending(g)} · {moves} move{'' if moves == 1 else 's'}")
        x += opp_w + 10

        text_at(x, res_w, top, bold, QColor(RESULT_COLOR[outcome]), outcome.capitalize())
        text_at(x, res_w, bottom, small, dim, f"you {me.get('rating', '?')}")
        x += res_w + 10

        summary = self.panel.summary_for(url)
        badge = ""
        if url == batch.current_url:
            done_n, total = batch.progress
            badge = f"Analysing {done_n}/{total}"
        elif queued:
            badge = f"Queued #{batch.urls().index(url) + 1}" + (" (paused)" if batch.paused else "")
        badge_color = QColor("#4a7fc1") if not selected else text
        if summary:
            mine, theirs = (summary["acc_white"], summary["acc_black"]) if colour == "white" \
                else (summary["acc_black"], summary["acc_white"])

            def fmt(v):
                return f"{v:.1f}%" if v is not None else "—"

            text_at(x, acc_w, top, bold, text, f"You {fmt(mine)}")
            if badge:
                text_at(x, acc_w, bottom, small, badge_color, badge)
            else:
                text_at(x, acc_w, bottom, small, dim, f"Opponent {fmt(theirs)}")
            p.save()
            p.setClipRect(graph)
            paint_eval(p, graph, summary["wins"], summary["marks"], dot=2.5)
            p.restore()
        else:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(128, 128, 128, 40))
            p.drawRoundedRect(graph, 4, 4)
            p.setFont(small)
            p.setPen(dim)
            p.drawText(graph, Qt.AlignmentFlag.AlignCenter, "not analysed")
            if badge:
                text_at(x, acc_w, top, bold, badge_color, badge)
        p.setPen(QColor(128, 128, 128, 60))
        p.drawLine(rect.bottomLeft(), rect.bottomRight())
        p.restore()


class QueuePanel(QWidget):
    """Foldable batch-queue panel: status, progress, pause/resume, queued games (reorder/remove)."""

    def __init__(self, panel: GameListPanel):
        super().__init__()
        self.panel = panel
        batch = panel.batch
        self.title = title = QLabel("Batch analysis queue")
        title.setStyleSheet("font-weight: 600;")
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.progress = QProgressBar()
        self.progress.setFormat("%v / %m positions")
        self.pause_btn = QPushButton()
        self.pause_btn.clicked.connect(self._pause_clicked)
        add_all = QPushButton("Add all unanalysed")
        add_all.setToolTip("Queue every game in the list that isn't analysed yet (newest first)")
        add_all.clicked.connect(lambda: batch.add(panel.unanalysed()))
        row1 = QHBoxLayout()
        row1.addWidget(self.pause_btn)
        row1.addWidget(add_all)

        self.list = QListWidget()
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.list.setToolTip("Tick the box on a game row (or right-click it) to add or remove it")
        top_btn = QPushButton("Move to top")
        top_btn.clicked.connect(lambda: batch.move_to_front(self._selected()))
        remove_btn = QPushButton("Remove")
        remove_btn.clicked.connect(lambda: batch.remove(self._selected()))
        clear_btn = QPushButton("Clear")
        clear_btn.clicked.connect(batch.clear)
        row2 = QHBoxLayout()
        row2.addWidget(top_btn)
        row2.addWidget(remove_btn)
        row2.addWidget(clear_btn)

        hint = QLabel("Tick games in the list to queue them. Each account has its own queue: "
                      "the active account's runs first, then the others'. New games are added (at the front) "
                      "automatically for the accounts ticked in Settings → Account. Progress is saved after every position.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: palette(placeholder-text); font-size: 90%;")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 0, 0, 0)
        layout.addWidget(title)
        layout.addWidget(self.status)
        layout.addWidget(self.progress)
        layout.addLayout(row1)
        layout.addWidget(self.list, 1)
        layout.addLayout(row2)
        layout.addWidget(hint)

    def _selected(self) -> list[str]:
        return [i.data(Qt.ItemDataRole.UserRole) for i in self.list.selectedItems()]

    def _pause_clicked(self) -> None:
        batch = self.panel.batch
        if {USER, ERROR} & batch.paused:
            log.info("Resume clicked")
            batch.resume(ERROR)  # try again after an error
            batch.resume(USER)
        else:
            log.info("Pause clicked")
            batch.pause(USER)

    def refresh(self) -> None:
        batch = self.panel.batch
        self.pause_btn.setText("Resume" if {USER, ERROR} & batch.paused else "Pause")
        self.title.setText(f"Batch analysis queue: {batch.account}" if batch.account
                           else "Batch analysis queue")
        status = batch.status()
        current = batch.current_game
        if current is not None:
            colour, _ = chesscom.result_for(current, batch.current_account) if batch.current_account \
                else ("white", "")
            opp = current["black"] if colour == "white" else current["white"]
            status += f": vs {opp['username']}"
        elsewhere = batch.waiting_elsewhere()
        self.status.setText(f"{status} · {len(batch.queue)} queued"
                            + (f" · {elsewhere} in other accounts" if elsewhere else ""))
        done, total = batch.progress
        self.progress.setVisible(batch.current_url is not None)
        self.progress.setMaximum(max(1, total))
        self.progress.setValue(done)
        # rebuild the list only when the queue itself changed
        urls = batch.urls()
        if urls != [self.list.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.list.count())]:
            selected = set(self._selected())
            self.list.clear()
            for g in batch.queue:
                item = QListWidgetItem(self._label(g))
                item.setData(Qt.ItemDataRole.UserRole, g["url"])
                self.list.addItem(item)
                item.setSelected(g["url"] in selected)
        for i in range(self.list.count()):
            item = self.list.item(i)
            f = item.font()
            f.setBold(item.data(Qt.ItemDataRole.UserRole) == batch.current_url)
            item.setFont(f)

    def _label(self, g: dict) -> str:
        when = datetime.fromtimestamp(g.get("end_time", 0)).strftime("%d %b %Y %H:%M")
        if self.panel.username:
            colour, _ = chesscom.result_for(g, self.panel.username)
            opp = g["black"] if colour == "white" else g["white"]
            return f"{when} · vs {opp['username']} · {chesscom.time_label(g)}"
        return f"{when} · {g['white']['username']} – {g['black']['username']}"

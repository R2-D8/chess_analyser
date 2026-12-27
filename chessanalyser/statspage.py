"""Stats page: rating, results, openings, habits and move quality of the active account.

Counts every game the account played: months that aren't stored yet are downloaded the first time the
page is opened. Older months only count here; the game list keeps its own "Load older month".
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QFrame, QGridLayout, QHBoxLayout, QHeaderView, QLabel, QPushButton,
    QScrollArea, QSpinBox, QStackedWidget, QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget,
)

from . import analysis as an
from . import chesscom
from . import stats as st
from .charts import CLASS_COLOR, BarRow, Column, ColumnChart, LineChart, RowsChart, Series, month_name
from .db import Database, ReadOnlyDatabase
from .gamelist import RESULT_COLOR
from .preview import stored_summary
from .theme import hint_color

log = logging.getLogger(__name__)

DAY = 86400
FEW = 5  # fewer games than this: drawn faded
WINDOW = 10  # games in a moving average
WDL_LEGEND = [("Win", RESULT_COLOR["win"]), ("Draw", RESULT_COLOR["draw"]), ("Loss", RESULT_COLOR["loss"])]
PERIODS = (("All time", 0), ("Last 7 days", 7), ("Last 30 days", 30), ("Last 90 days", 90), ("Last year", 365))
NUMBERS = {"Games", "Won", "Drawn", "Lost", "Win rate", "Score", "Accuracy", "Rating", "Their rating"}  # table columns
RESULT_WORD = {"win": "Won", "draw": "Draw", "loss": "Lost"}


# --- background work ------------------------------------------------------------------

class GamesLoader(QObject):
    """Reads an account's whole history on a daemon thread, newest month first; downloads what isn't stored."""
    profile = Signal(object, object)  # loader, chesscom.fetch_profile
    month = Signal(object, str, object, object)  # loader, 'YYYY/MM', games to store (or None), rows
    progress = Signal(object, str)
    finished = Signal(object, str)  # loader, problem ('' = everything is there)

    def __init__(self, path: Path, username: str, have: set[str]):
        super().__init__()
        self.path, self.username, self.have = path, username, have
        self.cancelled = False

    def start(self) -> None:
        threading.Thread(target=self._thread, daemon=True, name="stats-games").start()

    def _thread(self) -> None:
        try:
            try:
                problem = self._load()
            except Exception as e:  # noqa: BLE001
                log.exception("Loading the stats games of %r failed", self.username)
                problem = str(e)
            if problem:
                log.warning("Stats games of %r: %s", self.username, problem)
            self.finished.emit(self, problem)
        except RuntimeError:
            pass  # the app was closed meanwhile

    def _load(self) -> str:
        db = ReadOnlyDatabase(self.path)
        try:
            try:
                self.profile.emit(self, chesscom.fetch_profile(self.username))
            except Exception as e:  # noqa: BLE001
                log.warning("Could not load the profile of %r, showing the last known one: %s", self.username, e)
            offline = ""
            try:
                months = chesscom.list_archives(self.username)
            except Exception as e:  # noqa: BLE001
                offline = f"Offline, only stored games are counted ({e})"
                months = db.cached_months(self.username)
            months = [m for m in reversed(months) if m not in self.have]
            missing = []
            for i, ym in enumerate(months, start=1):
                if self.cancelled:
                    return ""
                self.progress.emit(self, f"Loading games: month {i} of {len(months)}…")
                stored = db.get_month(self.username, ym)
                games, new = stored[0] if stored else None, None
                if not offline and not (stored and chesscom.month_is_final(ym, stored[1])):
                    try:
                        games = new = self._fetch(ym)
                        stored = db.get_month(self.username, ym)  # the game list may have stored it meanwhile
                        if stored:  # rows need the addresses the games are stored under
                            games = chesscom.merge_month(new, stored[0])
                    except Exception as e:  # noqa: BLE001
                        log.warning("Could not download %s of %r: %s", ym, self.username, e)
                        missing.append(ym)
                if games is None or self.cancelled:
                    continue
                rows = [r for r in (st.make_row(g, self.username, ym) for g in games) if r]
                self.month.emit(self, ym, new, rows)
            if missing:
                return f"Could not download {len(missing)} month(s): {', '.join(missing[:4])}" \
                       f"{'…' if len(missing) > 4 else ''}. Press Refresh to try again"
            return offline
        finally:
            db.close()

    def _fetch(self, ym: str) -> list[dict]:
        for wait in (5, 20, 0):
            try:
                return chesscom.fetch_month(self.username, ym)
            except Exception as e:  # noqa: BLE001
                response = getattr(e, "response", None)
                if not wait or self.cancelled or response is None or response.status_code != 429:
                    raise
                log.info("chess.com asks to slow down (429): waiting %d s", wait)
                time.sleep(wait)  # too many requests: chess.com wants a break
        raise AssertionError


class QualityLoader(QObject):
    """Works out accuracy and move classes of analysed games from the stored evaluations."""
    ready = Signal(object, str, str, object)  # loader, url, key, stats.quality_data
    finished = Signal(object)

    def __init__(self, path: Path, username: str, wanted: dict[str, dict[str, str]],
                 thresholds: tuple[float, float, float]):
        super().__init__()
        self.path, self.username, self.wanted, self.thresholds = path, username, wanted, thresholds
        self.style = an.STYLE
        self.cancelled = False

    def start(self) -> None:
        threading.Thread(target=self._thread, daemon=True, name="stats-quality").start()

    def _thread(self) -> None:
        try:
            try:
                self._load()
            except Exception:  # noqa: BLE001
                # those games stay out of the move statistics
                log.exception("Working out the move quality of %r's games failed", self.username)
            self.finished.emit(self)
        except RuntimeError:
            pass

    def _load(self) -> None:
        db = ReadOnlyDatabase(self.path)
        try:
            for ym, urls in self.wanted.items():  # 'YYYY/MM' -> {url: key}
                month = db.get_month(self.username, ym)
                for g in month[0] if month else ():
                    if self.cancelled:
                        return
                    if g["url"] not in urls:
                        continue
                    summary = stored_summary(db, g, self.thresholds)
                    if summary and an.STYLE == self.style:  # not while the settings change
                        self.ready.emit(self, g["url"], urls[g["url"]], st.quality_data(summary))
        finally:
            db.close()


# --- small widgets ----------------------------------------------------------------------

def pct(v: float | None) -> str:
    return "—" if v is None else f"{v:.0f}%"


def muted(text: str = "") -> QLabel:
    label = QLabel(text)
    label.setWordWrap(True)
    label.setStyleSheet("color: palette(placeholder-text);")
    return label


class Card(QFrame):
    """A titled box on the page."""

    def __init__(self, title: str, *widgets: QWidget, note: str = ""):
        super().__init__()
        self.setObjectName("card")
        self.setStyleSheet("#card { background: palette(base); border: 1px solid rgba(128, 128, 128, 80); "
                           "border-radius: 6px; }")
        self.title = QLabel(title)
        self.title.setStyleSheet("font-weight: 600;")
        self.note = muted(note)
        self.note.setVisible(bool(note))
        box = QVBoxLayout(self)
        box.setContentsMargins(12, 10, 12, 10)
        box.addWidget(self.title)
        box.addWidget(self.note)
        for w in widgets:
            box.addWidget(w)
        box.addStretch(1)

    def set_note(self, text: str) -> None:
        self.note.setText(text)
        self.note.setVisible(bool(text))


class Tile(QFrame):
    """One number with its name."""
    clicked = Signal(object)

    def __init__(self, label: str):
        super().__init__()
        self.setObjectName("card")
        self.setStyleSheet("#card { background: palette(base); border: 1px solid rgba(128, 128, 128, 80); "
                           "border-radius: 6px; }")
        self.payload = None
        self.value, self.sub = QLabel("—"), muted()
        self.value.setStyleSheet("font-size: 20px; font-weight: 600;")
        box = QVBoxLayout(self)
        box.setContentsMargins(12, 8, 12, 8)
        box.setSpacing(2)
        box.addWidget(muted(label))
        box.addWidget(self.value)
        box.addWidget(self.sub)
        box.addStretch(1)

    def set(self, value: str, sub: str = "", payload=None) -> None:
        self.value.setText(value)
        self.sub.setText(sub)
        self.payload = payload
        self.setCursor(Qt.CursorShape.PointingHandCursor if payload else Qt.CursorShape.ArrowCursor)

    def mouseReleaseEvent(self, event) -> None:
        if self.payload and event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.payload)


class Cell(QTableWidgetItem):
    """Sorts by its value, not its text; empty values go last when sorted from high to low."""

    def __init__(self, text: str, value=None, right: bool = False):
        super().__init__(text)
        self.value = text.lower() if value is None else value
        self.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
        if right:
            self.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

    def __lt__(self, other) -> bool:
        return self.value < other.value


def make_table(heads: list[str]) -> QTableWidget:
    t = QTableWidget(0, len(heads))
    t.setHorizontalHeaderLabels(heads)
    t.verticalHeader().hide()
    t.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    t.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    t.setAlternatingRowColors(True)
    t.setShowGrid(False)
    t.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    t.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
    t.setSortingEnabled(True)
    for i, head in enumerate(heads):
        right = head in NUMBERS
        t.horizontalHeaderItem(i).setTextAlignment(
            Qt.AlignmentFlag.AlignVCenter | (Qt.AlignmentFlag.AlignRight if right else Qt.AlignmentFlag.AlignLeft))
    return t


def fill_table(table: QTableWidget, rows: list[list[Cell]], payloads: list) -> None:
    """payloads: what each row stands for, kept on its first cell."""
    table.setSortingEnabled(False)  # otherwise rows move while they're filled
    table.setRowCount(len(rows))
    for i, (cells, payload) in enumerate(zip(rows, payloads)):
        cells[0].payload = payload
        for j, c in enumerate(cells):
            table.setItem(i, j, c)
    table.setSortingEnabled(True)


def result_row(g: st.Group, extra: list[str] | None = None, label: str = "") -> BarRow:
    w, d, lost = g.wdl
    tip = f"{g.label}: {g.n} games, {w} won, {d} drawn, {lost} lost" if g.n else ""
    return BarRow(label or g.label, [(w, RESULT_COLOR["win"]), (d, RESULT_COLOR["draw"]), (lost, RESULT_COLOR["loss"])],
                  [f"{g.n:,}", f"{w} / {d} / {lost}", *(extra or []), pct(g.score)], tip,
                  (g.label, g.rows) if g.n else None, weak=g.n < FEW)


RESULT_HEADS = ["Games", "W / D / L", "Score"]


class StatsPage(QWidget):
    back_requested = Signal()
    account_chosen = Signal(str)
    game_chosen = Signal(dict)  # chess.com game object

    def __init__(self, db: Database, parent=None):
        super().__init__(parent)
        self.db = db
        self.username = ""
        self.thresholds = (5.0, 10.0, 15.0)
        self.style_name = an.STYLE
        self.all_rows: list[st.GameRow] = []  # every game of the account, oldest first
        self.by_url: dict[str, st.GameRow] = {}
        self.months: dict[str, bool] = {}  # loaded months -> can't change any more
        self.quality: dict[str, tuple[str, dict]] = {}  # url -> (key, data)
        self.profile: dict = {}
        self.loader: GamesLoader | None = None
        self.quality_loader: QualityLoader | None = None
        self._dirty: set[int] = set()  # tabs to fill in again when shown
        self._listed: tuple[str, list[st.GameRow]] = ("", [])

        # new data arrives in bursts: redraw at most about once a second
        self._redraw = QTimer(self)
        self._redraw.setSingleShot(True)
        self._redraw.setInterval(800)
        self._redraw.timeout.connect(self._data_changed)

        back = QPushButton("← Games")
        back.setToolTip("Back to the game list (Esc)")
        back.clicked.connect(self.back_requested)
        self.account_box = QComboBox()
        self.account_box.setToolTip("Switch chess.com account")
        self.account_box.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.account_box.activated.connect(self._account_activated)
        self.class_box, self.rated_box, self.period_box = QComboBox(), QComboBox(), QComboBox()
        self.class_box.addItem("All time controls", "")
        for c in st.CLASSES:
            self.class_box.addItem(c.capitalize(), c)
        for text, value in (("Rated and unrated", None), ("Rated", True), ("Unrated", False)):
            self.rated_box.addItem(text, value)
        for text, days in PERIODS:
            self.period_box.addItem(text, days)
        self.status = muted()
        self.status.setWordWrap(False)
        refresh = QPushButton("Refresh")
        refresh.setToolTip("Check chess.com for new games")
        refresh.clicked.connect(self.load)
        top = QHBoxLayout()
        for w in (back, self.account_box, self.class_box, self.rated_box, self.period_box):
            top.addWidget(w)
        top.addWidget(self.status, 1)
        top.addWidget(refresh)
        for box in (self.class_box, self.rated_box, self.period_box):
            box.currentIndexChanged.connect(self._filters_changed)

        self.tabs = QTabWidget()
        self._fill = []  # one function per tab
        for name, build, fill in (("Overview", self._build_overview, self._fill_overview),
                                  ("Results", self._build_results, self._fill_results),
                                  ("Openings", self._build_openings, self._fill_openings),
                                  ("Time and habits", self._build_habits, self._fill_habits),
                                  ("Move quality", self._build_quality, self._fill_quality)):
            page = QWidget()
            build(page)
            area = QScrollArea()
            area.setWidgetResizable(True)
            area.setFrameShape(QFrame.Shape.NoFrame)
            area.setWidget(page)
            self.tabs.addTab(area, name)
            self._fill.append(fill)
        self.tabs.currentChanged.connect(self._fill_current)

        stats = QWidget()
        sl = QVBoxLayout(stats)
        sl.setContentsMargins(0, 0, 0, 0)
        sl.addLayout(top)
        sl.addWidget(self.tabs, 1)

        self.views = QStackedWidget()
        self.views.addWidget(stats)
        self.views.addWidget(self._build_games())
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 0)
        layout.addWidget(self.views)
        sc = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        sc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        sc.activated.connect(self._escape)

    # ================================================================ from the main window
    def set_accounts(self, accounts: list[str], active: str) -> None:
        self.account_box.clear()
        self.account_box.addItems(accounts)
        self.account_box.setCurrentIndex(next((i for i, a in enumerate(accounts) if a.lower() == active.lower()), -1))
        if active.lower() != self.username.lower():
            self._stop()
            self.username = active
            self.all_rows, self.by_url, self.months = [], {}, {}
            self.profile = json.loads(self.db.get_meta(f"profile:{active.lower()}", "{}"))
            self.status.clear()
            self.views.setCurrentIndex(0)
            if self.isVisible():
                self.load()
            self._data_changed()

    def set_classification(self, thresholds: tuple[float, float, float]) -> None:
        if (thresholds, an.STYLE) != (self.thresholds, self.style_name):
            self.thresholds, self.style_name = thresholds, an.STYLE
            if self.isVisible():
                self._load_quality()
                self._data_changed()

    def open(self) -> None:
        """The page is shown from the game list: start loading and go to the statistics."""
        self.views.setCurrentIndex(0)
        self.load()
        self._data_changed()

    def resume(self) -> None:
        """Back from a game, which may have been analysed meanwhile."""
        self._load_quality()
        self._data_changed()

    def game_analysed(self, _url: str) -> None:
        if self.isVisible():
            self._load_quality()

    def shutdown(self) -> None:
        self._stop()
        self._redraw.stop()

    def _stop(self) -> None:
        for loader in (self.loader, self.quality_loader):
            if loader:
                loader.cancelled = True
        self.loader = self.quality_loader = None

    # ================================================================ loading
    def load(self) -> None:
        if not self.username:
            self.status.setText("Add your chess.com username first (Settings, Ctrl+,).")
            return
        if self.loader:
            return
        self.status.setText("Checking chess.com…")
        self.loader = GamesLoader(self.db.path, self.username, {m for m, final in self.months.items() if final})
        self.loader.profile.connect(self._got_profile)
        self.loader.month.connect(self._got_month)
        self.loader.progress.connect(self._got_progress)
        self.loader.finished.connect(self._games_loaded)
        self.loader.start()

    def _got_profile(self, loader: GamesLoader, profile: dict) -> None:
        if loader is self.loader:
            self.profile = profile
            self.db.set_meta(f"profile:{self.username.lower()}", json.dumps(profile))
            self._schedule()

    def _got_month(self, loader: GamesLoader, ym: str, games: list[dict] | None, rows: list[st.GameRow]) -> None:
        if loader is not self.loader:
            return
        if games is not None:
            self.db.put_month(self.username, ym, games)
        self.months[ym] = chesscom.month_is_final(ym, time.time())
        for r in rows:
            self.by_url[r.url] = r
        self._schedule()

    def _got_progress(self, loader: GamesLoader, text: str) -> None:
        if loader is self.loader:
            self.status.setText(text)

    def _games_loaded(self, loader: GamesLoader, problem: str) -> None:
        if loader is not self.loader:
            return
        self.loader = None
        self._redraw.stop()
        self._data_changed()
        n = len(self.all_rows)
        since = f" since {_day(self.all_rows[0].end)}" if n else ""
        self.status.setText(problem or f"{n:,} games{since}")
        self.status.setToolTip(problem)
        self._load_quality()

    def _load_quality(self) -> None:
        """Compute move quality for analysed games that have none for the current settings."""
        if self.quality_loader:
            self.quality_loader.cancelled = True
            self.quality_loader = None
        self.quality = self.db.get_quality()
        wanted: dict[str, dict[str, str]] = {}
        for url, key in self._keys().items():
            if self.quality.get(url, ("",))[0] != key:
                wanted.setdefault(self.by_url[url].ym, {})[url] = key
        self._schedule()
        if not wanted:
            return
        self.quality_loader = QualityLoader(self.db.path, self.username, wanted, self.thresholds)
        self.quality_loader.ready.connect(self._got_quality)
        self.quality_loader.finished.connect(self._quality_loaded)
        self.quality_loader.start()

    def _keys(self) -> dict[str, str]:
        """Analysed games of this account -> key their move quality must have."""
        return {url: st.quality_key(self.thresholds, done) for url, done in self.db.analysed_times().items()
                if url in self.by_url}

    def _got_quality(self, loader: QualityLoader, url: str, key: str, data: dict) -> None:
        if loader is self.quality_loader:
            self.quality[url] = (key, data)
            self.db.put_quality(url, key, data)
            self._schedule()

    def _quality_loaded(self, loader: QualityLoader) -> None:
        if loader is self.quality_loader:
            self.quality_loader = None
            self._schedule()

    # ================================================================ filters and drawing
    def _schedule(self) -> None:
        if not self._redraw.isActive():
            self._redraw.start()

    def _account_activated(self, index: int) -> None:
        name = self.account_box.itemText(index)
        if name and name.lower() != self.username.lower():
            self.account_chosen.emit(name)

    def _data_changed(self) -> None:
        self.all_rows = st.link_rows(list(self.by_url.values()))
        self._filters_changed()

    def _filters_changed(self) -> None:
        tclass, rated, days = (b.currentData() for b in (self.class_box, self.rated_box, self.period_box))
        since = time.time() - days * DAY if days else 0
        # `base` ignores the period: rating changes have their own
        self.base = [r for r in self.all_rows if (not tclass or r.tclass == tclass)
                     and (rated is None or r.rated == rated)]
        self.rows = [r for r in self.base if r.end >= since]
        keys = self._keys()
        self.analysed = [(r, self.quality[r.url][1]) for r in self.rows
                         if r.url in keys and self.quality.get(r.url, ("",))[0] == keys[r.url]]
        self._dirty = set(range(self.tabs.count()))
        self._fill_current()

    def _fill_current(self) -> None:
        i = self.tabs.currentIndex()
        if i in self._dirty and self.isVisible():
            self._dirty.discard(i)
            self._fill[i]()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._fill_current()

    def _grid(self, page: QWidget) -> QGridLayout:
        grid = QGridLayout(page)
        grid.setContentsMargins(8, 8, 8, 8)
        grid.setSpacing(10)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        return grid

    def _tiles(self, *names: str) -> tuple[QHBoxLayout, list[Tile]]:
        row, tiles = QHBoxLayout(), []
        row.setSpacing(10)
        for name in names:
            tile = Tile(name)
            tile.clicked.connect(self._show_games)
            row.addWidget(tile, 1)
            tiles.append(tile)
        return row, tiles

    def _rows_chart(self) -> RowsChart:
        chart = RowsChart()
        chart.clicked.connect(self._show_games)
        return chart

    # ================================================================ overview
    def _build_overview(self, page: QWidget) -> None:
        grid = self._grid(page)
        row, (self.t_games, self.t_score, self.t_streak, self.t_wins, self.t_losses, self.t_best) = self._tiles(
            "Games", "Score", "Current streak", "Longest winning streak", "Longest losing streak",
            "Best win (rated)")
        grid.addLayout(row, 0, 0, 1, 2)
        self.ratings = QLabel()
        self.ratings.setTextFormat(Qt.TextFormat.RichText)
        self.extra = muted()
        grid.addWidget(Card("Ratings", self.ratings, self.extra,
                            note="Current, best and all-time record come from chess.com and ignore the filters. "
                                 "Changes are counted from your rated games."), 1, 0, 1, 2)
        self.rating_chart = LineChart(260)
        self.rating_chart.clicked.connect(self._open_row)
        grid.addWidget(Card("Rating over time", self.rating_chart, note="Rated games. Click a point to open the game."),
                       2, 0, 1, 2)
        self.month_chart, self.month_score = ColumnChart(), ColumnChart()
        for chart in (self.month_chart, self.month_score):
            chart.clicked.connect(self._show_games)
        grid.addWidget(Card("Games per month", self.month_chart, note="Click a month to see its games."), 3, 0)
        grid.addWidget(Card("Win rate per month", self.month_score, note=f"Faded: fewer than {FEW} games."), 3, 1)
        grid.setRowStretch(4, 1)

    def _fill_overview(self) -> None:
        rows = self.rows
        everything = st.Group("All games", rows)
        w, d, lost = everything.wdl
        self.t_games.set(f"{len(rows):,}", f"{w} won · {d} drawn · {lost} lost", ("All games", rows) if rows else None)
        self.t_score.set(pct(everything.score), f"draws count half; {pct(everything.win_rate)} won")
        s = st.streaks(rows)
        cur = s["current"]
        word = {"win": ("win", "wins"), "loss": ("loss", "losses"), "draw": ("draw", "draws")}
        self.t_streak.set(f"{len(cur)} {word[cur[0].outcome][len(cur) > 1]}" if cur else "—", "",
                          ("Current streak", cur) if cur else None)
        for tile, run, name in ((self.t_wins, s["win"], "Longest winning streak"),
                                (self.t_losses, s["loss"], "Longest losing streak")):
            tile.set(str(len(run)), f"until {_day(run[-1].end)}" if run else "", (name, run) if run else None)
        wins = [r for r in rows if r.outcome == "win" and r.rated]
        if wins:
            best = max(wins, key=lambda r: r.opp_rating)
            self.t_best.set(str(best.opp_rating), f"{best.opp}, {_day(best.end)}", ("Best win", [best]))
        else:
            self.t_best.set("—")
        self._fill_ratings()

        series = []
        for c in st.CLASSES:
            points = [(r.end, r.rating, f"{c.capitalize()} {r.rating} ({r.rating - r.before:+d})\n"
                                        f"{RESULT_WORD[r.outcome]} against {r.opp} ({r.opp_rating})\n{_day(r.end)}", r)
                      for r in rows if r.tclass == c and r.rated]
            series.append(Series(c.capitalize(), CLASS_COLOR[c], points))
        self.rating_chart.set_data(series, fmt="{:.0f}", empty="No rated games")

        counts, rates = [], []
        months = _months(rows)
        for ym in months:
            g = self._by_month.get(ym) or st.Group(ym)
            w, d, lost = g.wdl
            when = datetime.strptime(ym, "%Y/%m")
            name = f"{month_name(when)} {when.year}"
            payload = (name, g.rows) if g.n else None
            label = str(when.year) if when.month == 1 else month_name(when) if len(months) <= 14 else ""
            tip = f"{name}: {g.n} games\n{w} won, {d} drawn, {lost} lost\n" \
                  f"Win rate {pct(g.win_rate)}, score {pct(g.score)}"
            counts.append(Column(label, [(w, RESULT_COLOR["win"]), (d, RESULT_COLOR["draw"]),
                                         (lost, RESULT_COLOR["loss"])], tip, payload))
            rates.append(Column(label, [(g.win_rate or 0, "blue")], tip, payload, weak=g.n < FEW))
        self.month_chart.set_data(counts, legend=WDL_LEGEND)
        self.month_score.set_data(rates, percent=True)

    @property
    def _by_month(self) -> dict[str, st.Group]:
        key = lambda r: datetime.fromtimestamp(r.end).strftime("%Y/%m")  # noqa: E731
        if getattr(self, "_month_rows", None) is not self.rows:
            self._month_rows = self.rows
            self._month_groups = {g.label: g for g in st.group_by(self.rows, key)}
        return self._month_groups

    def _fill_ratings(self) -> None:
        stats, now = self.profile.get("stats", {}), time.time()
        heads = ["", "Now", "7 days", "30 days", "90 days", "Best", "Games", "Won", "Drawn", "Lost"]
        lines = ["".join(f"<td align='{'right' if h else 'left'}'><span style='color:{hint_color()}'>{h}</span></td>"
                         for h in heads)]
        for c in st.CLASSES:
            info = stats.get(f"chess_{c}")
            if not info:
                continue
            best, rec = info.get("best", {}), info.get("record", {})
            w, d, lost = (rec.get(k, 0) for k in ("win", "draw", "loss"))
            cells = [f"<b>{info.get('last', {}).get('rating', '—')}</b>"]
            for days in (7, 30, 90):
                change = st.rating_change(self.all_rows, c, now - days * DAY)
                colour = RESULT_COLOR["win" if change and change > 0 else "loss" if change else "draw"]
                arrow = "▲ " if change and change > 0 else "▼ " if change else ""
                cells.append("—" if change is None else f"<span style='color:{colour}'>{arrow}</span>{change:+d}")
            cells.append(f"{best['rating']} <span style='color:{hint_color()}'>({_day(best.get('date', 0))})</span>"
                         if "rating" in best else "—")
            cells += [f"{v:,}" for v in (w + d + lost, w, d, lost)]
            lines.append(f"<td>{c.capitalize()}</td>" + "".join(f"<td align='right'>{v}</td>" for v in cells))
        self.ratings.setText("<table cellspacing='0' cellpadding='5' width='100%'>"
                             + "".join(f"<tr>{x}</tr>" for x in lines) + "</table>" if len(lines) > 1
                             else "No ratings from chess.com yet.")
        extra = []
        if "highest" in stats.get("tactics", {}):
            extra.append(f"Highest puzzle rating {stats['tactics']['highest']['rating']}")
        if "score" in stats.get("puzzle_rush", {}).get("best", {}):
            extra.append(f"Best Puzzle Rush {stats['puzzle_rush']['best']['score']}")
        player = self.profile.get("player", {})
        if player.get("league"):
            extra.append(f"{player['league']} league")
        if player.get("joined"):
            extra.append(f"On chess.com since {_day(player['joined'])}")
        self.extra.setText(" · ".join(extra))
        self.extra.setVisible(bool(extra))

    # ================================================================ results
    def _build_results(self, page: QWidget) -> None:
        grid = self._grid(page)
        self.r_colour, self.r_class, self.r_strength, self.r_won, self.r_lost, self.r_drawn = (
            self._rows_chart() for _ in range(6))
        grid.addWidget(Card("By colour", self.r_colour), 0, 0)
        grid.addWidget(Card("By time control", self.r_class), 0, 1)
        grid.addWidget(Card("By opponent's strength", self.r_strength,
                            note="Rating difference before the game. “Expected” is the score the Elo formula predicts "
                                 "from both ratings. The opponent's rating before the game is an estimate: chess.com "
                                 "only gives the one after it."), 1, 0, 1, 2)
        grid.addWidget(Card("How you win", self.r_won), 2, 0)
        grid.addWidget(Card("How you lose", self.r_lost), 2, 1)
        grid.addWidget(Card("How you draw", self.r_drawn), 3, 0)
        grid.setRowStretch(4, 1)

    def _results(self, chart: RowsChart, groups: list[st.Group]) -> None:
        chart.set_data([result_row(g) for g in groups], RESULT_HEADS, WDL_LEGEND)

    def _fill_results(self) -> None:
        rows = self.rows
        self._results(self.r_colour, st.group_by(rows, lambda r: "White" if r.white else "Black", ("White", "Black"))
                      if rows else [])
        groups = st.group_by(rows, lambda r: r.tclass.capitalize(), [c.capitalize() for c in st.CLASSES])
        self._results(self.r_class, [g for g in groups if g.n])
        groups = st.group_by(rows, st.strength, st.STRENGTHS) if rows else []
        self.r_strength.set_data([result_row(g, [pct(g.expected)]) for g in groups],
                                 ["Games", "W / D / L", "Expected", "Score"], WDL_LEGEND)
        for chart, outcome in ((self.r_won, "win"), (self.r_lost, "loss"), (self.r_drawn, "draw")):
            part = [r for r in rows if r.outcome == outcome]
            bars = [BarRow(g.label[:1].upper() + g.label[1:], [(g.n, RESULT_COLOR[outcome])],
                           [str(g.n), pct(100 * g.n / len(part))], "",
                           (f"{RESULT_WORD[outcome]} {g.label}", g.rows))
                    for g in st.group_by(part, lambda r: r.how)]
            chart.set_data(bars, ["Games", "Share"], shares=False)

    # ================================================================ openings
    def _build_openings(self, page: QWidget) -> None:
        grid = self._grid(page)
        self.variations = QCheckBox("Separate variations")
        self.variations.setToolTip("Count for example each Sicilian variation on its own")
        self.variations.toggled.connect(self._fill_openings)
        self.min_games = QSpinBox()
        self.min_games.setRange(1, 100)
        self.min_games.setValue(FEW)
        self.min_games.setPrefix("at least ")
        self.min_games.setSuffix(" games")
        self.min_games.valueChanged.connect(self._fill_openings)
        options = QHBoxLayout()
        options.addWidget(self.variations)
        options.addSpacing(16)
        options.addWidget(QLabel("Best and worst openings:"))
        options.addWidget(self.min_games)
        options.addStretch(1)
        grid.addLayout(options, 0, 0, 1, 2)
        self.o_best, self.o_worst, self.o_white, self.o_black = (self._rows_chart() for _ in range(4))
        grid.addWidget(Card("Best openings", self.o_best), 1, 0)
        grid.addWidget(Card("Worst openings", self.o_worst), 1, 1)
        self.opening_table = make_table(["Opening", "You play", "Games", "Won", "Drawn", "Lost", "Win rate", "Score",
                                         "Accuracy"])
        self.opening_table.sortByColumn(2, Qt.SortOrder.DescendingOrder)
        self.opening_table.setMinimumHeight(340)
        self.opening_table.cellClicked.connect(
            lambda row, _c: self._show_games(self.opening_table.item(row, 0).payload))
        grid.addWidget(Card("All openings", self.opening_table,
                            note="Click an opening to see its games. Accuracy: average of the games you analysed."),
                       2, 0, 1, 2)
        grid.addWidget(Card("Your first move as White", self.o_white), 3, 0)
        grid.addWidget(Card("First move you face as Black", self.o_black), 3, 1)
        grid.setRowStretch(4, 1)

    def _fill_openings(self) -> None:
        variations = self.variations.isChecked()
        groups = st.group_by(self.rows, lambda r: (r.opening if variations else r.family,
                                                   "White" if r.white else "Black"))
        for g in groups:
            g.label = f"{g.label[0]} as {g.label[1]}"
        acc = {r.url: a for r, q in self.analysed if (a := st.accuracy(r, q)) is not None}
        cells, payloads = [], []
        for g in groups:
            w, d, lost = g.wdl
            accs = [acc[r.url] for r in g.rows if r.url in acc]
            mean = sum(accs) / len(accs) if accs else None
            name, _, colour = g.label.rpartition(" as ")
            cells.append([Cell(name), Cell(colour), Cell(str(g.n), g.n, True), Cell(str(w), w, True),
                          Cell(str(d), d, True), Cell(str(lost), lost, True), Cell(pct(g.win_rate), g.win_rate, True),
                          Cell(pct(g.score), g.score, True),
                          Cell(f"{mean:.1f}%" if accs else "—", mean if accs else -1, True)])
            if accs:
                cells[-1][-1].setToolTip(f"{len(accs)} analysed game{'s' if len(accs) > 1 else ''}")
            payloads.append((g.label, g.rows))
        fill_table(self.opening_table, cells, payloads)

        enough = sorted((g for g in groups if g.n >= self.min_games.value() and not g.label.startswith("Unknown ")),
                        key=lambda g: (-g.score, -g.n))
        half = min(5, (len(enough) + 1) // 2)  # no opening in both lists
        none = f"No opening with {self.min_games.value()} games"
        for chart, part in ((self.o_best, enough[:half]), (self.o_worst, enough[half:][::-1][:5])):
            chart.set_data([result_row(g) for g in part], RESULT_HEADS, WDL_LEGEND, empty=none)
        for chart, white in ((self.o_white, True), (self.o_black, False)):
            part = st.group_by([r for r in self.rows if r.white == white], lambda r: f"1. {r.first}")
            self._results(chart, part[:8])

    # ================================================================ time and habits
    def _build_habits(self, page: QWidget) -> None:
        grid = self._grid(page)
        self.h_hour, self.h_day = ColumnChart(), ColumnChart()
        for chart in (self.h_hour, self.h_day):
            chart.clicked.connect(self._show_games)
        grid.addWidget(Card("Score by hour of the day", self.h_hour,
                            note=f"When the game started. Faded: fewer than {FEW} games. Daily games are left out."), 0, 0)
        grid.addWidget(Card("Score by weekday", self.h_day, note="Hover for the number of games."), 0, 1)
        self.h_tilt, self.h_session, self.h_phase, self.h_trouble = (self._rows_chart() for _ in range(4))
        grid.addWidget(Card("After a win or a loss", self.h_tilt,
                            note="The game before it in the same session (a break of over an hour starts a new one)."),
                       1, 0)
        grid.addWidget(Card("By game number in a session", self.h_session), 1, 1)
        grid.addWidget(Card("Average time per move", self.h_phase), 2, 0)
        self.trouble_card = Card("Time trouble", self.h_trouble)
        grid.addWidget(self.trouble_card, 2, 1)
        grid.setRowStretch(3, 1)

    def _fill_habits(self) -> None:
        live = [r for r in self.rows if r.session_no]

        def columns(groups: list[st.Group], title) -> list[Column]:
            out = []
            for g in groups:
                name, (w, d, lost) = title(g.label), g.wdl
                out.append(Column(g.label, [(g.score or 0, "blue")],
                                  f"{name}: {g.n} games\n" + (f"Score {pct(g.score)} ({w} won, {d} drawn, {lost} lost)"
                                                              if g.n else ""),
                                  (name, g.rows) if g.n else None, weak=g.n < FEW))
            return out

        hours = st.group_by(live, lambda r: str(datetime.fromtimestamp(r.start).hour), [str(h) for h in range(24)])
        self.h_hour.set_data(columns(hours, lambda h: f"{h}:00–{h}:59"), percent=True)
        names = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
        days = st.group_by(live, lambda r: names[datetime.fromtimestamp(r.start).weekday()], names)
        self.h_day.set_data(columns(days, lambda d: d), percent=True)

        after = {"": "First of a session", "win": "After a win", "draw": "After a draw", "loss": "After a loss"}
        self._results(self.h_tilt, st.group_by(live, lambda r: after[r.prev], after.values()) if live else [])
        numbers = [f"Game {i}" for i in range(1, 6)] + ["Game 6 or later"]
        groups = st.group_by(live, lambda r: numbers[min(r.session_no, 6) - 1], numbers)
        self._results(self.h_session, [g for g in groups if g.n])

        times = st.phase_times(live)
        bars = [BarRow(name, [(mine or 0, "blue")],
                       [an.format_spent(mine) or "—", an.format_spent(theirs) or "—"])
                for name, (mine, theirs) in zip(st.PHASES, times)] if any(t[0] for t in times) else []
        self.h_phase.set_data(bars, ["You", "Opponents"], shares=False, empty="No clock data")
        clocked = [r for r in live if st.in_trouble(r) is not None]
        groups = st.group_by(clocked, lambda r: "In time trouble" if st.in_trouble(r) else "Enough time",
                             ("In time trouble", "Enough time"))
        self._results(self.h_trouble, groups if clocked else [])
        share = f" It happened in {pct(100 * groups[0].n / len(clocked))} of the games." if clocked else ""
        self.trouble_card.set_note("Your clock went under 10% of the starting time." + share)

    # ================================================================ move quality
    def _build_quality(self, page: QWidget) -> None:
        grid = self._grid(page)
        self.q_note = muted()
        grid.addWidget(self.q_note, 0, 0, 1, 2)
        row, (self.q_acc, self.q_white, self.q_black, self.q_blunders) = self._tiles(
            "Accuracy", "Accuracy as White", "Accuracy as Black", "Blunders per game")
        grid.addLayout(row, 1, 0, 1, 2)
        self.q_trend = LineChart(220)
        self.q_trend.clicked.connect(self._show_games)
        grid.addWidget(Card("Accuracy over time", self.q_trend,
                            note=f"Average of the last {WINDOW} analysed games at each point, game by game."), 2, 0, 1, 2)
        self.q_classes, self.q_phase, self.q_luck, self.q_left, self.q_spent = (self._rows_chart() for _ in range(5))
        self.trend_title = Card("Trends", note=f"Per game, average of the last {WINDOW} analysed games.")
        holder = QWidget()
        self.trend_grid = QGridLayout(holder)
        self.trend_grid.setContentsMargins(0, 0, 0, 0)
        self.small: list[tuple[QLabel, LineChart]] = []
        for i in range(4):
            label, chart = QLabel(), LineChart(110)
            chart.clicked.connect(self._show_games)
            self.small.append((label, chart))
            self.trend_grid.addWidget(label, i // 2 * 2, i % 2)
            self.trend_grid.addWidget(chart, i // 2 * 2 + 1, i % 2)
        self.trend_title.layout().insertWidget(2, holder)
        grid.addWidget(Card("Moves per game", self.q_classes, note="How often you play each kind of move."), 3, 0)
        grid.addWidget(self.trend_title, 3, 1)
        grid.addWidget(Card("Accuracy by phase", self.q_phase,
                            note="Plain average over your moves, so it differs a little from the game accuracy. The "
                                 "middlegame starts when pieces are traded or developed, the endgame when 6 or fewer "
                                 "pieces (without pawns and kings) are left."), 4, 0)
        grid.addWidget(Card("Won and lost positions", self.q_luck,
                            note=f"Games where your win chance was over {st.WINNING:.0f}%, or under {st.LOSING:.0f}%, "
                                 "at some point (about 3.8 pawns). Some games are in both."), 4, 1)
        grid.addWidget(Card("Blunders by time left", self.q_left,
                            note="Part of your moves that were blunders; book and forced moves don't count."), 5, 0)
        grid.addWidget(Card("Blunders by time spent on the move", self.q_spent), 5, 1)
        grid.setRowStretch(6, 1)

    def _fill_quality(self) -> None:
        games = self.analysed
        n = len(games)
        busy = " Still working them out…" if self.quality_loader else ""
        self.q_note.setText(f"{n:,} of the {len(self.rows):,} selected games are analysed; only those count on this "
                            f"tab. Analyse more games (or put them in the queue) to make it more reliable.{busy}")
        scored = [(r, q, a) for r, q in games if (a := st.accuracy(r, q)) is not None]
        for tile, part, name in ((self.q_acc, scored, "Analysed games"),
                                 (self.q_white, [x for x in scored if x[0].white], "Analysed games as White"),
                                 (self.q_black, [x for x in scored if not x[0].white], "Analysed games as Black")):
            tile.set(f"{sum(x[2] for x in part) / len(part):.1f}%" if part else "—", f"{len(part)} games",
                     (name, [x[0] for x in part]) if part else None)
        mean = rolling_points([(r, a) for r, _, a in scored], "Accuracy {:.1f}%")
        self.q_trend.set_data([Series("Accuracy", "blue", mean)], [r.end for r, _, _ in scored], "{:.1f}%",
                              empty="No analysed games")

        # each kind of move: yours per game
        bars = []
        for cls in an.SUMMARY_ROWS:
            hits = [(r, st.count_class(r, q, cls)) for r, q in games]
            total = sum(c for _, c in hits)
            with_it = [r for r, c in hits if c]
            bars.append(BarRow(an.LABEL[cls], [(total / n if n else 0, an.COLOR[cls])],
                               [str(total), f"{total / n:.2f}" if n else "—"],
                               f"{an.LABEL[cls]}: {total} in {n} games; {len(with_it)} games have one",
                               (f"Games with: {an.LABEL[cls]}", with_it) if with_it else None))
        self.q_classes.set_data(bars if n else [], ["Total", "Per game"], shares=False, empty="No analysed games")
        blunders = sum(st.count_class(r, q, an.BLUNDER) for r, q in games)
        self.q_blunders.set(f"{blunders / n:.2f}" if n else "—", f"{blunders} in {n} games")

        shown = [an.BLUNDER, an.MISTAKE, *([an.MISS, an.BRILLIANT] if an.STYLE == "chesscom" else [an.INACCURACY])]
        for i, (label, chart) in enumerate(self.small):
            label.setVisible(i < len(shown))
            chart.setVisible(i < len(shown))
            if i < len(shown):
                cls = shown[i]
                label.setText(f"<span style='color:{an.COLOR[cls]}'>●</span> {an.LABEL[cls]}")
                points = rolling_points([(r, st.count_class(r, q, cls)) for r, q in games],
                                        f"{an.LABEL[cls]}: {{}} in this game")
                chart.set_data([Series(an.LABEL[cls], an.COLOR[cls], points)], [r.end for r, _ in games], "{:.1f}", 0,
                               "No analysed games")

        phases = st.phase_accuracy(games)
        self.q_phase.set_data([BarRow(name, [(a or 0, "blue")], [f"{moves:,}", f"{a:.1f}%" if a is not None else "—"])
                               for name, (a, moves) in zip(st.PHASES, phases)] if n else [],
                              ["Moves", "Accuracy"], shares=False, empty="No analysed games")
        won = st.Group("You were winning", [r for r, q in games if st.had_position(r, q, True)])
        lost = st.Group("You were losing", [r for r, q in games if st.had_position(r, q, False)])
        not_won = st.Group("Won positions you didn't win", [r for r in won.rows if r.outcome != "win"])
        saved = st.Group("Lost positions you saved", [r for r in lost.rows if r.outcome != "loss"])
        rows = [result_row(won), result_row(lost)]
        for g, of in ((not_won, won), (saved, lost)):
            rows.append(result_row(g, label=g.label))
            rows[-1].cells[-1] = f"{pct(100 * g.n / of.n)} of {of.n}" if of.n else "—"
        self.q_luck.set_data(rows if n else [], RESULT_HEADS, WDL_LEGEND, empty="No analysed games")

        for chart, buckets in zip((self.q_left, self.q_spent), st.blunder_rates(games)):
            chart.set_data([BarRow(name, [(100 * b / m if m else 0, an.COLOR[an.BLUNDER])],
                                   [f"{m:,}", str(b), f"{100 * b / m:.1f}%" if m else "—"], weak=m < 30)
                            for name, b, m in buckets] if any(m for _, _, m in buckets) else [],
                           ["Moves", "Blunders", "Rate"], shares=False, empty="No analysed games with clock times")

    # ================================================================ list of games
    def _build_games(self) -> QWidget:
        page = QWidget()
        back = QPushButton("← Stats")
        back.setToolTip("Back to the statistics (Esc)")
        back.clicked.connect(lambda: self.views.setCurrentIndex(0))
        self.games_title = QLabel()
        self.games_title.setStyleSheet("font-weight: 600;")
        self.games_title.setTextFormat(Qt.TextFormat.PlainText)
        top = QHBoxLayout()
        top.addWidget(back)
        top.addWidget(self.games_title, 1)
        self.games_table = make_table(["Opening", "Date", "Time control", "You play", "Rating", "Opponent", "Their rating",
                                       "Result", "Accuracy"])
        self.games_table.sortByColumn(1, Qt.SortOrder.DescendingOrder)
        self.games_table.cellClicked.connect(lambda row, _c: self._open_row(self.games_table.item(row, 0).payload))
        box = QVBoxLayout(page)
        box.setContentsMargins(0, 0, 0, 0)
        box.addLayout(top)
        box.addWidget(self.games_table, 1)
        return page

    def _show_games(self, payload: tuple[str, list[st.GameRow]]) -> None:
        title, rows = payload
        if len(rows) == 1:
            self._open_row(rows[0])
            return
        acc = {r.url: st.accuracy(r, q) for r, q in self.analysed}
        cells = []
        for r in rows:
            a = acc.get(r.url)
            result = Cell(f"{RESULT_WORD[r.outcome]} {r.how}" if r.how != "other" else RESULT_WORD[r.outcome])
            result.setForeground(QColor(RESULT_COLOR[r.outcome]))
            cells.append([Cell(r.opening), Cell(f"{datetime.fromtimestamp(r.end):%Y-%m-%d %H:%M}", r.end),
                          Cell(r.tclass.capitalize() + ("" if r.rated else " (unrated)")),
                          Cell("White" if r.white else "Black"), Cell(str(r.rating), r.rating, True), Cell(r.opp),
                          Cell(str(r.opp_rating), r.opp_rating, True), result,
                          Cell(f"{a:.1f}%" if a is not None else "—", a if a is not None else -1, True)])
        fill_table(self.games_table, cells, rows)
        self.games_table.scrollToTop()
        self.games_title.setText(f"{title}: {len(rows):,} games. Click one to open it.")
        self.views.setCurrentIndex(1)

    def _open_row(self, r: st.GameRow) -> None:
        month = self.db.get_month(self.username, r.ym)
        game = next((g for g in month[0] if g["url"] == r.url), None) if month else None
        if game:
            self.game_chosen.emit(game)

    def _escape(self) -> None:
        if self.views.currentIndex() == 1:
            self.views.setCurrentIndex(0)
        else:
            self.back_requested.emit()


def rolling_points(values: list[tuple[st.GameRow, float]], text: str) -> list[tuple]:
    """Chart points game by game: moving average, tooltip with this game's own value.

    With enough games the line starts at the first full average; one game says little."""
    skip = WINDOW - 1 if len(values) >= 2 * WINDOW else 0
    means = st.rolling([v for _, v in values], WINDOW)
    return [(i, m, f"{text.format(v)}\nAverage {m:.2f}\n{RESULT_WORD[r.outcome]} against {r.opp}, {_day(r.end)}",
             ("", [r])) for i, ((r, v), m) in enumerate(zip(values, means)) if i >= skip]


def _day(t: float) -> str:
    when = datetime.fromtimestamp(t)
    return f"{when.day} {month_name(when)} {when.year}"


def _months(rows: list[st.GameRow]) -> list[str]:
    """Every month from the first game to the last, also those without games."""
    if not rows:
        return []
    a, b = datetime.fromtimestamp(rows[0].end), datetime.fromtimestamp(rows[-1].end)
    return [f"{i // 12:04d}/{i % 12 + 1:02d}" for i in range(a.year * 12 + a.month - 1, b.year * 12 + b.month)]

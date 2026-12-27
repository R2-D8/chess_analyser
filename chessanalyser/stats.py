"""Pure statistics for the stats page: games are boiled down to GameRow, everything else counts those."""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone

from . import analysis as an
from .chesscom import DRAW_HOW, TCN, WIN_HOW, opening_name, result_for

CLASSES = ("bullet", "blitz", "rapid", "daily")  # chess.com's time classes
OUTCOMES = ("win", "draw", "loss")
PHASES = ("Opening", "Middlegame", "Endgame")
SESSION_GAP = 3600  # a break longer than this (seconds) between two games starts a new session
TROUBLE = 0.10  # time trouble: less than this part of the starting time left
WINNING, LOSING = 80.0, 20.0  # win chance (%) that counts as a won / lost position (about 3.8 pawns)


@dataclass(slots=True)
class GameRow:
    url: str
    ym: str  # the month it's stored under
    start: float
    end: float
    tclass: str
    rated: bool
    white: bool  # you had White
    outcome: str  # 'win', 'draw', 'loss'
    how: str  # 'by checkmate', …
    rating: int  # yours, after the game
    opp_rating: int
    opp: str
    opening: str
    family: str
    first: str  # White's first move
    reply: str  # Black's first move
    base: float | None  # starting time in seconds (None: daily)
    clocks: list[float]  # left after each ply ([] = unknown)
    spent: list[float]  # per ply
    phases: tuple[int, int]  # the first ply of the middlegame and of the endgame
    before: int = 0  # your rating before the game
    prev: str = ""  # outcome of the game before it in the same session ('' = first of a session)
    session_no: int = 0  # 1 = first game of a session; 0 = daily game

    @property
    def points(self) -> float:
        return {"win": 1.0, "draw": 0.5, "loss": 0.0}[self.outcome]

    @property
    def opp_before(self) -> int:
        """The API only has ratings after the game: the opponent roughly lost what you won."""
        return self.opp_rating + max(-10, min(10, self.rating - self.before))

    @property
    def expected(self) -> float:
        return 1 / (1 + 10 ** ((self.opp_before - self.before) / 400))

    def phase(self, ply: int) -> int:
        """0, 1 or 2 (see PHASES) for the move that led to this ply (1 = White's first move)."""
        return 2 if ply >= self.phases[1] else 1 if ply >= self.phases[0] else 0

    def mine(self, ply: int) -> bool:
        return (ply % 2 == 1) == self.white

    def clock_before(self, ply: int) -> float | None:
        """Your clock when you started thinking about this move."""
        if not self.clocks or self.base is None:
            return None
        return self.clocks[ply - 3] if ply >= 3 else self.base


# --- reading chess.com's game objects -----------------------------------------------

_START = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR"
NEVER = 10_000


def game_phases(tcn: str) -> tuple[int, int]:
    """First ply of the middlegame and endgame, close to how Lichess divides games.

    Middlegame: 10 or fewer queens, rooks, bishops and knights are left, or a side has fewer than 4
    pieces on its back rank. Endgame: 6 or fewer are left.
    """
    squares: list[str] = [""] * 64  # a1, b1, … h8
    for r, rank in enumerate(_START.split("/")):
        f = 0
        for c in rank:
            if c.isdigit():
                f += int(c)
            else:
                squares[(7 - r) * 8 + f] = c
                f += 1
    middle = NEVER
    for i in range(0, len(tcn) - 1, 2):
        a, b = TCN.index(tcn[i]), TCN.index(tcn[i + 1])
        if a > 63:
            break  # a dropped piece: not normal chess
        piece, promoted = squares[a], ""
        if b > 63:
            promoted = "qnrbkp"[(b - 64) // 3]
            b = a + (8 if piece == "P" else -8) + (b - 64) % 3 - 1
            if piece == "P":
                promoted = promoted.upper()
        if piece in ("P", "p") and (a - b) % 8 and not squares[b]:
            squares[b + (-8 if piece == "P" else 8)] = ""  # en passant
        if piece in ("K", "k") and squares[b] == ("R" if piece == "K" else "r"):
            b = a + (2 if b > a else -2)  # some games have castling as "king takes own rook"
        if piece in ("K", "k") and a % 8 == 4 and abs(a - b) == 2:  # castling: the rook too
            rook, to = (b + 1, b - 1) if b > a else (b - 2, b + 1)
            squares[to], squares[rook] = squares[rook], ""
        squares[a], squares[b] = "", promoted or piece
        ply = i // 2 + 1
        pieces = sum(c != "" and c in "QRBNqrbn" for c in squares)
        if middle == NEVER and (pieces <= 10 or sum(c.isupper() for c in squares[:8]) < 4
                                or sum(c.islower() for c in squares[56:]) < 4):
            middle = ply
        if pieces <= 6:
            return min(middle, ply), ply
    return middle, NEVER


_FAMILY = re.compile(r"^.*?\b(?:Opening|Defense|Game|Gambit|Attack|System|Lopez)\b(?: (?:Declined|Accepted))?")
_CLOCK = re.compile(r"%clk (\d+):(\d+):([\d.]+)")
_HEADER = re.compile(r'^\[(\w+) "([^"]*)"\]', re.M)


def opening_family(name: str) -> str:
    """'Sicilian Defense Closed Variation' -> 'Sicilian Defense'."""
    m = _FAMILY.match(name)
    return m.group(0) if m else name


def make_row(g: dict, username: str, ym: str) -> GameRow | None:
    """None for variants, games without moves and games from a set-up position (practice)."""
    if g.get("rules") != "chess" or "pgn" not in g or g["white"].get("result") == "aborted":
        return None
    if not (g.get("initial_setup") or _START).startswith(_START):
        return None
    colour, outcome = result_for(g, username)
    me, opp = (g["white"], g["black"]) if colour == "white" else (g["black"], g["white"])
    head, _, body = g["pgn"].partition("\n\n")
    moves = re.sub(r"\{[^}]*\}|\d+\.+", " ", body[:200]).split()
    moves = [m for m in moves if m[0].isalpha()]
    if not moves:
        return None
    end = float(g.get("end_time", 0))
    headers = dict(_HEADER.findall(head))
    try:
        start = datetime.strptime(f"{headers['UTCDate']} {headers['UTCTime']}", "%Y.%m.%d %H:%M:%S") \
            .replace(tzinfo=timezone.utc).timestamp()
    except (KeyError, ValueError):
        start = end
    tc = an.parse_time_control(g.get("time_control", ""))
    clocks: list[float] = []
    spent: list[float] = []
    if tc:
        clocks = [int(h) * 3600 + int(m) * 60 + float(s) for h, m, s in _CLOCK.findall(body)]
        for i, left in enumerate(clocks):
            spent.append(max(0.0, (clocks[i - 2] if i >= 2 else tc[0]) - left + tc[1]))
    if outcome == "win":
        how = WIN_HOW.get(opp.get("result", ""), "other")
    elif outcome == "loss":
        how = WIN_HOW.get(me.get("result", ""), "other")
    else:
        how = DRAW_HOW.get(me.get("result", ""), "other")
    name = opening_name(g)
    if not name or name == "Undefined":
        name = "Unknown"
    return GameRow(
        url=g["url"], ym=ym, start=start, end=end, tclass=g.get("time_class", ""), rated=bool(g.get("rated", True)),
        white=colour == "white", outcome=outcome, how=how, rating=int(me.get("rating", 0)),
        opp_rating=int(opp.get("rating", 0)), opp=opp["username"], opening=name, family=opening_family(name),
        first=moves[0], reply=moves[1] if len(moves) > 1 else "", base=tc[0] if tc else None, clocks=clocks,
        spent=spent, phases=game_phases(g.get("tcn", "")))


def link_rows(rows: list[GameRow]) -> list[GameRow]:
    """Sort by date and fill in what depends on the games before: rating before, session."""
    rows = sorted(rows, key=lambda r: r.end)
    rating: dict[str, int] = {}
    last: GameRow | None = None
    for r in rows:
        r.before = rating.get(r.tclass, r.rating) if r.rated else r.rating
        rating[r.tclass] = r.rating
        r.prev, r.session_no = "", 0
        if r.tclass == "daily":
            continue  # played over days: no sessions
        if last is not None and r.start - last.end < SESSION_GAP:
            r.prev, r.session_no = last.outcome, last.session_no + 1
        else:
            r.session_no = 1
        last = r
    return rows


# --- counting results ---------------------------------------------------------------

@dataclass(slots=True)
class Group:
    """Some games under one label."""
    label: str
    rows: list[GameRow] = field(default_factory=list)

    @property
    def n(self) -> int:
        return len(self.rows)

    @property
    def wdl(self) -> tuple[int, int, int]:
        c = Counter(r.outcome for r in self.rows)
        return c["win"], c["draw"], c["loss"]

    @property
    def score(self) -> float | None:
        """Points won in %: a draw is half a point."""
        return 100 * sum(r.points for r in self.rows) / self.n if self.rows else None

    @property
    def win_rate(self) -> float | None:
        return 100 * self.wdl[0] / self.n if self.rows else None

    @property
    def expected(self) -> float | None:
        return 100 * sum(r.expected for r in self.rows) / self.n if self.rows else None


def group_by(rows: list[GameRow], key, order=None) -> list[Group]:
    """Groups by key(row) (None = leave out), in `order` (all its labels) or biggest first."""
    groups = {label: Group(label) for label in order or ()}
    for r in rows:
        k = key(r)
        if k is not None:
            groups.setdefault(k, Group(k)).rows.append(r)
    out = list(groups.values())
    return out if order else sorted(out, key=lambda g: -g.n)


STRENGTHS = ("100+ weaker", "26–99 weaker", "Within 25", "26–99 stronger", "100+ stronger")


def strength(r: GameRow) -> str:
    d = r.opp_before - r.before
    return STRENGTHS[0 if d <= -100 else 1 if d < -25 else 2 if d <= 25 else 3 if d < 100 else 4]


def streaks(rows: list[GameRow]) -> dict[str, list[GameRow]]:
    """'current': the latest run of the same result; 'win' / 'loss': the longest ones."""
    best: dict[str, list[GameRow]] = {"win": [], "loss": [], "draw": []}
    run: list[GameRow] = []
    for r in rows:
        run = [*run, r] if run and run[-1].outcome == r.outcome else [r]
        if len(run) > len(best[r.outcome]):
            best[r.outcome] = run
    return {"current": run, "win": best["win"], "loss": best["loss"]}


def rating_change(rows: list[GameRow], tclass: str, since: float) -> int | None:
    """Rating won or lost in rated games since a moment; None = no rated games in that time."""
    recent = [r for r in rows if r.tclass == tclass and r.rated and r.end >= since]
    return recent[-1].rating - recent[0].before if recent else None


def rolling(values: list[float], window: int) -> list[float]:
    """Mean of each value and the ones before it, up to `window` in total."""
    return [sum(values[max(0, i + 1 - window):i + 1]) / min(i + 1, window) for i in range(len(values))]


# --- clock --------------------------------------------------------------------------

def phase_times(rows: list[GameRow]) -> list[tuple[float | None, float | None]]:
    """Average seconds per move in each phase: (you, your opponents)."""
    total = [[0.0, 0.0] for _ in PHASES]
    count = [[0, 0] for _ in PHASES]
    for r in rows:
        for ply, s in enumerate(r.spent, start=1):
            ph, who = r.phase(ply), 0 if r.mine(ply) else 1
            total[ph][who] += s
            count[ph][who] += 1
    return [tuple(t / n if n else None for t, n in zip(ts, ns)) for ts, ns in zip(total, count)]


def in_trouble(r: GameRow) -> bool | None:
    """Did your clock go below 10% of the starting time? None: no clock data."""
    if not r.clocks or not r.base:
        return None
    return any(left < TROUBLE * r.base for left in r.clocks[0 if r.white else 1::2])


# --- move quality (analysed games) ----------------------------------------------------

def quality_key(thresholds: tuple[float, float, float], done_at: float) -> str:
    """Stored move quality is only valid for these settings and this analysis."""
    return f"1|{an.STYLE}|{','.join(map(str, thresholds))}|{done_at}"


def quality_data(summary: dict) -> dict:
    """What is kept per game from analysis.mainline_summary."""
    return {"acc": [summary["acc_white"], summary["acc_black"]],
            "wins": [None if w is None else round(w, 2) for w in summary["wins"]],
            "cls": summary["classes"]}


def accuracy(r: GameRow, q: dict) -> float | None:
    return q["acc"][0 if r.white else 1]


def count_class(r: GameRow, q: dict, cls: str) -> int:
    return sum(c == cls and r.mine(ply) for ply, c in enumerate(q["cls"]))


def my_win(r: GameRow, win: float) -> float:
    return win if r.white else 100 - win


def phase_accuracy(games: list[tuple[GameRow, dict]]) -> list[tuple[float | None, int]]:
    """Mean accuracy of your moves in each phase, and how many moves that were."""
    total, count = [0.0] * 3, [0] * 3
    for r, q in games:
        wins = q["wins"]
        for ply in range(1, len(wins)):
            if r.mine(ply) and wins[ply - 1] is not None and wins[ply] is not None:
                ph = r.phase(ply)
                total[ph] += an.move_accuracy(my_win(r, wins[ply - 1]), my_win(r, wins[ply]))
                count[ph] += 1
    return [(t / n if n else None, n) for t, n in zip(total, count)]


def had_position(r: GameRow, q: dict, winning: bool) -> bool:
    """Were you clearly winning (or losing) at some point, before the final position?"""
    for w in q["wins"][:-1]:
        if w is not None and (my_win(r, w) >= WINNING if winning else my_win(r, w) <= LOSING):
            return True
    return False


LEFT = (("Over 50% left", 0.5), ("25–50% left", 0.25), ("10–25% left", 0.1), ("Under 10% left", -1.0))
SPENT = (("Under 2 s", 2), ("2–5 s", 5), ("5–15 s", 15), ("15–30 s", 30), ("30 s or more", float("inf")))


def blunder_rates(games: list[tuple[GameRow, dict]]) -> tuple[list[tuple[str, int, int]], list[tuple[str, int, int]]]:
    """(label, blunders, moves) by time left and by time spent. Book and forced moves don't count."""
    left = [[0, 0] for _ in LEFT]
    spent = [[0, 0] for _ in SPENT]
    for r, q in games:
        for ply, cls in enumerate(q["cls"]):
            if ply == 0 or not r.mine(ply) or cls in (an.BOOK, an.FORCED) or ply > len(r.spent) or not r.base:
                continue
            if q["wins"][ply] is None or q["wins"][ply - 1] is None:
                continue
            part = r.clock_before(ply) / r.base
            i = next(i for i, (_, low) in enumerate(LEFT) if part > low)
            j = next(j for j, (_, high) in enumerate(SPENT) if r.spent[ply - 1] < high)
            for bucket in (left[i], spent[j]):
                bucket[0] += cls == an.BLUNDER
                bucket[1] += 1
    return ([(name, *c) for (name, _), c in zip(LEFT, left)],
            [(name, *c) for (name, _), c in zip(SPENT, spent)])

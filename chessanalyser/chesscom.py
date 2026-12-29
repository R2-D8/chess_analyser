"""chess.com public data API (no login needed)."""
from __future__ import annotations

import io
import logging
import re
import time
from datetime import datetime, timezone

import chess.pgn
import requests

PLAYER = "https://api.chess.com/pub/player/{user}"
API = PLAYER + "/games"
HEADERS = {"User-Agent": "chess-analyser-desktop/0.1 (personal game review tool)"}
TIMEOUT = 20
LIVE_CONTROLS = 3  # so many time controls, the last ones played, are checked for games the month's list lacks

log = logging.getLogger(__name__)

# squares a1, b1, … h8, then promotions: the alphabet of the compact move lists ("tcn")
TCN = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!?{~}(^)[_]@#$,./&-*++="
_HEADER = re.compile(r'^\[(\w+) "([^"]*)"\]', re.M)

LOSS_RESULTS = {"checkmated", "timeout", "resigned", "lose", "abandoned", "kingofthehill",
                "threecheck", "bughousepartnerlose"}

# how a game ended, from the loser's result code, or both players' code in a draw
WIN_HOW = {"checkmated": "by checkmate", "resigned": "by resignation", "timeout": "on time",
           "abandoned": "by abandonment"}
DRAW_HOW = {"agreed": "by agreement", "repetition": "by repetition", "stalemate": "by stalemate",
            "insufficient": "by insufficient material", "50move": "by the 50-move rule",
            "timevsinsufficient": "by timeout vs insufficient material"}


def _get(url: str) -> requests.Response:
    """GET from chess.com; every request, its answer and how long it took go to the log."""
    start = time.perf_counter()
    try:
        r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
    except requests.RequestException as e:
        log.warning("GET %s failed after %.1f s: %s", url, time.perf_counter() - start, e)
        raise
    log.log(logging.DEBUG if r.ok else logging.WARNING, "GET %s -> %d (%d bytes, %.1f s)", url, r.status_code,
            len(r.content), time.perf_counter() - start)
    return r


def list_archives(username: str) -> list[str]:
    """Months with games, oldest first, as 'YYYY/MM'. The current month is always there (if there are any), as
    chess.com's list can be days old and so lack a month that just began."""
    r = _get(API.format(user=username.lower()) + "/archives")
    if r.status_code == 404:
        raise ValueError(f"chess.com user '{username}' not found")
    r.raise_for_status()
    out = []
    for url in r.json().get("archives", []):
        m = re.search(r"/(\d{4})/(\d{2})$", url)
        if m:
            out.append(f"{m.group(1)}/{m.group(2)}")
    if out and current_month() not in out:
        out.append(current_month())
    return sorted(out)


def fetch_month(username: str, ym: str) -> list[dict]:
    """The month's games. chess.com can take a day to add a finished game to this list. For a month that can still
    change, missing games are taken from its lists per time control, which are up to date, and then from the
    month's PGN download, which is sometimes ahead of the list."""
    url = f"{API.format(user=username.lower())}/{ym}"
    r = _get(url)
    r.raise_for_status()
    games = r.json().get("games", [])
    if month_is_final(ym, time.time()):
        return games
    games = games + _live_games(username, ym, games)
    try:
        r = _get(url + "/pgn")
        r.raise_for_status()
        missing = _missing_games(r.content.decode("utf-8", "replace"), {g.get("uuid") for g in games})
    except Exception:  # noqa: BLE001
        log.exception("Could not check the PGN download of %s for newer games", ym)  # the list alone will do
        return games
    if missing:
        log.info("%d game(s) of %s are only in the PGN download so far: %s", len(missing), ym,
                 [g["url"] for g in missing])
    return games + missing


def _live_games(username: str, ym: str, games: list[dict]) -> list[dict]:
    """Games of the month that aren't in `games`, from the lists per time control. Such a list holds every game
    ever played at that control (over 1 MB for thousands of games), so only the last ones played are checked."""
    base = API.format(user=username.lower())
    known = {g.get("uuid") for g in games}
    recent = games
    if len(games) < 20:  # the month just began: the controls played before it count too
        try:
            r = _get(f"{base}/{previous_month(ym)}")
            r.raise_for_status()
            recent = games + r.json().get("games", [])
        except Exception:  # noqa: BLE001
            log.exception("Could not get the time controls played before %s", ym)
    controls = []
    for g in sorted(recent, key=lambda g: g.get("end_time", 0), reverse=True):
        control = g.get("time_control", "")
        if g.get("rules") == "chess" and re.fullmatch(r"\d+(\+\d+)?", control) and control not in controls:
            controls.append(control)  # not daily games ('1/86400')
    out = []
    for control in controls[:LIVE_CONTROLS]:
        seconds, _, increment = control.partition("+")
        try:
            r = _get(f"{base}/live/{seconds}/{increment or 0}")
            r.raise_for_status()
            listed = r.json().get("games", [])
        except Exception:  # noqa: BLE001
            log.exception("Could not check the %s games for newer ones", control)  # the other sources will do
            continue
        for g in listed:
            if g.get("rules") != "chess" or "pgn" not in g or _month(g.get("end_time", 0)) != ym:
                continue
            try:
                full = _complete_live(g)
            except (KeyError, ValueError) as e:
                log.warning("Skipping %s from the %s games: %r", g.get("url"), control, e)
                continue
            if full["uuid"] not in known:
                known.add(full["uuid"])
                out.append(full)
    if out:
        log.info("%d game(s) of %s are not in the month's list yet: %s", len(out), ym, [g["url"] for g in out])
    return out


def _complete_live(g: dict) -> dict:
    """A game of a time control's list, with the fields only the month's list has. Marked 'early'."""
    headers = dict(_HEADER.findall(g["pgn"]))
    game = chess.pgn.read_game(io.StringIO(g["pgn"]))
    if game is None or game.errors:
        raise ValueError("unreadable moves")
    return {**g, "uuid": headers["Link"].rsplit("/", 1)[-1], "early": True, "tcn": _tcn(game),
            "initial_setup": headers.get("FEN", "")}


def _missing_games(text: str, known: set[str | None]) -> list[dict]:
    out = []
    for pgn in re.split(r"^(?=\[Event )", text.replace("\r\n", "\n"), flags=re.M):
        headers = dict(_HEADER.findall(pgn))
        if not headers.get("Link") or headers["Link"].rsplit("/", 1)[-1] in known:
            continue
        try:
            game = _game_from_pgn(pgn.strip() + "\n", headers)
        except (KeyError, ValueError) as e:
            log.warning("Skipping %s from the PGN download: %r", headers["Link"], e)
            continue
        if game:
            out.append(game)
    return out


def _game_from_pgn(pgn: str, h: dict[str, str]) -> dict | None:
    """A game object like the API's, marked 'from_pgn'. None for variants and set-up positions, which the PGN
    doesn't tell apart well enough: those wait for the real list."""
    if "Variant" in h or "FEN" in h or h["Result"] not in ("1-0", "0-1", "1/2-1/2"):
        return None
    game = chess.pgn.read_game(io.StringIO(pgn))
    if game is None or game.errors:
        raise ValueError("unreadable moves")
    termination = h.get("Termination", "")
    if h["Result"] == "1/2-1/2":
        code = next((c for c, how in DRAW_HOW.items() if termination.endswith(how.removeprefix("by the "))), "draw")
        results = (code, code)
    else:
        code = "abandoned" if termination.endswith("abandoned") else \
            next((c for c, how in WIN_HOW.items() if termination.endswith(how)), "lose")
        results = ("win", code) if h["Result"] == "1-0" else (code, "win")
    end = datetime.strptime(f"{h['EndDate']} {h['EndTime']}", "%Y.%m.%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return {
        "url": h["Link"], "uuid": h["Link"].rsplit("/", 1)[-1], "pgn": pgn, "from_pgn": True,
        "time_control": h["TimeControl"], "time_class": _time_class(h["TimeControl"]),
        "end_time": int(end.timestamp()), "rules": "chess", "eco": h.get("ECOUrl", ""),
        "rated": True,  # the PGN doesn't say; corrected once the list has the game
        "tcn": _tcn(game),
        "white": {"username": h["White"], "rating": int(h.get("WhiteElo", 0)), "result": results[0]},
        "black": {"username": h["Black"], "rating": int(h.get("BlackElo", 0)), "result": results[1]},
    }


def _time_class(time_control: str) -> str:
    """chess.com's class, from the expected length of a 40-move game."""
    if "/" in time_control:
        return "daily"
    base, _, inc = time_control.partition("+")
    seconds = int(base) + 40 * int(inc or 0)
    return "bullet" if seconds < 180 else "blitz" if seconds < 600 else "rapid"


def _tcn(game: chess.pgn.Game) -> str:
    """The moves in chess.com's compact notation (read by stats.game_phases)."""
    out = []
    for m in game.mainline_moves():
        to = m.to_square
        if m.promotion:
            to = 64 + 3 * "qnrb".index(chess.piece_symbol(m.promotion)) \
                + chess.square_file(to) - chess.square_file(m.from_square) + 1
        out.append(TCN[m.from_square] + TCN[to])
    return "".join(out)


def merge_month(games: list[dict], stored: list[dict]) -> list[dict]:
    """A newly fetched month, given the stored copy. A game first seen in the PGN download has another address
    than in the list. It keeps the first one, as the queue and analysis are stored under it. Games that weren't in
    the month's list yet stay if this fetch doesn't have them (another download failed)."""
    urls = {g["uuid"]: g["url"] for g in stored if g.get("uuid")}
    have = {g.get("uuid") for g in games}
    # the PGN download knows less about a game than the list of its time control
    early = {g["uuid"]: g for g in stored if g.get("early")}
    games = [early.get(g["uuid"], g) if g.get("from_pgn") else g for g in games]
    return [{**g, "url": urls.get(g.get("uuid"), g["url"])} for g in games] \
        + [g for g in stored if (g.get("from_pgn") or g.get("early")) and g["uuid"] not in have]


def fetch_profile(username: str) -> dict:
    """{'player': joined, league, …, 'stats': ratings and records per time class, puzzles}."""
    url = PLAYER.format(user=username.lower())
    out = {}
    for key, address in (("player", url), ("stats", url + "/stats")):
        r = _get(address)
        r.raise_for_status()
        out[key] = r.json()
    return out


def month_is_final(ym: str, fetched_at: float) -> bool:
    """A month's archive can't change once it was fetched a day after the month ended."""
    year, month = map(int, ym.split("/"))
    year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    next_month = datetime(year, month, 1, tzinfo=timezone.utc).timestamp()
    return fetched_at > next_month + 86400


def previous_month(ym: str) -> str:
    year, month = map(int, ym.split("/"))
    year, month = (year - 1, 12) if month == 1 else (year, month - 1)
    return f"{year:04d}/{month:02d}"


def _month(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y/%m")


def current_month() -> str:
    return _month(time.time())


# --- helpers for displaying a game ------------------------------------------

def result_for(game: dict, username: str) -> tuple[str, str]:
    """(colour of the user, 'win'|'loss'|'draw')."""
    me_white = game["white"]["username"].lower() == username.lower()
    me = game["white"] if me_white else game["black"]
    res = me.get("result", "")
    if res == "win":
        outcome = "win"
    elif res in LOSS_RESULTS:
        outcome = "loss"
    else:
        outcome = "draw"
    return ("white" if me_white else "black"), outcome


def ending(game: dict) -> str:
    """How the game finished: 'name won by resignation', 'Draw by stalemate', …"""
    for winner, loser in (("white", "black"), ("black", "white")):
        if game[winner].get("result") == "win":
            how = WIN_HOW.get(game[loser].get("result", ""), "")
            return f"{game[winner]['username']} won {how}".rstrip()
    code = game["white"].get("result", "")
    if code == "aborted":
        return "Game aborted"
    return f"Draw {DRAW_HOW.get(code, '')}".rstrip()


def move_count(game: dict) -> int:
    """Full moves played (White's and Black's move together are one; a last move by White alone counts too)."""
    halfmoves = len(game.get("tcn", "")) // 2  # chess.com's compact move list: two characters per move
    return (halfmoves + 1) // 2


def opening_name(game: dict) -> str:
    url = game.get("eco", "")
    if not url:
        return ""
    slug = url.rstrip("/").rsplit("/", 1)[-1]
    # drop trailing move sequences: 'Alapin-Sicilian-Defense...5.Nf3-e6', 'Italian-Game-4.d3'
    slug = re.split(r"\.\.\.|-\d+\.", slug)[0]
    return slug.replace("-", " ").strip()


def time_label(game: dict) -> str:
    tc = game.get("time_control", "")
    kind = game.get("time_class", "")
    if "/" in tc:  # daily: '1/86400'
        days = int(tc.split("/")[1]) // 86400
        return f"{kind} {days}d"
    if "+" in tc:
        base, inc = tc.split("+")
        return f"{kind} {int(base) // 60}+{inc}" if int(base) >= 60 else f"{kind} {base}s+{inc}"
    if tc.isdigit():
        return f"{kind} {int(tc) // 60}" if int(tc) >= 60 else f"{kind} {tc}s"
    return kind

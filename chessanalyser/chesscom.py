"""chess.com public data API (no login needed)."""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timezone

import requests

PLAYER = "https://api.chess.com/pub/player/{user}"
API = PLAYER + "/games"
HEADERS = {"User-Agent": "chess-analyser-desktop/0.1 (personal game review tool)"}
TIMEOUT = 20

log = logging.getLogger(__name__)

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
    """Months with games, oldest first, as 'YYYY/MM'."""
    r = _get(API.format(user=username.lower()) + "/archives")
    if r.status_code == 404:
        raise ValueError(f"chess.com user '{username}' not found")
    r.raise_for_status()
    out = []
    for url in r.json().get("archives", []):
        m = re.search(r"/(\d{4})/(\d{2})$", url)
        if m:
            out.append(f"{m.group(1)}/{m.group(2)}")
    return sorted(out)


def fetch_month(username: str, ym: str) -> list[dict]:
    r = _get(f"{API.format(user=username.lower())}/{ym}")
    r.raise_for_status()
    return r.json().get("games", [])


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


def current_month() -> str:
    now = datetime.now(timezone.utc)
    return f"{now.year:04d}/{now.month:02d}"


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

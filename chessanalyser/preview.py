"""Game summaries shared by the game list and the analysis screen."""
from __future__ import annotations

import io
from datetime import datetime

import chess.pgn

from . import analysis as an
from .chesscom import opening_name, time_label
from .db import Database
from .theme import hint_color


def player_name(g: dict, side: str) -> str:
    p = g[side]
    return f"{p['username']} ({p.get('rating', '?')})"


def summary_table(g: dict, s: dict) -> str:
    """Accuracy and classification counts per player, as an HTML table."""
    def acc(v):
        return f"{v:.1f}%" if v is not None else "—"

    rows = [f"<tr><td></td><td><b>⚪ {player_name(g, 'white')}</b></td>"
            f"<td><b>⚫ {player_name(g, 'black')}</b></td></tr>",
            f"<tr><td>Accuracy</td><td><b>{acc(s['acc_white'])}</b></td><td><b>{acc(s['acc_black'])}</b></td></tr>"]
    for cls in an.SUMMARY_ROWS:
        w, b = s["counts"][cls]
        rows.append(f"<tr><td><span style='color:{an.COLOR[cls]}'>●</span> {an.LABEL[cls]}</td>"
                    f"<td>{w}</td><td>{b}</td></tr>")
    return f"<table cellspacing='0' cellpadding='3'>{''.join(rows)}</table>"


def game_header(g: dict, game: chess.pgn.Game) -> str:
    when = datetime.fromtimestamp(g.get("end_time", 0)).strftime("%Y-%m-%d %H:%M")
    result = game.headers.get("Result", "")
    term = game.headers.get("Termination", "")
    return (f"<b>{player_name(g, 'white')}</b> vs <b>{player_name(g, 'black')}</b><br>"
            f"{result} · {term}<br>"
            f"<span style='color:{hint_color()}'>{when} · {time_label(g)} · {opening_name(g)}</span>")


def stored_summary(db: Database, g: dict, thresholds: tuple[float, float, float]) -> dict | None:
    """Mainline summary of a game from stored evaluations, or None if nothing is evaluated."""
    game = chess.pgn.read_game(io.StringIO(g["pgn"]))
    if game is None:
        return None
    board = game.board()
    epds = [board.epd()]
    for move in game.mainline_moves():
        board.push(move)
        epds.append(board.epd())
    stored = db.get_evals(epds)
    if not stored:
        return None
    return an.mainline_summary(game, stored.get, thresholds)

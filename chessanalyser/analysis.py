"""Pure analysis maths: win chances, move classification, accuracy, clocks.

Win chance and accuracy follow Lichess (lila: WinPercent, AccuracyPercent, Advice).
Two classification styles:
  - "chesscom": Brilliant, Great, Best, Excellent, Good, Book, Forced, Inaccuracy, Mistake, Miss,
    Blunder, with chess.com-like colours. Chess.com's exact rules are not public; the rules here
    are documented approximations (see classify_full).
  - "lichess": only Inaccuracy / Mistake / Blunder, Lichess colours.
"""
from __future__ import annotations

import math
import statistics
from pathlib import Path

import chess
import chess.pgn

BRILLIANT, GREAT, BEST, EXCELLENT, GOOD = "brilliant", "great", "best", "excellent", "good"
BOOK, FORCED = "book", "forced"
INACCURACY, MISTAKE, MISS, BLUNDER = "inaccuracy", "mistake", "miss", "blunder"
ERRORS = (INACCURACY, MISTAKE, MISS, BLUNDER)

LABEL = {BRILLIANT: "Brilliant", GREAT: "Great", BEST: "Best", EXCELLENT: "Excellent", GOOD: "Good",
         BOOK: "Book", FORCED: "Forced", INACCURACY: "Inaccuracy", MISTAKE: "Mistake", MISS: "Miss",
         BLUNDER: "Blunder"}

# Glyph drawn on the badge ('book' is painted as a small book instead, see badges.py)
_SYMBOLS = {BRILLIANT: "!!", GREAT: "!", BEST: "★", EXCELLENT: "👍", GOOD: "✓", BOOK: "",
            FORCED: "□", INACCURACY: "?!", MISTAKE: "?", MISS: "✗", BLUNDER: "??"}
# Close to chess.com's review colours (picked to match their look; not an official list)
_CHESSCOM_COLORS = {BRILLIANT: "#1baca6", GREAT: "#5c8bb0", BEST: "#81b64c", EXCELLENT: "#96bc4b",
                    GOOD: "#96af8b", BOOK: "#a88865", FORCED: "#96af8b", INACCURACY: "#f7c631",
                    MISTAKE: "#ffa459", MISS: "#ff7769", BLUNDER: "#fa412d"}
_LICHESS_COLORS = {INACCURACY: "#56b4e9", MISTAKE: "#e69f00", BLUNDER: "#df5353"}

STYLES = ("chesscom", "lichess")
STYLE = "chesscom"
SYMBOL: dict[str, str] = {}
COLOR: dict[str, str] = {}
GRAPH_MARKS: set[str] = set()  # classes shown as dots on eval graphs
SUMMARY_ROWS: list[str] = []  # classes counted in the summary table


def apply_style(style: str) -> None:
    """Switch the classification style everywhere (dicts are updated in place)."""
    global STYLE
    STYLE = style if style in STYLES else "chesscom"
    SYMBOL.clear()
    COLOR.clear()
    GRAPH_MARKS.clear()
    SUMMARY_ROWS.clear()
    SYMBOL.update(_SYMBOLS)
    if STYLE == "chesscom":
        COLOR.update(_CHESSCOM_COLORS)
        GRAPH_MARKS.update({MISTAKE, MISS, BLUNDER, GREAT, BRILLIANT})
        SUMMARY_ROWS.extend([BRILLIANT, GREAT, BEST, EXCELLENT, GOOD, BOOK, INACCURACY, MISTAKE, MISS, BLUNDER])
    else:
        SYMBOL.update({INACCURACY: "?!", MISTAKE: "?", BLUNDER: "??"})
        COLOR.update(_LICHESS_COLORS)
        GRAPH_MARKS.update({INACCURACY, MISTAKE, BLUNDER})
        SUMMARY_ROWS.extend([INACCURACY, MISTAKE, BLUNDER])


apply_style("chesscom")

# --- opening book (Lichess chess-openings, CC0): positions reached by named opening lines -------
_BOOK: set[str] | None = None


def in_book(epd: str) -> bool:
    global _BOOK
    if _BOOK is None:
        try:
            _BOOK = set((Path(__file__).parent / "data" / "book.txt").read_text().split("\n"))
        except OSError:
            _BOOK = set()
    return epd in _BOOK


def win_pct_cp(cp: float) -> float:
    """Win chance (0..100) for a centipawn score, from that side's view."""
    cp = max(-1000.0, min(1000.0, cp))
    return 50 + 50 * (2 / (1 + math.exp(-0.00368208 * cp)) - 1)


def line_win_pct(line: dict) -> float:
    """White's win chance for one engine line ({cp, mate} from White's view)."""
    if line.get("mate") is not None:
        return 100.0 if line["mate"] > 0 else 0.0
    return win_pct_cp(line["cp"])


def drawn_by_rule(board: chess.Board) -> bool:
    """Third repetition or 50-move rule: chess.com ends the game there by itself.

    Stored evaluations don't know this (they're per position, without what came before). The board
    needs its move stack for the repetition.
    """
    return board.is_repetition(3) or board.is_fifty_moves()


def game_over(board: chess.Board) -> bool:
    return board.is_game_over() or drawn_by_rule(board)


def result(board: chess.Board) -> str:
    """Result of a finished game."""
    return board.result() if board.is_game_over() else "1/2-1/2"


def terminal_win_pct(board: chess.Board) -> float | None:
    """White's win chance if the game is over in this position, else None."""
    if board.is_checkmate():
        return 0.0 if board.turn == chess.WHITE else 100.0
    if board.is_stalemate() or board.is_insufficient_material() or drawn_by_rule(board):
        return 50.0
    return None


def position_win_pct(board: chess.Board, entry: tuple[int, list[dict]] | None) -> float | None:
    t = terminal_win_pct(board)
    if t is not None:
        return t
    if entry and entry[1]:
        return line_win_pct(entry[1][0])
    return None


def score_text(line: dict) -> str:
    if line.get("mate") is not None:
        m = line["mate"]
        return f"#{m}" if m > 0 else f"#-{-m}"
    cp = line["cp"]
    return f"{cp / 100:+.2f}"


def classify(before_white: float, after_white: float, mover: chess.Color,
             thresholds: tuple[float, float, float]) -> str | None:
    """Classify a move by how much the mover's win chance dropped."""
    if mover == chess.WHITE:
        drop = before_white - after_white
    else:
        drop = after_white - before_white
    inacc, mist, blun = thresholds
    if drop >= blun:
        return BLUNDER
    if drop >= mist:
        return MISTAKE
    if drop >= inacc:
        return INACCURACY
    return None


def move_accuracy(before: float, after: float) -> float:
    """Accuracy of one move (0..100), win chances from the mover's view."""
    if after >= before:
        return 100.0
    raw = 103.1668100711649 * math.exp(-0.04354415386753951 * (before - after)) - 3.166924740191411
    return max(0.0, min(100.0, raw + 1))  # +1 'uncertainty bonus', as Lichess does


def game_accuracy(wins: list[float], white_starts: bool = True) -> tuple[float | None, float | None]:
    """Lichess game accuracy per colour.

    `wins` = White's win chance for every position of the game, start position included.
    Each move's accuracy is weighted by the volatility (std. dev.) of the surrounding positions;
    the result is the mean of the weighted mean and the harmonic mean.
    """
    n_moves = len(wins) - 1
    if n_moves < 1:
        return None, None
    ws = max(2, min(8, n_moves // 10))
    ws_eff = min(ws, len(wins))
    windows = [wins[:ws_eff]] * max(0, ws_eff - 2) + [wins[i:i + ws_eff] for i in range(len(wins) - ws_eff + 1)]
    weights = [max(0.5, min(12.0, statistics.pstdev(w))) for w in windows]

    per_colour: dict[bool, list[tuple[float, float]]] = {True: [], False: []}
    for i in range(n_moves):
        white_moved = (i % 2 == 0) == white_starts
        prev, nxt = wins[i], wins[i + 1]
        if white_moved:
            acc = move_accuracy(prev, nxt)
        else:
            acc = move_accuracy(100 - prev, 100 - nxt)
        per_colour[white_moved].append((acc, weights[min(i, len(weights) - 1)]))

    def combine(items: list[tuple[float, float]]) -> float | None:
        if not items:
            return None
        weighted = sum(a * w for a, w in items) / sum(w for _, w in items)
        harmonic = len(items) / sum(1 / max(a, 1.0) for a, _ in items)
        return (weighted + harmonic) / 2

    return combine(per_colour[True]), combine(per_colour[False])


# --- clocks -------------------------------------------------------------------

def parse_time_control(tc: str) -> tuple[float, float] | None:
    """'180+2' -> (180, 2); '600' -> (600, 0); daily or unknown -> None."""
    if not tc or "/" in tc or tc == "-":
        return None
    try:
        if "+" in tc:
            base, inc = tc.split("+")
            return float(base), float(inc)
        return float(tc), 0.0
    except ValueError:
        return None


def clock_data(game: chess.pgn.Game) -> tuple[list[float | None], list[float | None]]:
    """For each mainline ply (index 1..n): clock left after the move, and time spent on it.

    Index 0 is the start position (clock = base time, spent = None).
    """
    tc = parse_time_control(game.headers.get("TimeControl", ""))
    clocks: list[float | None] = [tc[0] if tc else None]
    spent: list[float | None] = [None]
    last = {chess.WHITE: tc[0] if tc else None, chess.BLACK: tc[0] if tc else None}
    inc = tc[1] if tc else 0.0
    node = game
    mover = game.board().turn  # flipped each move: node.board() replays the game every time
    while node.variations:
        if node is not game:
            mover = not mover
        node = node.variations[0]
        clk = node.clock()
        clocks.append(clk)
        if clk is not None and last[mover] is not None:
            spent.append(max(0.0, last[mover] - clk + inc))
        else:
            spent.append(None)
        if clk is not None:
            last[mover] = clk
    return clocks, spent


def format_clock(seconds: float | None) -> str:
    if seconds is None:
        return ""
    seconds = max(0.0, seconds)
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    if seconds < 20:
        return f"{m}:{s:02d}.{int((seconds % 1) * 10)}"
    return f"{m}:{s:02d}"


def classify_move(parent_board: chess.Board, move: chess.Move, before: float | None, after: float | None,
                  parent_entry: tuple[int, list[dict]] | None,
                  thresholds: tuple[float, float, float], drawn: bool = False) -> str | None:
    """Classification of `move` played in `parent_board`, or None (unknown/fine/engine's best)."""
    if before is None or after is None:
        return None
    if not drawn and parent_entry and parent_entry[1] and parent_entry[1][0]["move"] == move.uci():
        return None  # the engine's best move is never a mistake (unless it repeats into a draw)
    return classify(before, after, parent_board.turn, thresholds)


VALUES = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9, chess.KING: 0}


def _balance(board: chess.Board, color: chess.Color) -> int:
    total = 0
    for piece in board.piece_map().values():
        total += VALUES[piece.piece_type] * (1 if piece.color == color else -1)
    return total


# The engine's line must show the material still given up after this many of the opponent's moves: a
# trade where it comes back a few moves later (15. Qe3 Nxg2 16. Qxg5 Bxg5 17. Rhg1 ... Rxg5) is no sacrifice.
SACRIFICE_REPLIES = 4


def is_sacrifice(parent_board: chess.Board, move: chess.Move, after_entry) -> bool:
    """Does the move give up material (at least 2 pawns' worth)?

    Either the moved piece is left en prise (something cheaper can take it, or it's undefended), or
    the engine's main line after the move shows the mover still down material after each of the
    opponent's next SACRIFICE_REPLIES moves (or until the line ends).
    """
    mover = parent_board.turn
    board = parent_board.copy(stack=False)
    captured = board.piece_at(move.to_square)
    captured_val = VALUES[captured.piece_type] if captured else 0
    base = _balance(board, mover)
    board.push(move)
    piece = board.piece_at(move.to_square)
    if piece is not None and VALUES[piece.piece_type] >= 3:
        # legal captures only: a pinned piece attacks the square but can't take
        captures = [m for m in board.legal_moves if m.to_square == move.to_square]
        attackers = {m.from_square for m in captures}
        if attackers:
            cheapest = min(VALUES[board.piece_at(sq).piece_type] or 100 for sq in attackers)
            # defended = every capture can be taken back. Played out rather than looked at, so a defender
            # behind the capturing piece counts (rooks doubled on a file or rank, queen behind a bishop)
            defended = all(_can_take_back(board, m) for m in captures)
            if VALUES[piece.piece_type] - captured_val >= 2 and (cheapest < VALUES[piece.piece_type] or not defended):
                return True
    if after_entry and after_entry[1]:
        b = board.copy(stack=False)
        levels = []
        for i, uci in enumerate(after_entry[1][0]["pv"][:2 * SACRIFICE_REPLIES - 1]):
            mv = chess.Move.from_uci(uci)
            if mv not in b.legal_moves:
                break
            b.push(mv)
            if i % 2 == 0:  # after each of the opponent's moves
                levels.append(_balance(b, mover) - base)
        if levels and max(levels) <= -2:
            return True
    return False


def _can_take_back(board: chess.Board, capture: chess.Move) -> bool:
    """After `capture`, can the side that was captured take back on that square?"""
    b = board.copy(stack=False)
    b.push(capture)
    return any(m.to_square == capture.to_square for m in b.legal_moves)


def _gives_mate(board: chess.Board, move: chess.Move) -> bool:
    b = board.copy(stack=False)
    b.push(move)
    return b.is_checkmate()


def _mover_pct(white_pct: float, mover: chess.Color) -> float:
    return white_pct if mover == chess.WHITE else 100 - white_pct


def classify_full(parent_board: chess.Board, move: chess.Move, before: float | None, after: float | None,
                  parent_entry, after_entry, prev_move: chess.Move | None, prev_cls: str | None,
                  book: bool, thresholds: tuple[float, float, float], drawn: bool = False) -> str | None:
    """Classify a move in the current style. before/after: White's win chance around the move.

    drawn: the move ended the game by repetition or the 50-move rule. The engine's lines don't know
    that, so its top move can then be a mistake (a win given away), and any move that saves a worse
    position is Best.

    Chess.com-style rules (approximations; chess.com's are not public):
      Forced     only one legal move
      Book       position still in the opening book (and every move before it was book)
      Blunder / Mistake / Inaccuracy   win-chance drop over the thresholds (Settings)
      Miss       a mistake/blunder right after the opponent's mistake/blunder, while you are still
                 at least equal afterwards: you missed the punishment rather than lost the game
      Best       the engine's top move;  Excellent: drop under 2 points;  Good: under the inaccuracy line
      Great      best move, and every other move would have been at least a blunder (2nd-best is
                 worse by the blunder threshold); not a plain recapture, not checkmate itself,
                 not when you were already completely winning (97%+)
      Brilliant  best/excellent move that sacrifices material, keeps you at least equal, and you
                 weren't already completely winning
    """
    if STYLE != "chesscom":
        return classify_move(parent_board, move, before, after, parent_entry, thresholds, drawn)
    if parent_board.legal_moves.count() == 1:
        return FORCED
    if book:
        return BOOK
    if before is None or after is None:
        return None
    inacc, mist, blun = thresholds
    mover = parent_board.turn
    mb, ma = _mover_pct(before, mover), _mover_pct(after, mover)
    loss = mb - ma
    best_uci = parent_entry[1][0]["move"] if parent_entry and parent_entry[1] else None
    if (drawn or move.uci() != best_uci) and loss >= inacc:
        cls = BLUNDER if loss >= blun else MISTAKE if loss >= mist else INACCURACY
        if cls in (MISTAKE, BLUNDER) and prev_cls in (MISTAKE, BLUNDER) and ma >= 50:
            return MISS
        return cls
    if move.uci() == best_uci or (drawn and loss <= 0):
        base = BEST
    elif loss <= 2:
        base = EXCELLENT
    else:
        base = GOOD
    if drawn:
        return base
    if base in (BEST, EXCELLENT) and ma >= 50 and mb <= 90 and is_sacrifice(parent_board, move, after_entry):
        return BRILLIANT
    if base == BEST and parent_entry and len(parent_entry[1]) >= 2 and mb < 97:
        second = _mover_pct(line_win_pct(parent_entry[1][1]), mover)
        recapture = prev_move is not None and parent_board.is_capture(move) \
            and move.to_square == prev_move.to_square
        if mb - second >= blun and not recapture and not _gives_mate(parent_board, move):
            return GREAT
    return base


def needs_alt_line(parent_board: chess.Board, move: chess.Move, parent_entry, book: bool) -> bool:
    """Chess.com style: is the 2nd-best move needed (to tell Great from Best) and not stored yet?"""
    if STYLE != "chesscom" or book or not parent_entry or not parent_entry[1]:
        return False
    if parent_board.legal_moves.count() < 2:
        return False
    return len(parent_entry[1]) < 2 and parent_entry[1][0]["move"] == move.uci()


def format_spent(seconds: float | None) -> str:
    if seconds is None:
        return ""
    if seconds < 10:
        return f"{seconds:.1f}s"
    if seconds < 60:
        return f"{seconds:.0f}s"
    m, s = divmod(int(round(seconds)), 60)
    return f"{m}:{s:02d}"


def mainline_summary(game: chess.pgn.Game, entry_for, thresholds: tuple[float, float, float]) -> dict:
    """Everything needed to summarise a game's mainline from stored evaluations.

    entry_for(epd) -> (depth, lines) | None.
    Returns wins, scores, labels, classes per ply, marks {ply: class}, accuracy per colour, counts per class
    ([white, black]) and how many positions are evaluated.
    """
    # One board walks the game: copying it with its move stack at every ply is quadratic, which froze the
    # window on long games. What needs the stack (repetitions) is worked out during the walk; the copies
    # kept for the rest are stackless.
    board = game.board()
    boards, moves, entries, wins, scores, drawn = [], [], [], [], [], []

    def note() -> None:
        boards.append(board.copy(stack=False))
        entry = entry_for(board.epd())
        entries.append(entry)
        wins.append(position_win_pct(board, entry))
        if game_over(board):
            scores.append(result(board))
        else:
            scores.append(score_text(entry[1][0]) if entry and entry[1] else "")
        drawn.append(drawn_by_rule(board))

    note()
    for node in game.mainline():
        moves.append(node.move)
        board.push(node.move)
        note()
    labels = ["Start"]
    marks: dict[int, str] = {}
    classes: list[str | None] = [None]
    counts = {c: [0, 0] for c in LABEL}
    book = True
    for ply, move in enumerate(moves, start=1):
        before_board = boards[ply - 1]
        num = f"{before_board.fullmove_number}." if before_board.turn == chess.WHITE \
            else f"{before_board.fullmove_number}..."
        labels.append(f"{num} {before_board.san(move)}")
        book = book and in_book(boards[ply].epd())
        cls = classify_full(before_board, move, wins[ply - 1], wins[ply], entries[ply - 1], entries[ply],
                            moves[ply - 2] if ply >= 2 else None, classes[-1], book, thresholds,
                            drawn[ply])
        classes.append(cls)
        if cls:
            counts[cls][0 if before_board.turn == chess.WHITE else 1] += 1
            if cls in GRAPH_MARKS:
                marks[ply] = cls
    acc_w = acc_b = None
    if all(w is not None for w in wins):
        acc_w, acc_b = game_accuracy(wins, boards[0].turn == chess.WHITE)
    return {
        "wins": wins, "scores": scores, "labels": labels, "marks": marks, "classes": classes,
        "acc_white": acc_w, "acc_black": acc_b, "counts": counts,
        "evaluated": sum(w is not None for w in wins), "positions": len(wins),
    }

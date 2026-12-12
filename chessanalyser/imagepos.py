"""Recognise a chess position in a screenshot of a digital board (cropped, or a whole window).

No neural network:
1. Board: find 9 evenly spaced edge lines in both directions (the square borders), then check the
   cells really alternate light/dark.
2. Pieces: in each square, everything that differs from the square's own background (which may be a
   last-move highlight) and is enclosed by the piece outline is the piece's silhouette.
3. Identical pieces in a screenshot look the same, so pieces are grouped first; each group is
   labelled by comparing its silhouette with reference piece sets (data/pieces, from Lichess) and
   with pieces learned from your corrections, then chess rules settle doubtful cases.
4. Orientation from where the pawns/pieces stand; side to move from the last-move highlight.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

import chess
import numpy as np
from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtSvg import QSvgRenderer

from .config import DB_FILE

N = 48  # cell resolution for analysis
F = 24  # feature resolution
PIECES_DIR = Path(__file__).parent / "data" / "pieces"
LEARNED_FILE = DB_FILE.parent / "learned_pieces.json"
TYPES = [chess.KING, chess.QUEEN, chess.ROOK, chess.BISHOP, chess.KNIGHT, chess.PAWN]


class NotFound(Exception):
    pass


@dataclass
class Recognition:
    board: chess.Board
    flipped: bool  # board shown from Black's side in the image
    features: dict[int, list[float]] = field(default_factory=dict)  # square -> appearance (for learning)
    notes: list[str] = field(default_factory=list)


# ====================================================================== image helpers
def qimage_to_array(image: QImage) -> np.ndarray:
    img = image.convertToFormat(QImage.Format.Format_RGB888)
    w, h, bpl = img.width(), img.height(), img.bytesPerLine()
    buf = np.frombuffer(img.constBits(), np.uint8, count=bpl * h).reshape(h, bpl)
    return buf[:, : w * 3].reshape(h, w, 3).astype(np.float32)


def _resample(a: np.ndarray, n: int) -> np.ndarray:
    ys = ((np.arange(n) + 0.5) * a.shape[0] / n).astype(int)
    xs = ((np.arange(n) + 0.5) * a.shape[1] / n).astype(int)
    return a[ys][:, xs]


def _fill_outside(passable: np.ndarray) -> np.ndarray:
    """Pixels reachable from the border through `passable` pixels (a flood fill)."""
    reach = np.zeros_like(passable)
    reach[0, :], reach[-1, :], reach[:, 0], reach[:, -1] = \
        passable[0, :], passable[-1, :], passable[:, 0], passable[:, -1]
    while True:
        grown = reach.copy()
        grown[1:, :] |= reach[:-1, :]
        grown[:-1, :] |= reach[1:, :]
        grown[:, 1:] |= reach[:, :-1]
        grown[:, :-1] |= reach[:, 1:]
        grown &= passable
        if np.array_equal(grown, reach):
            return reach
        reach = grown


def _main_blob(sil: np.ndarray) -> np.ndarray:
    """The connected part of the silhouette at (or nearest to) the centre: drops stray marks such as
    coordinate letters drawn in the square's corner."""
    ys, xs = np.nonzero(sil)
    if len(ys) == 0:
        return sil
    i = int(np.argmin((ys - sil.shape[0] / 2) ** 2 + (xs - sil.shape[1] / 2) ** 2))
    n = sil.shape[0]
    if not (0.3 * n <= ys[i] <= 0.7 * n and 0.3 * n <= xs[i] <= 0.7 * n):
        return np.zeros_like(sil)  # nothing reaches the middle: no piece (e.g. only a coordinate label)
    reach = np.zeros_like(sil)
    reach[ys[i], xs[i]] = True
    while True:
        grown = reach.copy()
        grown[1:, :] |= reach[:-1, :]
        grown[:-1, :] |= reach[1:, :]
        grown[:, 1:] |= reach[:, :-1]
        grown[:, :-1] |= reach[:, 1:]
        grown &= sil
        if np.array_equal(grown, reach):
            return reach
        reach = grown


def _shape_feature(sil: np.ndarray) -> np.ndarray | None:
    """Silhouette cropped to its bounding box at F×F, plus its height and width (fraction of square)."""
    ys, xs = np.nonzero(sil)
    if len(ys) == 0:
        return None
    crop = sil[ys.min(): ys.max() + 1, xs.min(): xs.max() + 1]
    size = np.array([(ys.max() - ys.min() + 1) / sil.shape[0], (xs.max() - xs.min() + 1) / sil.shape[1]])
    return np.concatenate([_resample(crop.astype(np.float32), F).ravel(), size])


def _look_distance(a: np.ndarray, b: np.ndarray) -> float:
    """Difference of two appearance features relative to the pieces' area (0 = identical)."""
    return float(np.abs(a - b).sum() / max(np.maximum(a, b).sum(), 1e-6))


def _normalise_sizes(feats: list[np.ndarray]) -> None:
    """Heights/widths relative to the tallest piece (the king, usually): every set and every
    screenshot scales its pieces differently, but their proportions to each other are similar."""
    if feats:
        tallest = max(f[-2] for f in feats)
        for f in feats:
            f[-2:] /= tallest


def _shape_distance(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.abs(a[:-2] - b[:-2]).mean() + 0.5 * np.abs(a[-2:] - b[-2:]).sum())


# ====================================================================== reference shapes
_templates: list[tuple[int, np.ndarray]] | None = None  # (piece type, shape feature)


def _render_svg(path: Path) -> np.ndarray:
    img = QImage(N, N, QImage.Format.Format_ARGB32)
    img.fill(Qt.GlobalColor.transparent)
    p = QPainter(img)
    QSvgRenderer(QByteArray(path.read_bytes())).render(p, QRectF(0, 0, N, N))
    p.end()
    bpl = img.bytesPerLine()
    buf = np.frombuffer(img.constBits(), np.uint8, count=bpl * N).reshape(N, bpl)[:, : N * 4].reshape(N, N, 4)
    return buf[:, :, 3] > 128  # alpha (ARGB32 is BGRA in memory on little-endian)


def templates() -> list[tuple[int, np.ndarray]]:
    global _templates
    if _templates is None:
        out = []
        for set_dir in sorted(p for p in PIECES_DIR.iterdir() if p.is_dir()):
            feats = []
            for color in "wb":
                for pt in TYPES:
                    f = set_dir / f"{color}{chess.piece_symbol(pt).upper()}.svg"
                    if not f.exists():
                        continue
                    alpha = _render_svg(f)
                    feat = _shape_feature(_main_blob(~_fill_outside(~alpha)))
                    if feat is not None:
                        feats.append((pt, feat))
            _normalise_sizes([f for _pt, f in feats])
            out.extend(feats)
        _templates = out
    return _templates


# ====================================================================== learned pieces
def load_learned() -> list[tuple[str, np.ndarray]]:
    try:
        data = json.loads(LEARNED_FILE.read_text())
        return [(d["piece"], np.array(d["f"], np.float32)) for d in data]
    except (OSError, ValueError, KeyError):
        return []


def learn(features: dict[int, list[float]], board: chess.Board) -> int:
    """Remember the appearance of the pieces on `board` (the corrected position). Returns how many."""
    learned = load_learned()
    added = 0
    for square, feat in features.items():
        piece = board.piece_at(square)
        if piece is None:
            continue
        f = np.array(feat, np.float32)
        near = [(_look_distance(f, g), sym) for sym, g in learned]
        if near and min(near)[0] < 0.04 and min(near)[1] == piece.symbol():
            continue  # already known
        learned.append((piece.symbol(), f))
        added += 1
    learned = learned[-600:]
    LEARNED_FILE.parent.mkdir(parents=True, exist_ok=True)
    LEARNED_FILE.write_text(json.dumps([{"piece": s, "f": [round(float(x), 3) for x in f]} for s, f in learned]))
    return added


# ====================================================================== board detection
def _profile(gray: np.ndarray, axis: int) -> np.ndarray:
    """Edge strength per boundary position along x (axis=1) or y (axis=0); index i = before pixel i."""
    d = np.abs(np.diff(gray, axis=axis)) > 10
    prof = d.sum(axis=1 - axis).astype(np.float32)
    out = np.zeros(gray.shape[axis] + 1, np.float32)
    out[1:-1] = prof
    out[0] = out[-1] = prof.max() if prof.size else 0  # the image border may be the board's edge
    return out


def _grid_candidates(prof: np.ndarray, top: int = 40) -> list[tuple[float, float, float]]:
    """(score, start, step) for 9 evenly spaced strong lines."""
    n = len(prof)
    smooth = np.maximum(prof, np.maximum(np.roll(prof, 1), np.roll(prof, -1)))
    thresh = max(np.percentile(prof, 90), 0.15 * prof.max())
    peaks = [i for i in range(n) if prof[i] >= thresh and prof[i] == smooth[i]]
    if len(peaks) > 150:
        peaks = sorted(sorted(peaks, key=lambda i: -prof[i])[:150])
    found = {}
    for i, a in enumerate(peaks):
        for b in peaks[i + 1:]:
            # a and b are the board's edges (8 squares apart), or lines inside it when a screenshot cuts
            # off part of the outer squares (then the grid runs a little past the image edge)
            for span in (8, 7):
                step = (b - a) / span
                if step < 10:
                    continue
                for shift in range(0, 9 - span):
                    start = a - shift * step
                    if start < -0.3 * step or start + 8 * step > n - 1 + 0.3 * step:
                        continue
                    lines = [start + k * step for k in range(1, 8)]
                    inner = [smooth[int(round(x))] for x in lines if 0 <= round(x) < n]
                    if len(inner) < 7 or min(inner) < 0.3 * max(inner):
                        continue
                    key = (round(start), round(step, 1))
                    score = sum(inner) / step  # per pixel of board length: fair to all sizes
                    if score > found.get(key, (0,))[0]:
                        found[key] = (score, start, step)
    return sorted(found.values(), reverse=True)[:top]


def _crop(arr: np.ndarray, y1: float, y2: float, x1: float, x2: float) -> np.ndarray:
    """Part of the image, clamped to it (the board may run slightly past a cropped screenshot)."""
    h, w = arr.shape[:2]
    return arr[max(0, int(y1)): max(0, min(h, int(y2))), max(0, int(x1)): max(0, min(w, int(x2)))]


def _square_bg(arr: np.ndarray, x0: float, y0: float, s: tuple[float, float]) -> np.ndarray:
    """Background colour of each of the 64 cells (median of small patches near the corners).
    s = square width and height (a cropped screenshot is rarely exactly square)."""
    sx, sy = s
    out = np.zeros((8, 8, 3), np.float32)
    for r in range(8):
        for c in range(8):
            ya, xa = y0 + r * sy, x0 + c * sx
            lx, hx = int(sx * 0.06), max(int(sx * 0.16), int(sx * 0.06) + 1)
            ly, hy = int(sy * 0.06), max(int(sy * 0.16), int(sy * 0.06) + 1)
            patches = [_crop(arr, ya + dy0, ya + dy1, xa + dx0, xa + dx1).reshape(-1, 3)
                       for dy0, dy1 in ((ly, hy), (int(sy) - hy, int(sy) - ly))
                       for dx0, dx1 in ((lx, hx), (int(sx) - hx, int(sx) - lx))]
            patches = [q for q in patches if len(q)] or \
                [_crop(arr, ya, ya + sy, xa, xa + sx).reshape(-1, 3)]
            out[r, c] = np.median(np.concatenate(patches), axis=0)
    return out


def _checker_score(bg: np.ndarray) -> float:
    parity = (np.add.outer(np.arange(8), np.arange(8)) % 2).astype(bool)
    a, b = bg[~parity], bg[parity]
    ma, mb = np.median(a, axis=0), np.median(b, axis=0)
    gap = float(np.linalg.norm(ma - mb))
    if gap < 15:
        return 0.0
    # cells close to their own group's colour (highlights and noise are the exceptions); every row
    # and column must look like the board, so a grid shifted by a square (one column off the board) fails
    own = np.where(parity[..., None], mb, ma)
    ok = np.linalg.norm(bg - own, axis=2) < gap / 2  # textured boards (marble, wood) vary a lot
    return float(min(ok.mean(axis=0).min(), ok.mean(axis=1).min()))


def find_board(arr: np.ndarray) -> tuple[float, float, tuple[float, float]]:
    """Top-left corner and square size (width, height) of the board."""
    gray = arr.mean(axis=2)
    xs, ys = _grid_candidates(_profile(gray, 1)), _grid_candidates(_profile(gray, 0))
    best = None
    for sx, x0, stepx in xs:
        for sy, y0, stepy in ys:
            if abs(stepx - stepy) > max(1.5, 0.03 * stepx):
                continue
            s = (stepx, stepy)
            if x0 + 8 * stepx > arr.shape[1] + 0.3 * stepx or y0 + 8 * stepy > arr.shape[0] + 0.3 * stepy:
                continue
            score = _checker_score(_square_bg(arr, x0, y0, s))
            if score < 0.6:
                continue
            key = (score > 0.8, stepx, score)  # prefer clear checkerboards, then the biggest one
            if best is None or key > best[0]:
                best = (key, (x0, y0, s))
    if best is None:
        raise NotFound("No chessboard found in the image.")
    return best[1]


# ====================================================================== pieces
def _cells(arr: np.ndarray, x0: float, y0: float, s: float):
    for r in range(8):
        for c in range(8):
            cell = _crop(arr, round(y0 + r * s[1]), round(y0 + (r + 1) * s[1]),
                         round(x0 + c * s[0]), round(x0 + (c + 1) * s[0]))
            yield r, c, _resample(cell, N)


def _bg_threshold(cell: np.ndarray, bg: np.ndarray) -> float:
    """How far a pixel's colour must be from the square's colour to count as 'not background':
    higher on textured squares (marble, wood), measured on the square's border."""
    k = max(2, N // 12)
    mid = slice(N // 3, N - N // 3)  # middle of each edge: corners may hold coordinate labels
    edges = [cell[:k, mid], cell[-k:, mid], cell[mid, :k], cell[mid, -k:]]
    # texture level per edge; a piece may touch an edge or two (pawn bases, knights), so use the
    # second-busiest edge, and never let texture hide a piece completely
    spread = sorted(float(np.percentile(np.linalg.norm(e.reshape(-1, 3) - bg, axis=1), 85)) for e in edges)
    return float(min(80.0, max(32.0, 1.3 * spread[2])))


def _overlay(cell: np.ndarray) -> np.ndarray:
    """Strongly coloured pixels: arrows, markers and badges drawn over the board (pieces are almost
    always neutral greys, white and black)."""
    mx, mn = cell.max(axis=2), cell.min(axis=2)
    return (mx - mn) > np.maximum(0.45 * mx, 60)


def _analyse_cell(cell: np.ndarray, bg: np.ndarray):
    """Silhouette, shape feature, appearance feature and median brightness of the piece (or None)."""
    dist = np.linalg.norm(cell - bg, axis=2)
    passable = dist < _bg_threshold(cell, bg)
    bg_sat = float(bg.max() - bg.min())
    if bg_sat > 40:  # a coloured square (blue, green, brown): neutral grey pixels belong to a piece
        passable &= (cell.max(axis=2) - cell.min(axis=2)) > 0.4 * bg_sat
    sil = ~_fill_outside(passable | _overlay(cell))
    k = int(N * 0.12)  # coordinates are drawn in square corners on some sites: ignore the corners
    for ys, xs in ((slice(0, k), slice(0, k)), (slice(0, k), slice(N - k, N)),
                   (slice(N - k, N), slice(0, k)), (slice(N - k, N), slice(N - k, N))):
        sil[ys, xs] = False
    sil = _main_blob(sil)
    if sil.mean() < 0.09:  # real pieces cover more; smaller marks are texture or dust
        return None
    lum = cell.mean(axis=2) / 255
    shape = _shape_feature(sil)
    appearance = np.concatenate([_resample(sil.astype(np.float32), F).ravel(),
                                 _resample(np.where(sil, lum, 0), F).ravel()])
    # white pieces are mostly bright fill; black ones mostly dark (outlines and details aside)
    return shape, appearance, float((lum[sil] > 0.6).mean())


def _corner_ink(arr: np.ndarray, x0: float, y0: float, s: tuple[float, float], r: int, c: int,
                corner: str) -> float:
    """Sharp edges in one corner of a square, at full resolution: printed coordinate labels have crisp
    edges, while board textures (marble, wood) change softly."""
    sx, sy = s
    k = 0.24
    ya = y0 + r * sy + (0.02 * sy if corner[0] == "t" else (1 - k) * sy)
    xa = x0 + c * sx + (0.02 * sx if corner[1] == "l" else (1 - k) * sx)
    box = _crop(arr, ya, ya + (k - 0.02) * sy, xa, xa + (k - 0.02) * sx).mean(axis=2)
    if box.shape[0] < 4 or box.shape[1] < 4:
        return 0.0
    grad = np.abs(np.diff(box, axis=0))[:, :-1] + np.abs(np.diff(box, axis=1))[:-1, :]
    return float((grad > 60).mean())


_digits: list[np.ndarray] | None = None  # "1".."8" as label shapes


def _label_shape(mask: np.ndarray) -> np.ndarray | None:
    """Largest connected blob of a label mask, cropped and scaled to 12×16."""
    h, w = mask.shape
    seen = np.zeros_like(mask)
    best: list[tuple[int, int]] = []
    for y0 in range(h):
        for x0 in range(w):
            if not mask[y0, x0] or seen[y0, x0]:
                continue
            stack, comp = [(y0, x0)], []
            seen[y0, x0] = True
            while stack:
                y, x = stack.pop()
                comp.append((y, x))
                for ny, nx in ((y + 1, x), (y - 1, x), (y, x + 1), (y, x - 1)):
                    if 0 <= ny < h and 0 <= nx < w and mask[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        stack.append((ny, nx))
            if len(comp) > len(best):
                best = comp
    if len(best) < 6:
        return None
    ys, xs = np.array([p[0] for p in best]), np.array([p[1] for p in best])
    crop = np.zeros((ys.max() - ys.min() + 1, xs.max() - xs.min() + 1), np.float32)
    crop[ys - ys.min(), xs - xs.min()] = 1
    ry = ((np.arange(16) + 0.5) * crop.shape[0] / 16).astype(int)
    rx = ((np.arange(12) + 0.5) * crop.shape[1] / 12).astype(int)
    return crop[ry][:, rx]


def _digit_shapes() -> list[np.ndarray]:
    global _digits
    if _digits is None:
        from PySide6.QtGui import QColor, QFont
        out = []
        for d in "12345678":
            img = QImage(48, 64, QImage.Format.Format_Grayscale8)
            img.fill(QColor("black"))
            p = QPainter(img)
            font = QFont()
            font.setPixelSize(48)
            font.setBold(True)
            p.setFont(font)
            p.setPen(QColor("white"))
            p.drawText(QRectF(0, 0, 48, 64), Qt.AlignmentFlag.AlignCenter, d)
            p.end()
            buf = np.frombuffer(img.constBits(), np.uint8, count=img.bytesPerLine() * 64)
            mask = buf.reshape(64, img.bytesPerLine())[:, :48] > 128
            out.append(_label_shape(mask))
        _digits = out
    return _digits


def _label_mask(arr: np.ndarray, x0: float, y0: float, s: tuple[float, float], r: int, c: int,
                corner: str) -> np.ndarray:
    sx, sy = s
    k = 0.26
    ya = y0 + r * sy + (0.01 * sy if corner[0] == "t" else (1 - k) * sy)
    xa = x0 + c * sx + (0.01 * sx if corner[1] == "l" else (1 - k) * sx)
    box = _crop(arr, ya, ya + (k - 0.01) * sy, xa, xa + (k - 0.01) * sx).mean(axis=2)
    if box.size == 0:
        return np.zeros((1, 1), bool)
    dev = np.abs(box - np.median(box))
    return dev > max(45.0, 3 * float(np.median(dev)))


def _orientation_from_coordinates(arr: np.ndarray, x0: float, y0: float, s: tuple[float, float]) -> bool | None:
    """Read the rank numbers drawn inside the edge squares (most sites do): compare each label with
    the digits 1-8 and see which order fits, 8..1 from the top (White at the bottom) or 1..8.
    Returns flipped (True/False), or None when there are no readable rank labels."""
    corners = ("tl", "tr", "bl", "br")
    best = None
    for col in (0, 7):
        for corner in corners:
            ink = [_corner_ink(arr, x0, y0, s, r, col, corner) for r in range(8)]
            others = [float(np.median([_corner_ink(arr, x0, y0, s, r, col, o) for o in corners if o != corner]))
                      for r in range(8)]
            labelled = sum(i - o > 0.02 for i, o in zip(ink, others))
            if labelled >= 6 and (best is None or labelled > best[0]):
                best = (labelled, col, corner)
    if best is None:
        return None
    _n, col, corner = best
    digits = _digit_shapes()
    normal = flipped = 0.0
    used = 0
    for r in range(8):
        shape = _label_shape(_label_mask(arr, x0, y0, s, r, col, corner))
        if shape is None:
            continue  # covered by a piece
        used += 1
        sims = [1 - float(np.abs(shape - d).mean()) for d in digits]
        normal += sims[7 - r]  # top row is rank 8
        flipped += sims[r]  # top row is rank 1
    if used < 4 or abs(normal - flipped) < 0.03 * used:
        return None  # not decisive
    return flipped > normal


def recognise(image: QImage) -> Recognition:
    arr = qimage_to_array(image)
    if min(arr.shape[:2]) < 80:
        raise NotFound("The image is too small.")
    x0, y0, s = find_board(arr)
    bg = _square_bg(arr, x0, y0, s)

    found = {}  # (row, col) -> (shape, appearance, brightness)
    cells = {}
    for r, c, cell in _cells(arr, x0, y0, s):
        cells[(r, c)] = cell
        res = _analyse_cell(cell, bg[r, c])
        if res is not None:
            found[(r, c)] = res
    if not found:
        raise NotFound("Found a board, but no pieces on it.")
    _normalise_sizes([v[0] for v in found.values()])

    # colour: split brightness into two groups (white pieces are bright, black ones dark)
    bright = np.array([v[2] for v in found.values()])
    split = 0.5
    if bright.max() - bright.min() > 0.3:
        lo, hi = bright.min(), bright.max()
        for _ in range(10):
            split = (lo + hi) / 2
            lo, hi = bright[bright < split].mean(), bright[bright >= split].mean()
    colour = {k: bool(v[2] >= split) for k, v in found.items()}  # True = white

    # group identical-looking pieces
    keys = list(found)
    groups: list[list[tuple[int, int]]] = []
    for key in keys:
        app = found[key][1]
        for g in groups:
            if colour[g[0]] == colour[key] and _look_distance(found[g[0]][1], app) < 0.12:
                g.append(key)
                break
        else:
            groups.append([key])

    # cost of each type for each group: reference shapes, and learned pieces
    tmpl = templates()
    learned = load_learned()
    costs = []
    for g in groups:
        c = {}
        for pt in TYPES:
            c[pt] = float(np.mean([min(_shape_distance(found[k][0], t) for tpt, t in tmpl if tpt == pt)
                                   for k in g]))
        if learned:
            app = np.mean([found[k][1] for k in g], axis=0)
            d, sym = min((_look_distance(app, f), sym) for sym, f in learned)
            if d < 0.1 and chess.Piece.from_symbol(sym).color == colour[g[0]]:
                c[chess.Piece.from_symbol(sym).piece_type] = -1.0  # seen and confirmed before
        costs.append(c)

    # orientation: white pieces (pawns if any) nearer the bottom = seen from White's side
    def mean_row(white: bool, pawns_only: bool) -> float | None:
        rows = [k[0] for gi, g in enumerate(groups) for k in g if colour[k] == white
                and (not pawns_only or min(costs[gi], key=costs[gi].get) == chess.PAWN)]
        return float(np.mean(rows)) if rows else None
    notes = []
    flipped = _orientation_from_coordinates(arr, x0, y0, s)
    if flipped is None:
        wr, br = mean_row(True, True), mean_row(False, True)
        if wr is None or br is None:
            wr, br = mean_row(True, False), mean_row(False, False)
        flipped = wr is not None and br is not None and wr < br
        notes.append(f"No coordinates found: guessed {'Black' if flipped else 'White'} at the bottom "
                     "from where the pieces stand.")

    labels = _assign(groups, costs, colour)

    board = chess.Board(None)
    features: dict[int, list[float]] = {}
    for gi, g in enumerate(groups):
        for (r, c) in g:
            sq = chess.square(7 - c, r) if flipped else chess.square(c, 7 - r)
            board.set_piece_at(sq, chess.Piece(labels[gi], colour[(r, c)]))
            features[sq] = found[(r, c)][1].tolist()

    # side to move: the last move's squares are highlighted; whoever stands on one just moved
    parity = (np.add.outer(np.arange(8), np.arange(8)) % 2).astype(bool)
    norm = np.where(parity[..., None], np.median(bg[parity], axis=0), np.median(bg[~parity], axis=0))
    dev = np.linalg.norm(bg - norm, axis=2)
    order = sorted(((float(dev[r, c]), (r, c)) for r in range(8) for c in range(8)), reverse=True)
    lit = []  # the one or two squares that stand clearly apart (textured boards vary a little everywhere)
    if order[1][0] > max(25.0, 1.5 * order[2][0]):
        lit = [order[0][1], order[1][1]]
    elif order[0][0] > max(25.0, 1.5 * order[1][0]):
        lit = [order[0][1]]
    movers = {colour[k] for k in lit if k in found}
    if 1 <= len(lit) <= 2 and len(movers) == 1:
        board.turn = not movers.pop()
        notes.append(f"{'White' if board.turn else 'Black'} to move (from the last-move highlight).")
    else:
        board.turn = chess.WHITE
        notes.append("No last-move highlight found: set to White to move.")

    rights = ""
    for key, king, rook, color in (("K", chess.E1, chess.H1, chess.WHITE), ("Q", chess.E1, chess.A1, chess.WHITE),
                                   ("k", chess.E8, chess.H8, chess.BLACK), ("q", chess.E8, chess.A8, chess.BLACK)):
        if board.piece_at(king) == chess.Piece(chess.KING, color) and \
                board.piece_at(rook) == chess.Piece(chess.ROOK, color):
            rights += key
    board.set_castling_fen(rights or "-")
    return Recognition(board, flipped, features, notes)


_USUAL_MAX = {chess.QUEEN: 1, chess.ROOK: 2, chess.BISHOP: 2, chess.KNIGHT: 2, chess.PAWN: 8}


def _assign(groups, costs, colour) -> list[int]:
    """Piece type per group: the best-matching shapes, within chess rules and usual piece counts.

    Small local search per colour: start from each group's best match, then keep applying the
    single relabel or pairwise swap that lowers the total cost most.
    """
    labels = [min(c, key=c.get) for c in costs]
    for white in (True, False):
        idx = [i for i, g in enumerate(groups) if colour[g[0]] == white]
        if not idx:
            continue
        allowed = {}
        for i in idx:
            a = list(TYPES)
            if any(r in (0, 7) for r, _c in groups[i]):
                a.remove(chess.PAWN)  # pawns never stand on the first or last rank
            if len(groups[i]) > 1:
                a.remove(chess.KING)
            if len(groups[i]) >= 3 and chess.PAWN in a and min(costs[i].values()) >= 0:
                a = [chess.PAWN]  # 3+ identical pieces: (almost) only pawns come in such numbers
            allowed[i] = a

        def total(lab: dict[int, int]) -> float:
            t = sum(costs[i][lab[i]] * len(groups[i]) for i in idx)
            counts = {pt: 0 for pt in TYPES}
            for i in idx:
                counts[lab[i]] += len(groups[i])
            t += 1.0 * abs(counts[chess.KING] - 1)  # exactly one king
            for pt, most in _USUAL_MAX.items():
                t += 0.12 * max(0, counts[pt] - most)  # promotions happen, but rarely
            # different-looking groups are usually different pieces (pawns excepted)
            for pt in TYPES:
                n = sum(1 for i in idx if lab[i] == pt)
                if pt != chess.PAWN and n > 1:
                    t += 0.05 * (n - 1)
            return t

        lab = {i: (labels[i] if labels[i] in allowed[i] else min(allowed[i], key=lambda t: costs[i][t]))
               for i in idx}
        best = total(lab)
        for _ in range(50):
            move = None
            for i in idx:
                for t in allowed[i]:
                    if t != lab[i]:
                        trial = dict(lab)
                        trial[i] = t
                        v = total(trial)
                        if v < best - 1e-9 and (move is None or v < move[0]):
                            move = (v, trial)
            for a_i, i in enumerate(idx):
                for j in idx[a_i + 1:]:
                    if lab[i] != lab[j] and lab[j] in allowed[i] and lab[i] in allowed[j]:
                        trial = dict(lab)
                        trial[i], trial[j] = lab[j], lab[i]
                        v = total(trial)
                        if v < best - 1e-9 and (move is None or v < move[0]):
                            move = (v, trial)
            if move is None:
                break
            best, lab = move
        for i in idx:
            labels[i] = lab[i]
    return labels

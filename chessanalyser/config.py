"""Settings (stored as JSON in ~/.config/chess-analyser/) and app paths."""
from __future__ import annotations

import json
import logging
import os
import shutil
import sys
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

log = logging.getLogger(__name__)

APP_ID = "chess-analyser"
APP_NAME = "Chess Analyser"

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / APP_ID
DATA_DIR = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / APP_ID
SETTINGS_FILE = CONFIG_DIR / "settings.json"
DB_FILE = DATA_DIR / "chess.db"

# name -> (light square, dark square)
BOARD_THEMES: dict[str, tuple[str, str]] = {
    "Brown": ("#f0d9b5", "#b58863"),
    "Blue": ("#dee3e6", "#8ca2ad"),
    "Green": ("#eeeed2", "#769656"),
    "Grey": ("#dcdcdc", "#a3a3a3"),
    "Purple": ("#e8e2f0", "#9b86b8"),
    "Orange": ("#fce4b2", "#d08b18"),
    "Red": ("#f5dbc3", "#bb5746"),
    "Pink": ("#fbeff2", "#e8a3b8"),
    "Sky": ("#f0f4f7", "#b3d3e6"),
    "Tan": ("#edc9a2", "#d3a36a"),
    "Night": ("#8b8f99", "#4b4f5a"),
}
# boards with a picture (data/boards): name -> (file, average light square, average dark square)
BOARD_IMAGES: dict[str, tuple[str, str, str]] = {
    "Wood": ("wood.jpg", "#d7a257", "#965120"),
    "Dark wood": ("wood2.jpg", "#9d8355", "#7e6434"),
    "Silver wood": ("wood3.jpg", "#beb5ac", "#8e6d46"),
    "Walnut": ("wood4.jpg", "#c3a36f", "#7e5532"),
    "Maple": ("maple.jpg", "#dfbd91", "#b87541"),
    "Cherry maple": ("maple2.jpg", "#e0c59d", "#ac765c"),
    "Green marble": ("marble.jpg", "#829883", "#647a63"),
    "Blue marble": ("blue-marble.jpg", "#e4e0d7", "#959da9"),
    "Slate": ("blue2.jpg", "#87a0b6", "#647d90"),
    "Ice": ("blue3.jpg", "#cbd4dd", "#568ab6"),
    "Canvas": ("canvas2.jpg", "#cccfe0", "#71809b"),
    "Leather": ("leather.jpg", "#cecec6", "#bf8b12"),
    "Metal": ("metal.jpg", "#c7c7c7", "#919191"),
    "Stone": ("grey.jpg", "#a8a8a8", "#878787"),
    "Olive": ("olive.jpg", "#aca593", "#837b68"),
    "Green plastic": ("green-plastic.png", "#f1f6b2", "#59935d"),
    "Pink pyramid": ("pink-pyramid.png", "#edeebf", "#f17575"),
    "Purple diagonal": ("purple-diag.png", "#e2d8ed", "#977bb2"),
    "Hand-drawn": ("horsey.jpg", "#f6e9d4", "#8f6648"),
}

# data/pieces; the first is the default
PIECE_SETS = ("cburnett", "alpha", "california", "cardinal", "chessnut", "companion", "fresca", "gioco", "leipzig",
              "maestro", "merida", "staunty", "tatiana")
ANIMATIONS = {"off": 0, "fast": 100, "normal": 180, "slow": 350}  # ms for a piece to slide to its square
SOUND_SETS = {"off": "Off", "wood": "Wood", "sfx": "Effects", "piano": "Piano", "nes": "8-bit",
              "futuristic": "Futuristic", "lisp": "Lisp"}  # data/sounds

# Most engine lines (arrows) per position. Game analysis stores only the best line;
# extra lines are computed live when shown, then stored.
MULTIPV = 3


def default_stockfish() -> str:
    if sys.platform == "win32":  # no standard place: empty unless it's on the PATH
        return shutil.which("stockfish") or ""
    return "/usr/bin/stockfish"


@dataclass
class Settings:
    # Accounts: chess.com usernames; the first is the main account (its queue goes first among the
    # accounts that aren't active). username is the active one, whose games the list shows.
    accounts: list[str] = field(default_factory=list)
    username: str = ""
    auto_refresh_min: int = 10  # check chess.com for new games every N minutes (0 = off)
    # accounts whose new games go to the front of their batch queue, also while another account is active
    auto_queue_accounts: list[str] = field(default_factory=list)
    # Engine
    stockfish_path: str = field(default_factory=default_stockfish)
    threads: int = 4  # benchmarked: 8 threads (hyperthreading) was no faster than 4 on this CPU
    hash_mb: int = 256
    analysis_mode: str = "depth"  # "depth" or "time"
    analysis_depth: int = 18
    analysis_time: float = 0.5  # seconds per position
    quick_depth: int = 10  # quick first pass before the deep one (0 = no quick pass)
    live_depth: int = 24  # live engine stops (and caches) at this depth
    auto_analyse: bool = False  # start game analysis when a game is opened
    batch_low_priority: bool = True  # batch Stockfish at idle CPU priority
    # Board
    arrows: int = 3  # 0..MULTIPV
    show_eval_bar: bool = True
    show_coords: bool = True
    auto_flip: bool = True
    # right-click drawings: "chesscom" (orange arrows, filled squares) or "lichess" (green, circles)
    draw_style: str = "chesscom"
    # own colours for: no key, Shift, Ctrl, Alt, Shift+Alt ("" = the style's colour)
    draw_colors: list[str] = field(default_factory=lambda: [""] * 5)
    engine_arrow_color: str = "#003088"
    show_last_move: bool = True
    last_move_color: str = "#9bc700"
    show_legal_moves: bool = True  # dots where the selected piece can go
    piece_set: str = "cburnett"
    animation: str = "normal"  # see ANIMATIONS
    sounds: str = "wood"  # see SOUND_SETS
    board_theme: str = "Brown"
    # "Board image" button
    image_to: str = "clipboard"  # "clipboard", "folder" or "both"
    image_folder: str = ""  # "" = the Pictures folder
    image_size: int = 1200  # board width in pixels, without the eval bar
    image_drawings: bool = True  # your arrows and highlighted squares
    image_arrows: int = 0  # engine arrows, 0..MULTIPV (not the number on screen)
    image_badge: bool = True
    image_eval_bar: bool = False
    image_eval_number: bool = True  # only with the bar
    app_theme: str = "system"  # theme.APP_THEMES
    # "chesscom": all badges (Brilliant … Blunder); "lichess": only inaccuracy/mistake/blunder
    classification_style: str = "chesscom"
    # Classification thresholds: drop in win chance (percentage points, mover's view)
    inaccuracy: float = 5.0
    mistake: float = 10.0
    blunder: float = 15.0

    @classmethod
    def load(cls) -> "Settings":
        try:
            data = json.loads(SETTINGS_FILE.read_text())
        except FileNotFoundError:
            log.info("No settings file yet (%s): using the defaults", SETTINGS_FILE)
            return cls()
        except (OSError, ValueError) as e:
            log.warning("Could not read the settings (%s): using the defaults. %s", SETTINGS_FILE, e)
            return cls()
        known = {f.name for f in fields(cls)}
        unknown = sorted(set(data) - known)
        if unknown:
            log.debug("Ignoring unknown settings: %s", ", ".join(unknown))
        s = cls(**{k: v for k, v in data.items() if k in known})
        s.normalise_accounts()
        if "auto_queue_accounts" not in data and data.get("auto_queue_new", True) and s.main_account:
            s.auto_queue_accounts = [s.main_account]  # settings from when only the main account could be queued
        return s

    @property
    def wanted_lines(self) -> int:
        """Engine lines needed per position, for the arrows on screen and in board images."""
        return max(1, min(max(self.arrows, self.image_arrows), MULTIPV))

    @property
    def main_account(self) -> str:
        return self.accounts[0] if self.accounts else ""

    def auto_queues(self, username: str) -> bool:
        return username.lower() in (a.lower() for a in self.auto_queue_accounts)

    def normalise_accounts(self) -> None:
        """No duplicates (case-insensitive); the active account is always in the list."""
        seen, out = set(), []
        for a in self.accounts:
            a = a.strip()
            if a and a.lower() not in seen:
                seen.add(a.lower())
                out.append(a)
        if self.username and self.username.lower() not in seen:
            out.append(self.username)  # settings from before multiple accounts: it becomes the main one
        self.accounts = out
        if not any(a.lower() == self.username.lower() for a in out):
            self.username = out[0] if out else ""
        self.auto_queue_accounts = [a for a in out if self.auto_queues(a)]

    def save(self) -> None:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        SETTINGS_FILE.write_text(json.dumps(asdict(self), indent=2))
        log.debug("Settings saved to %s", SETTINGS_FILE)

    def copy(self) -> "Settings":
        return Settings(**asdict(self))  # asdict deep-copies the lists

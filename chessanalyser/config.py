"""Settings (stored as JSON in ~/.config/chess-analyser/) and app paths."""
from __future__ import annotations

import json
import os
import shutil
import sys
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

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
}

APP_THEMES = ("system", "light", "dark")

# Most engine lines (arrows) per position. Game analysis stores only the best line;
# extra lines are computed live when shown, then stored.
MULTIPV = 3


def default_stockfish() -> str:
    if sys.platform == "win32":  # no standard place: empty unless it's on the PATH
        return shutil.which("stockfish") or ""
    return "/usr/bin/stockfish"


@dataclass
class Settings:
    # Accounts: chess.com usernames; the first is the main account (only its new games are
    # queued automatically). username is the active one, whose games the list shows.
    accounts: list[str] = field(default_factory=list)
    username: str = ""
    auto_refresh_min: int = 10  # check chess.com for new games every N minutes (0 = off)
    auto_queue_new: bool = True  # put new games at the front of the batch queue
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
    board_theme: str = "Brown"
    app_theme: str = "system"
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
        except (OSError, ValueError):
            return cls()
        known = {f.name for f in fields(cls)}
        s = cls(**{k: v for k, v in data.items() if k in known})
        s.normalise_accounts()
        return s

    @property
    def main_account(self) -> str:
        return self.accounts[0] if self.accounts else ""

    def is_main(self, username: str) -> bool:
        return bool(username) and username.lower() == self.main_account.lower()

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

    def save(self) -> None:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        SETTINGS_FILE.write_text(json.dumps(asdict(self), indent=2))

    def copy(self) -> "Settings":
        return Settings(**asdict(self))  # asdict deep-copies the accounts list

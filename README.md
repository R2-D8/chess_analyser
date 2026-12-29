# Chess Analyser

A desktop app for Linux and Windows (PySide6/Qt) for reviewing your chess.com games with a local Stockfish: move badges, accuracy,
eval graphs, engine arrows, variations and an analysis board. No chess.com login needed, only the username.

## Setup on Linux

Needs Python 3.10+ and Stockfish (Fedora: `sudo dnf install stockfish`, Debian/Ubuntu: `sudo apt install stockfish`).

```sh
git clone https://github.com/R2-D8/chess_analyser.git
cd chess_analyser
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m chessanalyser
```

`./install_desktop.sh` adds it to the app menu and the desktop (run it again if you move the folder).

On first start, add your chess.com username in Settings → Account. The app looks for Stockfish in `/usr/bin/stockfish`;
if yours is elsewhere (on Debian/Ubuntu it is `/usr/games/stockfish`), change the path in Settings.

## Setup on Windows

1. Install [Python](https://www.python.org/downloads/) 3.10 or newer. If the installer offers "Add Python to PATH", tick it.
2. Download [Stockfish](https://stockfishchess.org/download/) and unzip it somewhere permanent, outside the app's folder.
3. On this GitHub page: Code → Download ZIP. Unzip it ("Extract all").
4. Double-click `start.bat` in the unzipped folder. The first start downloads what the app needs, which takes a few
   minutes; after that it just opens the app. If Windows shows a warning: More info → Run anyway.
5. In the app, File → Settings: choose the Stockfish `.exe` (Engine → Browse…) and add your chess.com username (Account).

To update: close the app, download the ZIP again and replace the old folder. Your games, analysis and settings are
stored elsewhere, so they are kept.

If the app doesn't open or something goes wrong, look in `log.txt` in the data folder (Help → Open log folder, or
see "Where data is stored"), and send it along when you report a problem.

## Keys

| Key | Action |
|---|---|
| ← / → | previous / next move |
| Home / End | first / last position |
| F | flip the board |
| Esc | back to the game list |
| Mouse Back / Forward buttons | previous / next screen you visited, like a web browser (a game reopens at the move you left it on) |
| Ctrl+B | analysis board |
| Ctrl+T | stats |
| Ctrl+V | import a position from a screenshot (on the analysis board) |
| Ctrl+, | settings |

Right-click a variation move to delete it.

## Features

- Game-list screen: your recent games (current + previous month, "Load older month" for more), via chess.com's
  public API. Each row shows result, accuracy and a small eval graph; click a row to open it, or click the
  graph to open it at that move (← Games or Esc goes back). Games the app already has show at once at startup and
  when you switch accounts; new ones are added when chess.com has answered.
- "Analyse game": a quick shallow pass over the whole game first, then the deep pass refines each move.
  Positions already analysed (e.g. by the batch queue) are skipped; the progress bar counts them as done.
  Only Stockfish's best line is stored per position; extra lines (for 2–3 arrows) are computed live when
  you look at a position, then stored too. If you move on before they're finished, the lines found so far are
  kept (from depth 12) and shown next time, while the engine continues to the full depth.
- Multiple chess.com accounts: switch with the drop-down above the game list ("Add account…" adds one);
  manage them (add, remove, make main) in Settings → Account. Each account keeps its cached games,
  analysis and its own batch queue; removing an account deletes no data. The active
  account's queue runs first; when it is empty, the other accounts' queues follow (main account first, then in the
  order of the settings). Adding games to the active account, or switching to an account with queued games,
  interrupts another account's game, which later resumes where it stopped. A removed account's queue waits until you
  add the account back.
- Stats (button on the game list, or Ctrl+T) of the active account, with filters for time control, rated/unrated and
  period. Click a bar, number or opening to list its games, and a game to open it:
  - Overview: ratings, records and puzzles from chess.com, rating over time, streaks, best win, games per month.
  - Results: by colour, time control and opponent's strength (compared with what Elo predicts), how games end.
  - Openings: results and accuracy per opening and colour, best and worst ones, first moves.
  - Time and habits: by hour, weekday, after a win or loss, game number in a session, time per move, time trouble.
  - Move quality (analysed games only): accuracy over time and by phase, blunders and other moves per game, won and
    lost positions, blunders by time left and time spent.

  Variants and games from a set-up position don't count. The first time you open the page, the account's whole
  history is downloaded (about 3 KB per game); the game list still only shows the months you load there. The
  definitions are in `chessanalyser/stats.py`.
- Batch queue (foldable panel on the game list): tick games, or right-click for bulk options, to have them
  deep-analysed in the background while the app is open. The queue is stored in the database (it survives
  restarts and reboots) and every finished position is saved, so nothing is lost when it's interrupted.
  New games (found at startup, on Refresh, and by the automatic check every N minutes) go to the front of their
  account's queue, for the accounts ticked in Settings → Account (at first, only the first account you add). Ticked
  accounts are checked even while another one is active. Only games that end after you tick an account are queued.
  A game you just finished can be missing from chess.com's monthly game list for up to a day or so. The app then takes
  it from chess.com's lists per time control, which are up to date, for the three time controls you played last
  (about 1.5 MB per check for 2,000 games). The first game at another time control, and daily games, can still take
  a while; some come earlier through chess.com's PGN download, and those count as rated until the list has them,
  as the PGN doesn't say.
  With analysis by depth, a position gets at most 2 minutes (and 20 seconds for the extra check of the second-best
  move), as Stockfish can get stuck on one; the best result so far is kept.
  The batch pauses while "Analyse game" runs or the live engine thinks, then resumes on its own. If Stockfish fails,
  it stops and the panel says why; Resume, changing the settings or restarting the app tries again.
- Move badges, chess.com style (default): Brilliant, Great, Best, Excellent, Good, Book, Forced, Inaccuracy,
  Mistake, Miss, Blunder, in chess.com-like colours. Graphs mark only mistakes, misses, blunders, greats and
  brilliants. Chess.com's exact rules aren't public, so these are approximations (documented in
  `analysis.classify_full`). Brilliant needs a sacrifice: a piece left where it can be won, or
  material that the engine's line shows still given up after the opponent's next 4 moves. Book = positions from Lichess's CC0 opening list (`chessanalyser/data/book.txt`).
  Settings → Classification switches back to Lichess style (inaccuracy / mistake / blunder only).
- Accuracy uses the Lichess formula.
- A third repetition or the 50-move rule counts as a draw, as on chess.com: repeating in a won position is a blunder,
  even if the engine (which doesn't know the moves before) calls it the best move.
- Analysis board (button on the game list, "Analysis board" on a game, or File → Analysis board / Ctrl+B):
  free analysis from the start position, a game position, or a position you set up with "Edit position"
  (piece palette, side to move, castling, en passant, FEN). Moves form a variation tree. The live engine thinks to the
  live depth; results are cached in memory only, never stored in the database.
- Import from image (analysis board → "Import image", or Ctrl+V): reads a position from a screenshot of a
  digital board, cropped or the whole window, from either side. No neural network: board grid detection,
  piece silhouettes compared with 13 Lichess piece sets (`chessanalyser/data/pieces`, see SOURCES.md),
  chess rules, orientation from the rank numbers (or the pieces), side to move from the last-move
  highlight. Opens in edit mode to check; your fixes are remembered (`learned_pieces.json` in the data dir).
- Each game in the list says how it ended (who won, by checkmate, resignation, on time, …, or why it was a draw)
  and after how many moves. The Rated / Unrated buttons choose which games are shown; unrated ones have a tag.
- Pieces slide to their new squares when you step through a game, jump to a move or click a move on the board.
- Board with top-N engine arrows (thicker = better), eval bar, eval graph and time-per-move graph (click to jump).
- Right-drag to draw an arrow, right-click to highlight a square (Shift, Ctrl or Alt for other colours; the same
  again removes it). Left-click the board to clear them. Each position keeps its drawings until you leave the game.
  Chess.com look (default) or Lichess look in the settings. Also on the analysis board, except while editing a position.
- "Hide engine" (under the board) hides the engine arrows, move badge and eval bar on the board; click again to show them.
- "Board image" (under the board) copies the board as a picture, or saves it as PNG in a folder. Settings → Image: where
  it goes, its size, and whether it has your drawings, the move badge, the eval bar (and its number) and 0–3 engine
  arrows. What "Hide engine" hides is left out of the picture too.
- Looks (settings, with a live preview): plain, wood, marble, … boards, 13 piece sets, colours for the engine arrows,
  right-click drawings and last move, animation speed, legal move dots.
- Move sounds (six sets or off): move, capture and check, when you play a move or step one move forward.
- Hover a move in the engine lines to see a small board of the position at that point; click it to go there
  (the moves up to it are added as a variation).
- Move list in columns with the time spent per move (bars, like chess.com).
- Captured pieces right above and below the board (under the player names in games), with the material lead (+N) for the side ahead, like chess.com. Also on the analysis board.
- Play your own moves to explore variations; they're kept while the game is open and forgotten when you go back
  to the game list, open another game or close the app. They never count for accuracy, graphs or game analysis:
  those only use the game as played on chess.com. In variations the live engine runs until the configured depth;
  the result is remembered as long as the variation is. This also works while
  "Analyse game" runs: the analysis continues in the background (each uses its own Stockfish).
- Settings (File → Settings, Ctrl+,): accounts, Stockfish path/threads/hash, analysis depth or time,
  live depth, board, pieces, animation, sounds, arrows and colours, eval bar, coordinates, app theme,
  classification thresholds.
- App theme (Settings → Board): System (follows the desktop theme), Light, or a colour scheme. Light ones: Soft
  light (off-white, less glare), Solarized light. Dark ones: Dim (mid-grey), Dark, Midnight, Black, Nord,
  Solarized dark, Forest, Sepia. Each has its own accent colour; the eval and time graphs and the move list's time
  bars are tinted to match. Applies at once when you press OK.

## Where data is stored

- Settings: `~/.config/chess-analyser/`
- Games and evaluations: `~/.local/share/chess-analyser/chess.db`
- Log: `~/.local/share/chess-analyser/log.txt` (the 5 older ones are `log.txt.1` … `log.txt.5`, about 1 MB each)

On Windows `~` is your user folder (`C:\Users\<name>`). `start.bat` also keeps the downloaded Python packages there, in
`.local\share\chess-analyser\venv`.

## Logging

Everything is logged in detail (DEBUG) to `log.txt`: startup info (versions, paths, settings), every chess.com
request, Stockfish starts and errors, every batch pause and resume with its reason, queue changes, settings changes,
and uncaught exceptions, Qt warnings and hard crashes. A terminal, if there is one, shows INFO and up. To log
something new from a module:

```python
import logging
log = logging.getLogger(__name__)

log.info("Batch paused (%s)", reason)
log.exception("Something failed")  # in an except block: with the traceback
```

Nothing else is needed; see `chessanalyser/log.py` (also `timed()`, to log how long a block took).

The piece sets in `chessanalyser/data/pieces` come from Lichess; authors are listed in
[SOURCES.md](chessanalyser/data/pieces/SOURCES.md). So do the board pictures
([SOURCES.md](chessanalyser/data/boards/SOURCES.md)) and most sounds ([SOURCES.md](chessanalyser/data/sounds/SOURCES.md)).

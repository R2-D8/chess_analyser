"""App theme: follow the system (KDE) theme, Fusion's light palette, or one of our colour schemes."""
from __future__ import annotations

import logging

from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication, QStyleFactory

log = logging.getLogger(__name__)

# Buttons that stay pressed: the styles only make them slightly darker, so fill them with the accent colour
PRESSED_BUTTONS = """
QToolButton:checked {
    background: palette(highlight); color: palette(highlighted-text);
    border: 1px solid palette(highlight); border-radius: 3px;
}
QToolButton:checked:hover { border-color: palette(text); }
"""

# name -> (label, window, base, text, highlight, link). Window is the background of the window and buttons,
# base that of lists and text fields. Text colours were picked for at least 4.5:1 contrast on both.
SCHEMES: dict[str, tuple[str, str, str, str, str, str]] = {
    "soft light": ("Soft light", "#e2dfda", "#ecebe7", "#2b2a28", "#4f78ab", "#2f63a8"),
    "solarized light": ("Solarized light", "#eee8d5", "#fdf6e3", "#4a5c63", "#268bd2", "#1f72ad"),
    "dim": ("Dim", "#5c5f64", "#666a70", "#f2f2f2", "#365f91", "#bcd6ff"),
    "dark": ("Dark", "#302e2b", "#252422", "#e1e1e1", "#466e3c", "#6ea0e6"),
    "midnight": ("Midnight", "#1f2534", "#171c28", "#d8dee9", "#3b5b8c", "#7fa8e8"),
    "black": ("Black", "#0d0d0d", "#000000", "#d6d6d6", "#2d5f8a", "#6ea0e6"),
    "nord": ("Nord", "#3b4252", "#2e3440", "#eceff4", "#5e81ac", "#88c0d0"),
    "solarized dark": ("Solarized dark", "#073642", "#002b36", "#a3b0b0", "#2075b0", "#4fa9e8"),
    "forest": ("Forest", "#26322b", "#1d2721", "#dde6df", "#4f7a43", "#8cc4a0"),
    "sepia": ("Sepia", "#3a3026", "#2f271f", "#eadbc8", "#8a5a2b", "#e0a868"),
}
# Settings value -> label, in the order of the drop-down
APP_THEMES: dict[str, str] = {"system": "System", "light": "Light",
                              **{k: v[0] for k, v in SCHEMES.items()}}
SEPARATE_AFTER = ("system", "solarized light")

_system: tuple[str, QPalette] | None = None


def apply_theme(name: str) -> None:
    if name not in APP_THEMES:
        log.warning("Unknown app theme %r, using the system theme", name)
        name = "system"
    _apply_palette(name)
    QApplication.instance().setStyleSheet(PRESSED_BUTTONS)


def _mix(a: QColor, b: QColor, amount: float) -> QColor:
    """a with `amount` of b mixed in."""
    return QColor(*(round(x * (1 - amount) + y * amount) for x, y in zip(a.getRgb()[:3], b.getRgb()[:3])))


def _apply_palette(name: str) -> None:
    global _system
    app = QApplication.instance()
    if _system is None:
        _system = (app.style().name(), QPalette(app.palette()))
    if name == "system":
        app.setStyle(QStyleFactory.create(_system[0]))
        app.setPalette(_system[1])
        return
    app.setStyle(QStyleFactory.create("Fusion"))
    if name == "light":
        app.setPalette(app.style().standardPalette())
        return
    window, base, text, highlight, link = map(QColor, SCHEMES[name][1:])
    dark = base.lightness() < 128
    # This constructor derives the bevel shades (Light, Mid, Dark, Shadow) that Fusion draws borders with
    button = window.lighter(110) if dark else window.lighter(104)
    p = QPalette(button, window)
    Role = QPalette.ColorRole
    for role, color in ((Role.WindowText, text), (Role.Base, base), (Role.AlternateBase, _mix(base, window, 0.6)),
                        (Role.ToolTipBase, window), (Role.ToolTipText, text), (Role.Text, text),
                        (Role.ButtonText, text), (Role.PlaceholderText, _mix(text, base, 0.35)),
                        (Role.BrightText, QColor(255, 80, 80)), (Role.Link, link), (Role.LinkVisited, link),
                        (Role.Highlight, highlight), (Role.HighlightedText, QColor("white"))):
        p.setColor(role, color)
    disabled = _mix(text, window, 0.5)
    for role in (Role.Text, Role.ButtonText, Role.WindowText):
        p.setColor(QPalette.ColorGroup.Disabled, role, disabled)
    p.setColor(QPalette.ColorGroup.Disabled, Role.Highlight, _mix(highlight, window, 0.5))
    app.setPalette(p)


def side_colors(palette: QPalette | None = None) -> tuple[QColor, QColor, QColor]:
    """(dark, mid, light) shades of the scheme's background for graphs and time bars: dark and light stand
    for Black and White, mid for Black's bars on the dark background. Tinted, so they don't clash with it."""
    pal = palette or QApplication.instance().palette()
    hue, sat, _light, _ = pal.color(QPalette.ColorRole.Window).getHsl()
    sat = min(sat, 60)  # a strongly tinted scheme would otherwise turn the light side into a colour
    hue = max(hue, 0)  # -1 for greys
    return QColor.fromHsl(hue, sat, 55), QColor.fromHsl(hue, sat, 135), QColor.fromHsl(hue, sat, 230)



def hint_color() -> str:
    """Colour for secondary text in rich-text labels (stylesheets use palette(placeholder-text)): a fixed grey
    is unreadable on the mid-grey schemes. Taken when the text is built, so text built before a theme change
    keeps the old colour until it is rebuilt."""
    return QApplication.instance().palette().color(QPalette.ColorRole.PlaceholderText).name()

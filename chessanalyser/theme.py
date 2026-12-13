"""App theme: follow the system (KDE) theme, or force light / dark."""
from __future__ import annotations

from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication, QStyleFactory

# Buttons that stay pressed: the styles only make them slightly darker, so fill them with the accent colour
PRESSED_BUTTONS = """
QToolButton:checked {
    background: palette(highlight); color: palette(highlighted-text);
    border: 1px solid palette(highlight); border-radius: 3px;
}
QToolButton:checked:hover { border-color: palette(text); }
"""

_system: tuple[str, QPalette] | None = None


def apply_theme(name: str) -> None:
    _apply_palette(name)
    QApplication.instance().setStyleSheet(PRESSED_BUTTONS)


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
    p = QPalette()
    base, window, text = QColor(37, 36, 34), QColor(48, 46, 43), QColor(225, 225, 225)
    p.setColor(QPalette.ColorRole.Window, window)
    p.setColor(QPalette.ColorRole.WindowText, text)
    p.setColor(QPalette.ColorRole.Base, base)
    p.setColor(QPalette.ColorRole.AlternateBase, window)
    p.setColor(QPalette.ColorRole.ToolTipBase, window)
    p.setColor(QPalette.ColorRole.ToolTipText, text)
    p.setColor(QPalette.ColorRole.Text, text)
    p.setColor(QPalette.ColorRole.PlaceholderText, QColor(150, 150, 150))
    p.setColor(QPalette.ColorRole.Button, window)
    p.setColor(QPalette.ColorRole.ButtonText, text)
    p.setColor(QPalette.ColorRole.BrightText, QColor(255, 80, 80))
    p.setColor(QPalette.ColorRole.Link, QColor(110, 160, 230))
    p.setColor(QPalette.ColorRole.Highlight, QColor(70, 110, 60))
    p.setColor(QPalette.ColorRole.HighlightedText, QColor(255, 255, 255))
    for role in (QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText, QPalette.ColorRole.WindowText):
        p.setColor(QPalette.ColorGroup.Disabled, role, QColor(120, 120, 120))
    app.setPalette(p)

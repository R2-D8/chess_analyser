"""Move sounds (data/sounds, WAV files named <set>-<move|capture|check>.wav)."""
from __future__ import annotations

import logging
from pathlib import Path

from PySide6.QtCore import QObject, QUrl

from .config import SOUND_SETS

log = logging.getLogger(__name__)

try:
    from PySide6.QtMultimedia import QSoundEffect
except ImportError as e:  # e.g. a Linux without the system's audio libraries: no sounds, the rest works
    log.warning("No move sounds: Qt Multimedia can't be loaded (%s)", e)
    QSoundEffect = None

SOUNDS_DIR = Path(__file__).parent / "data" / "sounds"


class Sounds(QObject):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.sound_set = "off"
        self._effects: dict[str, QSoundEffect] = {}  # loaded when first played

    def play(self, kind: str) -> None:
        if QSoundEffect is None or self.sound_set == "off" or self.sound_set not in SOUND_SETS:
            return
        name = f"{self.sound_set}-{kind}"
        effect = self._effects.get(name)
        if effect is None:
            effect = self._effects[name] = QSoundEffect(self)
            effect.setSource(QUrl.fromLocalFile(str(SOUNDS_DIR / f"{name}.wav")))
        effect.play()  # plays as soon as it has loaded

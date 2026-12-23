"""Arabic text normalization helpers (pure domain)."""
from __future__ import annotations

AR_FOLD = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه", "ؤ": "و", "ئ": "ي"})


def norm_name(value: str | None) -> str:
    return " ".join((value or "").split()).translate(AR_FOLD)

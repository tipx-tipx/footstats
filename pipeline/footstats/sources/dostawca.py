"""Który moduł daje surowe mecze własnemu statshub: FotMob czy 365scores.

⚑ PRZEŁĄCZNIK (03.12.2026). Od 01.12 FotMob odrzuca każde zapytanie (401,
wymaga podpisu z przeglądarki), więc terminarz, składy przed meczem
i zakończone mecze bierzemy z 365scores (`s365`) – ten sam kształt danych,
numery w przestrzeni FotMob przez most `s365_most`. Zmienna repozytorium
`DOSTAWCA_MECZOW`: `365` = 365scores, brak / `fotmob` = jak przed zmianą.
Powrót = zmiana zmiennej, nie kodu.
"""

from __future__ import annotations

import os


def czy_365() -> bool:
    return os.environ.get("DOSTAWCA_MECZOW", "fotmob").strip().lower() in ("365", "s365", "365scores")


def modul():
    """Moduł z interfejsem `fotmob`: mecze_dnia, szczegoly_meczu, mecz_do_bazy,
    statystyki, FotmobOdmowa, FotmobLimit, LIMIT_ZAPYTAN (+ `przed_meczem` w s365)."""
    if czy_365():
        from . import s365
        return s365
    from . import fotmob
    return fotmob


def nazwa() -> str:
    return "365scores" if czy_365() else "FotMob"


# zapytań na jeden zakończony mecz (limit przebiegu `fm_baza`)
def zapytan_na_mecz() -> int:
    return 3 if czy_365() else 1

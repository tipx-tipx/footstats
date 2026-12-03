# -*- coding: utf-8 -*-
"""MOST NUMERÓW 365scores → FotMob (03.12.2026, przejście z FotMob na 365scores).

FotMob od 01.12 odrzuca zapytania, a cała nasza historia (baza meczów,
mapa tożsamości FotMob → Sofascore, bank) stoi na numerach FotMob. Ten job
raz łączy drużyny i rozgrywki 365scores z FotMob po meczach obecnych w obu
źródłach: terminarze 365 z okna `--od`–`--do` (jedno zapytanie na dzień)
kontra baza FotMob z tych miesięcy – ta sama metoda co mapa FotMob →
Sofascore (`tozsamosc.mapuj_druzyny`: głosy po starcie meczu, weryfikacja
przez rywali, propagacja, zapas po jedynej nazwie). Zawodników i sędziów
łączy potem `s365.Most` przy pierwszym spotkaniu (nazwisko w kadrze drużyny).

Istniejących par nie zmienia – ponowne uruchomienie tylko dopisuje.
Pisze wyłącznie `s365_most`.
"""
from __future__ import annotations

import argparse
import sys
import time
from collections import Counter
from datetime import date, timedelta

from .. import baza_meczow, supa
from ..sources import s365


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--od", default="2026-11-01", help="pierwszy dzień terminarzy 365 (RRRR-MM-DD)")
    ap.add_argument("--do", default="2026-12-01", help="ostatni dzień (RRRR-MM-DD) – FotMob odpowiadał do 01.12 rano")
    a = ap.parse_args(argv)
    t0 = time.time()
    od, do = date.fromisoformat(a.od), date.fromisoformat(a.do)
    miesiace = []
    d = (od - timedelta(days=1)).replace(day=1)
    while d <= do:
        miesiace.append(baza_meczow.KLUCZ_WZOR.format(d.strftime("%Y%m")))
        d = (d + timedelta(days=32)).replace(day=1)
    baza, braki = baza_meczow.wczytaj(miesiace)
    if braki:
        print(f"Most 365: odczyt {braki} padł – koniec bez zapisu")
        return 1
    if not s365.wczytaj_most():
        print(f"Most 365: odczyt '{s365.KLUCZ_MOSTU}' padł – koniec bez zapisu (nie nadpisujemy decyzji)")
        return 1
    stary = s365.most()
    print(f"Most 365: baza FotMob {len(baza)} meczów z {miesiace}; most przed: drużyny {len(stary.druzyny)}, "
          f"ligi {len(stary.ligi)}, zawodnicy {len(stary.zawodnicy)}")
    try:
        mecze = s365.terminarz_zrodlowy(od.strftime("%Y%m%d"), do.strftime("%Y%m%d"))
    except (s365.Odmowa, s365.Limit) as e:
        print(f"Most 365: 365scores odmówił przy terminarzu ({e}) – koniec bez zapisu")
        return 1
    mecze = list({m["id"]: m for m in mecze}.values())
    m, raport = s365.zbuduj_most(mecze, baza, stary=stary)
    m.wczytany = True
    s365.ustaw_most(m)
    print(f"Most 365: {raport}")

    # pokrycie: rozgrywki 365 z największą liczbą meczów – z parą i bez
    ile = Counter((x["liga_grupa"], x["liga"], x["kraj"]) for x in mecze)
    bez, z_para = [], 0
    for (comp, liga, kraj), n in ile.most_common():
        if comp in m.ligi:
            z_para += n
        else:
            bez.append(f"{kraj} – {liga} ({comp}): {n}")
    druz = Counter()
    for x in mecze:
        for k in ("home_id", "away_id"):
            druz["z_para" if x[k] in m.druzyny else "bez_pary"] += 1
    print(f"Most 365: mecze w rozgrywkach z parą {z_para}/{len(mecze)}; drużyny w meczach {dict(druz)}")
    print("Most 365: najczęstsze rozgrywki BEZ pary (dostaną numery 365):")
    for linia in bez[:40]:
        print("   ", linia)
    wynik = s365.zapisz_most()
    print(f"Most 365: zapis {wynik}; drużyny {len(m.druzyny)}, ligi {len(m.ligi)}; "
          f"365scores {s365.statystyki()}; {time.time() - t0:.0f} s")
    return 0 if wynik else 1


if __name__ == "__main__":
    sys.exit(main())

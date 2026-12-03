"""Łatka mapy strzałów z relacji Opta na BBC (`sources/bbc_opta.py`, 03.12.2026)
na prawdziwych danych Ekstraklasy: mecz 365 (bez mapy strzałów) + relacja BBC.

  * Wisła Kraków – Motor Lublin 28.11.2026 (1:1): łatka wpisana,
  * Jagiellonia – Radomiak 29.11.2026: zawodnik pod innym nazwiskiem w obu
    źródłach (365 „Ronaldo Afonso”, BBC „Ronaldo Lumungo”),
  * terminarz BBC 27.11.2026 (wycinek: Premier League + Ekstraklasa).
"""

import copy
import gzip
import json
from pathlib import Path

import pytest

from footstats import baza_meczow
from footstats.sources import bbc_opta, s365

DANE = Path(__file__).parent / "data" / "s365"


def _json(nazwa):
    return json.load(gzip.open(DANE / nazwa, "rt", encoding="utf-8"))


@pytest.fixture(autouse=True)
def _czysto():
    stary = s365.most()
    s365.ustaw_most(s365.Most())
    bbc_opta.wyczysc()
    yield
    s365.ustaw_most(stary)
    bbc_opta.wyczysc()


def _zaw(r, nazwa):
    return next(z for z in r["zawodnicy"] if z["name"] == nazwa)["staty"]


def _sumy(r, team):
    s = {}
    for z in r["zawodnicy"]:
        if z["team_id"] == team and z["staty"]:
            for k in bbc_opta.RYNKI + ("shots", "sot"):
                s[k] = s.get(k, 0) + z["staty"][k]
    return s


# ------------------------------------------------------------------ łatka ---
def test_latka_wisla_motor():
    r = s365.mecz_do_bazy(_json("ekstraklasa_4736331.json.gz"))
    assert r["mapa_strzalow"] and r["mapa_zrodlo"] == "bbc" and "mapa_bbc_odrzucona" not in r
    assert r["strzaly"] == []                        # bez współrzędnych: bank stylu jak liga bez mapy
    mb = _zaw(r, "Marko Božić")
    assert (mb["shots"], mb["sot"], mb["shots_outside_box"], mb["sot_outside_box"], mb["headed_shots"],
            mb["fh_shots"]) == (4, 0, 3, 0, 0, 1)
    cz = _zaw(r, "Karol Czubak")
    assert (cz["shots"], cz["headed_shots"], cz["headed_sot"], cz["shots_outside_box"], cz["sot_outside_box"],
            cz["fh_shots"], cz["fh_sot"]) == (3, 2, 0, 1, 1, 2, 1)
    # suma zawodników zza pola = statystyka drużyny 365 (kontrola w `scal`)
    for t in (r["home"]["id"], r["away"]["id"]):
        assert _sumy(r, t)["shots_outside_box"] == r["druzyny"][str(t)]["all"]["shots_outside_box"]
    # zawodnik bez strzału: jawne zera (nie „brak danych”)
    bez = next(z["staty"] for z in r["zawodnicy"] if z["staty"] and not z["staty"]["shots"])
    assert bez["headed_shots"] == 0.0 and bez["shots_outside_box"] == 0.0
    assert baza_meczow.rozpakuj(baza_meczow.spakuj(r)) == r
    assert bbc_opta.licz == {"latka": 1}


def test_bez_relacji_mecz_jak_dotad():
    d = _json("ekstraklasa_4736331.json.gz")
    del d["bbc"]
    r = s365.mecz_do_bazy(d)
    assert not r["mapa_strzalow"] and "mapa_zrodlo" not in r
    assert _zaw(r, "Marko Božić")["shots"] == 4.0 and _zaw(r, "Marko Božić")["shots_outside_box"] is None


def test_inne_nazwisko_para_po_strzalach():
    r = s365.mecz_do_bazy(_json("ekstraklasa_4736326.json.gz"))
    assert r["mapa_zrodlo"] == "bbc", r.get("mapa_bbc_odrzucona")
    ra = _zaw(r, "Ronaldo Afonso")
    assert ra["shots"] >= 1 and ra["shots_outside_box"] >= 1


def _zmien_wpis(d, stare, nowe, ile=1):
    zmienione = 0
    for w in d["bbc"]["wpisy"]:
        if zmienione < ile and stare in w[1]:
            w[1] = w[1].replace(stare, nowe, 1)
            zmienione += 1
    assert zmienione == ile


def test_rozne_celne_przy_strzale_zza_pola_to_brak_latki():
    d = _json("ekstraklasa_4736331.json.gz")
    # obroniony strzał zza pola → „zablokowany” (jak relacja sprzed przeglądu Opta)
    w = next(w for w in d["bbc"]["wpisy"] if w[1].startswith("Attempt saved") and "outside the box" in w[1])
    w[1] = w[1].replace("Attempt saved", "Attempt blocked", 1)
    r = s365.mecz_do_bazy(d)
    assert not r["mapa_strzalow"] and r["mapa_bbc_odrzucona"].startswith("celne ")
    assert all(z["staty"]["shots_outside_box"] is None for z in r["zawodnicy"] if z["staty"])
    assert bbc_opta.licz == {"odrzucona": 1}


def test_strzal_za_duzo_albo_obcy_zawodnik_to_brak_latki():
    d = _json("ekstraklasa_4736331.json.gz")
    d2 = copy.deepcopy(d)
    d["bbc"]["wpisy"].insert(5, ["2026-11-28T19:20:00Z", "Attempt missed. Jan Testowy (Motor Lublin) right footed "
                                                       "shot from outside the box misses to the left."])
    assert s365.mecz_do_bazy(d)["mapa_bbc_odrzucona"] == "bez pary: Jan Testowy"
    # strzał więcej u zawodnika z pary → strzały ≠ 365
    w = next(w for w in d2["bbc"]["wpisy"] if w[1].startswith("Attempt missed"))
    d2["bbc"]["wpisy"].append(w[:])
    assert s365.mecz_do_bazy(d2)["mapa_bbc_odrzucona"].startswith("strzały ")


def test_relacja_niepelna_to_brak_latki():
    d = _json("ekstraklasa_4736331.json.gz")
    d["bbc"]["wpisy"] = [w for w in d["bbc"]["wpisy"] if not w[1].startswith(("Match ends", "Second Half ends"))]
    assert s365.mecz_do_bazy(d)["mapa_bbc_odrzucona"] == "relacja niepełna"


def test_strzaly_polowy_samoboj_dogrywka():
    mecz = {"home": "Wisła Kraków", "away": "Motor Lublin", "home_krotka": "Wisła", "away_krotka": "Motor"}
    w = [["1", "First Half begins."],
         ["2", "Attempt saved. Angel Rodado (Wisła Kraków) header from the centre of the box is saved."],
         ["3", "Own Goal by Jan Nowak, Motor Lublin.  Wisła Kraków 1, Motor Lublin 0."],
         ["4", "First Half ends, Wisła Kraków 1, Motor Lublin 0."],
         ["5", "Goal! Wisła Kraków 1, Motor Lublin 1. Karol Czubak (Motor Lublin) right footed shot from "
               "outside the box to the bottom left corner."],
         ["6", "Angel Rodado (Wisła Kraków) hits the bar with a right footed shot from more than 35 yards."],
         ["7", "Second Half ends, Wisła Kraków 1, Motor Lublin 1."],
         ["8", "First Half Extra Time begins Wisła Kraków 1, Motor Lublin 1."],
         ["9", "Attempt missed. Angel Rodado (Wisła Kraków) right footed shot from the box."]]
    s = bbc_opta.strzaly(w, mecz)
    ar = s["home"]["Angel Rodado"]
    assert (ar["shots"], ar["sot"], ar["headed_shots"], ar["headed_sot"], ar["fh_shots"],
            ar["shots_outside_box"], ar["sot_outside_box"]) == (2, 1, 1, 1, 1, 1, 0)
    kc = s["away"]["Karol Czubak"]
    assert (kc["shots"], kc["sot"], kc["sot_outside_box"], kc.get("fh_shots", 0)) == (1, 1, 1, 0)
    assert "Jan Nowak" not in s["away"]
    assert bbc_opta.strzaly(w[1:], mecz) is None          # bez początku meczu


# ------------------------------------------------------------- terminarz ----
def test_mecz_bbc_po_nazwach_i_godzinie(monkeypatch):
    pytania = []

    def falszywe_get(sciezka, **p):
        pytania.append((sciezka, p))
        return _json("bbc_terminarz_20261127.json.gz")
    monkeypatch.setattr(bbc_opta, "_get", falszywe_get)
    ts = 1795798800                                         # 27.11.2026 17:00 UTC
    m = bbc_opta.mecz_bbc(153, ts, "Rakow Czestochowa", "Piast Gliwice")
    assert m == {"id": "s-5f8qj42p2xnnyhiwtvuk8txck", "link": "/sport/football/live/cm93rl7n0nplt",
                 "home": "Raków Częstochowa", "away": "Piast Gliwice", "home_krotka": "Raków", "away_krotka": "Piast"}
    assert pytania[0][1]["selectedStartDate"] == pytania[0][1]["selectedEndDate"] == "2026-11-27"
    assert pytania[0][1]["urn"] == "urn:bbc:sportsdata:football:tournament-collection:collated"
    assert bbc_opta.mecz_bbc(153, ts + 9000, "Gornik Zabrze", "Wisla Plock")["id"] == "s-5gllitbvae6836knz8bv7jf2s"
    assert bbc_opta.mecz_bbc(153, ts, "Legia Warszawa", "Piast Gliwice") is None     # gospodarz się nie zgadza
    assert bbc_opta.mecz_bbc(153, ts + 86400, "Rakow Czestochowa", "Piast Gliwice") is None
    n = len(pytania)
    assert bbc_opta.mecz_bbc(7, ts, "Nottingham Forest", "Chelsea") is None          # liga z mapą w 365
    assert len(pytania) == n


def test_szczegoly_meczu_pyta_bbc_tylko_bez_mapy(monkeypatch):
    d = _json("ekstraklasa_4736331.json.gz")
    pl = _json("mecz_pl_4741988.json.gz")
    odp = {4736331: d, 4741988: pl}

    def falszywe_get(sciezka, **p):
        gid = int(p.get("gameId") or p.get("games"))
        if sciezka == "game/":
            return {"game": odp[gid]["game"]}
        return {"statistics": odp[gid]["stats"].get("h1" if p.get("filterId") == 6 else "all") or []}
    wolania = []
    monkeypatch.setattr(s365, "_get", falszywe_get)
    monkeypatch.setattr(bbc_opta, "pobierz", lambda *a: wolania.append(a) or d["bbc"])
    out = s365.szczegoly_meczu(s365.PRZESUNIECIE + 4736331)
    assert out["bbc"] is d["bbc"] and wolania[0][0] == 153 and wolania[0][2:] == ("Wisla Krakow", "Motor Lublin")
    assert "bbc" not in s365.szczegoly_meczu(s365.PRZESUNIECIE + 4741988)      # Premier League ma mapę
    assert len(wolania) == 1

    def pada(*a):
        raise bbc_opta.Odmowa("BBC odmówiło (403)")
    monkeypatch.setattr(bbc_opta, "pobierz", pada)
    out = s365.szczegoly_meczu(s365.PRZESUNIECIE + 4736331)
    assert "bbc" not in out and bbc_opta.licz["blad"] == 1
    assert not s365.mecz_do_bazy(out)["mapa_strzalow"]


def test_zapytanie_z_naszym_naglowkiem_i_stop_po_odmowie(monkeypatch):
    wyslane = []

    class Odp:
        def __init__(self, kod):
            self.status_code, self.text = kod, "{}"

        def json(self):
            return {}

        def raise_for_status(self):
            pass
    kody = iter([200, 403])
    monkeypatch.setattr(bbc_opta, "ODSTEP_S", 0)
    monkeypatch.setattr(bbc_opta.requests, "get", lambda url, headers, timeout: wyslane.append(headers) or Odp(next(kody)))
    bbc_opta._get("stream", pageNumber=1)
    assert wyslane[0]["User-Agent"] == "footstats-pipeline/1.0" and "impersonate" not in wyslane[0]
    with pytest.raises(bbc_opta.Odmowa):
        bbc_opta._get("stream", pageNumber=2)
    with pytest.raises(bbc_opta.Odmowa):
        bbc_opta._get("stream", pageNumber=3)
    assert len(wyslane) == 2

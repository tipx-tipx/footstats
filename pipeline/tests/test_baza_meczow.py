"""Własna baza meczów (baza_meczow): zapis zwięzły, dopisywanie, zapis miesięcy, indeksy."""

import copy
import gzip
import json
from pathlib import Path

import pytest

from footstats import baza_meczow as B
from footstats import supa
from footstats.sources import fotmob

DANE = Path(__file__).parent / "data" / "fotmob"
PLIKI = ["mecz_pl_5795494.json.gz", "mecz_pen_6275371.json.gz", "mecz_bez_statystyk_1000007990.json.gz"]


def _rek(nazwa):
    return fotmob.mecz_do_bazy(json.load(gzip.open(DANE / nazwa, "rt", encoding="utf-8")))


@pytest.mark.parametrize("plik", PLIKI)
def test_zapis_zwiezly_odtwarza_rekord_co_do_pola(plik):
    r = _rek(plik)
    z = B.spakuj(r)
    assert B.rozpakuj(json.loads(json.dumps(z))) == json.loads(json.dumps(r))


def test_brak_mapy_to_none_nie_zero():
    """Liga bez mapy strzałów: rynki głową / zza pola po odczycie = None."""
    r = _rek("mecz_pl_5795494.json.gz")
    r["mapa_strzalow"] = False
    for z in r["zawodnicy"]:
        if z["staty"]:
            for kod in fotmob.RYNKI_Z_MAPY:
                z["staty"][kod] = None
    po = B.rozpakuj(B.spakuj(r))
    zaw = next(z for z in po["zawodnicy"] if z["staty"])
    assert all(zaw["staty"][k] is None for k in fotmob.RYNKI_Z_MAPY)
    assert zaw["staty"]["fouls_committed"] is not None


def test_klucz_miesiaca():
    assert B.klucz_miesiaca(1793215800) == "fm_baza_202610"      # 28.10.2026


def test_dopisz_nie_nadpisuje_ubozszym():
    r = _rek("mecz_pl_5795494.json.gz")
    baza = {}
    assert B.dopisz(baza, [r]) == {"fm_baza_202610"}
    ubozszy = copy.deepcopy(r)
    ubozszy["mapa_strzalow"] = False
    ubozszy["zawodnicy"] = []
    assert B.dopisz(baza, [ubozszy]) == set()
    assert len(B.rozpakuj(baza[r["id"]])["zawodnicy"]) == len(r["zawodnicy"])


def test_dopisz_nadpisuje_bogatszym():
    r = _rek("mecz_pl_5795494.json.gz")
    ubogi = copy.deepcopy(r)
    ubogi["staty_zawodnikow"] = False
    ubogi["mapa_strzalow"] = False
    baza = {}
    B.dopisz(baza, [ubogi])
    assert B.dopisz(baza, [r]) == {"fm_baza_202610"}
    assert baza[r["id"]]["mapa_strzalow"]


def test_dopisz_pomija_niezakonczone():
    r = _rek("mecz_pl_5795494.json.gz")
    r["status"] = "inprogress"
    baza = {}
    assert B.dopisz(baza, [r]) == set() and baza == {}


def test_wczytaj_odroznia_awarie_od_pustki(monkeypatch):
    odp = {"fm_baza_202609": (None, False), "fm_baza_202610": ({"1": {"ts": 1793215800}}, True),
           "fm_baza_202611": (None, True)}
    monkeypatch.setattr(supa, "get_key_ok", lambda k: odp[k])
    baza, braki = B.wczytaj(list(odp))
    assert set(baza) == {1} and braki == ["fm_baza_202609"]


def test_zapisz_pomija_miesiac_nieprzeczytany(monkeypatch):
    zapisane = {}
    monkeypatch.setattr(supa, "put_key", lambda k, v: zapisane.setdefault(k, v) is not None)
    # zapis czyta świeżą wersję miesiąca tuż przed (etap 6) – tu pusty miesiąc
    monkeypatch.setattr(supa, "get_key_ok", lambda k: (None, True))
    r = _rek("mecz_pl_5795494.json.gz")
    baza = {}
    zm = B.dopisz(baza, [r])
    assert B.zapisz(baza, zm, nieprzeczytane=["fm_baza_202610"]) == {"fm_baza_202610": False}
    assert zapisane == {}
    assert B.zapisz(baza, zm, nieprzeczytane=[]) == {"fm_baza_202610": True}
    assert set(zapisane["fm_baza_202610"]) == {str(r["id"])}


def _dubel_365(r, **zmiany):
    return {**copy.deepcopy(r), "id": B.PRZESUNIECIE_365 + 5, **zmiany}


def test_przesuniecie_365_zgodne_ze_zrodlem():
    from footstats.sources import s365
    assert B.PRZESUNIECIE_365 == s365.PRZESUNIECIE


def test_ten_sam_mecz_z_fotmob_i_365_liczy_sie_raz(monkeypatch):
    """⚑ 07.12: 29 meczów z 1–4.12 było w bazie pod numerem FotMob i 365."""
    r = _rek("mecz_pl_5795494.json.gz")
    dane = {str(r["id"]): B.spakuj(r), str(B.PRZESUNIECIE_365 + 5): B.spakuj(_dubel_365(r, ts=r["ts"] + 900))}
    monkeypatch.setattr(supa, "get_key_ok", lambda k: (dane, True))
    baza, _ = B.wczytaj(["fm_baza_202610"])
    assert set(baza) == {r["id"]}
    # zapis scala ze świeżą wersją klucza – dubel nie wraca
    zapisane = {}
    monkeypatch.setattr(supa, "put_key", lambda k, v: zapisane.update({k: v}) or True)
    B.zapisz(baza, {"fm_baza_202610"}, [])
    assert set(zapisane["fm_baza_202610"]) == {str(r["id"])} and set(baza) == {r["id"]}


def test_dubel_wygrywa_bogatszy_a_inny_mecz_zostaje():
    r = _rek("mecz_pl_5795494.json.gz")
    baza = {r["id"]: B.spakuj({**r, "mapa_strzalow": False}), B.PRZESUNIECIE_365 + 5: B.spakuj(_dubel_365(r))}
    assert B.usun_duble(baza) == 1 and set(baza) == {B.PRZESUNIECIE_365 + 5}
    # ta sama para drużyn innego dnia to inny mecz
    baza = {r["id"]: B.spakuj(r), B.PRZESUNIECIE_365 + 5: B.spakuj(_dubel_365(r, ts=r["ts"] + 3 * 86400))}
    assert B.usun_duble(baza) == 0 and len(baza) == 2


def test_indeksy_druzyn_i_zawodnikow():
    rek = [_rek(p) for p in PLIKI]
    baza = {}
    B.dopisz(baza, rek)
    hd = B.historia_druzyn(baza)
    pl = rek[0]
    assert [r["id"] for r in hd[pl["home"]["id"]]] == [pl["id"]]
    hz = B.historia_zawodnikow(baza)
    mecz, wiersz = hz[207236][0]                       # Xhaka
    assert mecz["id"] == pl["id"] and wiersz["staty"]["fouls_won"] == 3


def test_zmiennik_i_starszy_zapis_bez_tego_pola():
    """Kto za kogo wszedł (superzmiana w rozliczaniu); zapis sprzed 31.10
    (9 pól zawodnika) odtwarza się z None, nie wywraca odczytu."""
    r = _rek("mecz_pl_5795494.json.gz")
    po = {z["pid"]: z for z in r["zawodnicy"]}
    wszedl = next(z for z in r["zawodnicy"] if z["zmiana_za"])
    assert po[wszedl["zmiana_za"]]["zmiana_przez"] == wszedl["pid"]
    assert po[wszedl["zmiana_za"]]["zszedl"] == wszedl["wszedl"]
    z = B.spakuj(r)
    for w in z["zawodnicy"]:
        del w[9:]
    stary = B.rozpakuj(z)
    assert all(w["zmiana_za"] is None and w["zmiana_przez"] is None for w in stary["zawodnicy"])


@pytest.mark.magazyn_produkcyjny
def test_klucze_bazy_w_magazynie_repo():
    """Produkcyjny MAGAZYN (nie pusty z conftestu) kieruje miesiące bazy do repo."""
    assert supa.MAGAZYN.get("fm_baza_202610") == "repo"
    assert supa.MAGAZYN.get("fm_baza_203012") == "repo"
    assert supa.MAGAZYN.get("fm_tozsamosc") == "repo"

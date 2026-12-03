"""365scores jako zastępca FotMob (`sources/s365.py`, 03.12.2026), na prawdziwych odpowiedziach.

  * Everton – Liverpool, Premier League 29.11.2026 (1:1): mecz 365 (`game/`,
    statystyki całości i 1. połowy) i TEN SAM mecz z naszej bazy FotMob
    (`fm_baza_202611`, mecz 5795528) – rekord 365 ma się zgadzać z rekordem
    FotMob w numerach (przez most) i w liczbach rynków,
  * Tottenham – Fulham, Premier League 03.12.2026 przed meczem (skład
    przewidywany, niedostępni, sędzia),
  * terminarz 29.11.2026 (wycinek: Premier League, Serie A, dwa przełożone).
"""

import gzip
import json
from pathlib import Path

import pytest

from footstats import baza_meczow
from footstats import tozsamosc as T
from footstats.sources import s365, wlasny_statshub as W

DANE = Path(__file__).parent / "data" / "s365"
P = s365.PRZESUNIECIE


def _json(nazwa):
    return json.load(gzip.open(DANE / nazwa, "rt", encoding="utf-8"))


def _most_pl(fm_rekord=None):
    m = s365.Most({"druzyny": {"107": [8668, "Everton"], "108": [8650, "Liverpool"],
                               "114": [8586, "Tottenham Hotspur"], "120": [9879, "Fulham"]},
                   "ligi": {"7": [47, 47, "Premier League", "ENG"]}})
    m.przygotuj({5795528: fm_rekord or _json("fm_rekord_5795528.json.gz")})
    return m


@pytest.fixture(autouse=True)
def _czysty_most():
    stary = s365.most()
    yield
    s365.ustaw_most(stary)


@pytest.fixture()
def everton():
    fm = _json("fm_rekord_5795528.json.gz")
    m = _most_pl(fm)
    s365.ustaw_most(m)
    return s365.mecz_do_bazy(_json("mecz_pl_4741988.json.gz")), baza_meczow.rozpakuj(fm), m


# ------------------------------------------------------------------ mecz ----
def test_mecz_numery_w_przestrzeni_fotmob(everton):
    r, fm, _ = everton
    assert r["id"] == P + 4741988
    assert (r["home"], r["away"]) == ({"id": 8668, "name": "Everton"}, {"id": 8650, "name": "Liverpool"})
    assert (r["liga_id"], r["liga_grupa"], r["liga"], r["kraj"]) == (47, 47, "Premier League", "ENG")
    assert r["status"] == "finished" and r["powod"] == "FT"
    assert r["gole"] == fm["gole"] == [1, 1] and r["gole90"] == [1, 1]
    assert r["staty_zawodnikow"] and r["mapa_strzalow"]
    # sędzia połączony z numerem FotMob po nazwisku (bilans FotMob zostaje w W)
    assert r["sedzia"]["id"] == fm["sedzia"]["id"] == 1001072180


def test_zawodnicy_maja_numery_i_nazwiska_fotmob(everton):
    r, fm, most = everton
    fz = {z["pid"]: z for z in fm["zawodnicy"]}
    assert len(r["zawodnicy"]) == len(fm["zawodnicy"]) == 40
    for z in r["zawodnicy"]:
        assert z["pid"] in fz, z["name"]
        assert z["name"] == fz[z["pid"]]["name"]          # mapa tożsamości porównuje nazwisko
        assert abs(z["minuty"] - fz[z["pid"]]["minuty"]) <= 1
        assert z["start"] == fz[z["pid"]]["start"]
    assert most.licz["zawodnik_para_kadra"] == 40 and most.zmieniony


def test_rynki_zawodnikow_jak_fotmob(everton):
    """Strzały, celne, zza pola, głową, 1. połowa, faule, kartki, spalone –
    na 40 zawodnikach jedna różnica (celny Dewsbury-Halla: 365 „zablokowany”)."""
    r, fm, _ = everton
    fz = {z["pid"]: z for z in fm["zawodnicy"]}
    rozne = []
    for z in r["zawodnicy"]:
        for k in ("shots", "sot", "shots_outside_box", "sot_outside_box", "headed_shots", "headed_sot",
                  "fh_shots", "fh_sot", "fouls_committed", "fouls_won", "yellow_card", "red_card", "offsides"):
            if (z["staty"] or {}).get(k) != (fz[z["pid"]]["staty"] or {}).get(k):
                rozne.append((z["name"], k))
    assert rozne == [("Kiernan Dewsbury-Hall", "sot")]


def test_zmiany_kto_za_kogo(everton):
    r, _, _ = everton
    po_nazwie = {z["name"]: z for z in r["zawodnicy"]}
    nr = {z["name"]: z["pid"] for z in r["zawodnicy"]}
    # 365 zapisuje zmianę u wchodzącego: Armstrong za Hackneya w 73.
    assert po_nazwie["Harrison Armstrong"]["wszedl"] == 73
    assert po_nazwie["Harrison Armstrong"]["zmiana_za"] == nr["Hayden Hackney"]
    assert po_nazwie["Hayden Hackney"]["zszedl"] == 73
    assert po_nazwie["Hayden Hackney"]["zmiana_przez"] == nr["Harrison Armstrong"]
    # niewykorzystany rezerwowy w meczu ze statystykami: jawne zera
    assert po_nazwie["Tom King"]["minuty"] == 0 and po_nazwie["Tom King"]["staty"]["shots"] == 0.0


def test_druzyny_calosc_polowy_i_czas_regularny(everton):
    r, fm, _ = everton
    for t in ("8668", "8650"):
        a, b = r["druzyny"][t], fm["druzyny"][t]
        for k in ("shots", "sot", "corners", "fouls", "yellow_cards", "red_cards", "offsides", "shots_outside_box"):
            assert a["all"][k] == b["all"][k], (t, k)
            assert a["h1"][k] == b["h1"][k], (t, k, "h1")
            # bez dogrywki 2. połowa = całość − 1. połowa (jedno zapytanie mniej)
            assert a["h2"][k] == b["h2"][k], (t, k, "h2")
            assert a["reg"][k] == a["all"][k]
        assert "possession" not in a["h2"]
    # odbiory drużyny = próby („10/23”) – jak suma zawodników FotMob
    assert r["druzyny"]["8668"]["all"]["tackles"] == fm["druzyny"]["8668"]["all"]["tackles"] == 23.0


def test_mapa_strzalow_w_metrach_fotmob(everton):
    r, fm, _ = everton
    assert len(r["strzaly"]) == len(fm["strzaly"]) == 35
    # z pola karnego zgodnie z flagą FotMob na każdym strzale tego meczu
    assert sorted((s[0], s[8]) for s in r["strzaly"]) == sorted((s[0], s[8]) for s in fm["strzaly"])
    s = r["strzaly"][0]
    assert s[:2] == [950474, 8668] and s[4:6] == ["FreeKick", "RightFoot"]
    # sofascore'owa skala z metrów FotMob (bank stylu, `fetch_event_shotmap`)
    sx, _sy = W._wspolrzedne_sofascore(s[2], s[3], bool(s[8]))
    assert 15 < sx < 25


def test_zapis_zwiezly_odtwarza_rekord(everton):
    r, _, _ = everton
    assert baza_meczow.rozpakuj(baza_meczow.spakuj(r)) == r


def test_mapa_niepelna_to_brak_mapy():
    """Liga z samymi golami w chartEvents: rynki z mapy = None (brak danych),
    strzały ze statystyk zawodników."""
    s365.ustaw_most(_most_pl())
    d = _json("mecz_pl_4741988.json.gz")
    zd = d["game"]["chartEvents"]["events"]
    d["game"]["chartEvents"]["events"] = [e for e in zd if (e.get("outcome") or {}).get("id") == 0]
    r = s365.mecz_do_bazy(d)
    assert not r["mapa_strzalow"] and r["strzaly"] == []
    z = next(z for z in r["zawodnicy"] if z["name"] == "Thierno Barry")
    assert z["staty"]["shots"] >= 1 and z["staty"]["headed_shots"] is None


def test_w_polu_karnym():
    assert s365._w_polu(90, 50) and s365._w_polu(83.0, 21)
    assert not s365._w_polu(82.9, 50)            # zza pola
    assert not s365._w_polu(95, 10)              # z boku przy linii końcowej
    assert not s365._w_polu(None, 50)


# ---------------------------------------------------------- przed meczem ----
def test_przed_meczem_sklad_przewidywany_i_niedostepni():
    s365.ustaw_most(_most_pl())
    d = s365.przytnij(_json("przed_4741972.json.gz"))
    assert d["general"] == {"matchId": P + 4741972, "parentLeagueId": 47, "leagueId": 47}
    assert d["header"]["teams"] == [{"id": 8586}, {"id": 9879}]
    lu = d["content"]["lineup"]
    assert lu["lineupType"] == "predicted"            # NotConfirmed + 11 w składzie
    assert len(lu["homeTeam"]["starters"]) == len(lu["awayTeam"]["starters"]) == 11
    nied = lu["homeTeam"]["unavailable"]
    assert len(nied) == 7                              # 5 Missing + 2 Doubtful
    assert sum(1 for u in nied if u["unavailability"]["expectedReturn"] == "Doubtful") >= 2
    assert d["content"]["matchFacts"]["infoBox"]["Referee"]["text"] == "P. Tierney"
    # kształt czytany przez własny statshub: wątpliwy = dayToDay, reszta = out
    wpisy = [W.niedostepny_statshub(u, T.Tozsamosc(), 17) for u in nied]
    assert {w["status"] for w in wpisy} == {"dayToDay", "out"}
    assert W.swieze_przed_meczem({"dane": d, "pobrano": 0}, start=10 ** 10, teraz=10 ** 10 - 7200) is False


# ------------------------------------------------------------- terminarz ----
def test_mecze_dnia_ksztalt_fotmob(monkeypatch):
    s365.ustaw_most(_most_pl())
    pytania = []

    def falszywe_get(sciezka, **params):
        pytania.append((sciezka, params))
        return _json("dzien_20261129.json.gz")
    monkeypatch.setattr(s365, "_get", falszywe_get)
    mecze = s365.mecze_dnia("20261129")
    assert pytania == [("games/allscores/", {"sports": 1, "startDate": "29/11/2026", "endDate": "29/11/2026",
                                             "onlyMajorGames": "false", "withTop": "true"})]
    ev = next(m for m in mecze if m["gid"] == 4741988)
    assert ev == {"id": P + 4741988, "gid": 4741988, "start_ts": 1795953600, "home_id": 8668, "home": "Everton",
                  "away_id": 8650, "away": "Liverpool", "liga_id": 47, "liga_grupa": 47, "liga": "Premier League",
                  "kraj": "ENG", "status": "finished", "powod": "FT"}
    # drużyna i liga bez pary w moście → numery 365 z przesunięciem
    serie_a = next(m for m in mecze if m["home"] == "Udinese")
    assert serie_a["liga_id"] == P + 17 and serie_a["home_id"] > P
    assert {m["status"] for m in mecze if m["home"] in ("Stallion", "Jedinstvo BP")} == {"postponed"}


@pytest.mark.parametrize("tekst,grupa,oczek", [
    ("Ended", 4, ("finished", "FT")), ("After ET", 4, ("finished", "AET")),
    ("After Penalties", 4, ("finished", "Pen")), ("Just Ended", 4, ("finished", "FT")),
    ("Postponed", 4, ("postponed", "PP")), ("Cancelled", 4, ("canceled", "Can")),
    ("Awarded", 4, ("canceled", "Can")), ("Abandoned", 4, ("abandoned", "Ab")),
    ("Scheduled", 2, ("notstarted", "")), ("2nd Half", 3, ("inprogress", "")),
    ("Coś nowego", 4, ("inprogress", "coś nowego")),
])
def test_status_meczu(tekst, grupa, oczek):
    assert s365.status_meczu({"statusText": tekst, "statusGroup": grupa}) == oczek


# ------------------------------------------------------------------ most ----
def test_most_zawodnik_kadra_nazwa_i_brak():
    m = s365.Most({"druzyny": {"1": [10, "A"]}})
    m.przygotuj({1: {"zawodnicy": [[501, "Jan Kowalski", 10], [502, "Adam Nowak", 10],
                                   [601, "Zbigniew Bąk", 20]], "sedzia": None}})
    assert m.zawodnik(9001, "J. Kowalski", 10) == (501, "Jan Kowalski")        # inicjał + nazwisko
    assert m.zawodnik(9002, "Zbigniew Bak", 10) == (601, "Zbigniew Bąk")       # transfer: jedyna pełna nazwa
    assert m.zawodnik(9003, "Ktoś Inny", 10) == (P + 9003, "Ktoś Inny")        # bez pary – numer 365
    assert m.zawodnicy[9003] == 0
    # decyzja stała – drugi raz bez szukania, a numer FotMob nie idzie do dwóch osób
    assert m.zawodnik(9001, "Jan Kowalski", 10) == (501, "Jan Kowalski")
    assert m.zawodnik(9004, "Jan Kowalski", 10) == (P + 9004, "Jan Kowalski")


def test_most_bez_bazy_nie_decyduje():
    m = s365.Most()
    assert m.zawodnik(7, "Jan Kowalski", 10) == (P + 7, "Jan Kowalski")
    assert 7 not in m.zawodnicy and not m.zmieniony


def test_most_scal_zostawia_nasze_decyzje():
    a = s365.Most({"zawodnicy": {"1": [10, "X"]}})
    a.scal(s365.Most({"zawodnicy": {"1": [11, "Y"], "2": 0}, "druzyny": {"5": [50, "Z"]}}))
    assert a.zawodnicy == {1: [10, "X"], 2: 0} and a.druzyny == {5: [50, "Z"]}


def test_zbuduj_most_z_meczow_w_obu_zrodlach():
    baza, mecze = {}, []
    druzyny = [(100 + i, 900 + i) for i in range(6)]          # (FotMob, 365)
    n = 0
    for dzien in range(3):
        for i in range(0, 6, 2):
            (fh, sh), (fa, sa) = druzyny[(i + dzien) % 6], druzyny[(i + 1 + 2 * dzien) % 6]
            if fh == fa:
                continue
            ts = 1_795_000_000 + dzien * 86400 + i * 3600
            n += 1
            baza[n] = {"ts": ts, "status": "finished", "home": {"id": fh, "name": f"Klub {fh}"},
                       "away": {"id": fa, "name": f"Klub {fa}"}, "liga_id": 47, "liga_grupa": 47,
                       "liga": "Premier League", "kraj": "ENG"}
            mecze.append({"id": 5000 + n, "start_ts": ts, "home_id": sh, "away_id": sa, "home": "x", "away": "y",
                          "liga_id": 7, "liga_grupa": 7, "status": "finished"})
    m, raport = s365.zbuduj_most(mecze, baza)
    assert {c: v[0] for c, v in m.druzyny.items()} == {s: f for f, s in druzyny}
    assert m.ligi[7] == [47, 47, "Premier League", "ENG"]
    assert raport["druzyny_razem"] == 6


# ------------------------------------------------- własny statshub na 365 ----
def test_numer_meczu_typu_na_365(monkeypatch):
    """Typ sprzed przełączenia: mecz FotMob w bazie → numer FotMob; mecz
    FotMob bez bazy → None (szukany w terminarzu 365); para 365 → numer 365."""
    monkeypatch.setenv("DOSTAWCA_MECZOW", "365")
    t = T.Tozsamosc({"mecze": {"5795528": 14000000, str(P + 4889519): T.zastepczy(6300000)}})
    baza = {5795528: {}, 6000001: {}}
    assert W._numer_fm(t, T.zastepczy(6000001), baza) == 6000001
    assert W._numer_fm(t, T.zastepczy(6300001), baza) is None
    assert W._numer_fm(t, T.zastepczy(6300000), baza) == P + 4889519
    assert W._numer_fm(t, 14000000, baza) == 5795528
    assert W._numer_fm(t, T.zastepczy(P + 4741988), baza) == P + 4741988
    monkeypatch.setenv("DOSTAWCA_MECZOW", "fotmob")
    assert W._numer_fm(t, T.zastepczy(6300001), baza) == 6300001


def test_dopasuj_mecz_365_do_typu_fotmob():
    """Mecz 365 łączy się z typem FotMob (zastępczym) po nazwach i starcie –
    także drużyna bez pary Sofascore (nazwa z terminarza), a mecz Sofascore
    zajęty przez parę FotMob nie blokuje pary 365."""
    t = T.Tozsamosc({"druzyny": {"8668": 3, "8650": 44}, "mecze": {"5795528": 14000000}})
    nazwy = {3: "Everton", 44: "Liverpool"}
    znane = [(14000000, 1795953600, "Everton", "Liverpool"),
             (T.zastepczy(6300000), 1796000000, "Wieczysta Kraków", "Legia Warszawa")]
    mecze = [{"id": P + 4741988, "start_ts": 1795953600, "home_id": 8668, "away_id": 8650},
             {"id": P + 1, "start_ts": 1796000000, "home_id": P + 77, "away_id": P + 78,
              "home": "Wieczysta Krakow", "away": "Legia Warszawa"}]
    n, licz = T.dopasuj_mecze_znane(t, mecze, znane, nazwy, tylko_od=P, nazwy_z_meczu=True)
    assert n == 2 and t.mecze[P + 4741988] == 14000000 and t.mecze[P + 1] == T.zastepczy(6300000)
    # bez parametrów 365 – jak dotąd: Sofascore zajęty, drużyny bez pary pomijane
    t2 = T.Tozsamosc({"druzyny": {"8668": 3, "8650": 44}, "mecze": {"5795528": 14000000}})
    assert T.dopasuj_mecze_znane(t2, mecze, znane, nazwy)[0] == 0


def test_znane_do_dopasowania_na_365(monkeypatch):
    monkeypatch.setenv("DOSTAWCA_MECZOW", "365")
    ksiega = {"a": {"mecz_id": T.zastepczy(6000001), "kickoff_ts": 2_000_000_000, "mecz": "A – B"},
              "b": {"mecz_id": T.zastepczy(6300001), "kickoff_ts": 2_000_000_000, "mecz": "C – D"},
              "c": {"mecz_id": T.zastepczy(P + 5), "kickoff_ts": 2_000_000_000, "mecz": "E – F"},
              "d": {"mecz_id": 14000001, "kickoff_ts": 2_000_000_000, "mecz": "G – H"}}
    znane = W.znane_do_dopasowania([], ksiega, {6000001: {}}, od_ts=0)
    assert sorted(z[0] for z in znane) == sorted([T.zastepczy(6300001), 14000001])


def test_sedzia_bez_bilansu_nie_kasuje_bilansu_fotmob():
    t = T.Tozsamosc()
    z = W.Zrodlo(t, {}, {}, {})
    stary = {"id": 1, "ts": 1000, "status": "finished", "home": {"id": 1, "name": "A"},
             "away": {"id": 2, "name": "B"}, "sedzia": {"id": 77, "nazwa": "Ref", "kraj": "X", "m": 10,
                                                         "zk": 4.0, "ck": 1, "k": 2}, "zawodnicy": []}
    nowy = {**stary, "id": P + 5, "ts": 2000, "sedzia": {"id": 77, "nazwa": "Ref", "kraj": None}}
    for r in (nowy, stary):                       # kolejność w bazie dowolna
        z._dodaj_mecz_fm(r)
    sid = T.zastepczy(77)
    assert z.fetch_referee(sid)["m"] == 10 and z._sedziowie[sid]["ost"] == 2000

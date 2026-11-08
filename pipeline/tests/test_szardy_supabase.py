# -*- coding: utf-8 -*-
"""DUŻY KLUCZ ZAPISYWANY W CZĘŚCIACH (2026-08-19).

Zapis do `app_data` rośnie w czasie SZYBCIEJ NIŻ LINIOWO wraz z payloadem —
zmierzone upserty tej samej struktury: 8 MB → 7,8 s, 10 MB → 23,2 s,
12 MB → 34,8 s, 14 MB → HTTP 500 (57014 „canceling statement due to statement
timeout"). Trzy nasze najcięższe klucze siedziały w tym paśmie: `trend_lib`
(14,0 MB), `typy_log` (12,4 MB) i `players` (9,1 MB) — ten ostatni wywalał
CAŁY cykl po 36 minutach liczenia, bo `cycle.py` robi z porażki pushu
RuntimeError.

Testujemy trzy rzeczy, każda odpowiada innej klasie awarii:
  1. duży payload w ogóle idzie w kawałkach i wraca w całości,
  2. marker powstaje DOPIERO po częściach (inaczej czytelnik zobaczyłby
     nowy nagłówek nad starymi danymi),
  3. brak choćby jednej części to AWARIA ODCZYTU, nie pusty klucz — bo
     wołający dopisuje do historii i zapisuje ją z powrotem.
"""
import copy
import json

import pytest

from footstats import supa


class _Odp:
    def __init__(self, status: int, dane=None):
        self.status_code = status
        self._dane = dane if dane is not None else []
        self.text = "…"

    def json(self):
        return self._dane


class _Baza:
    """Atrapa `app_data`: pamięta klucze i kolejność zapisów."""

    def __init__(self, zawartosc: dict | None = None):
        self.dane: dict = dict(zawartosc or {})
        self.kolejnosc: list[str] = []
        self.padaja: set[str] = set()

    # --- podpięcie pod curl_cffi ---------------------------------------
    def post(self, url, headers=None, data=None, **kw):
        wiersze = json.loads(data)
        for w in wiersze:
            if w["key"] in self.padaja:
                return _Odp(500, {"code": "57014"})
            self.dane[w["key"]] = w["payload"]
            self.kolejnosc.append(w["key"])
        return _Odp(201)

    def get(self, url, headers=None, **kw):
        if "key=like." in url:
            wzor = url.split("key=like.")[1].split("&")[0].rstrip("*")
            trafione = [k for k in self.dane if k.startswith(wzor)]
            if "select=key,payload" in url:
                return _Odp(200, [{"key": k, "payload": self.dane[k]}
                                  for k in trafione])
            return _Odp(200, [{"key": k} for k in trafione])
        klucz = url.split("key=eq.")[1].split("&")[0]
        if klucz not in self.dane:
            return _Odp(200, [])
        return _Odp(200, [{"payload": self.dane[klucz]}])

    def delete(self, url, headers=None, **kw):
        klucz = url.split("key=eq.")[1].split("&")[0]
        self.dane.pop(klucz, None)
        return _Odp(204)


@pytest.fixture()
def baza(monkeypatch):
    monkeypatch.setenv("SUPABASE_URL", "https://x.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_KEY", "k")
    monkeypatch.setattr(supa.time, "sleep", lambda _: None)
    b = _Baza()
    monkeypatch.setattr(supa.requests, "post", b.post)
    monkeypatch.setattr(supa.requests, "get", b.get)
    monkeypatch.setattr(supa.requests, "delete", b.delete)
    return b


def _ksiega(n: int) -> dict:
    """Payload w kształcie prawdziwej księgi typów."""
    return {f"{i}:zawodnik:sot:0.5:powyzej": {
        "mecz": "Drużyna A – Drużyna B", "kurs": 1.85, "p_model": 0.71,
        "podmiot": f"Zawodnik {i}", "rynek": "sot", "czynniki": ["forma", "rywal"],
    } for i in range(n)}


def _duzy(monkeypatch, ile_czesci: int = 3) -> dict:
    """Księga na tyle ciężka, że musi pójść w `ile_czesci` kawałkach."""
    ksiega = _ksiega(400)
    waga = supa.waga(ksiega)
    monkeypatch.setattr(supa, "PROG_SZARDU", waga // 2)
    monkeypatch.setattr(supa, "CEL_CZESCI", waga // ile_czesci + 1)
    return ksiega


def test_maly_klucz_idzie_jak_dotad(baza):
    assert supa.put_key("meta", {"ts": 1}) is True
    assert baza.dane == {"meta": {"ts": 1}}
    assert supa.get_key_ok("meta") == ({"ts": 1}, True)


def test_duzy_klucz_wraca_w_calosci(baza, monkeypatch):
    ksiega = _duzy(monkeypatch)
    assert supa.put_key("typy_log", ksiega) is True
    assert supa.ile_czesci(baza.dane["typy_log"]) is not None, \
        "pod głównym kluczem powinien zostać marker, nie dane"
    assert supa.get_key_ok("typy_log") == (ksiega, True)


def test_lista_tez_wraca_w_kolejnosci(baza, monkeypatch):
    zawodnicy = [{"id": i, "nazwa": f"Zawodnik {i}", "forma": {"shots": [1] * 20}}
                 for i in range(300)]
    waga = supa.waga(zawodnicy)
    monkeypatch.setattr(supa, "PROG_SZARDU", waga // 2)
    monkeypatch.setattr(supa, "CEL_CZESCI", waga // 3 + 1)
    assert supa.put_key("players", zawodnicy) is True
    odczyt, ok = supa.get_key_ok("players")
    assert ok and odczyt == zawodnicy       # kolejność też, nie tylko zawartość


def test_marker_powstaje_DOPIERO_po_czesciach(baza, monkeypatch):
    """Odwrotna kolejność zostawiałaby czytelnikowi nagłówek bez treści."""
    ksiega = _duzy(monkeypatch)
    supa.put_key("typy_log", ksiega)
    assert baza.kolejnosc[-1] == "typy_log", \
        "marker musi być ostatni — inaczej czytelnik trafia na niekomplet"
    assert all(k.startswith("typy_log__cz") for k in baza.kolejnosc[:-1])


def test_padnieta_czesc_nie_rusza_glownego_klucza(baza, monkeypatch):
    ksiega = _duzy(monkeypatch)
    baza.dane["typy_log"] = _ksiega(5)          # poprzednia, spójna wersja
    baza.padaja = {"typy_log__cz01"}
    assert supa.put_key("typy_log", ksiega) is False
    assert baza.dane["typy_log"] == _ksiega(5), \
        "gdy część nie doszła, pod kluczem ma zostać STARA całość"


def test_brak_czesci_to_awaria_odczytu_a_nie_pustka(baza, monkeypatch):
    """Najgroźniejszy przypadek: wołający dopisuje do historii i zapisuje ją
    z powrotem — sklejona połowa skończyłaby się skasowaniem reszty."""
    ksiega = _duzy(monkeypatch)
    supa.put_key("typy_log", ksiega)
    baza.dane.pop("typy_log__cz01")
    assert supa.get_key_ok("typy_log") == (None, False)


def test_schudniety_klucz_sprzata_po_sobie(baza, monkeypatch):
    ksiega = _duzy(monkeypatch)
    supa.put_key("typy_log", ksiega)
    assert [k for k in baza.dane if "__cz" in k]
    # ta sama nazwa, ale payload już mieści się w limicie
    monkeypatch.setattr(supa, "PROG_SZARDU", 4_000_000)
    assert supa.put_key("typy_log", {"a": 1}) is True
    assert [k for k in baza.dane if "__cz" in k] == [], \
        "kawałki bez czytelnika zostałyby w bazie na zawsze"
    assert supa.get_key_ok("typy_log") == ({"a": 1}, True)


def test_mniej_czesci_niz_poprzednio_kasuje_ogon(baza, monkeypatch):
    supa.put_key("typy_log", _duzy(monkeypatch, ile_czesci=4))
    bylo = sorted(k for k in baza.dane if "__cz" in k)
    supa.put_key("typy_log", _duzy(monkeypatch, ile_czesci=2))
    jest = sorted(k for k in baza.dane if "__cz" in k)
    assert len(jest) < len(bylo)
    assert supa.get_key_ok("typy_log")[1] is True


def test_bezpiecznik_wagi_dziala_na_sklejonej_calosci(baza, monkeypatch):
    """`put_key_bezpiecznie` porównuje wagi — musi widzieć całość, nie kawałek,
    inaczej każdy szardowany klucz wyglądałby na gwałtownie schudnięty."""
    ksiega = _duzy(monkeypatch)
    supa.put_key("typy_log", ksiega)
    assert supa.put_key_bezpiecznie("typy_log", _ksiega(3)) is False
    assert supa.get_key_ok("typy_log") == (ksiega, True)


def test_payload_nie_do_podzialu_leci_jak_stal(baza, monkeypatch):
    monkeypatch.setattr(supa, "PROG_SZARDU", 5)
    assert supa.put_key("kupony_profil", "zbalansowany") is True
    assert supa.get_key_ok("kupony_profil") == ("zbalansowany", True)


def test_jeden_gruby_element_tez_sie_dzieli(baza, monkeypatch):
    """Kopia księgi to `{"ts": …, "log": {cała księga}}` — podział „po
    wierzchu" dałby kawałek równy oryginałowi i zapis padłby tak samo."""
    kopia = {"ts": 1787112204, "log": _ksiega(400)}
    waga = supa.waga(kopia)
    monkeypatch.setattr(supa, "PROG_SZARDU", waga // 2)
    monkeypatch.setattr(supa, "CEL_CZESCI", waga // 4)
    assert supa.put_key("typy_log_kopia", kopia) is True
    kawalki = [v for k, v in baza.dane.items() if "__cz" in k]
    assert len(kawalki) > 1
    assert all(supa.waga(k) <= supa.PROG_SZARDU for k in kawalki), \
        "żaden kawałek nie może przekroczyć progu — inaczej cały podział jest bez sensu"
    assert supa.get_key_ok("typy_log_kopia") == (kopia, True)


def test_glebokie_scalanie_nie_gubi_stempla(baza, monkeypatch):
    """`ts` siedzi w innym kawałku niż większość księgi — musi przetrwać."""
    kopia = {"ts": 42, "log": _ksiega(400)}
    waga = supa.waga(kopia)
    monkeypatch.setattr(supa, "PROG_SZARDU", waga // 2)
    monkeypatch.setattr(supa, "CEL_CZESCI", waga // 5)
    supa.put_key("typy_log_kopia", kopia)
    odczyt, ok = supa.get_key_ok("typy_log_kopia")
    assert ok and odczyt["ts"] == 42 and len(odczyt["log"]) == 400


def test_gruby_element_listy_wraca_w_calosci(baza, monkeypatch):
    """Incydent 2026-09-21: dzień Skuteczności z 4047 typami ważył więcej niż
    kawałek. `_potnij` ciął go W ŚRODKU i owijał podkawałki w `[pod]`, a
    `sklej_czesci` dopisywał je do listy jako osobne „dni" bez pola `dzien`
    — strona /model padała na `dzien.split`. Element listy nie ma klucza,
    pod którym dałoby się go skleić, więc jedzie w całości."""
    dni = [
        {"dzien": "2026-09-21", "rozliczone": 1, "typy": [{"mecz": "A – B"}]},
        {"dzien": "2026-09-20", "rozliczone": 400, "typy": list(_ksiega(400).values())},
        {"dzien": "2026-09-19", "rozliczone": 2, "typy": [{"mecz": "C – D"}]},
    ]
    payload = {"skutecznosc_dzienna": dni, "podsumowanie": {"n": 403}}
    waga = supa.waga(payload)
    monkeypatch.setattr(supa, "PROG_SZARDU", waga // 2)
    monkeypatch.setattr(supa, "CEL_CZESCI", waga // 4)
    assert supa.put_key("typy_wyniki", payload) is True
    odczyt, ok = supa.get_key_ok("typy_wyniki")
    assert ok and odczyt == payload
    assert [d["dzien"] for d in odczyt["skutecznosc_dzienna"]] == \
        ["2026-09-21", "2026-09-20", "2026-09-19"]


def test_kawalki_nie_sklejajace_sie_w_oryginal_nie_ida_do_bazy(baza, monkeypatch):
    """Strażnik na przyszłość: jakikolwiek błąd cięcia ma zatrzymać zapis
    GŁOŚNO, a pod kluczem ma zostać poprzednia, spójna wersja."""
    stara = {"skutecznosc_dzienna": [{"dzien": "2026-09-19", "roi_flat": 1.0}]}
    assert supa.put_key("typy_wyniki", stara) is True
    nowa = {"skutecznosc_dzienna": [{"dzien": "2026-09-20", "roi_flat": 2.0},
                                    {"dzien": "2026-09-21", "roi_flat": 3.0}]}
    monkeypatch.setattr(supa, "PROG_SZARDU", 5)
    monkeypatch.setattr(supa, "_potnij", lambda p: [
        {"skutecznosc_dzienna": [{"roi_flat": 2.0}]},          # dzień bez daty
        {"skutecznosc_dzienna": [{"dzien": "2026-09-20"}]},
    ])
    assert supa.put_key("typy_wyniki", nowa) is False
    assert supa.get_key_ok("typy_wyniki") == (stara, True)
    assert not [k for k in baza.dane if "__cz" in k], "żaden kawałek nie wyszedł"


def test_kontrola_kawalkow_nie_rusza_payloadu(baza, monkeypatch):
    """Sklejanie na próbę dopisuje listy w miejscu — musi pracować na kopii,
    inaczej sam pomiar podwoiłby listy w payloadzie, który potem jedzie."""
    dni = [{"dzien": f"2026-09-{d:02d}", "typy": list(_ksiega(60).values())}
           for d in range(10, 20)]
    payload = {"skutecznosc_dzienna": dni}
    wzor = copy.deepcopy(payload)
    waga = supa.waga(payload)
    monkeypatch.setattr(supa, "PROG_SZARDU", waga // 2)
    monkeypatch.setattr(supa, "CEL_CZESCI", waga // 4)
    assert supa.put_key("typy_wyniki", payload) is True
    assert payload == wzor
    assert supa.get_key_ok("typy_wyniki") == (wzor, True)


def _linie_dnia(n: int) -> dict:
    """Payload w kształcie `linie_dnia` w2 (zaw, forma, druzyny, linie)."""
    return {
        "w": 2, "prog": 0.5,
        "zaw": {str(i): [f"Zawodnik {i}", "M", "Drużyna", True, [[20400, i % 7]]]
                for i in range(n)},
        "forma": {f"{i}|shots": [[1, 2, 0, 3, 1, 2, 2, 0, 1, 4], [90] * 10, None]
                  for i in range(n)},
        "druzyny": [f"Rywal {j}" for j in range(7)],
        "linie": [[4000000000 + i // 20, i, "shots", 1.5, 1.9, 2.0] for i in range(n)],
    }


def test_prog_klucza_nizszy_od_globalnego(monkeypatch):
    """08.11: `linie_dnia` tnie się od własnego progu, reszta jak dotąd;
    globalny próg mniejszy od klucza wygrywa (testy go zmniejszają)."""
    monkeypatch.setattr(supa, "PROG_SZARDU_KLUCZY", {"linie_dnia": 800_000})
    assert supa.prog_szardu("linie_dnia") == 800_000
    assert supa.cel_czesci("linie_dnia") == 800_000
    assert supa.prog_szardu("players") == supa.PROG_SZARDU
    assert supa.cel_czesci("players") == supa.CEL_CZESCI
    monkeypatch.setattr(supa, "PROG_SZARDU", 500)
    assert supa.prog_szardu("linie_dnia") == 500


def test_linie_dnia_ida_w_czesciach_od_wlasnego_progu(baza, monkeypatch):
    """Klucz poniżej globalnego progu, ale ponad progiem `linie_dnia` – idzie
    w częściach nie cięższych od celu i wraca bit w bit (także kolejność linii
    i numery rywali w `druzyny`, do których odwołuje się `zaw`)."""
    linie = _linie_dnia(600)
    waga = supa.waga(linie)
    assert waga < supa.PROG_SZARDU
    cel = waga // 3
    monkeypatch.setattr(supa, "PROG_SZARDU_KLUCZY", {"linie_dnia": cel})
    assert supa.put_key("linie_dnia", linie) is True
    ile = supa.ile_czesci(baza.dane["linie_dnia"])
    assert ile is not None and ile >= 3
    for nr in range(ile):
        cz = baza.dane[supa.klucz_czesci("linie_dnia", nr)]
        assert supa.waga(cz) <= cel * 1.05, f"część {nr} cięższa od celu"
    assert supa.get_key_ok("linie_dnia") == (linie, True)
    # ten sam payload pod innym kluczem jedzie w całości
    assert supa.put_key("matches", linie) is True
    assert supa.ile_czesci(baza.dane["matches"]) is None


def test_linie_dnia_po_odchudzeniu_wracaja_w_calosci(baza, monkeypatch):
    """Sobota w częściach, niedziela mała: pod kluczem cały payload, stare
    części sprzątnięte (strona czyta główny klucz – marker by ją zmylił)."""
    duze, male = _linie_dnia(600), _linie_dnia(20)
    monkeypatch.setattr(supa, "PROG_SZARDU_KLUCZY",
                        {"linie_dnia": supa.waga(duze) // 3})
    assert supa.put_key("linie_dnia", duze) is True
    assert supa.put_key("linie_dnia", male) is True
    assert baza.dane["linie_dnia"] == male
    assert not [k for k in baza.dane if k.startswith("linie_dnia__cz")]

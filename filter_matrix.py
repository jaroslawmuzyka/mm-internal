"""
Matryca linkowania wewnetrznego dla KATEGORII FILTROWANYCH (max 20 linkow na
strone, kazdy z anchorem). Dziala obok linking_engine.py i go nie zmienia.
W aplikacji uzywa go filter_ui.py; z wiersza polecen:

  python filter_matrix.py --dane <folder> --wynik <plik.xlsx>

Folder z danymi:
  crawl.xlsx                              eksport Internal HTML (jak w app.py)
  kategorie.xml / filtry.xml / marki.xml  sitemapy (albo .xlsx/.csv)
  ahrefs*.csv / ahrefs*.xlsx              eksport Organic keywords z Ahrefs (fraza, wolumen, pozycja, URL);
                                          moze byc kilka plikow, plik bez URL-i doklada same wolumeny
  anchory_reczne.csv (opcjonalny)         url,anchor - nadpisuje automat

ANCHOR (jeden na URL, jeden URL na anchor): sposrod wszystkich fraz z plikow Ahrefs wybierana jest ta z
najwiekszym wolumenem, ktora zawiera produkt i wartosc filtra, nie ma obcych slow, literowek ani urwanego konca.
Liczba pojedyncza ma pierwszenstwo ("Telewizor", nie "Telewizory"/"TV"). Brak frazy -> anchor z H1.
Frazy bez wolumenu trafiaja do pliku <wynik>-frazy-do-ahrefs.txt (do wklejenia w Keywords Explorer).

LINKI: ocena trafnosci = podobienstwo tresci (embeddingi z crawla) + relacja + wolumen, bez rezerwacji miejsc
(RELACJE, MIN_PODOBIENSTWO). Strony niepasujace odpadaja, nawet jesli zostaja wolne miejsca do limitu 20.
Kolejnosc na stronie: malejaco po wolumenie anchora.
"""
from __future__ import annotations

import argparse
import csv
import io
import math
import re
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import unquote, unquote_plus

import numpy as np

import io_utils

MAX_LINKOW = 20
MIN_LINKOW_PRZYCHODZACYCH = 3

# Dobor linkow: ocena = podobienstwo tresci (embeddingi) + premia za relacje + WAGA_WOLUMENU * log10(wolumen).
# Zadna relacja nie ma zarezerwowanych miejsc; tylko kategoria bazowa filtra jest zawsze.
# relacja -> (premia, podobienstwo przyjmowane, gdy strona nie ma embeddingu)
RELACJE = {
    "kategoria_bazowa": (9.0, 2.8),
    "strona_marki": (0.4, 2.8),
    "model_i_akcesoria": (0.8, 2.1),
    "inna_wartosc_filtra": (0.3, 3.2),
    "ten_sam_filtr_inna_kategoria": (0.3, 2.9),
    "inny_filtr_tej_kategorii": (0.2, 2.9),
    "kategoria_nadrzedna": (0.8, 2.5),
    "kategoria_siostrzana": (0.0, 2.2),
    "podobna_strona_tego_produktu": (0.0, 0.0),
    "podobna_strona_tej_marki": (0.0, 0.0),
}
TYLKO_EMBEDDING = ("podobna_strona_tego_produktu", "podobna_strona_tej_marki")     # te pary moze ocenic AI
PRIORYTET = {g: i for i, g in enumerate(RELACJE)}
WAGA_WOLUMENU = 0.3
MIN_PODOBIENSTWO = 2.0              # odchylenia standardowe powyzej sredniej; nizej = strona nie pasuje
PREMIA_PRODUKT = 0.8                # ten sam produkt (pralka - pralka)
MIN_PODOBIENSTWO_MARKI = 2.5        # inny produkt tej samej marki (air fryer Ariete - czajnik Ariete)

SPOJNIKI = {"do", "na", "z", "ze", "w", "i", "dla", "o", "od"}
OPCJONALNE = {"cali", "cale", "cal", "cm", "wolnostojace", "przenosne", "konsole", "gier"}
ZAKAZANE = {"telewizja", "telewizji"}       # wygladaja jak odmiana produktu, znacza co innego
ZBYT_OGOLNE = {"akcesoria", "marki", "pozostale", "rozne", "pojazdy"}        # nazwy stron, ktore nie nadaja sie na anchor
_MARKI: set = set()                         # slowa z nazw marek - bez tolerancji na odmiane
# Grupy zamiennikow: slowo z grupy spelnia wymaganie dowolnego innego z tej grupy
SYNONIMY = [
    {"telewizory", "telewizor", "tv"},
    {"gamingowe", "gaming", "gamingowa", "gamingowy", "graczy", "gracza"},
    {"myszy", "mysz", "myszka", "myszki"},
    {"etui", "case", "pokrowiec", "obudowa"},
    {"smartwatche", "smartwatch", "zegarek", "zegarki"},
    {"pendrive", "pendrivy"},
    {"pady", "pad", "kontroler", "kontrolery"},
    {"mikrofalowe", "mikrofalowka", "mikrofalowki"},
    {"playstation", "ps5"},
    {"noze", "noz"},
    {"gry", "gra"},
]
WARTOSCI = {  # wartosc filtra -> dopuszczalne zapisy (kazdy = zestaw wymaganych slow)
    "4k uhd": ["4k"], "8k uhd-2": ["8k"], "de longhi": ["delonghi", "de longhi"],
    "karcher": ["karcher"], "androidos": ["android"], "wodoodpornosc": ["wodoodporny", "wodoszczelny"],
    "zintegrowany mlynek": ["mlynkiem"], "kompatybilnosc z indukcja": ["indukcje", "indukcyjna"],
    "wewnatrz": ["wewnetrzna"], "na zewnatrz": ["zewnetrzna"], "jonizacja": ["jonizacja"],
    "mikrofon": ["mikrofonem"], "obsluga gps": ["gps"], "mesh-wlan": ["mesh"],
    "ips (in-plane switching)": ["ips"], "tn (twisted nematic)": ["tn"],
    "zakrzywiony ekran": ["zakrzywiony"], "ladowanie bezprzewodowe": ["ladowaniem bezprzewodowym"],
    "bowers & wilkins": ["bowers wilkins"], "segway-ninebot": ["segway", "ninebot"],
    "1000 gb": ["1tb", "1 tb"], "2000 gb": ["2tb", "2 tb"], "4000 gb": ["4tb", "4 tb"],
    "playstation 5 pro": ["ps5 pro", "playstation 5 pro"],
    "playstation 5 slim": ["ps5 slim", "playstation 5 slim"],
    "playstation 5 slim digital": ["ps5 slim digital", "playstation 5 slim digital"],
}
KOLOR_MNOGA = {"bialy": "białe", "czarny": "czarne", "niebieski": "niebieskie", "zielony": "zielone",
               "pomaranczowy": "pomarańczowe", "srebrny": "srebrne", "szary": "szare", "rozowy": "różowe",
               "fioletowy": "fioletowe", "czerwony": "czerwone", "bezowy": "beżowe", "zloty": "złote",
               "przezroczysty": "przezroczyste"}
# Koncowka H1 przepisana z filtra -> poprawna polszczyzna (gdy brak frazy z Ahrefs)
WARTOSC_W_ANCHORZE = {
    "mikrofon": "z mikrofonem", "wodoszczelny": "wodoszczelne", "wodoodpornosc": "wodoodporne",
    "obsluga gps": "z GPS", "czujnik lokalizacji": "z czujnikiem lokalizacji", "nfc": "z NFC",
    "ladowanie bezprzewodowe": "z ładowaniem bezprzewodowym", "mesh wlan": "Mesh", "zakrzywiony ekran": "zakrzywione",
    "ips in plane switching": "IPS", "tn twisted nematic": "TN", "nauszne": "nauszne",
    "1000 gb": "1 TB", "2000 gb": "2 TB", "4000 gb": "4 TB",
}
SKROTY = {"rtx", "gtx", "vr", "3d", "5g", "hdd", "dvd", "cd", "mp3", "mp4", "ddr3", "ddr4", "ddr5", "amd", "ai", "av", "ups",
          "ip", "fm", "ram", "dj", "plc", "sim", "dvb", "t2", "hevc", "pc", "tv", "led", "oled", "qled", "qned", "4k", "8k", "usb", "ssd", "gps", "nfc", "ips", "tn", "lg",
          "tcl", "hp", "ps5", "ps4", "ip", "lego", "mpm", "wmf", "jbl", "hmd", "pdp", "zte", "aeg", "msi",
          "jmgo", "xgimi", "gb", "tb", "sim", "se", "xr", "pc", "hdmi", "rgb", "hd", "anc", "agd", "xl", "ipl", "led"}
PISOWNIA = {"tp link": "TP-Link", "d link": "D-Link", "oral b": "Oral-B", "wd": "WD", "dji": "DJI", "gopro": "GoPro",
            "sandisk": "SanDisk", "steelseries": "SteelSeries", "switch": "Switch", "dvb t2": "DVB-T2", "imac": "iMac", "oppo": "Oppo", "poco": "Poco", "sup": "SUP", "iphone": "iPhone", "ipad": "iPad", "esim": "eSIM", "airpods": "AirPods", "macbook": "MacBook",
            "playstation": "PlayStation", "delonghi": "DeLonghi", "hyperx": "HyperX", "wifi": "Wi-Fi",
            "tp": "TP", "bluetooth": "Bluetooth", "android": "Android", "karcher": "Kärcher",
            "ultragear": "UltraGear", "8bitdo": "8BitDo", "a4tech": "A4Tech", "oneplus": "OnePlus",
            "xblitz": "Xblitz", "dreamzzz": "DREAMZzz", "smart": "Smart", "mini": "Mini", "pro": "Pro",
            "max": "Max", "plus": "Plus", "ultra": "Ultra", "air": "Air", "galaxy": "Galaxy", "slim": "Slim",
            "jura": "Jura", "nivona": "Nivona", "apple": "Apple", "samsung": "Samsung", "dual": "Dual", "mesh": "Mesh", "marvel": "Marvel",
            "digital": "Digital", "google": "Google", "bravia": "Bravia", "ambilight": "Ambilight"}


class BladDanych(ValueError):
    """Blad w plikach wejsciowych - komunikat jest dla uzytkownika."""


# ---------------------------------------------------------------- tekst

def norm(s: str) -> str:
    s = (s or "").lower().replace("ł", "l")
    s = "".join(c for c in unicodedata.normalize("NFD", s) if not unicodedata.combining(c))
    s = s.replace("s26+", "s26 plus").replace("s26 +", "s26 plus").replace("wi-fi", "wifi").replace("iphone 17 air", "iphone air")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def slowa(s: str) -> list[str]:
    return norm(s).split()


def _syn(t: str) -> set:
    for g in SYNONIMY:
        if t in g:
            return g
    return {t}


def pasuje(a: str, b: str) -> bool:
    """To samo slowo z dokladnoscia do polskiej odmiany (pralka/pralki)."""
    if a == b or b in _syn(a):
        return True
    if a in _MARKI or b in _MARKI or a in ZAKAZANE:
        return False
    if any(c.isdigit() for c in a + b) or min(len(a), len(b)) < 4:
        return False
    wsp = 0
    for x, y in zip(a, b):
        if x != y:
            break
        wsp += 1
    return wsp >= 4 and wsp >= min(len(a), len(b)) - 2 and max(len(a), len(b)) - wsp <= 4


def _pomijalne(ts) -> set:
    """Slowa nieistotne dla znaczenia frazy; 'apple' tylko przy nazwie produktu Apple."""
    apple = {"apple"} if {"iphone", "ipad", "macbook"} & set(ts) else set()
    return SPOJNIKI | OPCJONALNE | apple


def klucz_frazy(s: str) -> tuple:
    """Tozsamosc frazy niezalezna od szyku i odmiany - do wykrywania duplikatow."""
    out, ts = [], slowa(s)
    pom = _pomijalne(ts)
    for t in ts:
        if t in pom:
            continue
        g = min(_syn(t))
        out.append(g if any(c.isdigit() for c in g) or len(g) < 5 else g[:max(4, len(g) - 2)])
    return tuple(sorted(set(out)))


# ---------------------------------------------------------------- odmiana (liczba pojedyncza)

_M = """telewizory:telewizor smartwatche:smartwatch ekspresy:ekspres laptopy:laptop odkurzacze:odkurzacz dyski:dysk
monitory:monitor smartfony:smartfon rowery:rower roboty:robot okapy:okap czajniki:czajnik projektory:projektor
zegarki:zegarek piekarniki:piekarnik telefony:telefon procesory:procesor odtwarzacze:odtwarzacz blendery:blender
głośniki:głośnik kontrolery:kontroler pady:pad mikrofony:mikrofon routery:router tablety:tablet zestawy:zestaw
adaptery:adapter czujniki:czujnik grille:grill grzejniki:grzejnik uchwyty:uchwyt wentylatory:wentylator
aparaty:aparat depilatory:depilator komputery:komputer baseny:basen drony:dron fotele:fotel trymery:trymer
oczyszczacze:oczyszczacz obiektywy:obiektyw smartbandy:smartband soundbary:soundbar generatory:generator
klimatyzatory:klimatyzator laktatory:laktator miksery:mikser młynki:młynek mopy:mop nawilżacze:nawilżacz
plecaki:plecak przełączniki:przełącznik tostery:toster zasilacze:zasilacz wzmacniacze:wzmacniacz budziki:budzik
czytniki:czytnik gimbale:gimbal lokalizatory:lokalizator masażery:masażer piloty:pilot powerbanki:powerbank
saturatory:saturator termometry:termometr statywy:statyw stojaki:stojak rozdrabniacze:rozdrabniacz
alkomaty:alkomat amplitunery:amplituner ciśnieniomierze:ciśnieniomierz cyrkulatory:cyrkulator dekodery:dekoder
dyktafony:dyktafon ekrany:ekran gramofony:gramofon subwoofery:subwoofer huby:hub inhalatory:inhalator
irygatory:irygator kalkulatory:kalkulator ogrzewacze:ogrzewacz kompresory:kompresor konwertery:konwerter
laminatory:laminator modemy:modem multicookery:multicooker opiekacze:opiekacz osuszacze:osuszacz
opryskiwacze:opryskiwacz parowary:parowar podgrzewacze:podgrzewacz pulsoksymetry:pulsoksymetr
radiobudziki:radiobudzik serwery:serwer skanery:skaner spieniacze:spieniacz sterylizatory:sterylizator
szybkowary:szybkowar termosy:termos termowentylatory:termowentylator transmitery:transmiter
wideodomofony:wideodomofon wypiekacze:wypiekacz macbooki:macbook notebooki:notebook namioty:namiot"""
_F = """pralki:pralka zmywarki:zmywarka kamery:kamera kuchenki:kuchenka lodówki:lodówka klawiatury:klawiatura
drukarki:drukarka suszarki:suszarka konsole:konsola zamrażarki:zamrażarka myszy:mysz myszki:myszka
hulajnogi:hulajnoga płyty:płyta stacje:stacja ładowarki:ładowarka maszynki:maszynka myjki:myjka
chłodziarki:chłodziarka patelnie:patelnia podkładki:podkładka golarki:golarka lornetki:lornetka
parownice:parownica wyciskarki:wyciskarka szczoteczki:szczoteczka kawiarki:kawiarka maszyny:maszyna
prostownice:prostownica wagi:waga wkrętarki:wkrętarka zgrzewarki:zgrzewarka mikrofalówki:mikrofalówka
frytkownice:frytkownica bieżnie:bieżnia kierownice:kierownica kosiarki:kosiarka kostkarki:kostkarka
krajalnice:krajalnica lokówki:lokówka lustrzanki:lustrzanka niszczarki:niszczarka naleśnikarki:naleśnikarka
gofrownice:gofrownica pilarki:pilarka przetwornice:przetwornica sokowirówki:sokowirówka szlifierki:szlifierka
wiertarki:wiertarka deskorolki:deskorolka trampoliny:trampolina krótkofalówki:krótkofalówka
karty:karta lodówko-zamrażarki:lodówko-zamrażarka pralko-suszarki:pralko-suszarka
lokówko-suszarki:lokówko-suszarka suszarko-lokówki:suszarko-lokówka gilotyny:gilotyna wieże:wieża lampy:lampa"""
_N = "żelazka:żelazko radia:radio"
RZECZOWNIKI = {a: (b, r) for zb, r in ((_M, "m"), (_F, "f"), (_N, "n")) for a, b in (x.split(":") for x in zb.split())}
NIE_PRZYMIOTNIK = {"pendrive", "noże", "kable", "folie", "karmy", "puzzle", "nintendo", "lego"}
UNIKAJ = {"tv", "case", "gaming", "gracza", "obudowa", "smartwatch", "konsole"}   # zamiennik tylko, gdy slowo jest w H1


# Wyjatki: za ogolne jako skrot dluzszej nazwy ("Uchwyty" dla uchwytow do projektorow). Dozwolone, gdy to cale H1.
ZLE_SKROTY = {"dyski", "folie", "uchwyty", "multimedia", "koncowki", "golenie", "akcesoria do kuchni", "kuchnia gotowanie"}


def zly_skrot(q: str, p) -> bool:
    return norm(q) in ZLE_SKROTY and norm(q) != norm(p.h1)


def pojedyncza(a: str) -> str | None:
    """'Klawiatury gamingowe Logitech' -> 'Klawiatura gamingowa Logitech'; None, gdy nie umiemy."""
    ts, rodzaj, koniec = a.split(), None, 0
    for t in ts:                                            # tylko czesc przed przyimkiem
        if t.lower() in SPOJNIKI:
            break
        if not rodzaj and t.lower() not in RZECZOWNIKI and not re.search(r"[^\W\d_]{2}e$", t.lower()):
            return None                                     # "Łączniki pralki...": glowne slowo spoza slownika
        koniec += 1
        rodzaj = rodzaj or RZECZOWNIKI.get(t.lower(), (0, None))[1]
    if not rodzaj or "i" in (t.lower() for t in ts):
        return None
    for i, t in enumerate(ts[:koniec]):
        n = t.lower()
        if n in RZECZOWNIKI:
            w = RZECZOWNIKI[n][0]
        elif t.islower() and re.search(r"[a-ząćęłńóśźż]{2}e$", n) and n not in NIE_PRZYMIOTNIK and norm(n) not in _MARKI \
                and n not in ("cale", "mini", "slim") or (i == 0 and n.endswith("e") and norm(n) not in _MARKI | {"apple"}
                                                         and len(ts) > 1 and ts[1].lower() in RZECZOWNIKI):
            r = n[:-1]
            if r.endswith(("ki", "gi")):
                w = {"m": r, "f": r[:-1] + "a", "n": r + "e"}[rodzaj]
            else:
                w = r + {"m": "y", "f": "a", "n": "e"}[rodzaj]
        else:
            continue
        ts[i] = w[:1].upper() + w[1:] if t[:1].isupper() else w
    return " ".join(ts)


# ---------------------------------------------------------------- strony

class Strona:
    def __init__(self, r: dict, typ: str):
        self.url, self.typ = r["url"], typ
        self.h1 = (r["h1"] or "").strip()
        self.h1 = re.sub(r"\s+w\s+[A-Z][a-z]+[A-Z]\w+$", "", self.h1)     # "... w <NazwaSklepu>"
        self.crumbs_u, self.crumbs = r["breadcrumb_urls"], r["breadcrumb_names"]
        self.rodzic = self.crumbs_u[-1] if self.crumbs_u else None
        self.poziom = len(self.crumbs)
        self.ok = r["status_code"] == 200 and r["indexability"] == "Indexable" and not r["soft_404"]
        self.baza, _, q = self.url.partition("?")
        self.param, _, w = q.partition("=")
        self.param, w = unquote(self.param), unquote(w)
        self.wartosc = w.split(" – ")[0]
        self.h1 = self.h1.replace(w, self.wartosc)          # "PEAQ – <dopisek sklepu>" -> "PEAQ"
        self.slug = re.sub(r"-\d+$", "", self.baza.rsplit("/", 1)[-1].replace(".html", ""))
        self.model = self._model()
        self.rozmiar = self._rozmiar()
        self.anchor = self.h1
        self.zrodlo_anchora = "H1"
        self.wolumen = 0
        self.zrodlo_wolumenu = "brak danych"
        self.fraz = 0                                       # na ile fraz URL rankuje w Ahrefs
        self.pomin = False
        self.wektor = np.asarray(r.get("embedding") or (), dtype=np.float32)
        self.title = r.get("title") or ""
        self.warianty = []

    def _model(self):
        """(generacja, wariant) iPhone'a - z filtra akcesoriow albo z nazwy kategorii."""
        t = norm(self.wartosc if self.param == "accessoriesForModel" else self.slug.replace("-", " "))
        m = re.search(r"iphone (?:(\d+)(e)?|(xr|se|air|duo))\b ?(pro max|pro|plus|mini|air)?", t)
        if not m:
            return None
        gen = int(m[1]) if m[1] else {"xr": 10, "se": 13, "air": 17, "duo": 18}[m[3]]
        return gen, (m[2] or m[3] or "") + (m[4] or "")

    def _rozmiar(self):
        m = re.search(r"(\d+)-(cal\w*|kg|cm)\b", self.slug)
        return (int(m[1]), m[2][:3]) if m else None


# ---------------------------------------------------------------- anchory

def _wymagania(p: Strona) -> tuple[list[set], list[list[str]], set]:
    """(warianty nazwy produktu, warianty wartosci filtra, slownik dozwolony)."""
    def istotne(ts):
        ts = list(ts)
        return set(ts) - _pomijalne(ts)

    if p.typ == "brand":
        t = istotne(slowa(p.baza.split("/brand/")[-1].replace("/", " ").replace("-", " ")))
        return [t], [[]], t | set(slowa(p.h1))
    slug = slowa(p.slug.replace("-", " "))
    fac = []
    if p.wartosc:
        n = norm(p.wartosc)
        fac = [slowa(x) for x in WARTOSCI.get(p.wartosc.lower(), WARTOSCI.get(n, [n]))]
        fac = [[t for t in f if t not in SPOJNIKI] for f in fac]
    fac_all = {t for f in fac for t in f}
    h1 = slowa(p.h1)
    if p.param == "accessoriesForModel":
        produkt = [{"etui"}]
    elif p.param == "model":
        produkt = [{"galaxy"}]
    elif p.param == "consoleType":
        produkt = [set()]
    elif p.param == "fanArticles":
        produkt = [{"lego"}]
    else:
        produkt = [istotne(slug)]
        if not p.wartosc and "i" in slug:                   # "etui-do-telefonow-i-smartfonow"
            produkt.append(istotne(slug[: slug.index("i")]))
        bez = {t for t in istotne(h1) if not any(pasuje(t, f) for f in fac_all)}
        if p.wartosc and bez:
            produkt.append(bez)
    produkt = [x for x in produkt if x or p.param == "consoleType"] or [istotne(h1)]
    return produkt, fac or [[]], set(slug) | set(h1) | fac_all | {"samsung", "apple"} & (set(slug) | set(h1))


def fraza_ok(q: str, p: Strona, wym=None) -> bool:
    produkt, fac, slownik = wym or _wymagania(p)
    ts = slowa(q)
    if not ts or re.search(r"[^\x00-\x7fąćęłńóśźżäöü]", q.lower()):
        return False
    ma = lambda t: any(pasuje(x, t) for x in ts)
    # produkt (jeden wariant w calosci) ORAZ wartosc filtra (jeden wariant w calosci)
    if not any(all(ma(t) for t in v) for v in produkt) or not any(all(ma(t) for t in f) for f in fac):
        return False
    # zadnego slowa spoza slownika strony
    return all(t in SPOJNIKI or t in OPCJONALNE or any(pasuje(t, s) for s in slownik) for t in ts)


def czysta(q: str) -> bool:
    """Bez dziwnych znakow i nie urwana na przyimku ('uchwyt na', 'iphone.16')."""
    return not re.search(r"[^a-z0-9ąćęłńóśźżäöüé +&-]|(^|\s)[+&-]|[+&-]\s|\d\+\d", q.lower()) and \
        (q.lower().split() or ["na"])[-1] not in SPOJNIKI


def _zapis(q: str, h1: str) -> tuple:
    """Mniejsza krotka = lepszy zapis tej samej frazy (warianty maja w Ahrefs ten sam wolumen)."""
    znane = set(re.findall(r"\w+", h1.lower()))
    return len(re.findall(r"[^a-z0-9ąćęłńóśźż ]", q.lower())), -sum(t in znane for t in q.lower().split())


def warianty(p: Strona, a: str) -> list[str]:
    """Naturalne zapisy nazwy strony: l. pojedyncza/mnoga i szyk. Trafiaja tez na liste do Keywords Explorer."""
    out = [a]
    for x, y in ((r"dla graczy", "gamingowe"), (r"\s?wolnostojące", ""), (r"^Etui do ", "Etui "), (r"^Etui do ", "Etui na ")):
        for b in list(out):
            c = re.sub(x, y, b)
            if c != b and (p.param == "accessoriesForModel" or not x.startswith("^Etui")):
                c = " ".join(c.split())
                out.insert(0, c) if x == "dla graczy" else out.append(c)
    out = [c for c in map(pojedyncza, out) if c] + out
    marka = p.wartosc if p.param == "brand" else ""
    if p.typ == "brand" and p.poziom > 1:
        marka = p.url.split("/brand/")[-1].split("/")[0].replace("-", " ")
    for b in list(out):
        m = re.search(r"\s(\d+ (?:cal\w*|cm|kg))\b", b)
        i = norm(b).find(norm(marka)) if marka else -1
        if i > 0:
            ts, dl = b.split(), len(marka.split())
            k = next((k for k in range(len(ts)) if norm(" ".join(ts[k:k + dl])) == norm(marka)), None)
            if k:
                reszta, mk = ts[:k] + ts[k + dl:], ts[k:k + dl]
                if m:                                       # marka przed rozmiarem / po rozmiarze
                    r = m[1].split()
                    bez = [x for x in reszta if x not in r]
                    out += [" ".join(bez + mk + r), " ".join(bez + r + mk)]
                for j, x in enumerate(reszta):              # "Suszarka Philips do włosów"
                    if j and x.lower() in SPOJNIKI:
                        out.append(" ".join(reszta[:j] + mk + reszta[j:]))
                        break
        ts = b.split()
        if p.param == "colorNominated" and len(ts) == 2:
            out.append(f"{ts[1][:1].upper()}{ts[1][1:]} {ts[0].lower()}" if ts[0].lower() != "iphone" else b)
    return list(dict.fromkeys(out))


def zamienniki(p: Strona) -> list[str]:
    """Inne popularne nazwy tej samej strony - tylko do listy fraz do sprawdzenia w Keywords Explorer."""
    marka = p.wartosc if p.param == "brand" else ""
    if p.typ == "brand" and p.poziom > 1:
        marka = p.url.split("/brand/")[-1].split("/")[0].replace("-", " ")
    out = [a.lower() for a in p.warianty]
    if p.typ == "category":
        out.append(p.slug.replace("-", " ") if re.search(r"[ąćęłńóśźż]", p.h1.lower()) is None or "air-fryer" in p.slug
                   else p.h1.lower())
        for c in re.split(r"\s+i\s+|,\s*", p.h1.lower())[:1]:                  # "Gry planszowe i towarzyskie"
            out += [c, (pojedyncza(c.capitalize()) or c).lower()]
    for wz, zam in ZAMIENNIKI:
        out += [re.sub(wz, zam, a) for a in out if re.search(wz, a)]
    for a in list(out):
        ts, mk = a.split(), marka.lower().split()
        i = next((i for i in range(1, len(ts)) if mk and ts[i:i + len(mk)] == mk), 0)
        if i:
            r = ts[:i] + ts[i + len(mk):]
            if "i" in r or r[0] not in _POJ:
                continue                                    # szyk przestawiamy tylko w l. pojedynczej
            out.append(" ".join(r + mk))                                         # "pralka slim beko"
            if r[1:2] and (r[1] in {"do", "slim", "side", "mini", "ładowana", "na", "ip"} or r[1] in SKROTY):
                out.append(" ".join(r[:1] + mk + r[1:]))                         # "pralka beko slim"
            elif len(r) > 2 and r[1] not in SPOJNIKI and re.search(r"(y|i|a)$", r[1]) and r[2] not in ("na", "do"):
                out.append(" ".join(r[:2] + mk + r[2:]))                         # "smartwatch męski huawei z gps"
        elif len(ts) > 2 and ts[0] not in _RZ and ts[1] in _RZ and "do" not in ts:
            out.append(" ".join(ts[1:] + ts[:1]))                                # "rower elektryczny miejski"
        m = re.fullmatch(r"(\S+) (\d+ (?:cali|cale|cm|kg)) (.+)", a)
        if m:
            out.append(f"{m[1]} {m[3]} {m[2]}")                                  # "telewizor mini led 50 cali"
    return [a for a in dict.fromkeys(" ".join(a.split()) for a in out) if czysta(a) and norm(a) not in _RZ_OGOLNE]


ZAMIENNIKI = [(r"^(mysz\w*) komputerow[ae]$", r"\1"), (r"^ekspres (?!do |ciś|kol|prz|na )", "ekspres do kawy "),
              (r"^mysz\b", "myszka"), (r"^(pad|kontroler) do (gier|pc)\b", "pad"), (r"^kontroler\b", "pad"),
              (r"^kuchenka mikrofalowa\b", "mikrofalówka"), (r"^maszynka do strzyżenia włosów\b", "maszynka do włosów"),
              (r"^playstation 5\b", "ps5"), (r"^ps5\b", "playstation 5"), (r"^drukarka etykiet", "drukarka do etykiet"),
              (r"^czajnik elektryczny\b", "czajnik"), (r"z funkcją mikrofali", "z mikrofalą"),
              (r"^mikrofon do komputera\b", "mikrofon"), (r"^pralka wolnostojąca|^pralka automatyczna", "pralka")]
_RZ = {x for k, (b, _) in RZECZOWNIKI.items() for x in (k, b)}
_POJ = {b for b, _ in RZECZOWNIKI.values()} | {"mysz", "myszka", "mikrofalówka", "air"}
_RZ_OGOLNE = {"akcesoria", "urzadzenia", "sprzet"}


def _formy(p: Strona) -> tuple[set, set, set]:
    """(slowa dozwolone, tylko l. mnoga, tylko l. pojedyncza) dla anchora strony - literowki i przypadki odpadaja."""
    mn = {t for a in p.warianty for t in slowa(a)} | set(slowa(p.h1)) | set(slowa(p.slug.replace("-", " ")))
    pj = set()
    for a in [p.h1.lower().capitalize(), *p.warianty]:
        c = pojedyncza(a)
        if c:
            for x, y in zip(a.split(), c.split()):
                if norm(x) != norm(y):
                    pj.add(norm(y))
    pj = {t for x in pj for t in x.split()}
    wart = {t for x in WARTOSCI.get(p.wartosc.lower(), WARTOSCI.get(norm(p.wartosc), [])) for t in slowa(x)}
    baza = mn | pj
    syn = {x for t in baza for x in _syn(t)} - UNIKAJ - {x for t in baza for x in _syn(t)
                                                      if x in {norm(k) for k in RZECZOWNIKI}}
    tylko_mn = {norm(k) for k in RZECZOWNIKI} & mn - pj
    return baza | syn | wart | SPOJNIKI | (OPCJONALNE - {"cal"}), tylko_mn, pj


def poprawna(q: str, formy) -> bool:
    ts = set(slowa(q))
    return all(t in formy[0] or any(c.isdigit() for c in t) for t in ts) and not (ts & formy[1] and ts & formy[2])


def _odmieniony(t: str) -> bool:
    """klawiaturą / białą - forma zalezna, nie nadaje sie na zapis slowa 'klawiatura'."""
    return t[-1:] in "ąę"


def ladnie(q: str, marki: dict, ogonki: dict | None = None, h1: str = "") -> str:
    # wielkie litery nazw wlasnych z H1 strony (LEGO Ninjago, iPhone Duo); bez CAPS LOCKA
    wlasne = {norm(t): t for t in h1.split()[1:] if t[:1].isupper() and not t.isupper()}
    out = []
    for t in q.split():
        n = norm(t)
        if n and out and norm(out[-1]) == n:                # "LEGO LEGO Classic"
            continue
        if n in PISOWNIA:
            w = PISOWNIA[n]
        elif n in SKROTY:
            w = t.upper()
        elif n and n in marki:
            w = marki[n]
        elif n in wlasne:
            w = wlasne[n]
        elif re.fullmatch(r"[a-z]\d+", n):
            w = t.upper()
        else:
            w = (ogonki or {}).get(n, t.lower())
        out.append(w)
    s = " ".join(out)
    return s if re.match(r"(iP|eS)", s) else s[:1].upper() + s[1:]


def anchor_z_h1(p: Strona, marki: dict) -> str:
    n = norm(p.wartosc)
    if p.param == "accessoriesForModel":
        return ladnie(f"Etui do {p.wartosc}", marki)
    if p.h1_bledny:                                         # H1 nie mowi o tym filtrze
        rdzen, w = p.h1_bazy, p.wartosc
    elif n and p.h1.lower().endswith(p.wartosc.lower()):
        rdzen, w = p.h1[: -len(p.wartosc)].strip(), p.wartosc
    else:
        return ladnie(p.h1, marki, h1=p.h1)
    if p.param == "colorNominated":
        w = w.lower() if "iphone" in p.slug else KOLOR_MNOGA.get(n, w.lower())
    return ladnie(f"{rdzen} {WARTOSC_W_ANCHORZE.get(n, w)}", marki, h1=p.h1)


def _jednostka(a: str, p: Strona) -> str:
    """'Zmywarka Bosch 45' -> 'Zmywarka Bosch 45 cm'."""
    if p.rozmiar and not re.search(r"\b(cal\w*|cm|kg)\b", a):
        j = re.search(r"\d+-(cal\w*|kg|cm)\b", p.slug)[1]
        a = re.sub(rf"\b{p.rozmiar[0]}\b", f"{p.rozmiar[0]} {j}", a, count=1)
    return a


POPRAWKI = [                                # ostatni szlif zapisu anchora (regex, zamiana)
    (r"\s+–\s+.*poleca$", ""), (r"Pendrive\s\W\s*pamięci przenośne", "Pendrive"),
    (r"^Kierownice do gier\s\W\s*PC", "Kierownice do gier"),
    (r"^Apple (iPhone|iPad)", r"\1"), (r"\b(suszarko|lokówko) (lokówka|suszarka)", r"\1-\2"),
    (r"z jonizacja\b", "z jonizacją"), (r"\busb[ -]c\b", "USB-C"), (r"\bfull ?hd\b", "Full HD"),
    (r"\bs(\d\d)\b", r"S\1"), (r"^(Galaxy .*) Samsung$", r"Samsung \1"), (r"\bpodkladk", "podkładk"),
    (r"z klawiatura\b", "z klawiaturą"), (r"\bwodoszczelny\b", "wodoszczelny"), (r"(?<=\s)cyfrowy\b", "cyfrowy"),
    (r"(\d+) ?hz\b", r"\1 Hz"), (r"\bfiolet$", "fioletowy"), (r"^eSIM (iPhone.*)$", r"\1 eSIM"),
    (r"^(iPhone.*) etui$", r"Etui \1"), (r"^Case (iPhone)", r"Etui \1"),
    (r"\b(lodówko|pralko|gazowo) (zamrażark|suszark|elektryczn)", r"\1-\2"),
    (r"^(Nivona) (ekspres do kawy)$", r"\2 \1"), (r"na karte sim", "na kartę SIM"), (r"wielofunkcyjne laserowa", "wielofunkcyjne laserowe"),
]


def _szlif(a: str, p: Strona) -> str:
    for wz, zam in POPRAWKI:
        a = re.sub(wz, zam, a, flags=re.I)
    a = re.sub(r"(?<=Galaxy )[a-z]$", lambda m: m[0].upper(), a)
    if p.param:
        a = a.replace("Smartwatche i zegarki", "Smartwatche")
    marka = p.wartosc if p.param == "brand" else ""
    if p.typ == "brand":
        marka = p.url.split("/brand/")[-1].split("/")[0].replace("-", " ")
    if marka and not a.startswith("LEGO"):
        # naturalny szyk: "Beko pralka 6 kg" -> "Pralka 6 kg Beko" (nazwy linii, np. Philips Lumea, bez zmian)
        ts = a.split()
        ile = next((i for i in range(1, len(ts)) if norm(" ".join(ts[:i])) == norm(marka)), 0)     # "TP-Link" = 1 slowo
        reszta = ts[ile:]
        if ile and not norm(" ".join(reszta)).startswith("galaxy") and \
                (p.typ == "brand" or not norm(p.h1).startswith(norm(marka))) and "–" not in a and \
                any(pasuje(t, x) for t in slowa(" ".join(reszta)) for x in slowa(p.h1)):
            a = " ".join(reszta + ts[:ile])
    ts = a.split()
    for i, t in enumerate(ts):
        n = norm(t)
        if i and (n in KOLOR_MNOGA or n in ("nauszne", "zakrzywiony")):
            ts[i] = t.lower()
        elif i and ts[0] == "LEGO" and n in SPOJNIKI | {"latkow"}:
            ts[i] = t.lower()
        elif i and ts[0] == "LEGO" and t.islower():
            ts[i] = t.capitalize()
    a = " ".join(ts)
    return a[:1].upper() + a[1:] if not re.match(r"i[A-Z]", a) else a


def _klucz_slowa(t: str) -> str:
    return t[:4] if len(t) >= 4 and not any(c.isdigit() for c in t) else t


class Indeks:
    """Szybkie wyszukanie fraz, ktore moga pasowac do strony (zamiast kazda fraza x kazda strona)."""
    def __init__(self, frazy):
        self.ids = defaultdict(set)
        for q in frazy:
            for t in slowa(q):
                self.ids[_klucz_slowa(t)].add(q)

    def szukaj(self, wym) -> set:
        out = set()
        for pr in wym[0]:
            for fa in wym[1]:
                zb = sorted((set().union(*(self.ids.get(_klucz_slowa(x), set()) for x in _syn(t) | {t}))
                             for t in set(pr) | set(fa)), key=len)
                out |= set.intersection(*zb) if zb else set()
        return out


def nadaj_anchory(strony: dict, rank: dict, wol: dict, reczne: dict, wol_frazy=()) -> tuple[list[dict], list[dict]]:
    """rank: url -> {fraza: pozycja}; wol: norm(fraza) -> wolumen."""
    marki = {}
    for p in strony.values():
        if p.param == "brand":
            for t in p.wartosc.split():
                if norm(t):
                    marki[norm(t)] = t if len(t) <= 3 and norm(t) in SKROTY else "-".join(
                        x.capitalize() for x in t.split("-"))
                    _MARKI.update(slowa(t))
    for p in strony.values():
        if p.typ == "brand" and "/brand/" in p.url:
            for x in p.url.split("/brand/")[1].split("/")[0].split("-"):
                if len(norm(x)) > 2 and not norm(x).isdigit() and norm(x) not in SKROTY:
                    marki.setdefault(norm(x), x.capitalize())
            _MARKI.update(t for t in slowa(p.url.split("/brand/")[1].split("/")[0]) if len(t) > 3)
        baza = strony.get(p.baza)
        fac = _wymagania(p)[1] if p.typ == "filter" else [[]]
        p.h1_bazy = baza.h1 if baza else p.h1
        p.h1_bledny = not any(all(any(pasuje(x, t) for x in slowa(p.h1)) for t in f) for f in fac) and \
            norm(p.wartosc) not in norm(p.h1) and p.param != "consoleType"
    # slownik pisowni z ogonkami: najczestszy zapis z H1 i fraz
    licz = defaultdict(Counter)
    for p in strony.values():
        for t in re.findall(r"[^\W\d_]+", p.h1.lower()):
            if norm(t) != t and not _odmieniony(t):
                licz[norm(t)][t] += 10 ** 6
    wszystkie = {q for qs in rank.values() for q in qs}
    bez_ogonkow = {t for p in strony.values() for t in re.findall(r"[^\W\d_]+", p.h1.lower()) if norm(t) == t}
    uzycia = Counter(t for q in wszystkie for t in set(re.findall(r"[a-ząćęłńóśźż]+", q.lower())))
    z_h1 = tuple({re.match(r".*[ąćęłńóśźż]", t)[0] for p in strony.values()
                  for t in re.findall(r"[a-ząćęłńóśźż]+", p.h1.lower()) if re.search("[ąćęłńóśźż]", t)})
    for t, ile in uzycia.items():
        # odmiana slowa z H1 ("dokujące" -> "dokująca") albo zapis czesty; "robót" przy setkach "robot" to literowka
        if norm(t) != t and not _odmieniony(t) and norm(t) not in bez_ogonkow and (
                (len(t) > 4 and t.startswith(z_h1)) or ile >= max(2, 0.3 * uzycia[norm(t)])):
            licz[norm(t)][t] += 50 * ile
    for t in {t for p in strony.values() for t in re.findall(r"[^\W\d_]+", p.h1.lower()) if norm(t) != t}:
        for ile in (1, 2):                                  # "przełączniki" -> "przełącznik"
            if len(t) - ile >= 6 and norm(t[:-ile]) != t[:-ile] and not _odmieniony(t[:-ile]):
                licz[norm(t[:-ile])][t[:-ile]] += 50
    ogon = {n: c.most_common(1)[0][0] for n, c in licz.items() if sum(c.values()) >= 50}

    oferty, odrzucone = [], []                              # oferta = (wolumen, pozycja, fraza, url)
    wymagania = {u: _wymagania(p) for u, p in strony.items()}
    for u, p in strony.items():
        p.fraz = len(rank.get(u, {}))
        for q, poz in rank.get(u, {}).items():
            v = wol.get(norm(q), 0)
            if fraza_ok(q, p, wymagania[u]):
                if v:
                    oferty.append((v, poz, q, u))
            elif p.typ == "filter" and v >= 100:
                odrzucone.append({"url": u, "fraza": q, "wolumen": v, "pozycja": poz})

    # Fraze (we wszystkich odmianach) dostaje pasujacy URL, ktory jest na nia najlepiej widoczny
    wlasciciel = defaultdict(Counter)                       # tylko z eksportu z URL-ami
    for v, poz, q, u in oferty:
        wlasciciel[klucz_frazy(q)][u] += v / poz
    zajete, konflikty = {}, []

    def ustaw(p, anchor, zrodlo, v):
        if zrodlo != "ręczny":
            anchor = _szlif(anchor, p)
        p.anchor, p.zrodlo_anchora = anchor, zrodlo
        zajete[klucz_frazy(anchor)] = p.url
        p.wolumen = v or 0
        p.zrodlo_wolumenu = "Ahrefs" if v else "brak danych" if v is None else "0 w Ahrefs"

    def z_frazy(u, q, v, zrodlo):
        a = _jednostka(ladnie(q, marki, ogon, strony[u].h1), strony[u])
        w = wol.get(norm(a), v)
        if not w and _jednostka(q, strony[u]) != q:         # Ahrefs zna "zmywarka 60 beko", a nie "... 60 cm ..."
            w = v
        ustaw(strony[u], a, zrodlo, w)

    for u, a in reczne.items():
        if u in strony:
            ustaw(strony[u], a, "ręczny", wol.get(norm(a)))
    gotowe = set(reczne)
    # Kandydaci: wszystkie frazy z obu plikow, ktore pasuja do strony i sa poprawnie zapisane
    for p in strony.values():
        p.warianty = warianty(p, _szlif(anchor_z_h1(p, marki), p))
    czyste = {}
    for q in wol_frazy:
        if czysta(q):
            czyste.setdefault(norm(q), set()).add(q)
    indeks, kand = Indeks(czyste), []
    for u, p in strony.items():
        if u in gotowe or not p.ok:
            continue
        formy, wlasne = _formy(p), {norm(a): a for a in p.warianty}
        pierwsze = {x for a in p.warianty for x in _syn(slowa(a)[0]) | {slowa(a)[0]}} if p.warianty else set()
        for n in indeks.szukaj(wymagania[u]) | (wlasne.keys() & wol.keys()):
            if not wol.get(n) or not (n in wlasne or (fraza_ok(n, p, wymagania[u]) and poprawna(n, formy))):
                continue
            if zly_skrot(n, p):
                continue
            q = wlasne.get(n) or min(czyste[n], key=lambda x: (_zapis(x, p.h1), x))
            # liczba mnoga wygrywa z pojedyncza dopiero, gdy ma 3x wiekszy wolumen (jednolity zapis)
            waga = wol[n] / (3 if set(slowa(n)) & formy[1] else 1)
            if n.split()[0] not in pierwsze:                # nienaturalny szyk: "rtx 4050 laptop"
                waga /= 3
            kand.append((waga, n in wlasne, wol[n], q, u))
    for waga, wl, v, q, u in sorted(kand, key=lambda o: (
            -o[0], strony[o[4]].typ != "filter", not o[1], len(strony[o[4]].h1), o[3], o[4])):
        k = klucz_frazy(q)
        if u in gotowe or k in zajete:
            continue
        najl = max(wlasciciel[k], key=lambda x: (wlasciciel[k][x], x)) if k in wlasciciel else u
        if najl != u and najl not in gotowe:                # inna pasujaca strona jest na te fraze lepiej widoczna
            konflikty.append({"fraza": q, "wolumen": v, "url": u, "pozycja": min(
                (x for f, x in rank.get(u, {}).items() if klucz_frazy(f) == k), default=None), "url_wygrywajacy": najl,
                "pozycja_wygrywajacego": min(x for f, x in rank[najl].items() if klucz_frazy(f) == k)})
            continue
        z_frazy(u, q, v, "Ahrefs")
        gotowe.add(u)
    # 3. H1
    for u in sorted(strony, key=lambda x: (-strony[x].fraz, x)):
        p = strony[u]
        if u in gotowe:
            continue
        a = _szlif((p.warianty or [anchor_z_h1(p, marki)])[0], p)
        poprz = zajete.get(klucz_frazy(a))
        ustaw(p, a, "H1" + (" (powtórzona fraza)" if poprz else ""), wol.get(norm(a)))
        if poprz:
            # filtr i strona marki o tej samej tresci: linkujemy tylko jedna z nich
            (p if p.typ == "brand" else strony[poprz]).pomin = strony[poprz].typ == "brand" or p.typ == "brand"
            if p.typ == "category" and norm(a) == norm(strony[poprz].anchor):
                p.pomin = True                              # dwie kategorie o tej samej nazwie
            zajete[klucz_frazy(a)] = poprz
    strony_konf = {}
    for k in konflikty:
        strony_konf.setdefault((k["url"], klucz_frazy(k["fraza"])), k)
    return list(strony_konf.values()), odrzucone


# ---------------------------------------------------------------- dobor linkow

def duplikaty_filtrow(strony: dict) -> dict:
    """Ten sam filtr zapisany inaczej (np. 'Pro Max' / 'pro Max') -> URL glowny."""
    g = defaultdict(list)
    for p in strony.values():
        if p.typ == "filter":
            g[(p.baza, p.param, norm(p.wartosc))].append(p)
    out = {}
    for ps in g.values():
        ps.sort(key=lambda p: (-p.fraz, p.url))
        out.update({p.url: ps[0].url for p in ps[1:]})
    return out


def _bliskosc(s: Strona, t: Strona) -> float | None:
    """Kara za odleglosc rozmiaru/generacji; None = nie linkuj."""
    if s.model and t.model:
        d = t.model[0] - s.model[0]
        if d < -1:
            return None            # nie cofamy sie do starszych generacji
        return 0.35 * abs(d) - (0.6 if d >= 0 else 0) - (0.6 if t.model == s.model else 0)
    if s.rozmiar and t.rozmiar and s.rozmiar[1] == t.rozmiar[1]:
        d = abs(s.rozmiar[0] - t.rozmiar[0])
        return d * {"cal": 0.06, "kg": 0.4, "cm": 0.04}[s.rozmiar[1]]
    return 0.0


class Dobor:
    def __init__(self, strony: dict, bez_konkurencji=False):
        self.s, self.bez_konkurencji = strony, bez_konkurencji
        self.dupl = duplikaty_filtrow(strony)
        self.rzeczowniki = {norm(x) for k, (b, _) in RZECZOWNIKI.items() for x in (k, b)}
        self.cele = {u: p for u, p in strony.items() if p.ok and not p.pomin and u not in self.dupl and p.poziom > 1
                     and norm(p.h1) not in ZBYT_OGOLNE}
        # jeden anchor = jeden URL: przy tej samej nazwie zostaje filtr, potem strona z wiekszym ruchem
        widziane = set()
        for p in sorted(self.cele.values(), key=lambda p: (p.typ != "filter", -p.fraz, p.url)):
            if norm(p.anchor) in widziane:
                del self.cele[p.url]
            widziane.add(norm(p.anchor))
        self.po_bazie, self.po_wart, self.dzieci = defaultdict(list), defaultdict(list), defaultdict(list)
        self.po_modelu, self.po_marce = defaultdict(list), defaultdict(list)
        for p in self.cele.values():
            if p.typ == "filter":
                self.po_bazie[p.baza].append(p)
                self.po_wart[(p.param, norm(p.wartosc))].append(p)
                if p.param == "accessoriesForModel" and p.model:
                    self.po_modelu[p.model].append(p)
            elif p.typ == "category":
                self.dzieci[p.rodzic].append(p)
                if p.model:
                    self.po_modelu[p.model].append(p)
            else:
                seg = p.url.split("/brand/")[-1].split("/")
                self.po_marce[norm(seg[0])].append(p)
        self._podobienstwa()
        self.do_sprawdzenia, self.kand, self.oceny = [], None, {}

    def _podobienstwa(self):
        """Podobienstwo tresci w odchyleniach od sredniej OBU stron - sam cosinus faworyzuje strony ogolne."""
        dl = Counter(len(p.wektor) for p in self.s.values() if len(p.wektor))
        dim = dl.most_common(1)[0][0] if dl else 0
        self.nr = {u: i for i, u in enumerate(u for u, p in self.s.items() if dim and len(p.wektor) == dim)}
        cele = [i for u, i in self.nr.items() if u in self.cele]
        if len(cele) < 10:
            self.nr = {}
            return
        m = np.array([self.s[u].wektor for u in self.nr], dtype=np.float32)
        m /= np.maximum(np.linalg.norm(m, axis=1, keepdims=True), 1e-9)
        c = m @ m.T
        sr, od = c[:, cele].mean(1), np.maximum(c[:, cele].std(1), 1e-6)
        self.z = ((c - sr[:, None]) / od[:, None] + (c - sr[None, :]) / od[None, :]) / 2

    def _produkt(self, p: Strona) -> set:
        """Glowne slowa nazwy produktu, np. {'pralka'}; dla filtra - z jego kategorii."""
        b = self.s.get(p.baza, p)
        nazwa = p.url.split("/brand/")[-1].split("/")[-1].replace("-", " ") if p.typ == "brand" else b.slug.replace("-", " ")
        ts = re.split(r" (?:do|na|dla|z|ze|w|i) ", nazwa)[0].split()
        rz = {t for t in ts if t in self.rzeczowniki}
        return {min(_syn(t)) for t in rz or [t for t in ts if t not in {"apple", "samsung", "male", "mini"}][:1]}

    def _marka(self, p: Strona) -> str:
        return norm(p.wartosc) if p.param == "brand" else (
            norm(p.url.split("/brand/")[-1].split("/")[0]) if p.typ == "brand" else "")

    def kandydaci(self, s: Strona) -> list[tuple]:
        """[(ocena, relacja, cel, podobienstwo)] - jeden wpis na cel."""
        out, pr_s, i = {}, self._produkt(s), self.nr.get(s.url)

        def dodaj(t, relacja, min_z=None):
            if t is None or t.url == s.url or t.url not in self.cele or t.url in out:
                return
            b = _bliskosc(s, t)
            if b is None:
                return
            premia, domyslne = RELACJE[relacja]
            j = self.nr.get(t.url)
            pod = float(self.z[i, j]) if i is not None and j is not None else domyslne
            produkt = bool(pr_s & self._produkt(t))
            if relacja != "kategoria_bazowa":
                prog = min_z or (MIN_PODOBIENSTWO_MARKI if relacja == "ten_sam_filtr_inna_kategoria" and s.param == "brand"
                                 and not produkt else MIN_PODOBIENSTWO)
                if pod + (0 if min_z else premia) + PREMIA_PRODUKT * produkt < prog:
                    return
            ocena = pod + premia + PREMIA_PRODUKT * produkt - b + WAGA_WOLUMENU * math.log10(t.wolumen + 1)
            out[t.url] = (ocena, relacja, t, round(pod, 2) if j is not None and i is not None else None)

        baza = self.s.get(s.baza)
        if baza is None:
            return []
        dodaj(baza, "kategoria_bazowa")
        dodaj(self.s.get(baza.rodzic), "kategoria_nadrzedna")
        if s.param == "brand":
            pr = [t for t in slowa(baza.slug.replace("-", " ")) if t not in SPOJNIKI | OPCJONALNE]
            for t in self.po_marce[norm(s.wartosc)]:
                seg = t.url.split("/brand/")[-1].split("/")[1:]
                ost = slowa(seg[-1].replace("-", " ")) if seg else []
                if not seg or (sum(any(pasuje(a, b) for b in ost) for a in pr) >= max(1, len(pr) - 1) and pasuje(pr[0], ost[0])):
                    dodaj(t, "strona_marki")
        if s.model:
            for t in self.po_modelu[s.model]:
                if (t.param == "accessoriesForModel") != (s.param == "accessoriesForModel"):
                    dodaj(t, "model_i_akcesoria")
        for t in self.po_wart[(s.param, norm(s.wartosc))]:
            tb = self.s.get(t.baza)
            if tb and t.baza != s.baza and (tb.rodzic == baza.rodzic or (s.param == "brand" and tb.crumbs[0] == baza.crumbs[0])):
                dodaj(t, "ten_sam_filtr_inna_kategoria")
        for t in self.po_bazie[s.baza]:
            if t.param != s.param:
                dodaj(t, "inny_filtr_tej_kategorii")
            elif not (self.bez_konkurencji and s.param == "brand"):
                dodaj(t, "inna_wartosc_filtra")
        rodz = self.s.get(baza.rodzic)
        for t in self.dzieci[s.baza]:
            dodaj(t, "kategoria_siostrzana")
        if rodz is not None and rodz.poziom > 1:
            for t in self.dzieci[baza.rodzic]:
                dodaj(t, "kategoria_siostrzana")
        # reszta serwisu: tylko strony o podobnej tresci ORAZ tym samym produkcie albo tej samej marce
        if i is not None:
            marka = self._marka(s)
            for u, t in self.cele.items():
                j = self.nr.get(u)
                if u in out or j is None or self.z[i, j] < MIN_PODOBIENSTWO:
                    continue
                if pr_s & self._produkt(t):
                    if not (self.bez_konkurencji and marka and self._marka(t) not in ("", marka)):
                        dodaj(t, "podobna_strona_tego_produktu", MIN_PODOBIENSTWO)
                elif marka and self._marka(t) == marka:
                    dodaj(t, "podobna_strona_tej_marki", MIN_PODOBIENSTWO_MARKI)
        return sorted(out.values(), key=lambda x: (-x[0], x[2].url))

    def _kandydaci_filtrow(self) -> dict:
        if self.kand is None:
            self.kand = {p.url: self.kandydaci(p) for p in self.s.values() if p.typ == "filter" and p.ok}
        return self.kand

    def pary_do_oceny(self, zapas: int = 5) -> list[tuple]:
        """Pary (zrodlo, cel) oparte tylko na podobienstwie tresci, ktore maja szanse wejsc do matrycy."""
        return [(u, k[2].url) for u, ks in self._kandydaci_filtrow().items()
                for k in ks[:MAX_LINKOW + zapas] if k[1] in TYLKO_EMBEDDING]

    def licz(self, oceny: dict | None = None) -> dict:
        """oceny: {(zrodlo, cel): "TAK"/"NIE"/"MOŻE"} - pary "NIE" odpadaja, wolne miejsce zajmuje nastepny kandydat."""
        self.oceny = oceny or {}
        kand = {u: [k for k in ks if self.oceny.get((u, k[2].url)) != "NIE"]
                for u, ks in self._kandydaci_filtrow().items()}
        wyb = {u: {k[2].url: k for k in ks[:MAX_LINKOW]} for u, ks in kand.items()}
        self._wyrownaj(kand, wyb)
        return {u: sorted(w.values(), key=lambda k: (-k[2].wolumen, -k[2].fraz, PRIORYTET[k[1]], k[2].url))
                for u, w in wyb.items()}

    def _wyrownaj(self, kand, wyb):
        """Kazdy filtr ma dostac min. kilka linkow od innych filtrow."""
        przych = Counter(t for w in wyb.values() for t in w)
        stale = {"kategoria_bazowa"}
        for t in sorted((u for u in wyb if u in self.cele), key=lambda u: -self.s[u].wolumen):
            dawcy = sorted(((k[0], u, k) for u, ks in kand.items() if t not in wyb[u] for k in ks if k[2].url == t),
                           key=lambda x: (-x[0], x[1]))
            for _, u, k in dawcy:
                if przych[t] >= MIN_LINKOW_PRZYCHODZACYCH:
                    break
                if len(wyb[u]) >= MAX_LINKOW:
                    of = [x for x in wyb[u].values() if x[1] not in stale and przych[x[2].url] > 2 * MIN_LINKOW_PRZYCHODZACYCH]
                    if not of:
                        continue
                    z = min(of, key=lambda x: (x[0], x[2].url))[2].url
                    del wyb[u][z]
                    przych[z] -= 1
                wyb[u][t] = k
                przych[t] += 1


# ---------------------------------------------------------------- wejscie / wyjscie

def _znajdz(folder: Path, nazwa: str, *rozsz) -> Path:
    for ext in rozsz:
        if (folder / f"{nazwa}.{ext}").exists():
            return folder / f"{nazwa}.{ext}"
    raise BladDanych(f"Brak pliku {nazwa} ({', '.join(rozsz)}) w {folder}")


def _pamiec(f: Path) -> io.BytesIO:
    """Plik z dysku w tej samej postaci, co plik wgrany w aplikacji (bajty + nazwa)."""
    b = io.BytesIO(f.read_bytes())
    b.name = f.name
    return b


def _tabela(plik):
    """Wiersze tabeli: xlsx albo csv (UTF-8 lub UTF-16; przecinek, srednik lub tabulator)."""
    plik.seek(0)
    raw = plik.read()
    plik.seek(0)
    if plik.name.lower().endswith(".xlsx"):
        import openpyxl
        yield from openpyxl.load_workbook(io.BytesIO(raw), read_only=True).worksheets[0].iter_rows(values_only=True)
        return
    try:
        tekst = raw.decode("utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig")
    except UnicodeDecodeError:
        tekst = raw.decode("cp1250", errors="replace")      # csv zapisany ponownie w Excelu
    nagl = tekst.split("\n", 1)[0]
    yield from csv.reader(io.StringIO(tekst, newline=""), delimiter=max("\t;,", key=nagl.count))


def _liczba(x) -> int | None:
    s = re.sub(r"[\s,]", "", str(x if x is not None else ""))
    return int(float(s)) if re.fullmatch(r"\d+(\.\d+)?", s) else None


def _adres(u: str) -> str:
    """Wspolny zapis URL-a: bez protokolu i www, rozkodowany."""
    return re.sub(r"^(https?://)?(www\.)?", "", unquote_plus((u or "").strip()))


def czytaj_ahrefs(pliki) -> tuple[list[tuple], dict, set, list[str]]:
    """([(fraza, url, pozycja)], {norm(fraza): wolumen}, frazy, komunikaty) ze wszystkich plikow Ahrefs."""
    if not pliki:
        raise BladDanych("Brak pliku z Ahrefs (Organic keywords).")
    info = []
    wiersze, wol = [], {}
    frazy = set()
    for f in pliki:
        it = _tabela(f)
        nagl = [str(c or "").strip().lower() for c in next(it, [])]
        kol = lambda *n: next((nagl.index(x) for x in n if x in nagl), None)
        kq, kv, kk = kol("keyword"), kol("volume"), kol("country")
        ku, kp = kol("current url", "url"), kol("current position", "position")
        if kq is None or kv is None:
            raise BladDanych(f"{f.name}: brak kolumny Keyword albo Volume. Znalezione kolumny: {', '.join(nagl)[:300]}")
        ile = 0
        for w in it:
            if len(w) <= max(kq, kv) or not w[kq]:
                continue
            if kk is not None and w[kk] and str(w[kk]).strip().lower() not in ("pl", "poland", "polska"):
                continue                                    # wolumen z innego kraju
            q, v = str(w[kq]).strip(), _liczba(w[kv])
            if czysta(q):                                   # "купить iphone" to nie to samo, co "iphone"
                wol[norm(q)] = max(v or 0, wol.get(norm(q), 0))     # pusty wolumen = sprawdzone, Ahrefs nic nie ma
                frazy.add(q)
            if ku is not None and len(w) > ku and w[ku]:
                poz = _liczba(w[kp]) if kp is not None and len(w) > kp else None
                wiersze.append((q, str(w[ku]), max(poz or 100, 1)))
            ile += 1
        info.append(f"{f.name}: {ile} fraz" + ("" if ku is not None else " (bez kolumny URL - tylko wolumeny)"))
    if not wiersze:
        raise BladDanych("Zaden plik z Ahrefs nie zawiera fraz z URL-ami (kolumna 'Current URL' lub 'URL').")
    return wiersze, wol, frazy, info


def wczytaj(crawl, kategorie, filtry, marki, ahrefs: list, reczne: dict | None = None, sufiks: str = ""):
    """Pliki = obiekty z .name i .read() (wgrane w aplikacji albo _pamiec()). sufiks: staly dopisek na koncu H1."""
    kat, fil, mar = (io_utils.read_url_list_file(f) for f in (kategorie, filtry, marki))
    strony = {}
    for r in io_utils.read_internal_html_file(crawl):
        if sufiks.strip() and (r["h1"] or "").strip().endswith(sufiks.strip()):
            r["h1"] = r["h1"].strip()[:-len(sufiks.strip())].strip()
        typ = "category" if r["url"] in kat else "filter" if r["url"] in fil else "brand" if r["url"] in mar else None
        if typ and r["url"] not in strony:
            strony[r["url"]] = Strona(r, typ)
    if not any(p.typ == "filter" for p in strony.values()):
        raise BladDanych("Zaden URL z listy filtrow nie wystepuje w crawlu (Internal HTML) - sprawdz, czy pliki "
                         "dotycza tej samej domeny i maja taki sam zapis adresow.")
    po_adresie = {_adres(u): u for u in strony}
    rank, obce = defaultdict(dict), defaultdict(dict)
    wiersze, wol, frazy, info = czytaj_ahrefs(ahrefs)
    for q, adres, poz in wiersze:
        u = po_adresie.get(_adres(adres))
        if u:
            rank[u][q] = min(poz, rank[u].get(q, poz))
        else:
            # reszta serwisu tez sie liczy: fraza moze rankowac nie tym adresem, co trzeba
            rank[adres][q] = poz
            if re.search(r"/category/[^?]+\?[^=&]+=[^&]+$", adres) and not re.search(r"\?(page|utm_|sort)", adres):
                obce[adres][q] = wol.get(norm(q), 0)
    if not any(u in strony for u in rank):
        raise BladDanych("Zaden URL z plikow Ahrefs nie wystepuje w crawlu - sprawdz, czy to ta sama domena.")
    return strony, rank, wol, reczne or {}, obce, frazy, info


def wczytaj_folder(folder: Path):
    """Zestaw plikow dla wiersza polecen."""
    reczne = folder / "anchory_reczne.csv"
    if reczne.exists():
        with open(reczne, encoding="utf-8-sig", newline="") as h:
            reczne = {r["url"]: r["anchor"] for r in csv.DictReader(h)}
    else:
        reczne = {}
    ahrefs = sorted(f for f in folder.glob("*") if re.fullmatch(r"ahrefs.*\.(csv|xlsx)", f.name.lower()))
    return wczytaj(_pamiec(_znajdz(folder, "crawl", "xlsx", "csv")),
                   *(_pamiec(_znajdz(folder, n, "xml", "xlsx", "csv")) for n in ("kategorie", "filtry", "marki")),
                   [_pamiec(f) for f in ahrefs], reczne)


def przygotuj(dane, bez_konkurencji=False):
    """Anchory i kandydaci, jeszcze bez wyboru linkow -> (strony, dobor, konflikty, odrzucone, obce)."""
    strony, rank, wol, reczne, obce, frazy, _ = dane
    konflikty, odrzucone = nadaj_anchory(strony, rank, wol, reczne, frazy)
    d = Dobor(strony, bez_konkurencji)
    znane, lista = {q.lower() for q in frazy}, set()        # dokladny zapis: "lodowka" ma inny wolumen niz "lodówka"
    for u, p in strony.items():
        if u in d.cele or (p.typ == "filter" and p.ok):
            lista.update(a for a in zamienniki(p) if a not in znane and not zly_skrot(a, p))
    d.do_sprawdzenia = sorted(lista)
    return strony, d, konflikty, odrzucone, obce


def zapisz(wynik, strony, linki, d, konflikty, odrzucone, obce):
    """wynik: sciezka albo bufor (io.BytesIO)."""
    import openpyxl
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    def ark(tytul, nagl, wiersze, szer=None):
        ws = wb.create_sheet(tytul)
        ws.append(nagl)
        for w in wiersze:
            ws.append(w)
        for c in ws[1]:
            c.font, c.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="404040")
        ws.freeze_panes = "B2"
        ws.auto_filter.ref = ws.dimensions
        for i in range(len(nagl)):
            ws.column_dimensions[get_column_letter(i + 1)].width = (szer or [])[i] if szer and i < len(szer) else 32

    src = sorted(linki)
    n = range(1, MAX_LINKOW + 1)
    ark("Matryca URL (Contentful)", ["Source_URL"] + [f"Link_{i}" for i in n],
        [[u] + [k[2].url for k in linki[u]] for u in src], [70])
    ark("Matryca URL + anchor", ["Source_URL"] + [x for i in n for x in (f"Anchor_{i}", f"Link_{i}")],
        [[u] + [x for k in linki[u] for x in (k[2].anchor, k[2].url)] for u in src], [70])
    ark("Lista linkow", ["Source_URL", "Pozycja", "Anchor", "Target_URL", "Wolumen", "Zrodlo_wolumenu", "Relacja",
                         "Typ_celu", "Podobienstwo", "Ocena_AI"],
        [[u, i, k[2].anchor, k[2].url, k[2].wolumen, k[2].zrodlo_wolumenu, k[1], k[2].typ,
          k[3], d.oceny.get((u, k[2].url), "")]
         for u in src for i, k in enumerate(linki[u], 1)], [70, 9, 38, 70, 11, 24, 30, 12, 13, 11])
    przych = Counter(k[2].url for w in linki.values() for k in w)
    uzyte = {u for u, p in strony.items() if p.typ == "filter"} | set(przych)
    ark("Anchory", ["URL", "Anchor", "Wolumen", "Zrodlo_wolumenu", "Zrodlo_anchora", "H1", "Typ",
                    "Frazy_w_Ahrefs", "Linki_przychodzace_z_filtrow"],
        [[u, p.anchor, p.wolumen, p.zrodlo_wolumenu, p.zrodlo_anchora, p.h1, p.typ, p.fraz, przych[u]]
         for u, p in sorted(((u, strony[u]) for u in uzyte), key=lambda x: (-x[1].wolumen, x[0]))],
        [70, 38, 11, 24, 24, 38, 12, 16, 16])
    brak = sorted({strony[u].anchor for u in uzyte if strony[u].zrodlo_wolumenu == "brak danych"})
    ark("Brak wolumenu", ["Anchor (do wklejenia w Keywords Explorer)"], [[a] for a in brak], [50])
    ark("Kanibalizacja", ["Fraza", "Wolumen", "URL", "Pozycja", "URL_wygrywajacy", "Pozycja_wygrywajacego"],
        [list(k.values()) for k in sorted(konflikty, key=lambda k: -k["wolumen"])], [38, 11, 70, 10, 70, 14])
    ark("Odrzucone frazy", ["URL", "Fraza", "Wolumen", "Pozycja"],
        [list(k.values()) for k in sorted(odrzucone, key=lambda k: -k["wolumen"])], [70, 40, 11, 10])
    probl = [[u, "duplikat filtra - pominięty jako cel", g] for u, g in d.dupl.items()]
    probl += [[u, f"H1 nie zawiera wartości filtra: '{p.h1}' / {p.wartosc}", ""] for u, p in strony.items()
              if p.typ == "filter" and p.h1_bledny]
    probl += [[u, "nieindeksowalny - pominięty", ""] for u, p in strony.items() if p.typ == "filter" and not p.ok]
    ark("Filtry do sprawdzenia", ["URL", "Problem", "URL_glowny"], probl, [80, 40, 80])
    ark("Filtry spoza listy", ["URL (rankuje w Ahrefs, brak w sitemapie filtrow)", "Liczba_fraz", "Najwieksza_fraza", "Wolumen"],
        [[u, len(q), *max(q.items(), key=lambda x: (x[1], x[0]))]
         for u, q in sorted(obce.items(), key=lambda x: (-max(x[1].values()), x[0]))], [90, 12, 38, 11])
    wb.save(wynik)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Matryca linkowania dla kategorii filtrowanych")
    ap.add_argument("--dane", required=True, type=Path)
    ap.add_argument("--wynik", required=True, type=Path)
    ap.add_argument("--bez-konkurencyjnych-marek", action="store_true",
                    help="filtr marki nie linkuje do filtrow innych marek w tej samej kategorii")
    a = ap.parse_args()
    try:
        dane = wczytaj_folder(a.dane)
    except BladDanych as e:
        raise SystemExit(str(e))
    print("\n".join(dane[-1]))
    strony, d, *reszta = przygotuj(dane, a.bez_konkurencyjnych_marek)
    linki = d.licz()
    zapisz(a.wynik, strony, linki, d, *reszta)
    lista = a.wynik.with_name(a.wynik.stem + "-frazy-do-ahrefs.txt")
    lista.write_text("\n".join(d.do_sprawdzenia), encoding="utf-8")
    print(f"{len(d.do_sprawdzenia)} fraz do sprawdzenia w Keywords Explorer -> {lista}")
    print(f"{len(linki)} filtrow, {sum(map(len, linki.values()))} linkow -> {a.wynik}")

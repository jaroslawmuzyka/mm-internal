"""
Tryb "Kategorie filtrowane" w aplikacji Streamlit: wgranie plikow z Ahrefs,
lista fraz do sprawdzenia, opcjonalna ocena AI (z cache w Supabase) i pobranie
matrycy. Cala logika doboru linkow i anchorow jest w filter_matrix.py.
"""
from __future__ import annotations

import io
import threading
import time
from collections import Counter

import pandas as pd
import streamlit as st

import ai_eval
import filter_matrix as fm
import supabase_cache
from linking_engine import EMBEDDING_RULE

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

OPIS = """
1. Wgraj 4 pliki (te same, co dla zwyklych kategorii) oraz eksport z Ahrefs:
   **Site Explorer -> Organic keywords -> Polska -> Export (CSV)**.
2. Kliknij **Przygotuj liste fraz**. Dostaniesz frazy, dla ktorych nie ma jeszcze wolumenu. Wklej je do
   **Ahrefs -> Keywords Explorer (Polska)**, wyeksportuj wynik do CSV i wgraj jako drugi plik.
   Ten krok jest opcjonalny - bez niego czesc anchorow bedzie bez wolumenu.
3. Kliknij **Utworz rekomendacje**.

**Anchor:** fraza z najwiekszym wolumenem, ktora pasuje do strony i nie ma literowek. Gdy takiej nie ma - H1.
Jeden anchor = jeden URL.

**Linki:** maks. 20 na strone, malejaco po wolumenie. O wyborze decyduje podobienstwo tresci (embeddingi z crawla),
powiazanie stron i wolumen. Zadna grupa nie ma zarezerwowanych miejsc, a strony niepasujace odpadaja -
dlatego niektore filtry maja mniej niz 20 linkow.
"""


def trwa_ocena() -> bool:
    b = st.session_state.get("filtry_bieg")
    return bool(b and b["watek"].is_alive())


def _podpis(pliki, ustawienia) -> tuple:
    return tuple(getattr(p, "file_id", None) for p in pliki) + tuple(ustawienia)


def _uruchom_ocene(d, pary, ai, bieg) -> bool:
    """Bierze oceny z Supabase, a o reszte pyta OpenAI w osobnym watku. False = nie ma o co pytac."""
    zapisane, blad = supabase_cache.fetch_cached_verdicts(pary, ai["sb_url"], ai["sb_key"])
    if blad:
        bieg["bledy"].append(blad)
    nowe = []
    for para in pary:
        ocena = zapisane.get(ai_eval.canonical_pair(*para))
        if ocena:
            bieg["oceny"][para] = ocena
        else:
            nowe.append({"Source_URL": para[0], "Target_URL": para[1], "Rule": EMBEDDING_RULE})
    bieg["z_cache"] = len(bieg["oceny"])
    if not nowe:
        return False

    def zapisz_cache(wiersze):
        e = supabase_cache.upsert_verdicts(wiersze, ai["sb_url"], ai["sb_key"], ai["model"])
        if e:
            bieg["bledy"].append(e)

    def praca():
        try:
            bieg["bledy"].extend(ai_eval.evaluate_embedding_candidates(
                nowe, d.s, api_key=ai["klucz"], model=ai["model"], stop_event=bieg["stop"],
                progress=lambda ile, z: bieg["postep"].update(ile=ile, z=z),
                results_holder=bieg["oceny"], on_batch_evaluated=zapisz_cache))
        except Exception as e:                              # watek nie moze zginac po cichu
            bieg["bledy"].append(f"Ocena AI przerwana: {e}")

    bieg["watek"] = threading.Thread(target=praca, daemon=True)
    bieg["watek"].start()
    return True


def _zbuduj(bieg) -> None:
    strony, d, *reszta = bieg["wynik"]
    linki = d.licz(bieg["oceny"])
    buf = io.BytesIO()
    fm.zapisz(buf, strony, linki, d, *reszta)
    wszystkie = [k for ks in linki.values() for k in ks]
    oceny = Counter(bieg["oceny"].values())
    st.session_state["filtry_gotowe"] = {
        "podpis": bieg["podpis"], "xlsx": buf.getvalue(), "frazy": d.do_sprawdzenia, "info": bieg["info"],
        "bledy": list(bieg["bledy"]), "oceny": oceny, "z_cache": bieg["z_cache"],
        "filtry": len(linki), "linki": len(wszystkie),
        "bez_wolumenu": sum(k[2].zrodlo_wolumenu == "brak danych" for k in wszystkie),
        "malo": sum(len(ks) < 10 for ks in linki.values()),
        "embeddingi": bool(d.nr),
        "podglad": {u: [{"Anchor": k[2].anchor, "Wolumen": k[2].wolumen, "URL": k[2].url, "Relacja": k[1],
                         "Podobienstwo": k[3], "Ocena_AI": bieg["oceny"].get((u, k[2].url), "")} for k in ks]
                    for u, ks in sorted(linki.items())},
    }


def _pokaz_wyniki(podpis) -> None:
    g = st.session_state["filtry_gotowe"]
    st.header("4. Wyniki")
    if g["podpis"] != podpis:
        st.warning("Pliki albo ustawienia zmienily sie od ostatniego obliczenia. Ponizej sa poprzednie wyniki - "
                   "kliknij ponownie przycisk w sekcji 3.")
    for i in g["info"]:
        st.caption(i)
    if g["bledy"]:
        st.warning("Czesc par zostala bez oceny AI albo bez zapisu w Supabase:\n\n"
                   + "\n".join(f"- {e}" for e in g["bledy"][:10]))
    if g["frazy"]:
        st.info(f"{len(g['frazy'])} fraz nie ma jeszcze wolumenu. Wklej liste do Ahrefs -> Keywords Explorer (Polska), "
                "wyeksportuj CSV i wgraj w polu 'Ahrefs: brakujace wolumeny'. Frazy bez wyniku w Ahrefs "
                "zostana na liscie - to normalne.")
        st.download_button("⬇️ Lista fraz do Ahrefs (TXT)", "\n".join(g["frazy"]).encode("utf-8"),
                           "frazy-do-ahrefs.txt", "text/plain")
    if "xlsx" not in g:
        return
    if not g["embeddingi"]:
        st.warning("W pliku Internal HTML nie ma embeddingow - linki dobrano tylko po strukturze i wolumenie.")
    m = st.columns(4)
    m[0].metric("Filtry (strony zrodlowe)", g["filtry"])
    m[1].metric("Linki", g["linki"])
    m[2].metric("Linki bez wolumenu", g["bez_wolumenu"])
    m[3].metric("Filtry z mniej niz 10 linkami", g["malo"])
    if g["oceny"]:
        o = g["oceny"]
        st.caption(f"Ocena AI: TAK {o['TAK']}, MOŻE {o['MOŻE']}, NIE {o['NIE']} (odrzucone i zastapione kolejnymi "
                   f"propozycjami). Z cache Supabase: {g['z_cache']}.")
    st.download_button("⬇️ Matryca linkowania filtrow (XLSX)", g["xlsx"], "matryca_filtry.xlsx", XLSX, type="primary")
    st.caption("Pierwszy arkusz, 'Matryca URL (Contentful)', jest gotowy do wgrania. Pozostale: wersja z anchorami, "
               "pelna lista linkow i arkusze kontrolne.")
    u = st.selectbox("Podglad linkow dla filtra", list(g["podglad"]))
    if u:
        st.dataframe(pd.DataFrame(g["podglad"][u]), width="stretch", hide_index=True)


def pokaz(pliki: dict, domyslne: dict) -> None:
    """pliki: {nazwa: wgrany plik | None}; domyslne: wartosci pol z Secrets."""
    zajety = trwa_ocena()
    a1, a2 = st.columns(2)
    with a1:
        organic = st.file_uploader("Ahrefs: Organic keywords (csv lub xlsx)", type=["csv", "xlsx"],
                                   accept_multiple_files=True, key="ahrefs_organic")
    with a2:
        wolumeny = st.file_uploader("Ahrefs: brakujace wolumeny z Keywords Explorer (opcjonalnie)",
                                    type=["csv", "xlsx"], accept_multiple_files=True, key="ahrefs_wolumeny")

    st.header("2. Ustawienia")
    with st.expander("Jak dziala matryca filtrow?"):
        st.markdown(OPIS)
    konkurencja = st.checkbox("Filtr marki moze linkowac do filtrow innych marek", value=True, disabled=zajety)
    sufiks = st.text_input("Staly dopisek na koncu H1 do usuniecia (opcjonalnie)", value=domyslne["sufiks"],
                           disabled=zajety)
    st.caption("Strony inne niz 200, noindex i soft-404 sa zawsze pomijane. Linki, ktore sa juz na stronie, "
               "zostaja i maja oznaczenie w kolumnie Juz_na_stronie.")
    uzyj_ai = st.checkbox("Ocena AI propozycji opartych tylko na embeddingach", value=bool(domyslne["klucz"]),
                          disabled=zajety, help="OpenAI dostaje Title i H1 obu stron. Pary z ocena NIE odpadaja, "
                                                "a ich miejsce zajmuje nastepna propozycja. Oceny z Supabase sa "
                                                "uzywane ponownie, wiec kolejne uruchomienia sa szybsze.")
    ai = {**domyslne}
    if uzyj_ai:
        k1, k2 = st.columns(2)
        ai["klucz"] = k1.text_input("Klucz API OpenAI", domyslne["klucz"], type="password", key="filtry_openai",
                                    disabled=zajety)
        ai["model"] = k2.text_input("Model OpenAI", domyslne["model"], key="filtry_model",
                                    disabled=zajety).strip() or ai_eval.DEFAULT_MODEL
        ai["sb_url"] = k1.text_input("Supabase URL", domyslne["sb_url"], key="filtry_sb_url", disabled=zajety)
        ai["sb_key"] = k2.text_input("Supabase API key (service_role)", domyslne["sb_key"], type="password",
                                     key="filtry_sb_key", disabled=zajety)
        if not ai["klucz"]:
            st.warning("Brak klucza OpenAI - rekomendacje powstana bez oceny AI.")

    st.header("3. Analiza")
    podpis = _podpis([*pliki.values(), *organic, *wolumeny], (konkurencja, sufiks, uzyj_ai))
    b1, b2 = st.columns(2)
    tylko_frazy = b1.button("📋 Przygotuj liste fraz do Ahrefs", disabled=zajety, width="stretch")
    start = b2.button("▶️ Utworz rekomendacje", type="primary", disabled=zajety, width="stretch")

    if tylko_frazy or start:
        brak = [n for n, p in pliki.items() if p is None] + ([] if organic else ["Ahrefs: Organic keywords"])
        if brak:
            st.error(f"Brakuje plikow: {', '.join(brak)}.")
            return
        st.session_state.pop("filtry_gotowe", None)
        with st.status("Wczytywanie plikow...", expanded=False) as status:
            try:
                dane = fm.wczytaj(pliki["Internal HTML"], pliki["Kategorie"], pliki["Filtry"], pliki["Marki"],
                                  [*organic, *wolumeny], sufiks=sufiks)
                status.update(label="Dobieranie anchorow i kandydatow (zwykle ponizej minuty)...")
                wynik = fm.przygotuj(dane, not konkurencja)
            except Exception as e:                          # zly plik nie moze wywalic aplikacji
                status.update(label="Nie udalo sie przetworzyc plikow", state="error")
                st.error(f"Blad: {e}")
                return
            d = wynik[1]
            if tylko_frazy:
                st.session_state["filtry_gotowe"] = {"podpis": podpis, "frazy": d.do_sprawdzenia, "info": dane[-1],
                                                     "bledy": []}
            else:
                bieg = {"wynik": wynik, "podpis": podpis, "info": dane[-1], "bledy": [], "oceny": {}, "z_cache": 0,
                        "stop": threading.Event(), "postep": {"ile": 0, "z": 0}}
                if uzyj_ai and ai["klucz"]:
                    status.update(label="Sprawdzanie zapisanych ocen AI...")
                    if _uruchom_ocene(d, d.pary_do_oceny(), ai, bieg):
                        st.session_state["filtry_bieg"] = bieg
                        st.rerun()
                status.update(label="Zapisywanie pliku...")
                _zbuduj(bieg)
            status.update(label="Gotowe", state="complete")

    elif zajety:
        bieg = st.session_state["filtry_bieg"]
        ile, z = bieg["postep"]["ile"], bieg["postep"]["z"]
        st.progress(ile / z if z else 0.0, text=f"Ocena AI: {ile}/{z or '...'} par (z cache: {bieg['z_cache']})")
        if bieg["stop"].is_set() or st.button("⏹ Przerwij ocene AI", key="filtry_stop"):
            bieg["stop"].set()
            st.info("Konczy sie biezaca paczka. Potem powstanie matryca z tym, co juz ocenione.")
        time.sleep(0.5)
        st.rerun()

    elif "filtry_bieg" in st.session_state:
        with st.spinner("Zapisywanie pliku..."):
            _zbuduj(st.session_state.pop("filtry_bieg"))
        st.rerun()                                          # odblokuj pola

    if "filtry_gotowe" in st.session_state:
        _pokaz_wyniki(podpis)

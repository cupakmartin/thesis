from __future__ import annotations

import argparse
import itertools
import json
import os
import random
import statistics
import sys
import time
from collections import defaultdict
from dataclasses import asdict, replace
from pathlib import Path

KOREN = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(KOREN / "backend"))
os.environ.setdefault("MRO_PREDEHRAT_MODELY", "false")

import numpy as np

from app.config import Nastaveni
from app.data.generator_katalogu import VYCHOZI_SEED, Polozka, generuj_katalog
from app.jadro.duplicity import (
    METODA_HYBRIDNI,
    METODA_LEXIKALNI,
    METODA_PRAVIDLOVA,
    METODA_SEMANTICKA,
    NastaveniDeduplikace,
    VysledekDeduplikace,
    ZaznamPolozky,
    najdi_duplicity,
)
from app.jadro.embeddingy import SpravceEmbeddingu
from app.jadro.index_faiss import VektorovyIndex
from app.jadro.normalizace import normalizuj_pro_embedding

SEED_KALIBRACE = VYCHOZI_SEED
SEED_TEST = VYCHOZI_SEED + 1
POCET_ZAZNAMU = 5000
MODEL = "sentence-transformers/LaBSE"
MODELY_SEPARACE = {
    "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2": 384,
    "intfloat/multilingual-e5-base": 768,
    "sentence-transformers/distiluse-base-multilingual-cased-v2": 512,
    "sentence-transformers/LaBSE": 768,
}
TYP_PREKLAD = "překlad"
MAX_NEGATIVNICH_DVOJIC = 20000
VAHY_KROK = 0.1
PRAHY_KALIBRACE = [round(0.60 + 0.025 * i, 3) for i in range(13)]
PRAHY_CITLIVOSTI = [round(0.60 + 0.025 * i, 3) for i in range(15)]
POCTY_SOUSEDU = (8, 16, 32)
VYSTUP = KOREN / "data" / "vyhodnoceni"


class Katalog:
    def __init__(self, seed: int) -> None:
        self.seed = seed
        self.polozky: list[Polozka] = generuj_katalog(POCET_ZAZNAMU, seed)
        self.zaznamy = [
            ZaznamPolozky(
                itemnum=p.itemnum, popis=p.description, popis_dlouhy=p.long_description,
                komoditni_skupina=p.commodity_group, vyrobce=p.manufacturer,
                iso_trida=p.iso_class, model=p.model_num,
            )
            for p in self.polozky
        ]
        skupiny: dict[int, list[int]] = defaultdict(list)
        for i, p in enumerate(self.polozky):
            skupiny[p.skupina_id].append(i)
        self.skupiny = skupiny
        self.skutecne_dvojice = {
            (a, b) for cleny in skupiny.values() for a, b in itertools.combinations(sorted(cleny), 2)
        }
        self.original = {
            p.skupina_id: i for i, p in enumerate(self.polozky) if not p.je_duplicita
        }

    def vektory(self, model: str, dimenze: int) -> np.ndarray:
        spravce = SpravceEmbeddingu(Nastaveni(model_embeddingu=model, dimenze_vektoru=dimenze))
        texty = [normalizuj_pro_embedding(z.text_pro_porovnani()) for z in self.zaznamy]
        vektory = spravce.zakoduj(texty)
        spravce.uloz_cache()
        return vektory


def vyhodnot(katalog: Katalog, vysledek: VysledekDeduplikace) -> dict[str, float]:
    predikovane = {
        (a, b) for k in vysledek.klastry for a, b in itertools.combinations(sorted(k.indexy), 2)
    }
    tp = len(predikovane & katalog.skutecne_dvojice)
    presnost = tp / len(predikovane) if predikovane else 0.0
    uplnost = tp / len(katalog.skutecne_dvojice) if katalog.skutecne_dvojice else 0.0
    f1 = 2 * presnost * uplnost / (presnost + uplnost) if presnost + uplnost else 0.0
    return {
        "presnost": round(presnost, 4), "uplnost": round(uplnost, 4), "f1": round(f1, 4),
        "predikovanych_dvojic": len(predikovane), "skutecnych_dvojic": len(katalog.skutecne_dvojice),
        "skupin": len(vysledek.klastry),
    }


def podle_typu(katalog: Katalog, vysledek: VysledekDeduplikace) -> dict[str, dict[str, int]]:
    klastr_podle_indexu = {i: k.id for k in vysledek.klastry for i in k.indexy}
    vysledky: dict[str, dict[str, int]] = defaultdict(lambda: {"odhaleno": 0, "celkem": 0})
    for i, p in enumerate(katalog.polozky):
        if not p.je_duplicita:
            continue
        original = katalog.original[p.skupina_id]
        zaznam = vysledky[p.typ_varianty]
        zaznam["celkem"] += 1
        klastr = klastr_podle_indexu.get(i)
        zaznam["odhaleno"] += klastr is not None and klastr == klastr_podle_indexu.get(original)
    return dict(vysledky)


def uplnost_zachytu(
    katalog: Katalog, vektory: np.ndarray, index: VektorovyIndex, konfigurace: NastaveniDeduplikace
) -> dict[str, dict[str, int]]:
    podobnosti, sousede = index.hledej(vektory, pocet_sousedu=konfigurace.pocet_sousedu, vynechat_sebe=True)
    kandidati: set[tuple[int, int]] = set()
    for a in range(len(sousede)):
        for poradi in range(sousede.shape[1]):
            b = int(sousede[a, poradi])
            if b >= 0 and podobnosti[a, poradi] >= konfigurace.prah_kandidatu:
                kandidati.add((min(a, b), max(a, b)))
    vysledky: dict[str, dict[str, int]] = defaultdict(lambda: {"zachyceno": 0, "celkem": 0})
    for i, p in enumerate(katalog.polozky):
        if not p.je_duplicita:
            continue
        o = katalog.original[p.skupina_id]
        zaznam = vysledky[p.typ_varianty]
        zaznam["celkem"] += 1
        zaznam["zachyceno"] += (min(i, o), max(i, o)) in kandidati
    return dict(vysledky)


def separace(katalog: Katalog, vektory: np.ndarray) -> dict[str, float]:
    normy = np.linalg.norm(vektory, axis=1, keepdims=True)
    normy[normy == 0] = 1.0
    jednotkove = vektory / normy
    duplicitni = [
        float(jednotkove[i] @ jednotkove[katalog.original[p.skupina_id]])
        for i, p in enumerate(katalog.polozky)
        if p.je_duplicita and p.typ_varianty == TYP_PREKLAD
    ]
    podle_typu_dilu: dict[str, list[int]] = defaultdict(list)
    for i, p in enumerate(katalog.polozky):
        if not p.je_duplicita:
            podle_typu_dilu[p.kod_typu].append(i)
    kandidati = [
        (a, b) for cleny in podle_typu_dilu.values() for a, b in itertools.combinations(cleny, 2)
    ]
    generator = random.Random(katalog.seed)
    if len(kandidati) > MAX_NEGATIVNICH_DVOJIC:
        kandidati = generator.sample(kandidati, MAX_NEGATIVNICH_DVOJIC)
    negativni = [float(jednotkove[a] @ jednotkove[b]) for a, b in kandidati]
    median_negativnich = statistics.median(negativni)
    return {
        "prumer_duplicitnich": round(statistics.mean(duplicitni), 4),
        "prumer_negativnich": round(statistics.mean(negativni), 4),
        "separace": round(statistics.mean(duplicitni) - statistics.mean(negativni), 4),
        "duplicit_nad_medianem": round(sum(d > median_negativnich for d in duplicitni) / len(duplicitni), 4),
        "pocet_duplicitnich": len(duplicitni),
        "pocet_negativnich": len(negativni),
    }


def mrizka_vah() -> list[tuple[float, float, float]]:
    kroky = int(round(1 / VAHY_KROK))
    vahy = []
    for s in range(1, kroky):
        for lex in range(1, kroky - s):
            atr = kroky - s - lex
            vahy.append((s / kroky, lex / kroky, atr / kroky))
    return vahy


def spust(
    katalog: Katalog,
    vektory: np.ndarray,
    index: VektorovyIndex,
    konfigurace: NastaveniDeduplikace,
) -> VysledekDeduplikace:
    return najdi_duplicity(katalog.zaznamy, konfigurace, vektory=vektory, index=index)


def kalibrace(katalog: Katalog, vektory: np.ndarray, index: VektorovyIndex) -> dict[str, object]:
    zaklad = NastaveniDeduplikace(
        metoda=METODA_HYBRIDNI, prisne_shlukovani=True, pocet_sousedu=Nastaveni().pocet_sousedu
    )
    zaznamy: list[dict[str, object]] = []
    nejlepsi: tuple[float, NastaveniDeduplikace] | None = None
    start = time.perf_counter()
    for vs, vl, va in mrizka_vah():
        for prah in PRAHY_KALIBRACE:
            konfigurace = replace(zaklad, vaha_semanticka=vs, vaha_lexikalni=vl, vaha_atributu=va,
                                  prah_rozhodnuti=prah)
            metriky = vyhodnot(katalog, spust(katalog, vektory, index, konfigurace))
            zaznamy.append({"vahy": [vs, vl, va], "prah": prah, **metriky})
            if nejlepsi is None or metriky["f1"] > nejlepsi[0]:
                nejlepsi = (metriky["f1"], konfigurace)
        print(f"  váhy {vs:.1f}/{vl:.1f}/{va:.1f} hotovo ({time.perf_counter() - start:.0f} s)", flush=True)
    assert nejlepsi is not None
    zvolene = nejlepsi[1]
    sousede = []
    for k in POCTY_SOUSEDU:
        metriky = vyhodnot(katalog, spust(katalog, vektory, index, replace(zvolene, pocet_sousedu=k)))
        sousede.append({"pocet_sousedu": k, **metriky})
        if metriky["f1"] > nejlepsi[0]:
            nejlepsi = (metriky["f1"], replace(zvolene, pocet_sousedu=k))
    zvolene = nejlepsi[1]
    return {"zvolene_nastaveni": asdict(zvolene), "f1_kalibrace": nejlepsi[0],
            "mrizka": zaznamy, "pocet_sousedu": sousede}


PRAHY_BEZ_SEMANTIKY = [round(0.30 + 0.025 * i, 3) for i in range(25)]
_prah_bez_semantiky: dict[str, float] = {}


def bez_semantiky(zvolene: NastaveniDeduplikace) -> NastaveniDeduplikace:
    zbytek = zvolene.vaha_lexikalni + zvolene.vaha_atributu
    return replace(
        zvolene,
        vaha_semanticka=0.0,
        vaha_lexikalni=zvolene.vaha_lexikalni / zbytek,
        vaha_atributu=zvolene.vaha_atributu / zbytek,
        prah_rozhodnuti=_prah_bez_semantiky.get("prah", zvolene.prah_rozhodnuti),
    )


def kalibruj_bez_semantiky(
    katalog: Katalog, vektory: np.ndarray, index: VektorovyIndex, zvolene: NastaveniDeduplikace
) -> dict[str, float]:
    nejlepsi = (-1.0, 0.0)
    for prah in PRAHY_BEZ_SEMANTIKY:
        _prah_bez_semantiky["prah"] = prah
        f1 = vyhodnot(katalog, spust(katalog, vektory, index, bez_semantiky(zvolene)))["f1"]
        if f1 > nejlepsi[0]:
            nejlepsi = (f1, prah)
    _prah_bez_semantiky["prah"] = nejlepsi[1]
    return {"prah": nejlepsi[1], "f1_kalibrace": nejlepsi[0]}


def varianty(zvolene: NastaveniDeduplikace) -> list[tuple[str, NastaveniDeduplikace]]:
    tranzitivni = replace(zvolene, prisne_shlukovani=False)
    return [
        ("Sémantická, práh 0,85", replace(tranzitivni, metoda=METODA_SEMANTICKA, prah_rozhodnuti=0.85)),
        ("Sémantická, práh 0,70", replace(tranzitivni, metoda=METODA_SEMANTICKA, prah_rozhodnuti=0.70)),
        ("Lexikální, práh 0,85", replace(tranzitivni, metoda=METODA_LEXIKALNI, prah_rozhodnuti=0.85)),
        ("Hybridní bez atributů a druhu komponenty, tranzitivní",
         replace(tranzitivni, uplatnit_atributy=False, uplatnit_druh_komponenty=False)),
        ("Sémantická + úplné propojení, práh 0,85",
         replace(zvolene, metoda=METODA_SEMANTICKA, prah_rozhodnuti=0.85)),
        ("Pravidlová, tranzitivní", replace(tranzitivni, metoda=METODA_PRAVIDLOVA, prah_rozhodnuti=0.72)),
        ("Hybridní, tranzitivní", tranzitivni),
        ("Pravidlová + úplné propojení", replace(zvolene, metoda=METODA_PRAVIDLOVA, prah_rozhodnuti=0.72)),
        ("Hybridní + úplné propojení bez sémantické složky", bez_semantiky(zvolene)),
        ("Hybridní + úplné propojení bez druhu komponenty", replace(zvolene, uplatnit_druh_komponenty=False)),
        ("Hybridní + úplné propojení (zvolená)", zvolene),
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description="Vyhodnocení deduplikace s oddělenou kalibrací a testem.")
    parser.add_argument("--bez-separace", action="store_true")
    parser.add_argument("--pouzit-kalibraci", action="store_true")
    argumenty = parser.parse_args()
    VYSTUP.mkdir(parents=True, exist_ok=True)

    print(f"Kalibrační katalog (seed {SEED_KALIBRACE}) a testovací katalog (seed {SEED_TEST})", flush=True)
    kalibracni, testovaci = Katalog(SEED_KALIBRACE), Katalog(SEED_TEST)
    vysledek: dict[str, object] = {
        "seed_kalibrace": SEED_KALIBRACE, "seed_test": SEED_TEST, "pocet_zaznamu": POCET_ZAZNAMU,
        "prekryv_dilu": len({p.signatura for p in kalibracni.polozky} & {p.signatura for p in testovaci.polozky}),
    }

    if not argumenty.bez_separace:
        print("Separace embedding modelů na kalibračním katalogu", flush=True)
        vysledek["separace"] = {
            model: separace(kalibracni, kalibracni.vektory(model, dimenze))
            for model, dimenze in MODELY_SEPARACE.items()
        }

    vektory_k = kalibracni.vektory(MODEL, 768)
    index_k = VektorovyIndex(768, Nastaveni())
    index_k.postav(vektory_k)
    predchozi = VYSTUP / "deduplikace.json"
    if argumenty.pouzit_kalibraci and predchozi.exists():
        print("Použita uložená kalibrace", flush=True)
        ulozene = json.loads(predchozi.read_text(encoding="utf-8"))
        kalibrace_vysledek = ulozene["kalibrace"]
        if argumenty.bez_separace and "separace" in ulozene:
            vysledek["separace"] = ulozene["separace"]
    else:
        print("Kalibrace vah, prahu a počtu sousedů", flush=True)
        kalibrace_vysledek = kalibrace(kalibracni, vektory_k, index_k)
    vysledek["kalibrace"] = kalibrace_vysledek
    nastaveni_slovnik = kalibrace_vysledek["zvolene_nastaveni"]
    assert isinstance(nastaveni_slovnik, dict)
    zvolene = NastaveniDeduplikace(**nastaveni_slovnik)
    vysledek["kalibrace_bez_semantiky"] = kalibruj_bez_semantiky(kalibracni, vektory_k, index_k, zvolene)

    cas = time.perf_counter()
    vektory_t = testovaci.vektory(MODEL, 768)
    doba_vektoru = time.perf_counter() - cas
    cas = time.perf_counter()
    index_t = VektorovyIndex(768, Nastaveni())
    index_t.postav(vektory_t)
    doba_indexu = time.perf_counter() - cas
    print("Vyhodnocení na testovacím katalogu", flush=True)
    vysledek["test_varianty"] = [
        {"metoda": nazev, **vyhodnot(testovaci, spust(testovaci, vektory_t, index_t, konfigurace))}
        for nazev, konfigurace in varianty(zvolene)
    ]
    cas = time.perf_counter()
    finalni = spust(testovaci, vektory_t, index_t, zvolene)
    doba_rozhodnuti = time.perf_counter() - cas
    vysledek["doby_test_s"] = {
        "vektory": round(doba_vektoru, 1), "index": round(doba_indexu, 1),
        "rozhodnuti_a_shlukovani": round(doba_rozhodnuti, 1),
    }
    vysledek["test_podle_typu"] = podle_typu(testovaci, finalni)
    pravidlova = replace(zvolene, metoda=METODA_PRAVIDLOVA, prah_rozhodnuti=0.72)
    vysledek["test_podle_typu_pravidlova"] = podle_typu(
        testovaci, spust(testovaci, vektory_t, index_t, pravidlova)
    )
    vysledek["test_uplnost_zachytu"] = uplnost_zachytu(testovaci, vektory_t, index_t, zvolene)
    vysledek["test_podle_typu_bez_semantiky"] = podle_typu(
        testovaci, spust(testovaci, vektory_t, index_t, bez_semantiky(zvolene))
    )
    vysledek["kalibrace_zvolene"] = vyhodnot(kalibracni, spust(kalibracni, vektory_k, index_k, zvolene))
    vysledek["test_citlivost"] = [
        {"prah": prah, **vyhodnot(testovaci, spust(testovaci, vektory_t, index_t,
                                                  replace(zvolene, prah_rozhodnuti=prah)))}
        for prah in PRAHY_CITLIVOSTI
    ]
    vysledek["kalibrace_podle_typu"] = podle_typu(kalibracni, spust(kalibracni, vektory_k, index_k, zvolene))

    cesta = VYSTUP / "deduplikace.json"
    cesta.write_text(json.dumps(vysledek, ensure_ascii=False, indent=1), encoding="utf-8")
    shrnuti = {k: v for k, v in vysledek.items() if k not in ("kalibrace",)}
    print(json.dumps(shrnuti, ensure_ascii=False, indent=1))
    print(json.dumps({"zvolene": nastaveni_slovnik, "f1_kalibrace": kalibrace_vysledek["f1_kalibrace"],
                      "pocet_sousedu": kalibrace_vysledek["pocet_sousedu"]}, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()

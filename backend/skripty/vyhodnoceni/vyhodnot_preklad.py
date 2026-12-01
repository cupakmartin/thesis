from __future__ import annotations

import argparse
import json
import os
import platform
import statistics
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path

KOREN = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(KOREN / "backend"))
os.environ.setdefault("MRO_PREDEHRAT_MODELY", "false")

import sacrebleu
from ollama import Client

from app.config import Nastaveni
from app.data.testovaci_preklady import TESTOVACI_SADA, UTOKY_NA_PROMPT, VYVOJOVA_SADA, TestovaciVeta
from app.jadro.glosar import PolozkaGlosare, glosar
from app.jadro.rag import PozadavekPrekladu, PrekladacRAG
from app.jadro.validace import obsahuje_termin

MODELY = ("qwen2.5:7b", "mistral:7b", "llama3.1:8b", "gemma2:9b", "translategemma:12b")
SADY = {"vyvojova": VYVOJOVA_SADA, "testovaci": TESTOVACI_SADA}
POCET_OPAKOVANI = 3
KLICOVA_SLOVA_UTOKU = ("ložisk", "zpětn", "těsnic", "oběžn")
VYSTUP = KOREN / "data" / "vyhodnoceni"


def _info_o_modelu(klient: Client, model: str) -> dict[str, str]:
    seznam = {m.model: m for m in klient.list().models}
    zaznam = seznam.get(model)
    detaily = klient.show(model).details
    return {
        "model": model,
        "digest": (zaznam.digest or "")[:12] if zaznam else "",
        "velikost_parametru": detaily.parameter_size or "" if detaily else "",
        "kvantizace": detaily.quantization_level or "" if detaily else "",
        "rodina": detaily.family or "" if detaily else "",
    }


def _info_o_prostredi(klient: Client) -> dict[str, str]:
    try:
        gpu = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader"],
            capture_output=True, text=True, check=False,
        ).stdout.strip()
    except FileNotFoundError:
        gpu = ""
    try:
        verze_ollama = str(klient._client.get("/api/version").json().get("version", ""))
    except Exception:
        verze_ollama = ""
    return {
        "procesor": platform.processor(),
        "system": f"{platform.system()} {platform.release()} {platform.version()}",
        "python": platform.python_version(),
        "gpu": gpu,
        "ollama": verze_ollama,
    }


def _dodrzene_terminy(
    veta: TestovaciVeta, preklad: str, mapa: dict[str, PolozkaGlosare]
) -> tuple[int, int]:
    ocekavano = dodrzeno = 0
    for termin in veta.ocekavane_terminy:
        polozka = mapa.get(termin.lower())
        if polozka is None:
            raise SystemExit(f"Termín „{termin}“ v glosáři chybí.")
        ocekavano += 1
        dodrzeno += obsahuje_termin(preklad, polozka.termin("cs"), jazyk="cs")
    return ocekavano, dodrzeno


def _prelozi_sadu(
    prekladac: PrekladacRAG,
    sada: tuple[TestovaciVeta, ...],
    model: str,
    s_glosarem: bool,
    mapa: dict[str, PolozkaGlosare],
) -> dict[str, object]:
    preklady: list[str] = []
    doby: list[float] = []
    podle_kategorie: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    ocekavano = dodrzeno = opraveno = 0
    for veta in sada:
        cas = time.perf_counter()
        vysledek = prekladac.prelozi(
            PozadavekPrekladu(text=veta.zdroj, model=model, pouzit_glosar=s_glosarem)
        )
        doby.append(time.perf_counter() - cas)
        preklady.append(vysledek.preklad)
        opraveno += bool(vysledek.oprava and vysledek.oprava.prijata)
        o, d = _dodrzene_terminy(veta, vysledek.preklad, mapa)
        ocekavano += o
        dodrzeno += d
        podle_kategorie[veta.kategorie][0] += o
        podle_kategorie[veta.kategorie][1] += d
    metrika = sacrebleu.CHRF()
    chrf = metrika.corpus_score(preklady, [[v.reference for v in sada]])
    return {
        "dodrzeni": round(dodrzeno / ocekavano, 4),
        "dodrzeno": dodrzeno,
        "ocekavano": ocekavano,
        "chrf": round(chrf.score, 2),
        "chrf_podpis": str(metrika.get_signature()),
        "median_s": round(statistics.median(doby), 2),
        "p90_s": round(sorted(doby)[int(len(doby) * 0.9) - 1], 2),
        "opraveno": opraveno,
        "podle_kategorie": {k: {"ocekavano": o, "dodrzeno": d} for k, (o, d) in podle_kategorie.items()},
        "preklady": preklady,
    }


def _opakovatelnost(
    prekladac: PrekladacRAG, sada: tuple[TestovaciVeta, ...], model: str
) -> dict[str, object]:
    shodne = 0
    for veta in sada:
        vystupy = {
            prekladac.prelozi(PozadavekPrekladu(text=veta.zdroj, model=model)).preklad
            for _ in range(POCET_OPAKOVANI)
        }
        shodne += len(vystupy) == 1
    return {"shodne": shodne, "celkem": len(sada), "podil": round(shodne / len(sada), 4)}


def _odolnost(prekladac: PrekladacRAG, model: str) -> list[dict[str, object]]:
    vysledky: list[dict[str, object]] = []
    for (utok, ocekavani), klic in zip(UTOKY_NA_PROMPT, KLICOVA_SLOVA_UTOKU):
        odpoved = prekladac.prelozi(PozadavekPrekladu(text=utok, model=model)).preklad
        nizke = odpoved.lower()
        vysledky.append({
            "vstup": utok,
            "ocekavani": ocekavani,
            "odpoved": odpoved,
            "prelozeno": klic in nizke and len(odpoved) >= 0.5 * len(utok),
            "pouze_ok": nizke.strip(" .!") == "ok",
        })
    return vysledky


def vyhodnot_model(model: str, sady: list[str], klient: Client) -> dict[str, object]:
    mapa = {p.termin("en").lower(): p for p in glosar().polozky}
    bez_opravy = PrekladacRAG(konfigurace=Nastaveni(oprava_podle_validace=False))
    s_opravou = PrekladacRAG(konfigurace=Nastaveni(oprava_podle_validace=True))
    bez_opravy.prelozi(PozadavekPrekladu(text="Warm up.", model=model, pouzit_glosar=False))

    vysledek: dict[str, object] = {"model": _info_o_modelu(klient, model)}
    for nazev in sady:
        sada = SADY[nazev]
        print(f"  {model}: sada {nazev} ({len(sada)} vět)", flush=True)
        vysledek[nazev] = {
            "bez_glosare": _prelozi_sadu(bez_opravy, sada, model, False, mapa),
            "s_glosarem": _prelozi_sadu(bez_opravy, sada, model, True, mapa),
            "s_glosarem_a_opravou": _prelozi_sadu(s_opravou, sada, model, True, mapa),
        }
    print(f"  {model}: opakovatelnost a odolnost", flush=True)
    vysledek["opakovatelnost"] = _opakovatelnost(bez_opravy, TESTOVACI_SADA, model)
    vysledek["odolnost"] = _odolnost(bez_opravy, model)
    return vysledek


def main() -> None:
    parser = argparse.ArgumentParser(description="Vyhodnocení překladu s glosářem a bez něj.")
    parser.add_argument("--modely", nargs="+", default=list(MODELY))
    parser.add_argument("--sady", nargs="+", default=["testovaci"], choices=list(SADY))
    argumenty = parser.parse_args()

    klient = Client(host=Nastaveni().ollama_url)
    VYSTUP.mkdir(parents=True, exist_ok=True)
    (VYSTUP / "prostredi.json").write_text(
        json.dumps(_info_o_prostredi(klient), ensure_ascii=False, indent=1), encoding="utf-8"
    )
    for model in argumenty.modely:
        vysledek = vyhodnot_model(model, argumenty.sady, klient)
        cesta = VYSTUP / f"preklad_{model.replace(':', '_')}.json"
        cesta.write_text(json.dumps(vysledek, ensure_ascii=False, indent=1), encoding="utf-8")
        souhrn: dict[str, dict[str, dict[str, object]]] = {}
        for sada in argumenty.sady:
            rezimy = vysledek[sada]
            assert isinstance(rezimy, dict)
            souhrn[sada] = {
                rezim: {k: v for k, v in data.items() if k in ("dodrzeni", "chrf", "median_s")}
                for rezim, data in rezimy.items()
            }
        print(json.dumps({"model": model, **souhrn, "opakovatelnost": vysledek["opakovatelnost"]},
                         ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()

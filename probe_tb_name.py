"""
probe_tb_name.py — Script de test : retrouver le nom d'une BT depuis les données du jeu Comlink.

Usage :
    python probe_tb_name.py [mot_clé ...]

Mots-clés par défaut : t05D, TB3_MIXED, TB_EVENT_TB3
Étapes :
    1. Parcourt les segments de /data et liste les tables liées au territoire.
    2. Cherche les mots-clés dans ces tables.
    3. Cherche les mêmes mots-clés (et "TB3") dans la localisation FR.
"""
import asyncio
import json
import logging
import sys

from services.comlink import _post_raw, get_localization

DEFAULT_KEYS = ["t05D", "TB3_MIXED", "TB_EVENT_TB3"]


async def main() -> None:
    keys = [k.lower() for k in (sys.argv[1:] or DEFAULT_KEYS)]

    meta = await _post_raw("metadata", {})
    version = meta.get("latestGamedataVersion")
    print(f"Version des données du jeu : {version}")

    for segment in range(0, 5):
        try:
            data = await _post_raw(
                "data",
                {"version": version, "includePveUnits": False, "requestSegment": segment},
                top_level_params={"enums": False},
            )
        except Exception as e:
            print(f"Segment {segment} : erreur {e}")
            continue
        tables = [k for k in data.keys() if "territory" in k.lower() or "tb" in k.lower()]
        print(f"\nSegment {segment} : {len(data)} tables. Tables liées au territoire : {tables}")
        for table in tables:
            for row in data[table] or []:
                if table == "territoryBattleDefinition":
                    # Champs simples uniquement : on évite les gros tableaux de zones
                    simple = {k: v for k, v in row.items() if not isinstance(v, (list, dict))}
                    print(f"  [{table}] clés : {list(row.keys())}")
                    print(f"  [{table}] champs simples : {json.dumps(simple, ensure_ascii=False)}")
                    continue
                blob = json.dumps(row, ensure_ascii=False)
                if any(k in blob.lower() for k in keys):
                    print(f"  [{table}] {blob[:600]}")

    print("\n--- Localisation FR ---")
    # Affiche les avertissements de get_localization() (clés candidates, fichiers du bundle...)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s : %(message)s")
    try:
        loc = await get_localization()
    except Exception as e:
        print(f"Localisation indisponible : {str(e)[:150]}")
        return
    print(f"Taille du texte de localisation : {len(loc)} caractères, {len(loc.splitlines())} lignes")
    print(f"Début : {loc[:200]!r}")
    shown = 0
    for line in loc.splitlines():
        low = line.lower()
        if any(k in low for k in keys) or "tb3" in low:
            print(line[:200])
            shown += 1
            if shown >= 40:
                print("... (limité à 40 lignes)")
                break
    if shown == 0:
        print("Aucune ligne trouvée.")


if __name__ == "__main__":
    asyncio.run(main())

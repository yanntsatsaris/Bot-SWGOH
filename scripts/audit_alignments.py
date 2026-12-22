"""
audit_alignments.py — Compare les alignements (Light / Dark / Neutral) de Comlink avec ceux stockés.

Sources comparées :
    1. Comlink (référence) : catégories alignment_light / alignment_dark / alignment_neutral,
       avec le même filtre d'unités jouables que sync_all_units.py.
    2. data/unit_alignments.json : fichier lu par services/image_generator.py pour la couleur des reliques.
       Une unité absente de ce fichier est affichée "Light Side" par défaut (cause probable du bug).
    3. Table game_characters (colonne alignment), si la BDD est accessible.

Usage (depuis la racine du projet, sur le serveur) :
    python scripts/audit_alignments.py            # rapport seul
    python scripts/audit_alignments.py --write    # corrige data/unit_alignments.json depuis Comlink
"""
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from services.comlink import get_game_data  # noqa: E402

ALIGN_FILE = ROOT / "data" / "unit_alignments.json"
MAX_LINES = 60


def _comlink_alignment(unit: dict) -> str | None:
    cat_ids = unit.get("categoryId", unit.get("categoryIdList", [])) or []
    if "alignment_light" in cat_ids:
        return "Light Side"
    if "alignment_dark" in cat_ids:
        return "Dark Side"
    if "alignment_neutral" in cat_ids:
        return "Neutral"
    return None


def _show(title: str, rows: list[str]) -> None:
    print(f"\n--- {title} : {len(rows)} ---")
    for r in rows[:MAX_LINES]:
        print(r)
    if len(rows) > MAX_LINES:
        print(f"... ({len(rows) - MAX_LINES} de plus)")


async def main() -> None:
    write = "--write" in sys.argv

    raw_units = await get_game_data()
    comlink: dict[str, str] = {}
    no_alignment: list[str] = []
    seen: set[str] = set()
    for u in raw_units:
        # Même filtre que sync_all_units.py
        if not (u.get("obtainable") is True and str(u.get("obtainableTime")) == "0"):
            continue
        bid = u.get("baseId", "")
        if not bid or bid in seen:
            continue
        seen.add(bid)
        align = _comlink_alignment(u)
        if align:
            comlink[bid] = align
        else:
            no_alignment.append(bid)
    print(f"Comlink : {len(seen)} unités jouables, {len(comlink)} avec alignement, {len(no_alignment)} sans.")

    stored: dict[str, str] = {}
    if ALIGN_FILE.exists():
        stored = json.loads(ALIGN_FILE.read_text(encoding="utf-8"))
    print(f"Fichier {ALIGN_FILE.name} : {len(stored)} entrées.")

    missing = sorted(b for b in comlink if b not in stored)
    wrong = sorted(b for b in comlink if b in stored and stored[b] != comlink[b])
    obsolete = sorted(b for b in stored if b not in comlink)

    _show(
        "Absentes du fichier (affichées Light Side par défaut)",
        [f"{b} : Comlink = {comlink[b]}" + ("   <-- AFFICHAGE FAUX" if comlink[b] != "Light Side" else "") for b in missing],
    )
    _show("Alignement différent entre fichier et Comlink", [f"{b} : fichier = {stored[b]} | Comlink = {comlink[b]}" for b in wrong])
    _show("Dans le fichier mais absentes de Comlink (non jouables ou retirées)", [f"{b} : {stored[b]}" for b in obsolete])
    _show("Jouables sans catégorie d'alignement dans Comlink", sorted(no_alignment))

    # Comparaison avec la table game_characters, si accessible
    try:
        from database.db import get_db

        async with get_db() as db:
            cursor = await db.execute("SELECT base_id, alignment FROM game_characters")
            db_rows = await cursor.fetchall()
        db_map = {str(r["base_id"]).upper(): r["alignment"] for r in db_rows}
        comlink_up = {b.upper(): a for b, a in comlink.items()}
        db_diff = sorted(b for b in comlink_up if b in db_map and db_map[b] != comlink_up[b])
        db_missing = sorted(b for b in comlink_up if b not in db_map)
        _show("BDD game_characters : alignement différent de Comlink", [f"{b} : BDD = {db_map[b]} | Comlink = {comlink_up[b]}" for b in db_diff])
        _show("BDD game_characters : unités absentes", db_missing)
    except Exception as e:
        print(f"\nComparaison BDD ignorée : {str(e)[:150]}")

    if write:
        merged = {**stored, **comlink}
        ALIGN_FILE.write_text(json.dumps(dict(sorted(merged.items())), indent=4), encoding="utf-8")
        print(f"\nFichier {ALIGN_FILE} réécrit : {len(merged)} entrées, {len(missing) + len(wrong)} corrigées ou ajoutées.")
    else:
        print("\nRapport seul. Relance avec --write pour corriger le fichier depuis Comlink.")


if __name__ == "__main__":
    asyncio.run(main())

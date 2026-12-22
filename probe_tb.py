"""
probe_tb.py — Script de test : Comlink expose-t-il des données de Bataille de Territoire (TB) ?

Usage (pendant une TB active) :
    python probe_tb.py <ally_code> [fichier_sortie.json]

Étapes :
    1. Récupère le guildId depuis le profil du joueur.
    2. Appelle /guild avec includeRecentGuildActivityInfo=true.
    3. Sauvegarde la réponse brute dans un fichier JSON.
    4. Affiche un résumé : clés liées à la TB / territoire, vides ou non.
"""
import asyncio
import json
import sys

from services.comlink import get_player, _post_raw

KEYWORDS = ("territory", "territorybattle", "tb", "conflict", "recon", "reserve", "deploy")


def _walk(obj, path="", out=None):
    """Parcourt le JSON et liste les chemins dont la clé contient un mot-clé TB."""
    if out is None:
        out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = f"{path}.{k}" if path else k
            if any(kw in k.lower() for kw in KEYWORDS):
                out.append((p, v))
            _walk(v, p, out)
    elif isinstance(obj, list):
        # On n'explore que les 3 premiers éléments pour ne pas noyer le résumé
        for i, v in enumerate(obj[:3]):
            _walk(v, f"{path}[{i}]", out)
    return out


def _describe(v) -> str:
    if v is None:
        return "null"
    if isinstance(v, (dict, list)):
        if not v:
            return "VIDE"
        size = len(v)
        kind = "liste" if isinstance(v, list) else "objet"
        return f"{kind} de {size} élément(s)"
    return f"valeur = {str(v)[:60]}"


async def main() -> None:
    if len(sys.argv) < 2:
        print("Usage : python probe_tb.py <ally_code> [fichier_sortie.json]")
        return
    ally_code = sys.argv[1]
    out_file = sys.argv[2] if len(sys.argv) > 2 else "tb_probe_output.json"

    player = await get_player(ally_code)
    guild_id = player.get("guildId")
    print(f"Joueur : {player.get('name')} | guildId : {guild_id} | guildName : {player.get('guildName')}")
    if not guild_id:
        print("Aucun guildId dans le profil. Arrêt.")
        return

    data = await _post_raw("guild", {"guildId": guild_id, "includeRecentGuildActivityInfo": True})
    guild = data.get("guild", data)

    with open(out_file, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print(f"Réponse brute sauvegardée dans : {out_file}")
    print(f"Clés de premier niveau : {list(guild.keys())}")

    print("\n--- Clés liées à la TB / territoire ---")
    hits = _walk(guild)
    if not hits:
        print("Aucune clé trouvée.")
    for path, v in hits:
        print(f"{path} -> {_describe(v)}")

    members = guild.get("member", [])
    print(f"\n--- Membres : {len(members)} ---")
    if members:
        types = {}
        for m in members:
            for c in m.get("memberContribution", []) or []:
                types.setdefault(c.get("type"), 0)
                types[c.get("type")] += 1
        print(f"Types de memberContribution rencontrés (type -> nb de membres) : {types}")
        print(f"Clés d'un membre : {list(members[0].keys())}")

    tracker = (guild.get("profile") or {}).get("guildEventTracker")
    print(f"\nprofile.guildEventTracker -> {_describe(tracker)}")


if __name__ == "__main__":
    asyncio.run(main())

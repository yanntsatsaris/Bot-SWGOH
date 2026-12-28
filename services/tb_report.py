"""
services/tb_report.py — Bilan de Bataille de Territoire (TB).

Comlink ne fournit que le bilan d'une TB terminée (recentTerritoryBattleResult),
jamais l'état en direct. Chaque statistique (mapStatId) porte un score par joueur :
  <stat>                                  total
  <stat>_round_<N>                        par phase
  <stat>_zone_phase<NN>_conflict<NN>      par zone
"""
import csv
import io
import re

from services.comlink import _post_raw

# (mapStatId, libellé des colonnes CSV)
STATS = (
    ("summary", "Points"),
    ("power", "Deploiement"),
    ("strike_attempt", "Combats tentes"),
    ("strike_encounter", "Vagues reussies"),
    ("covert_attempt", "Speciales tentees"),
    ("unit_donated", "Dons"),
    ("disobey", "Consignes non suivies"),
)
_ROUND_RE = re.compile(r"^summary_round_(\d+)$")
# Sous cette part de la puissance galactique, le déploiement d'une phase est jugé faible.
# Une mission seule compte déjà pour environ 1 % de déploiement.
LOW_DEPLOY_RATIO = 0.30

# Le nom de zone peut porter le code de la TB (tb3_mixed) et un suffixe _bonus
_ZONE_RE = re.compile(r"^(.+?)_zone_(?:\w+?_)?phase(\d+)_conflict(\d+)(_bonus)?$")


def _to_seconds(value) -> int:
    """Convertit un horodatage Comlink (secondes ou millisecondes, souvent en texte)."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number // 1000 if number > 10**11 else number


def normalize_results(guild: dict) -> list[dict]:
    """
    Transforme les bilans de la réponse /guild en entrées enregistrables.
    Les membres sont joints au bilan : un joueur parti ensuite garde son nom.
    """
    members = [
        {
            "id": m.get("playerId"),
            "name": m.get("playerName"),
            "gp": int(m.get("galacticPower") or 0),
            "join_time": _to_seconds(m.get("guildJoinTime")),
        }
        for m in guild.get("member", [])
    ]
    results = []
    for tb in guild.get("recentTerritoryBattleResult", []):
        stats = {
            s["mapStatId"]: {p["memberId"]: int(p.get("score") or 0) for p in s.get("playerStat", [])}
            for s in tb.get("finalStat", [])
        }
        results.append({
            "instance_id": tb["instanceId"],
            "definition_id": tb.get("definitionId", "?"),
            "start_time": _to_seconds(tb.get("startTime")),
            "end_time": _to_seconds(tb.get("endTime")),
            "total_stars": int(tb.get("totalStars") or 0),
            "payload": {"stats": stats, "members": members},
        })
    return results


async def fetch_guild(guild_id: str) -> dict:
    """Profil de guilde avec l'activité récente (dont les bilans de TB)."""
    data = await _post_raw("guild", {"guildId": guild_id, "includeRecentGuildActivityInfo": True})
    return data.get("guild", data)


def build_report(tb: dict) -> dict:
    """Calcule le classement et les absents par phase à partir d'un bilan enregistré."""
    stats = tb["payload"]["stats"]
    # Un joueur arrivé après le début de la TB n'est pas compté comme absent
    members = [m for m in tb["payload"]["members"] if m["join_time"] <= tb["start_time"]]
    names = {m["id"]: m["name"] for m in tb["payload"]["members"]}
    phases = sorted(int(m.group(1)) for m in map(_ROUND_RE.match, stats) if m)

    def score(stat: str, player_id: str) -> int:
        return stats.get(stat, {}).get(player_id, 0)

    def absents(stat: str) -> list[str]:
        return sorted((m["name"] for m in members if not score(stat, m["id"])), key=str.lower)

    def low_deploy(stat: str) -> list[tuple[str, float]]:
        """(nom, part de la puissance déployée), du plus faible au plus fort."""
        low = [
            (m["name"], score(stat, m["id"]) / m["gp"])
            for m in members
            if m["gp"] and score(stat, m["id"]) < m["gp"] * LOW_DEPLOY_RATIO
        ]
        return sorted(low, key=lambda item: (item[1], item[0].lower()))

    ranking = sorted(
        ((names.get(pid, "Ancien membre"), points) for pid, points in stats.get("summary", {}).items()),
        key=lambda item: item[1], reverse=True,
    )
    return {
        "member_count": len(members),
        "total_points": sum(stats.get("summary", {}).values()),
        "total_deploy": sum(stats.get("power", {}).values()),
        "ranking": ranking,
        "never_fought": absents("strike_attempt"),
        "phases": [
            {
                "phase": n,
                "points": sum(stats.get(f"summary_round_{n}", {}).values()),
                "deploy": sum(stats.get(f"power_round_{n}", {}).values()),
                "low_deploy": low_deploy(f"power_round_{n}"),
                "no_combat": absents(f"strike_attempt_round_{n}"),
            }
            for n in phases
        ],
    }


def _csv_bytes(rows: list[list]) -> bytes:
    """CSV lisible directement par Excel en français."""
    buffer = io.StringIO()
    csv.writer(buffer, delimiter=";").writerows(rows)
    return buffer.getvalue().encode("utf-8-sig")


def _players(tb: dict) -> list[tuple[str, str, int | str]]:
    """(id, nom, puissance) des membres, puis des joueurs partis présents dans les stats."""
    players = [(m["id"], m["name"], m["gp"]) for m in tb["payload"]["members"]]
    known = {p[0] for p in players}
    former = {pid for scores in tb["payload"]["stats"].values() for pid in scores} - known
    players += [(pid, f"Ancien membre {pid[:6]}", "") for pid in sorted(former)]
    return sorted(players, key=lambda p: tb["payload"]["stats"].get("summary", {}).get(p[0], 0), reverse=True)


def players_csv(tb: dict) -> bytes:
    """Une ligne par joueur : totaux puis détail par phase."""
    stats = tb["payload"]["stats"]
    phases = sorted(int(m.group(1)) for m in map(_ROUND_RE.match, stats) if m)
    columns = [(stat, f"{label} total") for stat, label in STATS]
    columns.append(("covert_complete", "Speciales reussies total"))
    columns += [(f"{stat}_round_{n}", f"P{n} {label}") for n in phases for stat, label in STATS]

    rows = [["Joueur", "Puissance galactique"] + [label for _, label in columns]]
    for pid, name, gp in _players(tb):
        rows.append([name, gp] + [stats.get(stat, {}).get(pid, 0) for stat, _ in columns])
    return _csv_bytes(rows)


def points_csv(tb: dict) -> bytes:
    """
    Déploiement et combats par joueur et par phase, avec une ligne TOTAL.
    Les points de combat sont les points du joueur moins son déploiement.
    Les points de pelotons ne figurent pas dans les données du jeu.
    """
    stats = tb["payload"]["stats"]
    phases = sorted(int(m.group(1)) for m in map(_ROUND_RE.match, stats) if m)
    header = ["Joueur"]
    for n in phases:
        header += [f"P{n} Deploiement", f"P{n} Combat"]
    header += ["Total Deploiement", "Total Combat"]

    rows = []
    for pid, name, _ in _players(tb):
        values = []
        for n in phases:
            deploy = stats.get(f"power_round_{n}", {}).get(pid, 0)
            values += [deploy, stats.get(f"summary_round_{n}", {}).get(pid, 0) - deploy]
        values += [sum(values[0::2]), sum(values[1::2])]
        rows.append([name] + values)

    totals = ["TOTAL"] + [sum(column) for column in list(zip(*rows))[1:]]
    return _csv_bytes([header] + rows + [totals])


def zones_csv(tb: dict) -> bytes:
    """Une ligne par joueur, statistique et zone."""
    labels = dict(STATS)
    names = {pid: name for pid, name, _ in _players(tb)}
    # La "phase" d'un nom de zone est le palier de la planète, pas le jour de la TB :
    # une planète reste ouverte sur plusieurs phases et cumule leurs points.
    rows = []
    for stat_id, scores in tb["payload"]["stats"].items():
        match = _ZONE_RE.match(stat_id)
        if not match:
            continue
        kind, phase, zone = match.group(1), int(match.group(2)), int(match.group(3))
        if match.group(4):
            zone = f"{zone} bonus"
        for pid, value in scores.items():
            rows.append([phase, zone, labels.get(kind, kind), names.get(pid, pid), value])
    rows.sort(key=lambda r: (r[0], str(r[1]), r[2], -r[4]))
    return _csv_bytes([["Palier", "Zone", "Statistique", "Joueur", "Valeur"]] + rows)

"""
services/gac_attack_planner.py
Planification et filtrage des counters.
"""
import logging
from database.db import (
    get_counters_from_db,
    get_counter_feedback_stats,
    get_player_feedback_teams,
    record_counter_feedback,
)

log = logging.getLogger(__name__)


# Personnages dont l'Omicron GAC est particulièrement décisif pour leur efficacité en contre.
# Si le joueur n'a pas activé leur omicron, un badge ⚠️ / ! s'affiche et le score est ajusté.
NEEDS_GAC_OMICRON = {
    "WAMPA", "SAVAGEOPRESS", "QUIGONJINN", "IDENVERSIOEMPIRE", 
    "CAPTAINREX", "DARTHTRAYA", "ZAMWESELL", "ZORIIBLISS", "DASHRENDAR",
    "CHIEFCHIRPA", "TARONMALICOS", "DARTHBANE", "STARKILLER", "QUEENAMIDALA",
    "BAYLANSKOLL", "BENSOLO", "ADMIRALRADDUS", "CEREJUNDA", "DARTHMALGUS",
    "DARKREY", "ASAJVENTRESS", "FIRSTORDERTIEPILOT", "BOBAFETTSCION",
    "HEROAMIRAL", "PRINCESSKNEESAA", "CAPTAINDROGAN", "KRRSANTAN"
}

# Personnages ou leaders capables de battre des défenses même avec un fort déficit de reliques (Relic Delta négatif)
HARD_COUNTERS_BYPASS_DELTA = {
    "WAMPA", "SAVAGEOPRESS", "DARTHBANE"
}

# Unités légitimes reconnues capables de mener un contre en Solo
RECOGNIZED_SOLO_LEADERS = {
    "WAMPA", "NEST", "SAVAGEOPRESS", "DARTHBANE", "SUPREMELEADERKYLOREN",
    "SITHPALPATINE", "DARTHMALAK", "AHSOKATANAFULCRUM", "LORDVADER", "JEDIMASTERLUKE"
}

# Relic max accessible selon le nombre d'étoiles du personnage
# (en dessous de 7★, le relic max est limité mais le perso EST utilisable en GAC)
MAX_RELIC_BY_RARITY = {
    7: 9,   # 7★ : R1 → R9 (aucune limite)
    6: 5,   # 6★ : R1 → R5
    5: 4,   # 5★ : R1 → R4
    4: 3,   # 4★ : R1 → R3
    3: 2,   # 3★ : R1 → R2
    2: 1,   # 2★ : R1
    1: 0,   # 1★ : pas de relic
}

# Seuils d'aptitude au combat adaptés par ligue.
# min_gear   : niveau de gear minimum pour être considéré "utilisable"
# min_rarity : nombre d'étoiles minimum (0 = toutes acceptées si relic présent)
# require_relic_or_g12 : True = exige G12 OU Relic (désactivé pour les petits comptes)
LEAGUE_THRESHOLDS = {
    "CARBONITE": {"min_gear": 6,  "min_rarity": 4, "require_g12_or_relic": False},
    "BRONZIUM":  {"min_gear": 8,  "min_rarity": 5, "require_g12_or_relic": False},
    "CHROMIUM":  {"min_gear": 10, "min_rarity": 6, "require_g12_or_relic": True },
    "AURODIUM":  {"min_gear": 12, "min_rarity": 7, "require_g12_or_relic": True },
    "KYBER":     {"min_gear": 12, "min_rarity": 7, "require_g12_or_relic": True },
}


# Leaders/Unités dont le Zéta est absolument indispensable pour l'efficacité du contre
ZETA_DEPENDENT_LEADERS = {
    "COMMANDERLUKESKYWALKER", "JEDIKNIGHTREVAN", "VEERS", "BOSSK", "DARTHTRAYA",
    "EMPERORPALPATINE", "SUPREMELEADERKYLOREN", "SITHPALPATINE", "IDENVERSIOEMPIRE",
    "GENERALHUX", "FINN", "PADMEAMIDALA", "MOTHERTALZIN", "GARSAXON", "MANDALORIAN",
    "GREEFCARGA", "GEONOSIANBROODALPHA", "HEROAMIRAL", "JEDIMASTERKENOBI", "MARAJADE", "JANGOFETT"
}

def filter_counters_by_roster(
    counters: list[dict], 
    my_roster_index: dict, 
    format_type: str, 
    league: str = "KYBER",
    enemy_roster_index: dict = None,
) -> list[dict]:

    """
    Filtre et enrichit les counters selon le roster du joueur.

    Prend en compte le Relic Delta et les Zétas/Omicrons vitaux pour garantir
    des propositions de contres fiables avec un DPS suffisant.
    """
    thresh = LEAGUE_THRESHOLDS.get(league.upper(), LEAGUE_THRESHOLDS["KYBER"])
    min_gear             = thresh["min_gear"]
    min_rarity           = thresh["min_rarity"]
    require_g12_or_relic = thresh["require_g12_or_relic"]

    result = []
    
    for counter in counters:
        max_atk_members = 2 if format_type == "3v3" else 4
        all_ids = [counter["atk_leader_id"]] + counter.get("atk_members_ids", [])[:max_atk_members]
        
        # ── Anti-Faux Solos : Interdire les solos non-reconnus ──────────────
        # Un contre composé d'un seul personnage (solo) n'est valide QUE si le leader est un solo reconnu.
        # Cela élimine les entrées de données incomplètes (ex: Emperor Palpatine Solo).
        if len(all_ids) == 1 and counter["atk_leader_id"].upper() not in RECOGNIZED_SOLO_LEADERS:
            continue

        # ── Anti-Gaspillage Solos : Interdire les personnages solos en soutiens dans d'autres équipes ──
        # Wampa, Nest et Savage doivent être réservés pour leurs propres contres et ne JAMAIS être placés en bouche-trou.
        SOLO_ONLY_CHARACTERS = {"WAMPA", "NEST", "SAVAGEOPRESS"}
        if len(all_ids) > 1:
            atk_members = counter.get("atk_members_ids", [])
            if any(m.upper() in SOLO_ONLY_CHARACTERS for m in atk_members):
                continue

        # ── Gestion spéciale Gungans 4/4 (sans Jar Jar) ──
        # Si le contre propose Jar Jar mais que le joueur possède les 4 Gungans de base (Boss Nass, Tarpals, Phalanx, Boomadier),
        # l'équipe 4 Gungans est automatiquement conservée en sous-effectif (4v5) sans être rejetée ni comblée par des persos non-Gungans !
        if counter["atk_leader_id"].upper() == "BOSSNASS" and "JARJARBINKS" in [x.upper() for x in all_ids]:
            if "JARJARBINKS" not in my_roster_index:
                all_ids = [x for x in all_ids if x.upper() != "JARJARBINKS"]
                counter = {**counter, "atk_members_ids": [x for x in counter.get("atk_members_ids", []) if x.upper() != "JARJARBINKS"]}
        
        # ── Calcul préalable de la puissance relique ennemie ──────────────
        def_ids = [counter.get("def_leader_id")] + counter.get("def_members_ids", [])
        def_relics = []
        if enemy_roster_index:
            for duid in def_ids:
                if duid and duid.upper() in enemy_roster_index:
                    def_relics.append(enemy_roster_index[duid.upper()].get("relic_tier", 0))
        def_relic_avg = (sum(def_relics) / max(len(def_relics), 1)) if def_relics else 3.0

        available = []       # Possédés ET prêts (seuils league)
        owned_not_ready = [] # Possédés mais pas encore au niveau requis
        missing = []         # Complètement non possédés ou incompatibles → éliminatoire
        missing_omicron = []
        missing_zeta = []
        roster_power = 0

        for unit_id in all_ids:
            unit = my_roster_index.get(unit_id.upper())

            if unit is None:
                missing.append(unit_id)
                continue

            r_tier = unit.get("relic_tier", 0)
            g_tier = unit.get("gear_tier", 0)
            rarity = unit.get("rarity", 0)
            level  = unit.get("level", 85)
            has_omi = unit.get("has_omicron") or unit.get("omicrons", 0) > 0
            z_count = unit.get("zetas", 0)

            # ── Règle absolue 100% Reliques contre défenses Reliques ──────────
            # En Kyber / Aurodium / Chromium, exige des reliques. En Bronzium / Carbonite,
            # autorise les équipes G12 (elles auront simplement un malus de Relic Delta au score).
            is_hard_counter = unit_id.upper() in HARD_COUNTERS_BYPASS_DELTA or counter.get("atk_leader_id", "").upper() in HARD_COUNTERS_BYPASS_DELTA
            if def_relic_avg >= 1.0 and r_tier == 0 and not is_hard_counter and require_g12_or_relic:
                missing.append(unit_id)
                continue

            # ── Règle anti-perso "Pas Monté" (Niveau 1 / Gear très bas) ───────
            min_playable_gear = max(6, min_gear - 2) if not require_g12_or_relic else 9
            is_unbuilt = (r_tier == 0) and (g_tier < min_playable_gear or level < 60) and not has_omi

            if is_unbuilt:
                missing.append(unit_id)
                continue

            # ── Logique de disponibilité adaptée par étoiles, omicrons & league ─
            meets_rarity = rarity >= min_rarity
            max_relic_for_rarity = MAX_RELIC_BY_RARITY.get(rarity, 0)
            has_relic = r_tier >= 1
            at_relic_cap = has_relic and (rarity < 7) and (r_tier >= max_relic_for_rarity)
            is_7star = rarity == 7

            if require_g12_or_relic:
                if has_relic or has_omi:
                    unit_ready = meets_rarity or at_relic_cap or has_omi
                elif is_7star:
                    unit_ready = g_tier >= min_gear
                else:
                    unit_ready = False
            else:
                unit_ready = (rarity >= min_rarity) and (g_tier >= min_gear or has_relic or has_omi)

            # Vérification si le leader/membre a 0 Zéta alors qu'il est zéta-dépendant
            if unit_id.upper() in ZETA_DEPENDENT_LEADERS and z_count == 0:
                missing_zeta.append(unit_id)

            if unit_ready:
                available.append(unit_id)
                roster_power += (r_tier * 10) + g_tier
                if unit_id.upper() in NEEDS_GAC_OMICRON and not has_omi:
                    missing_omicron.append(unit_id)
            else:
                owned_not_ready.append(unit_id)
                roster_power += g_tier

        # ── Règle absolue : aucun perso non-possédé ni Zéta essentiel manquant ──
        if missing or missing_zeta:
            continue

        # Une équipe avec des Zétas essentiels manquants n'est PAS considérée 100% prête
        all_ready    = len(owned_not_ready) == 0 and len(missing_zeta) == 0
        availability = len(available) / max(len(all_ids), 1)

        # ── Calcul du Relic Delta (Attaque vs Défense) ──────────────────────
        atk_relics = [my_roster_index.get(uid.upper(), {}).get("relic_tier", 0) for uid in all_ids if my_roster_index.get(uid.upper())]
        atk_relic_avg = sum(atk_relics) / max(len(atk_relics), 1)


        relic_delta = atk_relic_avg - def_relic_avg
        # ── Règle absolue de viabilité face aux défenses haut niveau (Relic 4+) ──
        # Si une défense ennemie a une moyenne de Relique élevée (def_relic_avg >= 4.0),
        # envoyer une équipe qui a 0 Relique (ex: G8/G12) est voué à l'échec total (sauf hard counters solo comme Wampa/Savage/Bane).
        if def_relic_avg >= 4.0 and atk_relic_avg < 1.0 and not is_hard_counter:
            continue

        if relic_delta <= -4.0 and not is_hard_counter:
            continue

        relic_delta_score = 0 if (is_hard_counter or relic_delta >= 0) else (relic_delta * 5)

        base_win_pct = counter.get("win_pct", 0)
        
        # ── Ajustement réaliste du win_pct selon le déficit de reliques ──
        adjusted_win_pct = base_win_pct
        if relic_delta < -1.0 and not is_hard_counter:
            # Si l'équipe d'attaque est déjà R5+, le delta est mineur (3% par palier).
            # Si l'équipe est sous R3 / G12, la pénalité est plus sévère (8% par palier).
            tier_rate = 3.0 if atk_relic_avg >= 5.0 else (5.0 if atk_relic_avg >= 3.0 else 10.0)
            penalty = min(50.0, abs(relic_delta) * tier_rate)
            adjusted_win_pct = max(15.0, base_win_pct - penalty)

        # Score mémoire, diminué de la pénalité de reliques appliquée au taux de victoire
        relic_penalty = max(0.0, (base_win_pct - adjusted_win_pct) / 100)
        final_score = max(0.0, counter.get("final_score", base_win_pct / 100) - relic_penalty)
        
        # Pénalité si zéta vital manquant (ex: Mando 0 zéta)
        if missing_zeta:
            final_score *= 0.5

        # Pénalité si omicron manquant sur des personnages clés du contre
        if missing_omicron:
            critical_solos = {"WAMPA", "SAVAGEOPRESS", "DARTHBANE", "QUIGONJINN", "CHIEFCHIRPA", "IDENVERSIOEMPIRE"}
            if any(uid.upper() in critical_solos for uid in missing_omicron):
                final_score *= 0.35
                adjusted_win_pct = min(adjusted_win_pct, 45.0)
            else:
                final_score *= 0.75
                adjusted_win_pct = max(15.0, adjusted_win_pct - 15.0)

        # ── Règle anti-perso G12 contre défense Relique ─────────────
        has_unsubbed_g12 = any(my_roster_index.get(uid.upper(), {}).get("relic_tier", 0) == 0 for uid in all_ids)

        if has_unsubbed_g12 and def_relic_avg >= 1.0 and not is_hard_counter and require_g12_or_relic:
            all_ready = False
            final_score *= 0.1

        result.append({
            **counter,
            "win_pct":             round(adjusted_win_pct, 1),
            "roster_availability": availability,
            "all_members_ready":   all_ready,
            "all_members_owned":   True,
            "roster_power":        roster_power,
            "relic_delta":          relic_delta,
            "relic_delta_score":    relic_delta_score,
            "missing":             owned_not_ready,
            "missing_omicron":     missing_omicron,
            "missing_zeta":        missing_zeta,
            "needs_omicron":       len(missing_omicron) > 0,
            "final_score":         final_score,
        })

    result.sort(key=lambda c: (
        1 if c["all_members_ready"] else 0,
        round(c["final_score"] * 20),     # paliers de 5 % (données scrapées + retours joueurs)
        c.get("is_def_match", 0),
        c.get("relic_delta_score", 0),
        c["roster_power"],
        c["roster_availability"],
    ), reverse=True)

    dedup = []
    seen_leaders = set()
    for c in result:
        if c["atk_leader_id"] not in seen_leaders:
            seen_leaders.add(c["atk_leader_id"])
            dedup.append(c)

    has_positive_winrate = any(c.get("win_pct", 0) > 0 for c in dedup)
    if has_positive_winrate:
        dedup = [c for c in dedup if c.get("win_pct", 0) > 0]

    return dedup



# Noms courts de vaisseaux amiraux -> base_id
CAPITAL_MAP = {
    "NEGOTIATOR": "CAPITALNEGOTIATOR",
    "PROFUNDITY": "CAPITALPROFUNDITY",
    "LEVIATHAN": "CAPITALLEVIATHAN",
    "EXECUTOR": "CAPITALEXECUTOR",
    "HOMEONE": "CAPITALMONCALAMARICRUISER",
    "CHIMAERA": "CAPITALCHIMAERA",
    "FINALIZER": "CAPITALFINALIZER",
    "EXECUTRIX": "CAPITALSTARDESTROYER",
    "MALEVOLENCE": "CAPITALMALEVOLENCE",
    "RADDUS": "CAPITALRADDUS",
    "ENDURANCE": "CAPITALJEDICRUISER",
}

# Confiance accordée aux données : un taux observé sur peu de combats est ramené vers 50 %
PRIOR_SEEN = 20
# Poids des retours joueurs : plein effet à partir de 3 combats, plafonné à 60 %
FEEDBACK_FULL_WEIGHT_COUNT = 5
FEEDBACK_MAX_WEIGHT = 0.6


def score_counter(win_pct: float, seen: int, feedback: dict) -> float:
    """Score entre 0 et 1 combinant les données scrapées et les retours des joueurs."""
    seen = seen or 0
    score = ((win_pct or 0) * seen + 50 * PRIOR_SEEN) / (seen + PRIOR_SEEN) / 100
    if feedback["win_rate"] is None:
        return score
    weight = min(feedback["total"] / FEEDBACK_FULL_WEIGHT_COUNT, FEEDBACK_MAX_WEIGHT)
    return score * (1 - weight) + feedback["win_rate"] * weight


async def merge_player_teams(counters: list[dict], def_leader_id: str, format_type: str) -> list[dict]:
    """Ajoute les équipes gagnantes des joueurs absentes des données scrapées."""
    known = {(c.get("atk_leader_id") or "").upper() for c in counters}
    teams = await get_player_feedback_teams(def_leader_id, format_type)
    for team in sorted(teams, key=lambda t: (t["wins"], t["total"]), reverse=True):
        leader = team["atk_leader_id"].upper()
        if team["wins"] <= 0 or leader in known:
            continue
        known.add(leader)
        counters.append({
            "season_id": "players",
            "def_leader_id": def_leader_id,
            "def_members_ids": [],
            "atk_leader_id": leader,
            "atk_members_ids": team["atk_members_ids"],
            "seen": team["total"],
            "win_pct": round(team["wins"] / team["total"] * 100, 1),
            "avg_banners": 0.0,
        })
    return counters


async def record_attack_feedback(enemy_team: dict, atk_units: list[str], format_type: str, won: bool, discord_id: str) -> None:
    """Mémorise le résultat d'un combat. N'interrompt jamais la commande appelante."""
    def_leader = ((enemy_team or {}).get("leader_id") or "").upper()
    def_leader = CAPITAL_MAP.get(def_leader, def_leader)
    if not atk_units or def_leader in ("", "USED", "NONE", "EMPTY"):
        return
    try:
        await record_counter_feedback(
            def_leader, enemy_team.get("members_ids") or [], atk_units[0], atk_units[1:],
            format_type, "win" if won else "loss", discord_id
        )
    except Exception as e:
        log.warning("Impossible d'enregistrer le retour du combat contre %s: %s", def_leader, e)


async def get_best_counter_with_memory(
    def_leader_id: str, 
    def_members_ids: list[str], 
    format_type: str, 
    my_roster_index: dict, 
    excluded_chars: set = None,
    league: str = "KYBER",
    enemy_roster_index: dict = None,
) -> list[dict]:
    """
    Sélectionne les meilleurs counters en intégrant l'historique de feedback et le roster du joueur.
    """
    counters = await get_counters_from_db(def_leader_id, format_type)
    
    counters = await merge_player_teams(counters, def_leader_id, format_type)

    if not counters:
        return []

    
    # -------------------------------------------------------------
    # Évaluation de la correspondance de la défense
    # (Bonus aux contres spécifiques, mais SANS supprimer les autres contres)
    # -------------------------------------------------------------
    def_set = set(m.upper() for m in def_members_ids) if def_members_ids else set()
    for counter in counters:
        c_def_set = set(m.upper() for m in counter.get("def_members_ids", []))
        if def_set and len(def_set.intersection(c_def_set)) >= max(1, len(def_set) - 1):
            counter["is_def_match"] = 1
        else:
            counter["is_def_match"] = 0
            
    for counter in counters:
        feedback = await get_counter_feedback_stats(counter["atk_leader_id"], def_leader_id, format_type)
        counter["feedback_wins"] = feedback["wins"]
        counter["feedback_total"] = feedback["total"]
        counter["feedback_win_rate"] = feedback["win_rate"]
        
        counter["final_score"] = score_counter(counter.get("win_pct", 0), counter.get("seen", 0), feedback)
    
    if excluded_chars:
        counters = [
            c for c in counters
            if not set([c["atk_leader_id"]] + c["atk_members_ids"]).intersection(excluded_chars)
        ]
        
    filtered = filter_counters_by_roster(counters, my_roster_index, format_type, league=league, enemy_roster_index=enemy_roster_index)
    
    # ── Fallback progressif si aucun contre strict n'est trouvé pour le roster ──────
    if not filtered and league.upper() not in ["BRONZIUM", "CARBONITE"]:
        log.info(f"Aucun contre strict en {league} pour {def_leader_id}, tentative de fallback Bronzium...")
        filtered = filter_counters_by_roster(counters, my_roster_index, format_type, league="BRONZIUM", enemy_roster_index=enemy_roster_index)
        
    if not filtered and league.upper() != "CARBONITE":
        log.info(f"Tentative de fallback Carbonite pour {def_leader_id}...")
        filtered = filter_counters_by_roster(counters, my_roster_index, format_type, league="CARBONITE", enemy_roster_index=enemy_roster_index)
        
    return filtered

"""
cogs/gac.py — Commandes slash liées à la Grande Arène (GAC)
"""
import asyncio
import logging

import discord
from discord import app_commands
from discord.ext import commands

from database.db import get_db
from utils.helpers import format_ally_code
from config import FORUM_CHANNEL_ID

log = logging.getLogger(__name__)

# Cache court terme pour les lectures DB répétées lors de l'autocomplete (évite de re-payer la latence réseau à chaque frappe/tentative)
_autocomplete_cache: dict[str, tuple[float, object]] = {}
_AUTOCOMPLETE_CACHE_TTL = 15  # secondes


async def _cached_fetch(key: str, factory):
    import time
    now = time.monotonic()
    cached = _autocomplete_cache.get(key)
    if cached and (now - cached[0]) < _AUTOCOMPLETE_CACHE_TTL:
        return cached[1]
    value = await factory()
    _autocomplete_cache[key] = (now, value)
    return value


HELP_MESSAGE = """
🤖 **Bienvenue sur Bot-SWGOH !**

Ce bot est ton assistant personnel pour dominer la Grande Arène (GAC).
Voici les commandes principales que tu peux utiliser :

🔍 **`/gac-scout <code_allié_ennemi> <format>`**
> Scanne l'historique de ton adversaire, prédit sa défense et génère ta carte de contre-défense sur mesure.
> *Boutons interactifs sous la carte : [🔒 Valider ma Défense], [✏️ Ma Défense], [✏️ Défense Ennemie], et [⚔️ Plan d'Attaque Global].*

⚔️ **`/gac-counter <leader_ennemi> <format> [membres...]`**
> Recherche les meilleurs contres contre une équipe spécifique en utilisant **uniquement ton roster disponible** (tes unités posées en défense ou déjà brûlées en attaque sont automatiquement exclues).
> *Utilise les boutons [Victoire] ou [Défaite] pour enregistrer le résultat du combat et brûler l'équipe engagée.*

✏️ **`/gac-edit-slot <cote> <zone> <slot> <leader> [membres...]`**
> Modifie un emplacement d'équipe spécifique (sur ta défense ou la défense adverse) avec l'**autocomplétion textuelle des personnages** pour réajuster la carte exacte vue en jeu.

⚔️ **Planificateur d'Attaque Global (`[⚔️ Plan d'Attaque Global]`)**
> Génère une carte visuelle complète attribuant le meilleur contre 100% prêt de ton roster à chaque secteur ennemi.

⚔️ **`/gac-record-battle <zone> <slot> <resultat> [leader] [membres...]`**
> Enregistre le résultat d'un combat d'attaque avec l'équipe de ton choix (ou l'équipe suggérée), brûle les unités utilisées et réactualise instantanément la carte du plan d'attaque.

🧹 **`/gac-reset-round`**
> Réinitialise manuellement tes unités brûlées pour le round actif. (Le bot effectue également un reset automatique chaque soir de fin de combat à 23h00 Paris).

ℹ️ **`/help`**
> Affiche ce message d'aide à tout moment.
"""


async def unit_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    zone_raw = str(getattr(interaction.namespace, "zone", "") or "")
    is_fleet = ("fleet" in zone_raw.lower() or "flotte" in zone_raw.lower())
    has_zone = bool(zone_raw)

    # Récupérer les unités déjà renseignées dans les autres champs de la même commande
    already_selected = set()
    for field_name in [
        "leader", "membre_2", "membre_3", "membre_4", "membre_5",
        "renfort_1", "renfort_2", "renfort_3", "renfort_4"
    ]:
        val = getattr(interaction.namespace, field_name, None)
        if val and isinstance(val, str) and val.strip():
            already_selected.add(val.strip().upper())

    target_type = "ship" if is_fleet else "character"
    current_lower = current.strip().lower() if current else ""
    
    choices = []
    seen_bids = set()

    async with get_db() as db:
        if current_lower:
            # 1. Recherche prioritaire dans les abréviations (ex: SLKR, CLS, JMK...)
            try:
                # Connexion dédiée : un échec ici ne doit pas bloquer la recherche standard (PostgreSQL)
                async with get_db() as alias_db:
                    if has_zone:
                        cursor_alias = await alias_db.execute(
                            """
                            SELECT a.alias, c.base_id, c.name
                            FROM unit_aliases a
                            JOIN game_characters c ON UPPER(a.base_id) = UPPER(c.base_id)
                            WHERE c.type = ? AND (LOWER(a.alias) = ? OR LOWER(a.alias) LIKE ?)
                            ORDER BY LENGTH(a.alias) ASC, a.alias ASC
                            LIMIT 15
                            """,
                            (target_type, current_lower, f"{current_lower}%")
                        )
                    else:
                        cursor_alias = await alias_db.execute(
                            """
                            SELECT a.alias, c.base_id, c.name
                            FROM unit_aliases a
                            JOIN game_characters c ON UPPER(a.base_id) = UPPER(c.base_id)
                            WHERE LOWER(a.alias) = ? OR LOWER(a.alias) LIKE ?
                            ORDER BY LENGTH(a.alias) ASC, a.alias ASC
                            LIMIT 15
                            """,
                            (current_lower, f"{current_lower}%")
                        )
                    alias_rows = await cursor_alias.fetchall()
                    for r in alias_rows:
                        bid = r["base_id"].upper()
                        if bid not in already_selected and bid not in seen_bids:
                            choices.append(app_commands.Choice(
                                name=f"⚡ [{r['alias'].upper()}] {r['name']} ({r['base_id']})",
                                value=r["base_id"]
                            ))
                            seen_bids.add(bid)
            except Exception as err:
                log.debug("Erreur recherche alias dans autocomplete: %s", err)

            # 2. Recherche standard par nom et base_id
            if has_zone:
                cursor = await db.execute(
                    """
                    SELECT base_id, name 
                    FROM game_characters 
                    WHERE type = ? AND (LOWER(name) LIKE ? OR LOWER(base_id) LIKE ?)
                    ORDER BY name ASC
                    LIMIT 35
                    """,
                    (target_type, f"%{current_lower}%", f"%{current_lower}%")
                )
            else:
                cursor = await db.execute(
                    """
                    SELECT base_id, name 
                    FROM game_characters 
                    WHERE LOWER(name) LIKE ? OR LOWER(base_id) LIKE ?
                    ORDER BY name ASC
                    LIMIT 35
                    """,
                    (f"%{current_lower}%", f"%{current_lower}%")
                )
            rows = await cursor.fetchall()
        else:
            if has_zone:
                cursor = await db.execute(
                    """
                    SELECT base_id, name 
                    FROM game_characters 
                    WHERE type = ?
                    ORDER BY name ASC
                    LIMIT 35
                    """,
                    (target_type,)
                )
            else:
                cursor = await db.execute(
                    """
                    SELECT base_id, name 
                    FROM game_characters 
                    ORDER BY name ASC
                    LIMIT 35
                    """
                )
            rows = await cursor.fetchall()

    for row in rows:
        bid = row["base_id"].upper()
        if bid not in already_selected and bid not in seen_bids:
            choices.append(app_commands.Choice(name=f"{row['name']} ({row['base_id']})", value=row["base_id"]))
            seen_bids.add(bid)
            if len(choices) >= 25:
                break
                
    return choices[:25]


async def slot_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[int]]:
    # Normalisation robuste de la zone
    zone_raw = str(getattr(interaction.namespace, "zone", "") or "")
    zone = "North"
    for z_candidate in ["North", "South", "Back", "Fleet"]:
        if z_candidate.lower() in zone_raw.lower():
            zone = z_candidate
            break

    is_enemy_edit = False
    # Normalisation robuste du côté (Ma Défense vs Défense Adverse)
    cmd_name = str(getattr(interaction.command, "name", "") or "").lower()
    cote_raw = str(getattr(interaction.namespace, "cote", "") or "").lower()
    
    if "record-battle" in cmd_name:
        # Snapshot des zones ennemies scoutées, rafraîchi à chaque exécution de /gac-record-battle
        used_type_target = "enemy_defense"
    elif "enemy" in cote_raw or "adverse" in cote_raw:
        # Snapshot du scout + overrides manuels (fusionnés plus bas)
        used_type_target = "enemy_defense"
        is_enemy_edit = True
    else:
        used_type_target = "defense"

    discord_id = str(interaction.user.id)
    
    from database.db import get_db, load_active_gac_session, load_user_defense_zones
    from services.unit_names import get_name
    from utils.gac_config import get_gac_quotas
    
    league = "KYBER"
    format_type = "5v5"
    is_record_battle = "record-battle" in cmd_name

    async def _fetch_cleared_slots():
        if not is_record_battle:
            return set()
        try:
            async with get_db() as db:
                c_cursor = await db.execute(
                    "SELECT slot_index FROM active_sector_status WHERE discord_id = ? AND zone = ? AND status = 'CLEARED'",
                    (discord_id, zone)
                )
                c_rows = await c_cursor.fetchall()
                return {r["slot_index"] for r in c_rows}
        except Exception:
            return set()

    # Les 3 requêtes sont indépendantes : on les lance en parallèle pour rester sous les 3s de Discord
    async def _fetch_manual_zones():
        if not is_enemy_edit:
            return {}
        return await load_user_defense_zones(discord_id, "enemy_defense_manual")

    session_result, user_zones_result, cleared_slots, manual_zones = await asyncio.gather(
        _cached_fetch(f"session:{discord_id}", lambda: load_active_gac_session(discord_id)),
        _cached_fetch(f"zones:{discord_id}:{used_type_target}", lambda: load_user_defense_zones(discord_id, used_type_target)),
        _fetch_cleared_slots(),
        _fetch_manual_zones(),
        return_exceptions=True,
    )

    # 1. Session active (ligue / format)
    session = session_result if not isinstance(session_result, Exception) else None
    if session:
        if session.get("league"):
            league = session["league"].upper()
        if session.get("format"):
            format_type = session["format"]
    elif isinstance(session_result, Exception):
        log.debug("Erreur lecture session active pour slot_autocomplete: %s", session_result)

    # 2. Quotas de la ligue
    quotas = get_gac_quotas(league, format_type)
    quota_slots = quotas.get(zone, 4 if league == "KYBER" else 2)

    # 3. Charger les équipes actuelles enregistrées pour cette zone
    slots_dict = {}
    zone_teams = []
    if isinstance(user_zones_result, Exception):
        log.debug("Erreur lecture user_zones pour slot_autocomplete: %s", user_zones_result)
    else:
        zone_teams = user_zones_result.get(zone, [])
        for idx, t in enumerate(zone_teams, 1):
            s_idx = t.get("slot_index") or idx
            ldr = t.get("leader_id")
            if ldr and ldr not in ["USED", "None", "EMPTY", "Vide"]:
                slots_dict[s_idx] = ldr

        # Les slots modifiés manuellement ont priorité sur le snapshot du scout
        if is_enemy_edit and isinstance(manual_zones, dict):
            for idx, t in enumerate(manual_zones.get(zone, []), 1):
                s_idx = t.get("slot_index") or idx
                ldr = t.get("leader_id")
                if ldr and ldr not in ["USED", "None", "EMPTY", "Vide"]:
                    slots_dict[s_idx] = ldr

    if isinstance(cleared_slots, Exception):
        cleared_slots = set()

    max_slots = max(quota_slots, max(slots_dict.keys(), default=1), len(zone_teams))

    choices = []
    for s_idx in range(1, max_slots + 1):
        if s_idx in cleared_slots:
            continue  # Exclure les secteurs déjà tombés
        ldr_id = slots_dict.get(s_idx)
        if ldr_id and ldr_id not in ["USED", "None", "EMPTY", "Vide"]:
            label = f"Slot #{s_idx} : {get_name(ldr_id)}"
        else:
            label = f"Slot #{s_idx} (Vide / À modifier)"
        choices.append(app_commands.Choice(name=label[:100], value=s_idx))
        
    if not choices and is_record_battle:
        choices.append(app_commands.Choice(name=f"🎉 Tous les secteurs de la zone {zone} sont tombés !", value=1))
        
    return choices[:25]


class GacCog(commands.Cog, name="GAC"):
    """Commandes d'analyse et de gestion de la Grande Arène."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    # ------------------------------------------------------------------
    # /register — Enregistrement du compte SWGOH (PRIMORDIAL)
    # ------------------------------------------------------------------
    @app_commands.command(
        name="register",
        description="Lie ton compte Discord à ton compte SWGOH via ton code allié (ex: 123-456-789)."
    )
    @app_commands.describe(
        ally_code="Ton code allié SWGOH avec ou sans tirets (ex: 123-456-789 ou 123456789)"
    )
    async def register(self, interaction: discord.Interaction, ally_code: str) -> None:
        await interaction.response.defer(ephemeral=True)

        try:
            clean = format_ally_code(ally_code)
        except ValueError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return

        discord_id = str(interaction.user.id)
        username = interaction.user.display_name

        async with get_db() as db:
            await db.execute(
                """
                INSERT INTO players (discord_id, ally_code, username)
                VALUES (?, ?, ?)
                ON CONFLICT(ally_code) DO UPDATE SET
                    discord_id = excluded.discord_id,
                    username   = excluded.username,
                    updated_at = datetime('now')
                """,
                (discord_id, clean, username),
            )
            await db.commit()

        success_msg = f"✅ **Compte enregistré avec succès (Code Allié : `{clean}`) !**\n\n{HELP_MESSAGE}"
        await interaction.followup.send(success_msg, ephemeral=True)

        # Création / récupération du fil Forum si configuré
        if FORUM_CHANNEL_ID:
            try:
                from cogs.forum_manager import create_player_forum_thread
                from database.db import get_player_by_thread_id, set_player_forum_thread

                # Vérifier si ce compte précis a déjà un fil Forum enregistré en BDD
                async with get_db() as db:
                    cursor = await db.execute(
                        "SELECT forum_thread_id FROM players WHERE discord_id = ? AND REPLACE(ally_code, '-', '') = ?",
                        (discord_id, clean.replace("-", ""))
                    )
                    row = await cursor.fetchone()
                    existing_thread_id = row["forum_thread_id"] if row and row["forum_thread_id"] else None

                if existing_thread_id:
                    # Vérifier si le fil existe encore sur Discord
                    existing_thread = self.bot.get_channel(int(existing_thread_id))
                    if existing_thread is None:
                        try:
                            existing_thread = await self.bot.fetch_channel(int(existing_thread_id))
                        except discord.NotFound:
                            existing_thread = None
                        except Exception:
                            existing_thread = None

                    if existing_thread:
                        # Le fil existe → on pointe juste vers lui sans en recréer un
                        await interaction.followup.send(
                            f"📌 Tu as déjà un fil personnel pour ce compte (`{clean}`) : {existing_thread.mention}",
                            ephemeral=True,
                        )
                        return
                    else:
                        # Le fil a été supprimé → on nettoie et on en recrée un
                        log.info("[Forum] Fil %s supprimé, recréation pour %s (%s)", existing_thread_id, discord_id, clean)
                        await set_player_forum_thread(discord_id, "", ally_code=clean)  # Nettoyage

                # Récupérer la ligue et le pseudo en jeu officiel via Comlink
                league: str | None = None
                display_player_name = username
                try:
                    from services.comlink import get_player
                    player_data = await get_player(clean)
                    if player_data:
                        in_game_name = player_data.get("name")
                        if in_game_name:
                            if in_game_name.strip().lower() != username.strip().lower():
                                display_player_name = f"{in_game_name} ({username})"
                            else:
                                display_player_name = in_game_name
                        season_status = player_data.get("seasonStatus", [])
                        if season_status:
                            last_season = season_status[-1]
                            league_val = last_season.get("league", "")
                            if isinstance(league_val, str) and league_val:
                                league = league_val.split("_")[-1].lower()
                except Exception as e:
                    log.warning("[Forum] Impossible de récupérer le profil depuis Comlink : %s", e)

                thread = await create_player_forum_thread(
                    bot=self.bot,
                    discord_id=discord_id,
                    ally_code=clean,
                    username=display_player_name,
                    league=league,
                )
                if thread:
                    mention = thread.mention
                    await interaction.followup.send(
                        f"📌 Ton fil personnel a été créé dans le forum : {mention}",
                        ephemeral=True,
                    )
            except Exception as e:
                log.error("[Forum] Erreur lors de la création du fil forum : %s", e)


    # ------------------------------------------------------------------
    # /help — Manuel d'utilisation du bot
    # ------------------------------------------------------------------
    @app_commands.command(
        name="help",
        description="Affiche le manuel d'utilisation du bot.",
    )
    async def help_command(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(HELP_MESSAGE, ephemeral=True)

    # ------------------------------------------------------------------
    # /gac-edit-slot — Modification ciblée d'un slot (autocomplétion)
    # ------------------------------------------------------------------
    @app_commands.command(
        name="gac-edit-slot",
        description="Modifie un emplacement spécifique (Ta Défense ou Défense Adverse) avec autocomplétion."
    )
    @app_commands.describe(
        cote="Choisir si c'est ta défense ou la défense adverse",
        zone="La zone de la carte à modifier",
        slot="Numéro de l'emplacement (autocomplétion avec le nom de l'équipe actuelle)",
        leader="Leader / Vaisseau Amiral (autocomplétion)",
        membre_2="2ème membre / 1er Vaisseau Principal (optionnel)",
        membre_3="3ème membre / 2ème Vaisseau Principal (optionnel)",
        membre_4="4ème membre / 3ème Vaisseau Principal (optionnel)",
        membre_5="5ème membre / 1er Renfort Flotte (optionnel)",
        renfort_2="2ème Renfort Flotte (Flotte uniquement)",
        renfort_3="3ème Renfort Flotte (Flotte uniquement)",
        renfort_4="4ème Renfort Flotte (Flotte uniquement)",
    )
    @app_commands.choices(
        cote=[
            app_commands.Choice(name="Ma Défense", value="my"),
            app_commands.Choice(name="Défense Adverse", value="enemy"),
        ],
        zone=[
            app_commands.Choice(name="Zone Nord (North)", value="North"),
            app_commands.Choice(name="Zone Sud (South)", value="South"),
            app_commands.Choice(name="Zone Arrière (Back)", value="Back"),
            app_commands.Choice(name="Flotte (Fleet)", value="Fleet"),
        ]
    )
    @app_commands.autocomplete(
        slot=slot_autocomplete,
        leader=unit_autocomplete,
        membre_2=unit_autocomplete,
        membre_3=unit_autocomplete,
        membre_4=unit_autocomplete,
        membre_5=unit_autocomplete,
        renfort_2=unit_autocomplete,
        renfort_3=unit_autocomplete,
        renfort_4=unit_autocomplete,
    )

    async def edit_slot(
        self,
        interaction: discord.Interaction,
        cote: app_commands.Choice[str],
        zone: app_commands.Choice[str],
        slot: int,
        leader: str,
        membre_2: str | None = None,
        membre_3: str | None = None,
        membre_4: str | None = None,
        membre_5: str | None = None,
        renfort_2: str | None = None,
        renfort_3: str | None = None,
        renfort_4: str | None = None,
    ) -> None:
        # Vérification d'accès au fil Forum
        from cogs.forum_manager import check_forum_access
        if not await check_forum_access(interaction):
            return

        await interaction.response.defer(ephemeral=True)
        
        leader_id = leader.strip().upper()
        raw_members = [m for m in [membre_2, membre_3, membre_4, membre_5, renfort_2, renfort_3, renfort_4] if m]
        members_list = [m.strip().upper() for m in raw_members]
        
        from services.unit_names import get_name
        from database.db import save_user_defense_slot
        
        is_my = (cote.value == "my")
        used_type = "defense" if is_my else "enemy_defense_manual"
        await save_user_defense_slot(str(interaction.user.id), zone.value, slot, leader_id, members_list, used_type=used_type)
        side_str = "Ta Défense" if is_my else "Défense Adverse"
            
        m_str = ", ".join(get_name(m) for m in members_list) if members_list else "aucun"
        await interaction.followup.send(
            f"✅ **{side_str} mise à jour !**\n"
            f"📍 **{zone.name} — Slot #{slot}** : Leader/Amiral **{get_name(leader_id)}** ({len(members_list)} membres/renforts : {m_str}).\n"
            f"Toutes tes propositions de contres et ton plan d'attaque tiendront compte de cette modification.\n"
            f"💡 *Pour voir la carte mise à jour, réutilise `/gac-scout` ou clique sur `[🔄 Actualiser Carte]` dans le plan.*",
            ephemeral=True
        )

    # ------------------------------------------------------------------
    # /gac-reset-round — Réinitialisation manuelle des unités brûlées
    # ------------------------------------------------------------------
    @app_commands.command(
        name="gac-reset-round",
        description="Réinitialise tes unités brûlées (défense et attaques) pour le round en cours.",
    )
    async def reset_round(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        from database.db import clear_used_units
        await clear_used_units(str(interaction.user.id))
        await interaction.followup.send(
            "✅ **Tes unités pour ce round ont été réinitialisées !**\n"
            "Toutes tes unités sont de nouveau disponibles pour `/gac-counter`.",
            ephemeral=True
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(GacCog(bot))

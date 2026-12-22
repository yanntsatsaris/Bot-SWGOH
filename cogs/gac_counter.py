"""
cogs/gac_counter.py — Commande /gac-counter
Trouve les meilleurs counters pour une équipe ennemie en GAC.
"""
import asyncio
import logging

import discord
from discord import app_commands
from discord.ext import commands

from database.db import get_db, get_counters_from_db, record_counter_feedback, get_player_feedback_teams
from services.gac_attack_planner import get_best_counter_with_memory
from services.gac_counters_scraper import GacCountersScraper
from services.unit_names import get_name
from services.comlink import get_player
from services.image_generator import generate_gac_report
from cogs.gac_scout import enemy_code_autocomplete

log = logging.getLogger(__name__)

_scraper = GacCountersScraper()


# ─── HELPERS ────────────────────────────────────────────────────────────────

async def _build_roster(ally_code: str) -> dict | None:
    """Récupère le roster Comlink pour un ally_code donné et le transforme en index."""
    try:
        profile = await get_player(ally_code.replace("-", ""))
    except Exception as e:
        log.warning(f"[gac-counter] Impossible de récupérer le roster pour {ally_code}: {e}")
        return None

    if not profile:
        return None

    from services.scouting import get_omicron_dict, get_zeta_dict
    omicron_dict = await get_omicron_dict()
    zeta_dict = await get_zeta_dict()

    roster = {}
    for unit in profile.get("rosterUnit", []):
        def_id = unit.get("definitionId", "")
        base_id = def_id.split(":")[0] if ":" in def_id else def_id
        if not base_id:
            continue
        raw_relic = (unit.get("relic") or {}).get("currentTier", 0)
        relic_tier = max(0, raw_relic - 2) if raw_relic >= 2 else 0
        
        omicrons_count = 0
        zetas_count = 0
        
        for skill in unit.get("skill", []):
            skill_id = str(skill.get("id", ""))
            skill_tier_upgrades = int(skill.get("tier", 0))
            actual_skill_tier = skill_tier_upgrades + 1
            if omicron_dict and skill_id in omicron_dict and actual_skill_tier >= int(omicron_dict[skill_id]):
                omicrons_count += 1
            if zeta_dict and skill_id in zeta_dict and actual_skill_tier >= int(zeta_dict[skill_id]):
                zetas_count += 1
                
        roster[base_id] = {
            "base_id": base_id,
            "gear_tier": unit.get("currentTier", 0),
            "relic_tier": relic_tier,
            "rarity": unit.get("currentRarity", 0),
            "zetas": zetas_count,
            "omicrons": omicrons_count
        }
    return roster or None


async def _get_my_roster(interaction: discord.Interaction) -> tuple[dict | None, str | None, str | None]:
    """
    Récupère le roster du joueur via la BDD (contexte multi-compte par fil forum ou ID Discord).
    Retourne (roster, ally_code, username)
    """
    from database.db import get_player_for_interaction
    row = await get_player_for_interaction(interaction)

    if not row:
        return None, None, None

    clean = row["ally_code"].replace("-", "")
    roster = await _build_roster(clean)
    return roster, clean, row["username"]


# ─── AUTOCOMPLETE ────────────────────────────────────────────────────────────

async def unit_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    if not current:
        return []
    current_lower = current.lower()
    async with get_db() as db:
        cursor = await db.execute(
            "SELECT base_id, name FROM game_characters WHERE LOWER(name) LIKE ? OR LOWER(base_id) LIKE ? LIMIT 25",
            (f"%{current_lower}%", f"%{current_lower}%")
        )
        rows = await cursor.fetchall()
    return [
        app_commands.Choice(name=f"{row['name']} ({row['base_id']})", value=row["base_id"])
        for row in rows
    ]


# ─── VUE INTERACTIVE ────────────────────────────────────────────────────────

class CounterSuggestionView(discord.ui.View):
    def __init__(
        self, 
        interaction: discord.Interaction = None, 
        suggestions: list = None, 
        def_leader: str = "",
        def_members: list = None, 
        format_type: str = "5v5", 
        adv_roster: dict | None = None,
        adv_name: str = "", 
        my_roster: dict = None, 
        my_name: str = "", 
        used_attack_teams: dict = None, 
        current_index: int = 0
    ):
        super().__init__(timeout=None)
        self.original_interaction = interaction
        self.used_attack_teams = used_attack_teams or {}
        self.suggestions = suggestions or []
        self.def_leader = def_leader
        self.def_members = def_members or []
        self.format_type = format_type
        self.adv_roster = adv_roster
        self.adv_name = adv_name
        self.my_roster = my_roster or {}
        self.my_name = my_name
        self.current_index = current_index

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Empêche les autres joueurs d'interagir avec les boutons."""
        if self.original_interaction and interaction.user != self.original_interaction.user:
            await interaction.response.send_message("❌ Ces boutons ne te sont pas destinés.", ephemeral=True)
            return False
        return True

    async def _build_message_and_file(self) -> tuple[str, discord.File | None]:
        if self.current_index >= len(self.suggestions):
            return "❌ **Plus de contres disponibles**\nAucun autre contre n'a été trouvé pour cette équipe avec ton roster.", None

        sugg = self.suggestions[self.current_index]
        atk_leader = sugg["atk_leader_id"]
        
        # Limiter aux vrais membres selon le format
        max_atk_members = 2 if self.format_type == "3v3" else 4
        atk_members = sugg.get("atk_members_ids", [])[:max_atk_members]
        all_chars = [atk_leader] + atk_members

        win_pct = sugg.get("win_pct", 0)
        composite = sugg.get("composite_score", 0)
        total_suggestions = len(self.suggestions)

        # ── Construction de la défense (pour l'image) ──
        all_def_chars = [self.def_leader] + self.def_members
        team_dict = {
            "leader_name": get_name(self.def_leader),
            "members": [get_name(m) for m in all_def_chars],
            "members_base_ids": all_def_chars,
            "units_data": self.adv_roster or {}
        }
        
        counter_units = []
        for cid in all_chars:
            u = self.my_roster.get(cid)
            relic = u.get("relic_tier", 0) if u else 0
            gear = u.get("gear_tier", 0) if u else 0
            rarity = u.get("rarity", 0) if u else 0
            is_ready = True if u and rarity == 7 and (relic >= 1 or gear >= 12) else False



            
            counter_units.append({
                "base_id": cid,
                "name": get_name(cid),
                "relic_tier": relic,
                "gear_tier": gear,
                "ready": is_ready,
                "owned": True if u else False,
                "missing_omicron": cid in sugg.get("missing_omicron", []),
                "zetas": u.get("zetas", 0) if u else 0,
                "omicrons": u.get("omicrons", 0) if u else 0,
                "rarity": u.get("rarity", 7) if u else 7
            })
            
        mock_suggestions = [{"enemy_team": team_dict, "counters": counter_units}]
        
        # Rendu Pillow synchrone (CPU-bound) déchargé sur un thread pour ne pas geler l'event loop
        img_file = await asyncio.to_thread(generate_gac_report, self.my_name, self.adv_name, mock_suggestions, self.format_type)

        missing_str = ""
        if sugg.get("missing"):
            m_names = ", ".join(get_name(m) for m in sugg["missing"])
            missing_str = f"\n⚠️ **Manquants / faibles :** {m_names}"

        omicron_str = ""
        if sugg.get("needs_omicron") and sugg.get("missing_omicron"):
            o_names = ", ".join(get_name(m) for m in sugg["missing_omicron"])
            omicron_str = f"\n🔮 **Omicron GAC manquant :** {o_names} — Ce contre sera moins efficace sans l'omicron activé."

        content = (
            f"🎯 **Contre #{self.current_index + 1}/{total_suggestions}** — {get_name(self.def_leader)}\n"
            f"📊 **Win Rate global :** {win_pct}% (Score roster: {composite:.2f}){missing_str}{omicron_str}\n"
            f"⚠️ *Ce ne sont que des propositions automatiques du bot, des erreurs sont possibles.*"
        )

        return content, img_file

    @discord.ui.button(label="✅ Victoire", style=discord.ButtonStyle.success, custom_id="btn_counter_win")
    async def btn_victoire(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._record_and_advance(interaction, won=True)

    @discord.ui.button(label="❌ Défaite", style=discord.ButtonStyle.danger, custom_id="btn_counter_loss")
    async def btn_defaite(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._record_and_advance(interaction, won=False)

    @discord.ui.button(label="🔄 Autre option", style=discord.ButtonStyle.secondary, custom_id="btn_counter_next")
    async def btn_autre(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.suggestions:
            await interaction.response.send_message("❌ Aucune suggestion disponible.", ephemeral=True)
            return
        self.current_index = (self.current_index + 1) % len(self.suggestions)
        content, img_file = await self._build_message_and_file()
        
        if img_file:
            await interaction.response.edit_message(content=content, embed=None, view=self, attachments=[img_file])
        else:
            await interaction.response.edit_message(content=content, embed=None, view=self)

    async def _record_and_advance(self, interaction: discord.Interaction, won: bool):
        if self.current_index >= len(self.suggestions):
            return
        
        sugg = self.suggestions[self.current_index]
        atk_leader = sugg["atk_leader_id"]
        atk_members = sugg.get("atk_members_ids", [])

        await record_counter_feedback(
            self.def_leader, [], atk_leader, atk_members,
            self.format_type, "win" if won else "loss",
            str(interaction.user.id)
        )

        user_id = str(self.original_interaction.user.id)
        # Enregistrer toute l'équipe engagée (leader + membres) comme brûlée pour le reste du round
        all_engaged_units = [atk_leader] + atk_members
        from database.db import add_used_units
        await add_used_units(user_id, all_engaged_units, used_type="attack")

        if user_id not in self.used_attack_teams:
            self.used_attack_teams[user_id] = set()
        self.used_attack_teams[user_id].update(all_engaged_units)

        if won:
            # En cas de victoire, c'est terminé, on désactive les boutons
            for child in self.children:
                child.disabled = True
            content, img_file = await self._build_message_and_file()
            content += "\n✅ **Victoire enregistrée — merci ! Fin du combat.**"
        else:
            # En cas de défaite, on passe au contre suivant et on garde les boutons actifs
            self.current_index = (self.current_index + 1) % len(self.suggestions)
            content, img_file = await self._build_message_and_file()
            content += "\n❌ **Défaite enregistrée — merci ! Voici une autre option :**"

        
        if img_file:
            await interaction.response.edit_message(content=content, embed=None, view=self, attachments=[img_file])
        else:
            await interaction.response.edit_message(content=content, embed=None, view=self)


# ─── COG ─────────────────────────────────────────────────────────────────────

class GACCounterCog(commands.Cog, name="GACCounter"):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.used_attack_teams = {}

    @app_commands.command(
        name="gac-counter",
        description="Trouve le meilleur contre pour une équipe ennemie en GAC."
    )
    @app_commands.describe(
        leader="Leader de l'équipe ennemie (autocomplétion disponible)",
        format_gac="Format du combat",
        ally_code_adversaire="Ally code de l'adversaire (autocomplété avec le dernier ennemi scouté)",
        membre_2="2ème personnage de l'équipe ennemie",
        membre_3="3ème personnage (optionnel)",
        membre_4="4ème personnage (5v5 uniquement)",
        membre_5="5ème personnage (5v5 uniquement)",
    )
    @app_commands.choices(format_gac=[
        app_commands.Choice(name="3v3", value="3v3"),
        app_commands.Choice(name="5v5", value="5v5"),
    ])
    @app_commands.autocomplete(
        leader=unit_autocomplete,
        ally_code_adversaire=enemy_code_autocomplete,
        membre_2=unit_autocomplete,
        membre_3=unit_autocomplete,
        membre_4=unit_autocomplete,
        membre_5=unit_autocomplete,
    )
    async def gac_counter(
        self,
        interaction: discord.Interaction,
        leader: str,
        format_gac: app_commands.Choice[str],
        ally_code_adversaire: str | None = None,
        membre_2: str | None = None,
        membre_3: str | None = None,
        membre_4: str | None = None,
        membre_5: str | None = None,
    ) -> None:
        # Vérification d'accès au fil Forum
        from cogs.forum_manager import check_forum_access
        if not await check_forum_access(interaction):
            return

        await interaction.response.defer()

        fmt = format_gac.value
        leader_id = leader.strip().upper()

        # ── 1. Roster du joueur (via BDD /register uniquement) ───────────────
        my_roster, used_code, my_name = await _get_my_roster(interaction)
        if not my_roster:
            await interaction.followup.send(
                "❌ Impossible de trouver ton roster. "
                "Tu dois d'abord lier ton compte avec `/register`.",
                ephemeral=True
            )
            return
        
        my_name = my_name or interaction.user.display_name

        # ── 2. Membres ennemis selon le format ───────────────────────────────
        max_members = 2 if fmt == "3v3" else 4
        raw_members = [m for m in [membre_2, membre_3, membre_4, membre_5] if m]
        members_list = [m.strip().upper() for m in raw_members[:max_members]]

        # ── 3. Roster adversaire (Optionnel ou Mémoire active) ───────────────
        adv_roster = None
        adv_name = "Adversaire Inconnu"
        
        # Si aucun code n'est spécifié, tenter de charger l'adversaire de la session active
        if not ally_code_adversaire:
            from database.db import load_active_gac_session
            session = await load_active_gac_session(str(interaction.user.id))
            if session and session.get("enemy_code"):
                ally_code_adversaire = session["enemy_code"]
                adv_name = session.get("enemy_name", "Adversaire")
                adv_roster = session.get("enemy_roster_index")
                log.info(f"[/gac-counter] Utilisation automatique du dernier adversaire scouté : {adv_name} ({ally_code_adversaire})")

        if ally_code_adversaire and not adv_roster:
            adv_clean = ally_code_adversaire.replace("-", "").strip()
            try:
                profile = await get_player(adv_clean)
                if profile:
                    adv_name = profile.get("name", "Adversaire")
                adv_roster = await _build_roster(adv_clean)
            except Exception as e:
                log.warning(f"Impossible de récupérer l'adversaire {adv_clean}: {e}")

        # ── 4. Vérifier les données en BDD ───────────────────────────────────
        existing = await get_counters_from_db(leader_id, fmt)

        if not existing:
            # Scraping à la demande
            qsize = _scraper.waiting_jobs
            wait_time_sec = (qsize + 1) * 20
            wait_min = wait_time_sec // 60
            wait_sec = wait_time_sec % 60
            time_str = f"{wait_min}m {wait_sec}s" if wait_min > 0 else f"{wait_sec}s"

            if qsize > 0:
                msg_attente = (
                    f"⏳ **File d'attente** : tu es en position **{qsize + 1}** (~{time_str} d'attente).\n"
                    f"Extraction de **{get_name(leader_id)}** en {fmt} en cours..."
                )
            else:
                msg_attente = (
                    f"⏳ Aucune donnée pour **{get_name(leader_id)}** en {fmt}. "
                    f"Extraction en cours sur swgoh.gg (~20s)..."
                )
            
            await interaction.followup.send(msg_attente, ephemeral=True)
            members_str = ",".join(members_list)
            await _scraper.ensure_counters_available({leader_id: members_str}, fmt)
            existing = await get_counters_from_db(leader_id, fmt)

        if not existing and not await get_player_feedback_teams(leader_id, fmt):
            await interaction.followup.send(
                f"❌ Aucun counter trouvé pour **{get_name(leader_id)}** en {fmt}. "
                "swgoh.gg ne répertorie peut-être pas encore ce leader."
            )
            return

        # ── 5. Filtrer par roster et trier ───────────────────────────────────
        from database.db import get_used_units
        db_used = await get_used_units(str(interaction.user.id))
        memory_used = self.used_attack_teams.get(str(interaction.user.id), set())
        used_set = memory_used.union(db_used)
        
        # Récupérer la league du joueur pour adapter les seuils
        player_league = "KYBER"
        try:
            my_profile = await get_player(used_code)
            if my_profile:
                season_status = my_profile.get("seasonStatus", [])
                if season_status:
                    league_val = season_status[-1].get("league", "KYBER")
                    if isinstance(league_val, str):
                        player_league = league_val.split("_")[-1].upper()
        except Exception:
            pass
        
        counters = await get_best_counter_with_memory(leader_id, members_list, fmt, my_roster, excluded_chars=used_set, league=player_league)


        if not counters:
            await interaction.followup.send(
                f"❌ Aucun contre disponible avec ton roster actuel pour **{get_name(leader_id)}** en {fmt}.\n"
                "Tu n'as peut-être pas les personnages requis à un niveau suffisant."
            )
            return

        # ── 6. Afficher ───────────────────────────────────────────────────────
        view = CounterSuggestionView(
            interaction, counters, leader_id, members_list, fmt,
            adv_roster, adv_name, my_roster, my_name, self.used_attack_teams
        )
        content, img_file = await view._build_message_and_file()

        roster_info = f"Ton Roster : `{used_code}` • {len(counters)} option(s) trouvée(s)"
        if adv_roster and ally_code_adversaire:
            roster_info += f" | Adversaire : `{ally_code_adversaire}`"
            
        content = f"**{roster_info}**\n\n{content}"

        if img_file:
            await interaction.followup.send(content=content, file=img_file, view=view)
        else:
            await interaction.followup.send(content=content, view=view)


async def setup(bot: commands.Bot) -> None:
    bot.add_view(CounterSuggestionView())
    await bot.add_cog(GACCounterCog(bot))

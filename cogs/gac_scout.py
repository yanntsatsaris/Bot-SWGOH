import asyncio
import datetime
import logging
import discord
from discord import app_commands
from discord.ext import commands, tasks

from database.db import get_db, save_user_defense_slot, clear_used_units
from services.unit_names import get_name
from cogs.gac import unit_autocomplete, slot_autocomplete

log = logging.getLogger(__name__)


# ─── VUE DU PLAN D'ATTAQUE INTERACTIF ──────────────────────────────────────────

class SectorOutcomeSelectView(discord.ui.View):
    def __init__(self, parent_view, zone: str, slot_index: int):
        super().__init__(timeout=None)
        self.parent_view = parent_view
        self.zone = zone
        self.slot_index = slot_index

    @discord.ui.button(label="✅ Victoire (Secteur Tombé)", style=discord.ButtonStyle.success)
    async def btn_win(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        from database.db import set_sector_status, add_used_units
        
        # 1. Récupérer l'équipe de contre AVANT de marquer le secteur comme CLEARED
        plan = await self.parent_view.get_plan(interaction.user.id)
        slot_info = None
        for s in plan.get(self.zone, []):
            if s["slot_index"] == self.slot_index:
                slot_info = s
                break
        
        all_atk = []
        if slot_info and slot_info.get("counter"):
            c = slot_info["counter"]
            all_atk = [c["atk_leader_id"]] + c.get("atk_members_ids", [])

        # 2. Marquer le statut et enregistrer les unités utilisées
        await set_sector_status(str(interaction.user.id), self.zone, self.slot_index, "CLEARED")
        if slot_info and all_atk:
            from services.gac_attack_planner import record_attack_feedback
            await record_attack_feedback(slot_info.get("enemy_team"), all_atk, self.parent_view.fmt, True, str(interaction.user.id))
        if all_atk:
            await add_used_units(str(interaction.user.id), all_atk, used_type="attack", zone=self.zone, slot_index=self.slot_index)
            
        units_str = f"\n🔥 Unités verrouillées : {', '.join(get_name(u) for u in all_atk)}" if all_atk else ""
        await interaction.followup.send(f"✅ **Secteur {self.zone} #{self.slot_index} marqué comme VICTOIRE (TOMBÉ) !**{units_str}\nLe plan d'attaque a été rééquilibré.", ephemeral=True)
        await self.parent_view.refresh_plan_message(interaction)

    @discord.ui.button(label="❌ Échec (Défaite)", style=discord.ButtonStyle.danger)
    async def btn_loss(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        from database.db import set_sector_status, add_used_units
        
        # 1. Récupérer l'équipe de contre AVANT de marquer le secteur comme FAILED
        plan = await self.parent_view.get_plan(interaction.user.id)
        slot_info = None
        for s in plan.get(self.zone, []):
            if s["slot_index"] == self.slot_index:
                slot_info = s
                break
        
        all_atk = []
        if slot_info and slot_info.get("counter"):
            c = slot_info["counter"]
            all_atk = [c["atk_leader_id"]] + c.get("atk_members_ids", [])

        # 2. Marquer le statut et enregistrer les unités brûlées
        await set_sector_status(str(interaction.user.id), self.zone, self.slot_index, "FAILED")
        if slot_info and all_atk:
            from services.gac_attack_planner import record_attack_feedback
            await record_attack_feedback(slot_info.get("enemy_team"), all_atk, self.parent_view.fmt, False, str(interaction.user.id))
        if all_atk:
            await add_used_units(str(interaction.user.id), all_atk, used_type="attack", zone=self.zone, slot_index=self.slot_index)
            
        units_str = f"\n🔥 Unités brûlées : {', '.join(get_name(u) for u in all_atk)}" if all_atk else ""
        await interaction.followup.send(f"⚠ **Secteur {self.zone} #{self.slot_index} marqué comme ÉCHEC !**{units_str}\nUn contre de rattrapage a été réattribué avec tes unités disponibles restantes.", ephemeral=True)
        await self.parent_view.refresh_plan_message(interaction)


class SectorSlotSelectView(discord.ui.View):
    def __init__(self, parent_view, zone: str, action: str, cleared_slots: set = None):
        super().__init__(timeout=None)
        self.parent_view = parent_view
        self.zone = zone
        self.action = action
        cleared_slots = cleared_slots or set()

        teams = parent_view.enemy_zones.get(zone, [])
        options = []
        for idx in range(1, len(teams) + 1):
            if idx in cleared_slots:
                continue  # Exclure les secteurs déjà tombés (CLEARED)
            curr_leader = teams[idx-1].get("leader_id", "Inconnu")
            options.append(discord.SelectOption(
                label=f"Équipe #{idx} : {get_name(curr_leader)}",
                value=str(idx)
            ))
            
        self.has_options = len(options) > 0
        if options:
            select = discord.ui.Select(placeholder=f"Choisis l'emplacement de la zone {zone}...", options=options)
            select.callback = self.on_select_slot
            self.add_item(select)

    async def on_select_slot(self, interaction: discord.Interaction):
        slot_idx = int(interaction.data["values"][0])
        if self.action == "record":
            outcome_view = SectorOutcomeSelectView(self.parent_view, self.zone, slot_idx)
            await interaction.response.send_message(f"📌 **Secteur {self.zone} #{slot_idx}** — Sélectionne le résultat de ton combat :", view=outcome_view, ephemeral=True)
        else:
            await interaction.response.defer(ephemeral=True)
            from database.db import cycle_sector_counter_offset
            new_off = await cycle_sector_counter_offset(str(interaction.user.id), self.zone, slot_idx)
            await interaction.followup.send(f"🔄 **Secteur {self.zone} #{slot_idx}** — Passage à l'Alternative #{new_off + 1} ! Le plan global a été rééquilibré.", ephemeral=True)
            await self.parent_view.refresh_plan_message(interaction)


class SectorZoneSelectView(discord.ui.View):
    def __init__(self, parent_view, action: str):
        super().__init__(timeout=None)
        self.parent_view = parent_view
        self.action = action

        options = [
            discord.SelectOption(label="Zone Nord (North)", value="North", emoji="⬆️"),
            discord.SelectOption(label="Zone Sud (South)", value="South", emoji="⬇️"),
            discord.SelectOption(label="Zone Arrière (Back)", value="Back", emoji="⬅️"),
            discord.SelectOption(label="Flotte (Fleet)", value="Fleet", emoji="🚀"),
        ]
        select = discord.ui.Select(placeholder="Choisis la zone du secteur...", options=options)
        select.callback = self.on_select_zone
        self.add_item(select)

    async def on_select_zone(self, interaction: discord.Interaction):
        zone = interaction.data["values"][0]
        await interaction.response.defer(ephemeral=True)
        from database.db import get_active_sector_statuses
        
        # Auto-réparation : recharge l'état complet de la vue parente si elle a été perdue
        await self.parent_view._ensure_state(interaction)

        statuses = await get_active_sector_statuses(str(interaction.user.id))
        cleared_slots = {s_idx for (z, s_idx), data in statuses.items() if z == zone and data.get("status") == "CLEARED"}
        
        slot_view = SectorSlotSelectView(self.parent_view, zone, self.action, cleared_slots=cleared_slots)
        if not slot_view.has_options:
            await interaction.followup.send(f"🎉 **Tous les secteurs de la zone {zone} sont déjà tombés !**", ephemeral=True)
            return
        await interaction.followup.send(f"📍 **Zone {zone} sélectionnée.** Choisis l'emplacement :", view=slot_view, ephemeral=True)


class AttackPlanView(discord.ui.View):
    def __init__(
        self, 
        original_user_id: int = 0, 
        my_zones: dict = None, 
        enemy_zones: dict = None, 
        quotas: dict = None, 
        league: str = "KYBER", 
        fmt: str = "5v5", 
        my_name: str = "", 
        enemy_name: str = "", 
        my_roster_index: dict = None, 
        enemy_roster_index: dict = None
    ):
        super().__init__(timeout=None)
        self.original_user_id = original_user_id
        self.my_zones = my_zones or {}
        self.enemy_zones = enemy_zones or {}
        self.quotas = quotas or {}
        self.league = league
        self.fmt = fmt
        self.my_name = my_name
        self.enemy_name = enemy_name
        self.my_roster_index = my_roster_index or {}
        self.enemy_roster_index = enemy_roster_index or {}

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.original_user_id and interaction.user.id != self.original_user_id:
            await interaction.response.send_message("❌ Ces boutons ne te sont pas destinés.", ephemeral=True)
            return False
        return True

    async def get_plan(self, discord_id: int):
        from services.scouting import generate_attack_plan
        return await generate_attack_plan(str(discord_id), self.my_roster_index, self.enemy_zones, self.fmt, self.league, self.enemy_roster_index)

    async def _ensure_state(self, interaction: discord.Interaction) -> None:
        """Auto-réparation : si cette instance de vue a perdu son état (ex: routage vers l'instance
        persistante par défaut enregistrée via bot.add_view), on recharge tout depuis la BDD/Comlink."""
        if self.my_roster_index and self.enemy_zones:
            return
        discord_id = str(interaction.user.id)
        from database.db import load_active_gac_session, load_user_defense_zones, get_player_for_interaction

        session = await load_active_gac_session(discord_id)
        if session:
            if not self.enemy_roster_index and session.get("enemy_roster_index"):
                self.enemy_roster_index = session["enemy_roster_index"]
            if not self.enemy_name or self.enemy_name == "Ennemi":
                self.enemy_name = session.get("enemy_name", self.enemy_name)
            if not self.my_name:
                self.my_name = session.get("my_name", self.my_name)
            if session.get("league"):
                self.league = session["league"]
            if session.get("format"):
                self.fmt = session["format"]

        if not self.enemy_zones:
            self.enemy_zones = await load_user_defense_zones(discord_id, "enemy_defense")

        if not self.my_roster_index:
            try:
                from services.comlink import get_player
                from services.scouting import _build_roster_index, get_omicron_dict, get_zeta_dict, get_ship_base_ids
                p_info = await get_player_for_interaction(interaction)
                if p_info and p_info.get("ally_code"):
                    profile = await get_player(p_info["ally_code"])
                    if profile:
                        omicron_dict = await get_omicron_dict()
                        zeta_dict = await get_zeta_dict()
                        ship_base_ids = await get_ship_base_ids()
                        self.my_roster_index = _build_roster_index(profile.get("rosterUnit", []), omicron_dict, zeta_dict, ship_base_ids)
            except Exception as e:
                log.warning("[_ensure_state] Impossible de recharger le roster : %s", e)

    async def refresh_plan_message(self, interaction: discord.Interaction):
        from services.scouting import generate_attack_plan
        from services.scout_image import generate_attack_plan_image
        
        discord_id = str(interaction.user.id)
        await self._ensure_state(interaction)
        
        plan = await generate_attack_plan(discord_id, self.my_roster_index, self.enemy_zones, self.fmt, self.league, self.enemy_roster_index)
        # Rendu Pillow synchrone (CPU-bound) déchargé sur un thread pour ne pas geler l'event loop
        img_buf = await asyncio.to_thread(generate_attack_plan_image, plan, self.league, self.fmt, self.enemy_name, self.my_name, self.my_roster_index, self.enemy_roster_index)
        file_plan = discord.File(img_buf, filename="attack_plan.png")
        
        msg = (
            f"⚔️ **PLAN D'ATTAQUE GLOBAL GAC — {self.my_name} vs {self.enemy_name}**\n"
            f"Carte d'attribution mise à jour en temps réel !\n"
            f"⚠️ *Les secteurs tombés apparaissent en grisé (✔ TOMBÉ) et les contres restants sont automatiquement rééquilibrés.*"
        )
        await interaction.channel.send(content=msg, file=file_plan, view=self)

    @discord.ui.button(label="⚔️ Enregistrer Combat", style=discord.ButtonStyle.success, custom_id="btn_record_combat")
    async def btn_record_combat(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = SectorZoneSelectView(self, action="record")
        await interaction.response.send_message("📌 **Enregistrement de Combat** — Sélectionne la Zone du secteur :", view=view, ephemeral=True)

    @discord.ui.button(label="🔄 Autre Option", style=discord.ButtonStyle.primary, custom_id="btn_cycle_counter")
    async def btn_cycle_counter(self, interaction: discord.Interaction, button: discord.ui.Button):
        import time
        age = (discord.utils.utcnow() - interaction.created_at).total_seconds()
        t0 = time.monotonic()
        view = SectorZoneSelectView(self, action="cycle")
        try:
            await interaction.response.send_message("📌 **Changement de Contre** — Sélectionne le secteur dont tu souhaites voir l'Alternative suivante :", view=view, ephemeral=True)
        except Exception:
            log.warning("[btn_cycle_counter] échec send_message après %.3fs (âge interaction au clic=%.3fs)", time.monotonic() - t0, age)
            raise

    @discord.ui.button(label="🔄 Actualiser Carte", style=discord.ButtonStyle.secondary, custom_id="btn_refresh_plan")
    async def btn_refresh_plan(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        await self.refresh_plan_message(interaction)
        await interaction.followup.send("✅ Carte d'attaque actualisée !", ephemeral=True)


# ─── VUE PRINCIPALE DÉFENSE & PLAN D'ATTAQUE ──────────────────────────────────

class DefenseValidationView(discord.ui.View):
    def __init__(
        self, 
        original_user_id: int = 0, 
        my_zones: dict = None, 
        enemy_zones: dict = None, 
        quotas: dict = None, 
        league: str = "KYBER", 
        fmt: str = "5v5", 
        my_name: str = "", 
        enemy_name: str = "", 
        my_roster_index: dict = None, 
        enemy_roster_index: dict = None
    ):
        super().__init__(timeout=None)
        self.original_user_id = original_user_id
        self.my_zones = my_zones or {}
        self.enemy_zones = enemy_zones or {}
        self.quotas = quotas or {}
        self.league = league
        self.fmt = fmt
        self.my_name = my_name
        self.enemy_name = enemy_name
        self.my_roster_index = my_roster_index or {}
        self.enemy_roster_index = enemy_roster_index or {}

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.original_user_id and interaction.user.id != self.original_user_id:
            await interaction.response.send_message("❌ Ces boutons ne te sont pas destinés.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="🔒 Valider ma Défense", style=discord.ButtonStyle.success, custom_id="btn_valider_def")
    async def btn_valider(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        count = 0
        for zone, teams in self.my_zones.items():
            for idx, team in enumerate(teams, 1):
                leader = team.get("leader_id")
                members = team.get("members_ids", [])
                if leader and leader not in ["USED", "None", "EMPTY"]:
                    await save_user_defense_slot(str(interaction.user.id), zone, idx, leader, members)
                    count += len([leader] + members)
                    
        for child in self.children:
            if child.custom_id == "btn_valider_def":
                child.disabled = True
            
        await interaction.followup.send(
            f"✅ **Défense validée !** ({count} personnages verrouillés en défense pour ce round et exclus de `/gac-counter`).",
            ephemeral=True
        )

    @discord.ui.button(label="⚔️ Plan d'Attaque Global", style=discord.ButtonStyle.danger, custom_id="btn_attack_plan")
    async def btn_attack_plan(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=False)
        try:
            from services.scouting import generate_attack_plan
            from services.scout_image import generate_attack_plan_image
            
            await interaction.followup.send("⏳ **Génération du Plan d'Attaque Global en cours...** (Assignation optimale des contres secteur par secteur)...")
            
            plan = await generate_attack_plan(str(interaction.user.id), self.my_roster_index, self.enemy_zones, self.fmt, self.league, self.enemy_roster_index)
            # Rendu Pillow synchrone (CPU-bound) déchargé sur un thread pour ne pas geler l'event loop
            img_buf = await asyncio.to_thread(generate_attack_plan_image, plan, self.league, self.fmt, self.enemy_name, self.my_name, self.my_roster_index, self.enemy_roster_index)
            
            file_plan = discord.File(img_buf, filename="attack_plan.png")
            msg = (
                f"⚔️ **PLAN D'ATTAQUE GLOBAL GAC — {self.my_name} vs {self.enemy_name}**\n"
                f"Voici la carte d'attribution optimale de tes contres d'attaque pour détruire la défense de {self.enemy_name} !\n"
                f"⚠️ *Utilise les boutons ci-dessous pour enregistrer tes victoires/défaites ou changer de contre (`[🔄 Autre Option]`).*"
            )
            atk_view = AttackPlanView(
                interaction.user.id, self.my_zones, self.enemy_zones, self.quotas, self.league, self.fmt, self.my_name, self.enemy_name, self.my_roster_index, self.enemy_roster_index
            )
            await interaction.channel.send(content=msg, file=file_plan, view=atk_view)
        except Exception as e:
            log.exception("Erreur lors de la génération du plan d'attaque : %s", e)
            await interaction.followup.send(f"❌ Erreur lors de la génération du plan d'attaque : {e}")

    @discord.ui.button(label="🧹 Reset Round", style=discord.ButtonStyle.secondary, custom_id="btn_reset_round")
    async def btn_reset(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        await clear_used_units(str(interaction.user.id))
        await interaction.followup.send("✅ **Round réinitialisé !** Tous tes personnages sont de nouveau disponibles.", ephemeral=True)


async def enemy_code_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    """Autocomplète le code allié avec le dernier adversaire scouté par l'utilisateur."""
    from database.db import load_active_gac_session
    choices = []
    current_clean = current.replace("-", "").strip().lower()

    # Le dernier adversaire scouté en mémoire (session active de l'utilisateur)
    try:
        session = await load_active_gac_session(str(interaction.user.id))
        if session and session.get("enemy_code"):
            e_code = str(session["enemy_code"]).replace("-", "").strip()
            e_name = session.get("enemy_name") or "Dernier Adversaire"
            fmt_code = f"{e_code[:3]}-{e_code[3:6]}-{e_code[6:]}" if len(e_code) == 9 else e_code
            if not current_clean or current_clean in e_code.lower() or current_clean in e_name.lower():
                choices.append(app_commands.Choice(
                    name=f"⭐ {e_name} ({fmt_code})",
                    value=e_code
                ))
    except Exception as err:
        log.warning(f"Erreur lecture session active pour autocomplete : {err}")

    return choices


# ─── COG ─────────────────────────────────────────────────────────────────────

class GACScoutCog(commands.Cog, name="GACScout"):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.daily_gac_round_reset.start()
        # Messages de secours (salon textuel) par interaction, pour éditer au lieu de spammer
        self._fallback_messages: dict[int, discord.Message] = {}

    def cog_unload(self) -> None:
        if self.daily_gac_round_reset.is_running():
            self.daily_gac_round_reset.cancel()

    @tasks.loop(time=[
        datetime.time(hour=21, minute=0, tzinfo=datetime.timezone.utc),   # 23h00 Paris (Lock officiel & 1er essai poule)
        datetime.time(hour=22, minute=30, tzinfo=datetime.timezone.utc),  # 00h30 Paris (Rattrapage — Fleet scraper terminé depuis 30min)
    ])
    async def daily_gac_round_reset(self) -> None:
        """
        Gère le verrouillage GAC (Mercredi 23h & 23h30) et la réinitialisation des unités brûlées.
        """
        now = datetime.datetime.utcnow()
        weekday = now.weekday()
        # Mercredi (2) -> Fin des Inscriptions & Lock GAC
        if weekday == 2:
            log.info(f"⏰ {now.strftime('%H:%M')} UTC — Mercredi : Lock GAC. Verrouillage automatique des profils & extraction poules swgoh.gg...")
            try:
                from services.gac_lock_service import auto_lock_all_registered_players
                await auto_lock_all_registered_players()
                log.info("✅ Verrouillage automatique GAC terminé.")
            except Exception as e:
                log.exception(f"Erreur lors du verrouillage automatique GAC: {e}")

        # Fin de phase de combat : Vendredi (4), Dimanche (6), Mardi (1) uniquement à 23h00 Paris (21h00 UTC)
        if weekday in [4, 6, 1] and now.minute == 0:
            log.info("⏰ 23h00 (Paris) — Fin de phase de combat GAC détectée. Réinitialisation des unités brûlées...")
            await clear_used_units()
            log.info("✅ Réinitialisation automatique terminée.")

        # Purge du cache des messages de secours (évite une croissance illimitée)
        self._fallback_messages.clear()

    async def _send_response(
        self,
        inter: discord.Interaction,
        content: str = None,
        attachments: list[discord.File] = None,
        view: discord.ui.View = None
    ) -> None:
        """Envoie ou édite la réponse de l'interaction en toute sécurité avec fallback sur le salon textuel."""
        try:
            if inter.response.is_done():
                kwargs = {}
                if content is not None:
                    kwargs["content"] = content
                if attachments is not None:
                    kwargs["attachments"] = attachments
                if view is not None:
                    kwargs["view"] = view
                await inter.edit_original_response(**kwargs)
            else:
                kwargs = {}
                if content is not None:
                    kwargs["content"] = content
                if attachments is not None:
                    kwargs["files"] = attachments
                if view is not None:
                    kwargs["view"] = view
                await inter.response.send_message(**kwargs)
        except (discord.errors.NotFound, discord.errors.HTTPException) as e:
            log.warning("Échec réponse interaction (%s) — fallback sur le salon textuel", e)
            try:
                user_tag = f"<@{inter.user.id}> "
                full_content = f"{user_tag}{content}" if content else user_tag
                fallback_msg = self._fallback_messages.get(inter.id)
                if fallback_msg:
                    # Édite le même message de secours au lieu d'en spammer un nouveau à chaque étape
                    edit_kwargs = {"content": full_content}
                    if attachments is not None:
                        edit_kwargs["attachments"] = attachments
                    if view is not None:
                        edit_kwargs["view"] = view
                    await fallback_msg.edit(**edit_kwargs)
                else:
                    send_kwargs = {"content": full_content}
                    if attachments:
                        send_kwargs["files"] = attachments
                    if view is not None:
                        send_kwargs["view"] = view
                    self._fallback_messages[inter.id] = await inter.channel.send(**send_kwargs)
            except Exception as send_err:
                log.error("Échec de l'envoi fallback sur le salon : %s", send_err)

    @app_commands.command(
        name="gac-scout",
        description="Scout le profil GAC d'un adversaire."
    )
    @app_commands.describe(
        code_ennemi="Code allié de l'ennemi (ex: 123-456-789)",
        format_gac="Le format de la GAC en cours",
        force_sync="Forcer la synchro depuis swgoh.gg (ignore le cache de la semaine)"
    )
    @app_commands.choices(
        format_gac=[
            app_commands.Choice(name="3 contre 3", value="3v3"),
            app_commands.Choice(name="5 contre 5", value="5v5"),
        ]
    )
    @app_commands.autocomplete(
        code_ennemi=enemy_code_autocomplete
    )
    async def gac_scout(
        self, 
        interaction: discord.Interaction,
        code_ennemi: str,
        format_gac: app_commands.Choice[str],
        force_sync: bool = False
    ) -> None:
        """Commande principale pour scouter un ennemi."""
        # Vérification d'accès au fil Forum
        from cogs.forum_manager import check_forum_access
        if not await check_forum_access(interaction):
            return

        try:
            await interaction.response.defer(ephemeral=False)
        except (discord.errors.NotFound, discord.errors.HTTPException) as e:
            log.warning("Impossible de defer l'interaction /gac-scout (délai 3s dépassé ou interaction inconnue) : %s", e)
        
        from database.db import get_player_for_interaction
        player_info = await get_player_for_interaction(interaction)
        my_ally_code = player_info["ally_code"] if player_info else None
                
        if not my_ally_code:
            await self._send_response(interaction, content="❌ **Erreur** : Tu dois d'abord lier ton compte avec `/register <ton_ally_code>` pour utiliser le scouting ! Le bot a besoin de connaître ta ligue pour calibrer l'analyse.")
            return

        if hasattr(self.bot, "gac_scraper"):
            qsize = self.bot.gac_scraper.queue.qsize()
        else:
            qsize = 0
        if qsize > 0:
            attente_estimee = qsize * 2
            msg_attente = f"⏳ **[■□□□□□□□□□] 10%** : File d'attente : tu es en position **{qsize + 1}** (~{attente_estimee} min d'attente)..."
        else:
            msg_attente = "⏳ **[■□□□□□□□□□] 10%** : Vérification de l'historique GAC..."
            
        await self._send_response(interaction, content=msg_attente)
        
        try:
            async def on_scrape_finished(ally_code: str, inter: discord.Interaction):
                try:
                    from database.db import get_player_for_interaction
                    p_info = await get_player_for_interaction(inter)
                    my_ally_code = p_info["ally_code"] if p_info else None
                            
                    from services.scouting import get_scout_data
                    from services.scout_image import generate_scout_map
                    
                    async def cb(msg):
                        await self._send_response(inter, content=msg)

                    scout_data = await get_scout_data(ally_code, format_gac.value, my_ally_code, progress_callback=cb, discord_id=str(inter.user.id))
                    
                    from database.db import save_user_defense_zones, save_active_gac_session
                    if "my_zones" in scout_data:
                        await save_user_defense_zones(str(inter.user.id), scout_data["my_zones"], "defense")
                    # Snapshot des zones ennemies prédites : sert uniquement à l'autocomplétion des slots
                    # (/gac-edit-slot, /gac-record-battle). get_scout_data ne relit jamais ce snapshot,
                    # donc l'historique frais n'est pas écrasé.
                    # Les modifications manuelles (/gac-edit-slot) sont stockées dans enemy_defense_manual.
                    if scout_data.get("zones"):
                        await save_user_defense_zones(str(inter.user.id), scout_data["zones"], "enemy_defense")


                    await save_active_gac_session(
                        str(inter.user.id),
                        clean_code,
                        scout_data["enemy_name"],
                        scout_data["my_name"],
                        scout_data["league"],
                        scout_data["format"],
                        scout_data.get("roster_index")
                    )

                    
                    fmt_enemy_code = f"{clean_code[:3]}-{clean_code[3:6]}-{clean_code[6:]}" if len(clean_code) == 9 else clean_code

                    def _build_files(sd):
                        result_files = []
                        e_img = generate_scout_map(
                            sd["zones"], sd["quotas"], sd["league"], sd["format"],
                            f"{sd['enemy_name']} ({fmt_enemy_code}) [Ennemi]", sd["source"],
                            sd.get("roster_index")
                        )
                        result_files.append(discord.File(e_img, filename="enemy_defense.png"))
                        if "my_zones" in sd:
                            m_img = generate_scout_map(
                                sd["my_zones"], sd["quotas"], sd["league"], sd["format"],
                                f"{sd['my_name']} (Ta Défense Suggérée)",
                                "Contre-Défense Optimisée",
                                sd.get("my_roster_index"),
                                is_player=True
                            )
                            result_files.append(discord.File(m_img, filename="my_defense.png"))
                        return result_files

                    files = await asyncio.to_thread(_build_files, scout_data)

                    msg = (
                        f"<@{inter.user.id}> 🎯 **Scout GAC : {scout_data['enemy_name']}** (Code : `{fmt_enemy_code}`)\n"
                        f"📋 *Code copiable pour d'autres commandes :* `{clean_code}`\n\n"
                        f"⚠️ *Note : Les prédictions sont générées automatiquement. Utilise le bouton [🔒 Valider ma Défense] pour verrouiller tes persos posés, ou [⚔️ Plan d'Attaque Global] pour obtenir la stratégie complète d'attaque.*\n"
                        f"💡 *Pour réajuster un slot spécifique sur la carte, utilise `/gac-edit-slot` avec autocomplétion des persos.*\n"
                    )
                    
                    def_view = None
                    if "my_zones" in scout_data:
                        def_view = DefenseValidationView(
                            inter.user.id,
                            scout_data["my_zones"],
                            scout_data["zones"],
                            scout_data["quotas"],
                            scout_data["league"],
                            scout_data["format"],
                            scout_data["my_name"],
                            scout_data["enemy_name"],
                            scout_data.get("my_roster_index", {}),
                            scout_data.get("roster_index", {})
                        )
                        
                    await self._send_response(inter, content=msg, attachments=files, view=def_view)
                except Exception as e:
                    log.exception("Erreur lors de la génération de l'image de scouting : %s", e)
                    await self._send_response(inter, content=f"❌ Impossible de scouter cet ennemi (pas de données ou erreur interne).")

            clean_code = code_ennemi.replace("-", "").strip()
            
            has_history = False
            async with get_db() as db:
                cursor = await db.execute(
                    """
                    SELECT 1 FROM gac_matches m
                    JOIN gac_rounds r ON m.round_id = r.id
                    WHERE r.player_code = ? AND r.format = ?
                      AND (m.is_attack = FALSE OR m.is_attack = 0 OR m.is_attack IS FALSE)
                    LIMIT 1
                    """, 
                    (clean_code, format_gac.value)
                )
                has_history = await cursor.fetchone() is not None

            if has_history and not force_sync:
                await self._send_response(interaction, content="⏳ Historique trouvé en base de données. Génération de la prédiction sans refaire de scan...")
                await on_scrape_finished(clean_code, interaction)
            else:
                if force_sync:
                    async with get_db() as db:
                        await db.execute("DELETE FROM gac_matches WHERE round_id IN (SELECT id FROM gac_rounds WHERE player_code = ?)", (clean_code,))
                        await db.execute("DELETE FROM gac_round_teams WHERE round_id IN (SELECT id FROM gac_rounds WHERE player_code = ?)", (clean_code,))
                        await db.execute("DELETE FROM gac_rounds WHERE player_code = ?", (clean_code,))
                    log.info("🧹 Historique BDD purgé pour %s car force_sync=True", clean_code)

                if not hasattr(self.bot, "gac_scraper"):
                    await self._send_response(interaction, content="❌ Le service d'extraction GAC (Scan) n'est pas actif sur ce serveur.")
                    return
                    
                await self._send_response(interaction, content="⏳ **[■□□□□□□□□□] 10%** : Analyse approfondie du profil GAC de l'adversaire...")

                scraper = self.bot.gac_scraper
                if scraper.pending_tasks.get(clean_code, 0) > 0:
                    await self._send_response(
                        interaction,
                        content=f"⏳ **Un scan est déjà en cours** pour ce joueur ! Tu recevras automatiquement le résultat dès qu'il est prêt.\n"
                                f"Tu es abonné(e) à la notification — pas besoin de retaper la commande."
                    )
                    await scraper.queue_scrape(clean_code, interaction, callback=on_scrape_finished, format_filter=format_gac.value)
                else:
                    await scraper.queue_scrape(clean_code, interaction, callback=on_scrape_finished, format_filter=format_gac.value)
            
        except Exception as e:
            log.exception("Erreur lors du scouting : %s", e)
            await self._send_response(interaction, content=f"❌ Impossible d'initier le scouting : {e}")

    # ------------------------------------------------------------------
    # /gac-record-battle — Enregistrement du résultat d'un combat d'attaque
    # ------------------------------------------------------------------
    @app_commands.command(
        name="gac-record-battle",
        description="Enregistre un combat d'attaque (avec ton équipe ou celle proposée) et actualise la carte."
    )
    @app_commands.describe(
        zone="La zone du secteur attaqué",
        slot="Numéro de l'emplacement (Slot #1, Slot #2...)",
        resultat="Résultat du combat (Victoire ou Échec)",
        leader="Leader / Vaisseau Amiral réellement utilisé (optionnel si équipe proposée)",
        membre_2="2ème membre / 1er Vaisseau Principal (optionnel)",
        membre_3="3ème membre / 2ème Vaisseau Principal (optionnel)",
        membre_4="4ème membre / 3ème Vaisseau Principal (optionnel)",
        membre_5="5ème membre / 1er Renfort Flotte (optionnel)",
        renfort_2="2ème Renfort Flotte (Flotte uniquement)",
        renfort_3="3ème Renfort Flotte (Flotte uniquement)",
        renfort_4="4ème Renfort Flotte (Flotte uniquement)",
    )
    @app_commands.choices(
        zone=[
            app_commands.Choice(name="Zone Nord (North)", value="North"),
            app_commands.Choice(name="Zone Sud (South)", value="South"),
            app_commands.Choice(name="Zone Arrière (Back)", value="Back"),
            app_commands.Choice(name="Flotte (Fleet)", value="Fleet"),
        ],
        resultat=[
            app_commands.Choice(name="✅ Victoire (Secteur Tombé)", value="CLEARED"),
            app_commands.Choice(name="❌ Échec (Défaite / Fail)", value="FAILED"),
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
    async def gac_record_battle(
        self,
        interaction: discord.Interaction,
        zone: app_commands.Choice[str],
        slot: int,
        resultat: app_commands.Choice[str],
        leader: str | None = None,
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

        try:
            await interaction.response.defer(ephemeral=False)
        except (discord.errors.NotFound, discord.errors.HTTPException) as e:
            log.warning("Impossible de defer l'interaction /gac-record-battle (délai 3s dépassé ou interaction inconnue) : %s", e)
        discord_id = str(interaction.user.id)
        
        from database.db import set_sector_status, add_used_units, load_user_defense_zones, save_user_defense_zones, get_db
        from services.scouting import generate_attack_plan, _build_roster_index, get_omicron_dict, get_zeta_dict, get_ship_base_ids
        from services.scout_image import generate_attack_plan_image
        from services.unit_names import get_name
        from services.comlink import get_player
        
        # 1. Déterminer les personnages utilisés
        all_atk = []
        if leader:
            raw_members = [m for m in [membre_2, membre_3, membre_4, membre_5, renfort_2, renfort_3, renfort_4] if m]
            all_atk = [leader.strip().upper()] + [m.strip().upper() for m in raw_members]
            
        # 2. Récupérer les infos de la session active (ou historique DB)
        from database.db import load_active_gac_session
        session = await load_active_gac_session(discord_id)
        
        ally_code = None
        enemy_code = session.get("enemy_code") if session else None
        league = session.get("league") if session else "BRONZIUM"
        fmt = session.get("format") if session else "5v5"
        enemy_name = session.get("enemy_name") if session else "Ennemi"
        my_name = session.get("my_name") if session else interaction.user.display_name
        enemy_roster_index = session.get("enemy_roster_index") if session else {}
        
        from database.db import get_player_for_interaction
        p_info = await get_player_for_interaction(interaction)
        if p_info:
            ally_code = p_info["ally_code"]
                
        # 3. Charger le roster du joueur (et de l'ennemi si pas dans la session)
        my_roster_index = {}
        omicron_dict = await get_omicron_dict()
        zeta_dict = await get_zeta_dict()
        ship_base_ids = await get_ship_base_ids()
        
        # Même logique que /gac-scout : snapshot verrouillé (Lock GAC) en priorité, Comlink en secours
        from database.db import get_locked_roster
        from services.scouting import get_gac_valid_omicron_units
        gac_omicron_units = await get_gac_valid_omicron_units()

        if ally_code:
            p_profile = await get_locked_roster(ally_code)
            if not p_profile:
                try:
                    p_profile = await get_player(ally_code)
                except Exception as e:
                    log.warning(f"[gac-record-battle] Impossible de récupérer le profil Comlink pour {ally_code}: {e}")
                    p_profile = None
            if p_profile:
                my_roster_index = _build_roster_index(p_profile.get("rosterUnit", []), omicron_dict, zeta_dict, ship_base_ids, gac_omicron_units)
                my_name = p_profile.get("name", my_name)

        if not enemy_roster_index and enemy_code:
            e_profile = await get_locked_roster(enemy_code)
            if not e_profile:
                try:
                    e_profile = await get_player(enemy_code)
                except Exception as e:
                    log.warning(f"[gac-record-battle] Impossible de récupérer le profil Comlink pour {enemy_code}: {e}")
                    e_profile = None
            if e_profile:
                enemy_roster_index = _build_roster_index(e_profile.get("rosterUnit", []), omicron_dict, zeta_dict, ship_base_ids, gac_omicron_units)
                enemy_name = e_profile.get("name", enemy_name)

        # Reconstruire les zones ennemies depuis l'historique (fresh) + overrides manuels
        if enemy_code:
            try:
                from services.scouting import get_scout_data
                fresh_scout = await get_scout_data(enemy_code, fmt, my_ally_code=ally_code, discord_id=discord_id)
                enemy_zones = fresh_scout.get("zones", {})
            except Exception as e:
                log.warning(f"Impossible de reconstruire les zones ennemies pour le plan d'attaque: {e}")
                enemy_zones = await load_user_defense_zones(discord_id, "enemy_defense")
        else:
            enemy_zones = {"North": [], "South": [], "Back": [], "Fleet": []}

        # Snapshot des zones ennemies mis en cache pour que l'autocomplete du slot affiche les vrais leaders
        await save_user_defense_zones(discord_id, enemy_zones, "enemy_defense")
        
        my_zones = await load_user_defense_zones(discord_id, "defense")

        
        # Si aucun leader personnalisé n'a été spécifié, récupérer le contre actuellement proposé pour ce slot
        if not all_atk:
            current_plan = await generate_attack_plan(discord_id, my_roster_index, enemy_zones, fmt, league, enemy_roster_index)
            for s in current_plan.get(zone.value, []):
                if s["slot_index"] == slot and s.get("counter"):
                    c_info = s["counter"]
                    all_atk = [c_info["atk_leader_id"]] + c_info.get("atk_members_ids", [])
                    break

        # 4. Enregistrer le résultat et brûler les persos
        await set_sector_status(discord_id, zone.value, slot, resultat.value)
        if all_atk:
            await add_used_units(discord_id, all_atk, used_type="attack", zone=zone.value, slot_index=slot)

            enemy_team = next(
                (t for i, t in enumerate(enemy_zones.get(zone.value, []), 1) if t.get("slot_index", i) == slot),
                None,
            )
            from services.gac_attack_planner import record_attack_feedback
            await record_attack_feedback(enemy_team, all_atk, fmt, resultat.value == "CLEARED", discord_id)

        # 5. Régénérer le plan complet rééquilibré
        new_plan = await generate_attack_plan(discord_id, my_roster_index, enemy_zones, fmt, league, enemy_roster_index)
        # Rendu Pillow synchrone (CPU-bound) déchargé sur un thread pour ne pas geler l'event loop
        img_buf = await asyncio.to_thread(generate_attack_plan_image, new_plan, league, fmt, enemy_name, my_name, my_roster_index, enemy_roster_index)
        file_plan = discord.File(img_buf, filename="attack_plan.png")
        
        units_str = ", ".join(get_name(u) for u in all_atk) if all_atk else "Équipe inconnue"
        user_tag = f"<@{interaction.user.id}> "
        if resultat.value == "CLEARED":
            header_msg = (
                f"{user_tag}✅ **Secteur {zone.name} #{slot} enregistré comme VICTOIRE (TOMBÉ) !**\n"
                f"🔥 **Unités utilisées & verrouillées** : {units_str}.\n"
                f"Le secteur est désormais grisé (`✔ TOMBÉ`) et tous les autres contres ont été rééquilibrés avec tes troupes restantes."
            )
        else:
            header_msg = (
                f"{user_tag}⚠ **Secteur {zone.name} #{slot} enregistré comme ÉCHEC (DÉFAITE) !**\n"
                f"🔥 **Unités brûlées** : {units_str}.\n"
                f"Un nouveau contre de rattrapage (2-shot) a été calculé avec tes unités restantes disponibles."
            )
            
        atk_view = AttackPlanView(
            interaction.user.id, my_zones, enemy_zones, {}, league, fmt, my_name, enemy_name, my_roster_index, enemy_roster_index
        )
        await self._send_response(interaction, content=header_msg, attachments=[file_plan], view=atk_view)


async def setup(bot: commands.Bot) -> None:
    bot.add_view(DefenseValidationView())
    bot.add_view(AttackPlanView())
    await bot.add_cog(GACScoutCog(bot))

"""
cogs/tb_report.py — Commande /bt-bilan : bilan d'une Bataille de Territoire terminée.
"""
import asyncio
import datetime
import io
import logging

import discord
from discord import app_commands
from discord.ext import commands

from config import ADMIN_ROLE_ID
from database.db import get_player_for_interaction, get_tb_results, save_tb_results
from services.comlink import get_player
from services.tb_report import (
    LOW_DEPLOY_RATIO, build_report, fetch_guild, normalize_results, players_csv, points_csv, zones_csv,
)

log = logging.getLogger("tb_report")

# Limite par liste de noms, pour rester sous la limite Discord des 6000 caractères par embed
_MAX_LIST_CHARS = 300


def _is_officer(user) -> bool:
    """Administrateur du serveur ou rôle ADMIN_ROLE_ID."""
    if not isinstance(user, discord.Member):
        return False
    if user.guild_permissions.administrator:
        return True
    return bool(ADMIN_ROLE_ID) and any(role.id == ADMIN_ROLE_ID for role in user.roles)


def _join_names(names: list[str]) -> str:
    if not names:
        return "aucun"
    shown = []
    for name in names:
        if len(", ".join(shown + [name])) > _MAX_LIST_CHARS:
            break
        shown.append(name)
    text = discord.utils.escape_markdown(", ".join(shown))
    if len(shown) < len(names):
        text += f" … et {len(names) - len(shown)} autres"
    return text


def _percent(ratio: float) -> str:
    """Distingue un déploiement nul d'un déploiement infime."""
    if 0 < ratio < 0.01:
        return "<1 %"
    return f"{int(ratio * 100)} %"


def _number(value: int) -> str:
    return f"{value:,}".replace(",", " ")


def _date(timestamp: int) -> str:
    return datetime.datetime.fromtimestamp(timestamp).strftime("%d/%m/%Y")


def _build_embed(tb: dict, report: dict, previous: dict | None) -> discord.Embed:
    description = (
        f"Du {_date(tb['start_time'])} au {_date(tb['end_time'])}\n"
        f"⭐ **{tb['total_stars']} étoiles**\n"
        f"Points des joueurs (hors pelotons) : **{_number(report['total_points'])}**\n"
        f"Déploiement : **{_number(report['total_deploy'])}** · "
        f"Combats : **{_number(report['total_points'] - report['total_deploy'])}**"
    )
    if previous:
        old = build_report(previous)
        description += (
            f"\nDepuis la précédente du même type ({_date(previous['end_time'])}) : "
            f"{tb['total_stars'] - previous['total_stars']:+d} étoiles, "
            f"{_number(report['total_points'] - old['total_points'])} points"
        )
    embed = discord.Embed(title=f"Bilan BT `{tb['definition_id']}`", description=description,
                          color=discord.Color.gold())

    top = "\n".join(
        f"{i}. {discord.utils.escape_markdown(name)} : {_number(points)}"
        for i, (name, points) in enumerate(report["ranking"][:10], 1)
    )
    embed.add_field(name="Top 10 (points)", value=top or "aucune donnée", inline=False)

    embed.add_field(
        name=f"Aucun combat sur toute la BT ({len(report['never_fought'])})",
        value=_join_names(report["never_fought"]),
        inline=False,
    )

    for phase in report["phases"]:
        low = [f"{name} ({_percent(ratio)})" for name, ratio in phase["low_deploy"]]
        embed.add_field(
            name=f"Phase {phase['phase']} : {_number(phase['points'])} points",
            value=(
                f"Déploiement : {_number(phase['deploy'])} · "
                f"**Combats : {_number(phase['points'] - phase['deploy'])}**\n"
                f"**Déploiement sous {LOW_DEPLOY_RATIO:.0%} ({len(low)})** : {_join_names(low)}\n"
                f"**Sans combat ({len(phase['no_combat'])})** : {_join_names(phase['no_combat'])}"
            ),
            inline=False,
        )
    embed.set_footer(text=f"{report['member_count']} membres pris en compte · détail dans les fichiers CSV")
    return embed


class TBReportCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="bt-bilan", description="[OFFICIERS] Bilan d'une Bataille de Territoire terminée.")
    @app_commands.describe(
        numero="1 = dernière BT terminée, 2 = celle d'avant, etc.",
        public="Afficher le bilan à tout le salon (par défaut : visible par toi seul)",
    )
    @app_commands.guild_only()
    async def bt_bilan(
        self,
        interaction: discord.Interaction,
        numero: app_commands.Range[int, 1, 20] = 1,
        public: bool = False,
    ) -> None:
        if not _is_officer(interaction.user):
            await interaction.response.send_message("❌ Commande réservée aux officiers.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=not public)

        player_info = await get_player_for_interaction(interaction)
        if not player_info:
            await interaction.followup.send("❌ Lie d'abord ton compte avec `/register <ton_ally_code>`.")
            return

        try:
            player = await get_player(player_info["ally_code"])
            guild_id = player.get("guildId")
            if not guild_id:
                await interaction.followup.send("❌ Ton compte n'appartient à aucune guilde.")
                return

            try:
                guild = await fetch_guild(guild_id)
                await save_tb_results(guild_id, normalize_results(guild))
            except Exception:
                # Les bilans déjà enregistrés restent consultables si Comlink échoue
                log.exception("Impossible d'actualiser les bilans de BT depuis Comlink")

            history = await get_tb_results(guild_id)
            if len(history) < numero:
                await interaction.followup.send(f"❌ {len(history)} bilan(s) de BT disponible(s).")
                return

            tb = history[numero - 1]
            previous = next(
                (h for h in history[numero:] if h["definition_id"] == tb["definition_id"]), None
            )
            report = build_report(tb)
            points_data, players_data, zones_data = await asyncio.to_thread(
                lambda: (points_csv(tb), players_csv(tb), zones_csv(tb))
            )
            day = datetime.datetime.fromtimestamp(tb["end_time"]).strftime("%Y-%m-%d")
            await interaction.followup.send(
                embed=_build_embed(tb, report, previous),
                files=[
                    discord.File(io.BytesIO(points_data), filename=f"bt_{day}_points.csv"),
                    discord.File(io.BytesIO(players_data), filename=f"bt_{day}_joueurs.csv"),
                    discord.File(io.BytesIO(zones_data), filename=f"bt_{day}_zones.csv"),
                ],
            )
        except Exception:
            log.exception("Erreur lors du bilan de BT")
            await interaction.followup.send("❌ Impossible de produire le bilan. Voir les logs du bot.")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(TBReportCog(bot))

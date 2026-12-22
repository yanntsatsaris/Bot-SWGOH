import discord
from discord.ext import commands, tasks
from discord import app_commands
import logging
import datetime

from services.gac_meta_squads_scraper import GacMetaSquadsScraper
from database.db import get_db

logger = logging.getLogger("gac_global_meta")

class GacGlobalMetaCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.scraper = GacMetaSquadsScraper(bot)
        self.daily_meta_update.start()

    def cog_unload(self):
        self.daily_meta_update.cancel()

    @tasks.loop(time=datetime.time(hour=21, minute=0, tzinfo=datetime.timezone.utc))  # 23h00 Paris le Mercredi (Jour d'inscription)
    async def daily_meta_update(self):
        """
        Tâche de fond hebdomadaire pour mettre à jour la Meta GAC globale (Attack & Defense pour 5v5 et 3v3).
        Exécutée spécifiquement le Mercredi (Jour d'inscription GAC) pour capturer les dernières stats swgoh.gg.
        """
        weekday = datetime.datetime.utcnow().weekday()
        if weekday != 2:
            return  # S'exécute uniquement le Mercredi (2)

        logger.info("Démarrage de la mise à jour hebdomadaire de la Meta GAC (Mercredi — Jour d'inscription)...")
        
        failures = await self._update_all_meta()
        if failures:
            logger.error(f"Mise à jour de la Meta GAC en échec pour : {', '.join(failures)}. Anciennes données conservées.")
        else:
            logger.info("Mise à jour hebdomadaire de la Meta GAC (Mercredi) terminée avec succès.")

    async def _update_all_meta(self) -> list[str]:
        """Scrape les 4 combinaisons format/mode et retourne celles qui ont échoué."""
        failures = []
        for format_type in ("5v5", "3v3"):
            for mode in ("attack", "defense"):
                if not await self.scraper.fetch_and_parse(format_type=format_type, mode=mode):
                    failures.append(f"{format_type} {mode}")
        return failures

    @daily_meta_update.before_loop
    async def before_daily_meta_update(self):
        await self.bot.wait_until_ready()

    @app_commands.command(
        name="update-meta-squads",
        description="[ADMIN] Force la mise à jour immédiate de la Meta GAC globale."
    )
    @app_commands.default_permissions(administrator=True)
    async def update_meta_squads(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        await interaction.followup.send(ephemeral=True, content="🔄 Lancement de la mise à jour de la Meta GAC (ça va prendre environ 1 à 2 minutes)...")
        
        failures = await self._update_all_meta()
        if failures:
            message = f"❌ Échec de la mise à jour pour : {', '.join(failures)}. Anciennes données conservées. Voir les logs."
        else:
            message = "✅ Mise à jour des Meta Squads (5v5 et 3v3) terminée avec succès !"
        await interaction.followup.send(ephemeral=True, content=message)

    @app_commands.command(
        name="gac-meta-squads",
        description="Affiche les meilleures équipes de la meta GAC actuelle."
    )
    @app_commands.choices(
        format_type=[
            app_commands.Choice(name="5v5", value="5v5"),
            app_commands.Choice(name="3v3", value="3v3")
        ],
        mode=[
            app_commands.Choice(name="Attaque", value="attack"),
            app_commands.Choice(name="Défense", value="defense")
        ]
    )
    async def gac_meta_squads(self, interaction: discord.Interaction, format_type: str = "5v5", mode: str = "defense"):
        await interaction.response.defer()
        
        async with get_db() as db:
            async with db.execute(
                "SELECT squad_units, seen, hold_percent, avg_banners FROM gac_global_meta WHERE format = ? AND mode = ? ORDER BY hold_percent DESC LIMIT 10",
                (format_type, mode)
            ) as cur:
                rows = await cur.fetchall()

        if not rows:
            await interaction.followup.send("❌ Aucune donnée Meta trouvée. La synchronisation quotidienne n'a peut-être pas encore tourné.")
            return

        embed = discord.Embed(
            title=f"🏆 Top 10 Meta Squads - {format_type} {mode.capitalize()}",
            description=f"Basé sur les données globales de SWGOH.gg",
            color=discord.Color.blue()
        )

        for i, row in enumerate(rows, 1):
            import json
            units = json.loads(row["squad_units"])
            leader = units[0] if units else "Inconnu"
            team_size = len(units)
            
            # Simple affichage texte pour l'instant (les portraits viendront plus tard avec l'image generation)
            squad_str = f"**Leader:** {leader} (+ {team_size-1} alliés)"
            stats_str = f"👀 Vu: {row['seen']} | 🛡️ Hold: {row['hold_percent']}% | 🚩 Bannières: {row['avg_banners']}"
            
            embed.add_field(name=f"#{i}", value=f"{squad_str}\n{stats_str}", inline=False)

        await interaction.followup.send(embed=embed)

async def setup(bot: commands.Bot):
    await bot.add_cog(GacGlobalMetaCog(bot))

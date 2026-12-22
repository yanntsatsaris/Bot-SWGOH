import asyncio
import logging
import json
import os
from bs4 import BeautifulSoup
from database.db import get_db

logger = logging.getLogger("gac_squads_scraper")

class GacMetaSquadsScraper:
    def __init__(self, bot):
        self.bot = bot

    async def fetch_and_parse(self, format_type: str = "5v5", mode: str = "defense"):
        """
        Génère l'URL, demande à sb_worker.py de récupérer le HTML (via le VPS),
        et parse les résultats.
        """
        # swgoh.gg utilise season_id pour différencier 5v5 et 3v3.
        # Saisons paires = 5v5, saisons impaires = 3v3.
        _CURRENT_SEASONS = {
            "5v5": "CHAMPIONSHIPS_GRAND_ARENA_GA2_EVENT_SEASON_82",  # Saison 82 (pair) = 5v5 — ACTUELLE
            "3v3": "CHAMPIONSHIPS_GRAND_ARENA_GA2_EVENT_SEASON_81",  # Saison 81 (impair) = 3v3 — dernière terminée
        }
        season_id = _CURRENT_SEASONS.get(format_type)
        if season_id:
            target_url = f"https://swgoh.gg/gac/squads/?cutoff=0&season_id={season_id}"
        else:
            target_url = "https://swgoh.gg/gac/squads/?cutoff=0"
        
        logger.info(f"Début du scraping global meta ({format_type} {mode}) via SPA worker : {target_url}")

        output_file = "gac_meta_squads.html"
        
        # Ce code sera exécuté sur le VPS.
        import subprocess
        import sys
        try:
            # Lancement du worker SeleniumBase spécial SPA
            process = await asyncio.create_subprocess_exec(
                sys.executable, "scripts/meta_sb_worker.py", target_url, output_file, format_type, mode,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            
            stdout, stderr = await process.communicate()
            
            if process.returncode != 0:
                logger.error(f"Erreur meta_sb_worker (Code {process.returncode})\nSTDOUT: {stdout.decode()}\nSTDERR: {stderr.decode()}")
                return False

            if not os.path.exists(output_file):
                logger.error("Fichier HTML non généré par le worker.")
                return False

            with open(output_file, 'r', encoding='utf-8') as f:
                html = f.read()
                
            try:
                os.remove(output_file)
            except Exception as e:
                logger.error(f"Impossible de supprimer {output_file}: {e}")

            squads = self._parse_html(html)
            
            if squads:
                await self._save_to_db(squads, format_type, mode)
                logger.info(f"{len(squads)} squads {mode} ({format_type}) sauvegardées.")
                return True
            else:
                logger.warning("Aucune squad trouvée dans le HTML.")
                return False
                
        except Exception as e:
            logger.error(f"Erreur lors du scraping meta squads: {e}")
            return False

    @staticmethod
    def _parse_number(cell) -> float | None:
        """
        Lit la valeur d'une case. swgoh.gg préfixe le nom de la colonne
        sur sa propre ligne (ex: "Seen\n94.8K"), seule la dernière ligne compte.
        Retourne None si la valeur est illisible.
        """
        lines = cell.get_text().split()
        if not lines:
            return None
        text = lines[-1].replace(',', '').replace('%', '')
        factor = {'K': 1000, 'M': 1_000_000}.get(text[-1:].upper(), 1)
        if factor != 1:
            text = text[:-1]
        try:
            return float(text) * factor
        except ValueError:
            return None

    def _parse_html(self, html: str) -> list[dict]:
        """
        Parse le tableau HTML pour extraire Units, Seen, Hold %, Banners et Season ID.
        """
        squads = []
        chunks = html.split('<hr>')
        
        for chunk in chunks:
            soup = BeautifulSoup(chunk, 'html.parser')
            
            # Extract season_id from the injected marker
            season_id = "0"
            marker = soup.find(id=lambda x: x and x.startswith('season-index-'))
            if marker:
                season_id = marker['id'].split('-')[-1]
                
            table = soup.find('table')
            if not table:
                continue

            tbody = table.find('tbody')
            if not tbody:
                continue

            for row in tbody.find_all('tr'):
                cols = row.find_all('td')
                if len(cols) >= 4:
                    # 1. Units
                    units = []
                    # Les unités ont l'attribut 'data-unit-def-tooltip-app' contenant le base_id
                    unit_divs = cols[0].find_all(lambda tag: tag.has_attr('data-unit-def-tooltip-app'))
                    for u in unit_divs:
                        units.append(u['data-unit-def-tooltip-app'])

                    if not units:
                        continue

                    # 2. Seen, 3. Hold % / Win %, 4. Banners
                    seen = self._parse_number(cols[1])
                    hold_percent = self._parse_number(cols[2])
                    avg_banners = self._parse_number(cols[3])

                    # Ligne illisible : ne jamais enregistrer de faux zéros
                    if seen is None or hold_percent is None or avg_banners is None:
                        continue
                    seen = int(seen)

                    squads.append({
                        "units": units,
                        "seen": seen,
                        "hold_percent": hold_percent,
                        "avg_banners": avg_banners,
                        "season_id": season_id
                    })

        return squads

    async def _save_to_db(self, squads: list[dict], format_type: str, mode: str):
        async with get_db() as db:
            # On supprime les anciennes entrées pour ce format/mode
            await db.execute(
                "DELETE FROM gac_global_meta WHERE format = ? AND mode = ?",
                (format_type, mode)
            )
            
            for sq in squads:
                units_json = json.dumps(sq["units"])
                await db.execute("""
                    INSERT INTO gac_global_meta (season_id, format, mode, squad_units, seen, hold_percent, avg_banners)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (sq["season_id"], format_type, mode, units_json, sq["seen"], sq["hold_percent"], sq["avg_banners"]))
            
            await db.commit()

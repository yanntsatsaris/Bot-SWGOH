"""
database/db.py — Gestion des connexions Base de Données (PostgreSQL & SQLite asynchrones)
"""
import json
import logging
import os
import re
from contextlib import asynccontextmanager
from typing import AsyncIterator, Any

import aiosqlite

from config import DATABASE_PATH, DATABASE_URL

log = logging.getLogger(__name__)

# Pool de connexions PostgreSQL
_pg_pool = None


def is_postgres() -> bool:
    """Retourne True si DATABASE_URL est configuré pour PostgreSQL."""
    return bool(DATABASE_URL and (DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")))


async def get_pg_pool():
    """Initialise ou retourne le pool de connexions PostgreSQL (asyncpg)."""
    global _pg_pool
    if _pg_pool is None:
        import asyncpg
        # Correction pour les URLs commençant par postgres:// (recommandé postgresql://)
        url = DATABASE_URL
        if url.startswith("postgres://"):
            url = url.replace("postgres://", "postgresql://", 1)
        _pg_pool = await asyncpg.create_pool(
            url,
            min_size=2,
            max_size=20,
            command_timeout=60
        )
        log.info("🐘 Pool PostgreSQL initialisé avec succès (%s).", url.split("@")[-1] if "@" in url else "local")
    return _pg_pool


def _translate_sql_to_pg(query: str) -> str:
    """Traduit une requête SQL SQLite avec placeholders '?' vers PostgreSQL '$1, $2, ...'."""
    count = 0
    def _repl(match):
        nonlocal count
        count += 1
        return f"${count}"
    
    pg_sql = re.sub(r"\?", _repl, query)
    pg_sql = re.sub(r"datetime\('now'\)", "CURRENT_TIMESTAMP", pg_sql, flags=re.IGNORECASE)
    
    # Traduction automatique des comparaisons booléennes = 0 / = 1 pour PostgreSQL
    pg_sql = re.sub(r"\b(is_attack|is_image_valid|success)\s*=\s*0\b", r"\1 = FALSE", pg_sql, flags=re.IGNORECASE)
    pg_sql = re.sub(r"\b(is_attack|is_image_valid|success)\s*=\s*1\b", r"\1 = TRUE", pg_sql, flags=re.IGNORECASE)
    pg_sql = re.sub(r"\b(is_attack|is_image_valid|success)\s*!=\s*0\b", r"\1 = TRUE", pg_sql, flags=re.IGNORECASE)
    pg_sql = re.sub(r"\b(is_attack|is_image_valid|success)\s*!=\s*1\b", r"\1 = FALSE", pg_sql, flags=re.IGNORECASE)

    # Traduction INSERT OR IGNORE INTO -> INSERT INTO ... ON CONFLICT DO NOTHING
    if "INSERT OR IGNORE INTO" in pg_sql.upper():
        pg_sql = re.sub(r"INSERT\s+OR\s+IGNORE\s+INTO", "INSERT INTO", pg_sql, flags=re.IGNORECASE)
        if "ON CONFLICT" not in pg_sql.upper():
            pg_sql = pg_sql.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
            
    return pg_sql


class PGRowWrapper:
    """Enveloppe pour les enregistrements asyncpg afin d'offrir un accès dict et insensible à la casse."""
    def __init__(self, record):
        self._record = record
        self._dict = dict(record) if record else {}

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._record[key]
        if key in self._dict:
            return self._dict[key]
        key_lower = key.lower()
        if key_lower in self._dict:
            return self._dict[key_lower]
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        if key in self._dict:
            val = self._dict[key]
            return val if val is not None else default
        key_lower = key.lower()
        if key_lower in self._dict:
            val = self._dict[key_lower]
            return val if val is not None else default
        return default

    def keys(self):
        return self._dict.keys()

    def values(self):
        return self._dict.values()

    def items(self):
        return self._dict.items()

    def __contains__(self, key):
        return key in self._dict or (isinstance(key, str) and key.lower() in self._dict)

    def __repr__(self):
        return repr(self._dict)


class PGCursorWrapper:
    """Enveloppe de curseur pour standardiser fetchall / fetchone sur asyncpg."""
    def __init__(self, records: list, status: str = ""):
        self._records = [PGRowWrapper(r) for r in records] if records else []
        self._status = status
        self._idx = 0

    @property
    def lastrowid(self):
        if self._records and len(self._records) > 0 and "id" in self._records[0]:
            return self._records[0]["id"]
        return None

    async def fetchall(self) -> list[PGRowWrapper]:
        return self._records

    async def fetchone(self) -> PGRowWrapper | None:
        if self._records and self._idx < len(self._records):
            row = self._records[self._idx]
            self._idx += 1
            return row
        return None

    def __iter__(self):
        return iter(self._records)

    def __aiter__(self):
        self._idx = 0
        return self

    async def __anext__(self) -> PGRowWrapper:
        if self._idx < len(self._records):
            row = self._records[self._idx]
            self._idx += 1
            return row
        raise StopAsyncIteration


class PGExecuteContext:
    """Permet à db.execute() d'être soit attendu (await db.execute()), soit utilisé en contexte (async with db.execute() as cur:), soit itéré (async for row in db.execute():)."""
    def __init__(self, conn, query: str, parameters: tuple | list = ()):
        self._conn = conn
        self._query = query
        self._parameters = parameters
        self._cursor = None

    async def _run(self) -> PGCursorWrapper:
        if self._cursor is not None:
            return self._cursor
        from datetime import datetime
        pg_sql = _translate_sql_to_pg(self._query)
        params = list(self._parameters) if self._parameters else []
        
        normalized_params = []
        for p in params:
            if isinstance(p, str) and len(p) >= 19 and p[4] == '-' and p[7] == '-' and (' ' in p or 'T' in p):
                try:
                    normalized_params.append(datetime.fromisoformat(p.replace("T", " ")))
                    continue
                except Exception:
                    pass
            normalized_params.append(p)
        
        q_strip = pg_sql.strip().upper()
        is_query = q_strip.startswith("SELECT") or q_strip.startswith("WITH") or "RETURNING" in q_strip
        
        if is_query:
            records = await self._conn.fetch(pg_sql, *normalized_params)
            self._cursor = PGCursorWrapper(records)
        else:
            status = await self._conn.execute(pg_sql, *normalized_params)
            self._cursor = PGCursorWrapper([], status=status)
        return self._cursor

    def __await__(self):
        return self._run().__await__()

    async def __aenter__(self) -> PGCursorWrapper:
        return await self._run()

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        pass

    def __aiter__(self):
        async def _generator():
            cursor = await self._run()
            for r in cursor._records:
                yield r
        return _generator()


class PGConnectionWrapper:
    """Enveloppe de connexion pour exécuter des requêtes via asyncpg avec la syntaxe standard."""
    def __init__(self, conn):
        self._conn = conn
        self._tx = None

    async def begin(self):
        self._tx = self._conn.transaction()
        await self._tx.start()

    async def finish(self, success: bool):
        """Clôt la transaction en cours (commit si succès, rollback sinon)."""
        if self._tx is None:
            return
        tx, self._tx = self._tx, None
        if success:
            await tx.commit()
        else:
            await tx.rollback()

    def execute(self, query: str, parameters: tuple | list = ()):
        return PGExecuteContext(self._conn, query, parameters)

    async def executemany(self, query: str, seq_of_parameters: list):
        pg_sql = _translate_sql_to_pg(query)
        await self._conn.executemany(pg_sql, seq_of_parameters)

    async def commit(self):
        # Comme en SQLite : on valide puis on ouvre une nouvelle transaction
        await self.finish(True)
        await self.begin()

    async def rollback(self):
        await self.finish(False)
        await self.begin()


async def init_db() -> None:
    """Initialise toutes les tables (PostgreSQL si configuré, sinon SQLite)."""
    if is_postgres():
        from database.models import CREATE_TABLES_PG_SQL
        pool = await get_pg_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                for sql in CREATE_TABLES_PG_SQL:
                    await conn.execute(sql)
                
                # Migrations des colonnes manquantes pour game_characters
                migrations_pg = [
                    "ALTER TABLE game_characters ADD COLUMN IF NOT EXISTS alignment TEXT",
                    "ALTER TABLE game_characters ADD COLUMN IF NOT EXISTS role TEXT",
                    "ALTER TABLE game_characters ADD COLUMN IF NOT EXISTS factions TEXT",
                    "ALTER TABLE game_characters ADD COLUMN IF NOT EXISTS is_galactic_legend BOOLEAN DEFAULT FALSE",
                    "ALTER TABLE game_characters ADD COLUMN IF NOT EXISTS is_leader BOOLEAN DEFAULT FALSE",
                    "ALTER TABLE datacron_affixes ADD COLUMN IF NOT EXISTS target_alignment TEXT",
                    "ALTER TABLE datacron_affixes ADD COLUMN IF NOT EXISTS target_faction TEXT",
                    "ALTER TABLE datacron_affixes ADD COLUMN IF NOT EXISTS target_role TEXT",
                    # Forum Discord — fil personnel par joueur
                    "ALTER TABLE players ADD COLUMN IF NOT EXISTS forum_thread_id TEXT",
                    # Multi-compte : autoriser plusieurs comptes par discord_id
                    "ALTER TABLE players DROP CONSTRAINT IF EXISTS players_discord_id_key",
                ]
                for mig in migrations_pg:
                    try:
                        await conn.execute(mig)
                    except Exception as e:
                        log.debug("Migration PG ignorée ou déjà appliquée: %s", e)
        log.info("🐘 Base de données PostgreSQL initialisée avec succès.")
    else:
        from database.models import CREATE_TABLES_SQL
        os.makedirs(os.path.dirname(DATABASE_PATH), exist_ok=True)
        async with aiosqlite.connect(DATABASE_PATH) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("PRAGMA journal_mode=WAL")
            await db.execute("PRAGMA foreign_keys = ON")
            for sql in CREATE_TABLES_SQL:
                await db.execute(sql)
            
            # Migrations des colonnes manquantes pour game_characters (SQLite)
            cursor = await db.execute("PRAGMA table_info(game_characters)")
            existing_cols = {row["name"] for row in await cursor.fetchall()}
            if "alignment" not in existing_cols:
                await db.execute("ALTER TABLE game_characters ADD COLUMN alignment TEXT")
            if "role" not in existing_cols:
                await db.execute("ALTER TABLE game_characters ADD COLUMN role TEXT")
            if "factions" not in existing_cols:
                await db.execute("ALTER TABLE game_characters ADD COLUMN factions TEXT")
            if "is_galactic_legend" not in existing_cols:
                await db.execute("ALTER TABLE game_characters ADD COLUMN is_galactic_legend BOOLEAN DEFAULT 0")
            if "is_leader" not in existing_cols:
                await db.execute("ALTER TABLE game_characters ADD COLUMN is_leader BOOLEAN DEFAULT 0")

            # Migrations des colonnes manquantes pour datacron_affixes (SQLite)
            cursor_aff = await db.execute("PRAGMA table_info(datacron_affixes)")
            existing_aff_cols = {row["name"] for row in await cursor_aff.fetchall()}
            if "target_alignment" not in existing_aff_cols:
                await db.execute("ALTER TABLE datacron_affixes ADD COLUMN target_alignment TEXT")
            if "target_faction" not in existing_aff_cols:
                await db.execute("ALTER TABLE datacron_affixes ADD COLUMN target_faction TEXT")
            if "target_role" not in existing_aff_cols:
                await db.execute("ALTER TABLE datacron_affixes ADD COLUMN target_role TEXT")

            # Migration forum_thread_id dans players (SQLite)
            cursor_pl = await db.execute("PRAGMA table_info(players)")
            existing_pl_cols = {row["name"] for row in await cursor_pl.fetchall()}
            if "forum_thread_id" not in existing_pl_cols:
                await db.execute("ALTER TABLE players ADD COLUMN forum_thread_id TEXT")

            await db.commit()
        log.info("📁 Base de données SQLite initialisée : %s", DATABASE_PATH)
    
    # Initialisation des abréviations par défaut
    try:
        await seed_default_unit_aliases()
    except Exception as e:
        log.warning("Impossible d'initialiser les abréviations par défaut : %s", e)


@asynccontextmanager
async def get_db() -> AsyncIterator[Any]:
    """
    Gestionnaire de contexte asynchrone universel pour obtenir une connexion (PostgreSQL ou SQLite).

    Usage :
        async with get_db() as db:
            cursor = await db.execute("SELECT * FROM players WHERE discord_id = ?", (discord_id,))
            rows = await cursor.fetchall()
    """
    if is_postgres():
        pool = await get_pg_pool()
        async with pool.acquire() as conn:
            # Même sémantique que SQLite : tout le bloc est validé ou annulé
            wrapper = PGConnectionWrapper(conn)
            await wrapper.begin()
            try:
                yield wrapper
            except BaseException:
                await wrapper.finish(False)
                raise
            else:
                await wrapper.finish(True)
    else:
        async with aiosqlite.connect(DATABASE_PATH) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("PRAGMA foreign_keys = ON")
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise


async def save_gac_history_to_db(parsed_data: dict, ally_code: str):
    """
    Sauvegarde l'historique scrapé en base de données SQLite.
    Insère un round et ses matchs associés.
    """
    if not parsed_data.get("matches"):
        return
        
    async with get_db() as db:
        # 1. On détermine le Round, la Saison et l'adversaire (à partir du 1er match)
        first_match = parsed_data["matches"][0]
        season_id = "UNKNOWN"
        opponent_name = "UNKNOWN"
        round_number = 1
        
        # L'ally_code passé ici est le target_url (ex: https://swgoh.gg/p/266539582/gac-history/O1782248400000/1/)
        # On extrait les vraies valeurs
        real_ally_code = ally_code
        if "swgoh.gg/p/" in ally_code:
            parts = [p for p in ally_code.split("/") if p]
            try:
                # ex: ['https:', 'swgoh.gg', 'p', '266539582', 'gac-history', 'O1782248400000', '1']
                p_index = parts.index("p")
                real_ally_code = parts[p_index + 1]
                
                hist_index = parts.index("gac-history")
                season_id = parts[hist_index + 1]
                round_number = int(parts[hist_index + 2])
            except:
                pass
                
        # Vérification des doublons : on regarde si ce round exact a déjà été enregistré
        cursor = await db.execute(
            "SELECT id FROM gac_rounds WHERE player_code = ? AND season_id = ? AND round_number = ?",
            (real_ally_code, season_id, round_number)
        )
        existing = await cursor.fetchone()
        
        if existing:
            c_check = await db.execute("SELECT COUNT(*) FROM gac_matches WHERE round_id = ?", (existing["id"],))
            m_cnt = await c_check.fetchone()
            if m_cnt and m_cnt[0] > 0:
                log.info(f"⏭️ Historique déjà présent en BDD pour {real_ally_code} (Saison: {season_id}, Round: {round_number}). On ignore.")
                return
            else:
                log.info(f"🧹 Round existant mais vide (0 combats) pour {real_ally_code} -> Réinsertion propre...")
                await db.execute("DELETE FROM gac_rounds WHERE id = ?", (existing["id"],))
        
        # 2. Insertion du Round
        # On utilise le format détecté dans _parse_html (défaut '5v5')
        detected_format = parsed_data.get("format", "5v5")
        detected_league = parsed_data.get("league")
        
        cursor = await db.execute(
            """
            INSERT INTO gac_rounds (season_id, round_number, player_code, opponent_name, format, league)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (season_id, round_number, real_ally_code, opponent_name, detected_format, detected_league)
        )
        
        round_id = getattr(cursor, "lastrowid", None)
        if not round_id:
            # Fallback PostgreSQL : récupération directe de l'id inséré
            cursor_sel = await db.execute(
                "SELECT id FROM gac_rounds WHERE player_code = ? AND season_id = ? AND round_number = ? ORDER BY id DESC LIMIT 1",
                (real_ally_code, season_id, round_number)
            )
            row = await cursor_sel.fetchone()
            round_id = row["id"] if row else None
        
        # 3. Insertion des matchs associés
        for match in parsed_data["matches"]:
            attacker_json = json.dumps(match.get("attacker_team", []))
            defender_json = json.dumps(match.get("defender_team", []))
            
            await db.execute(
                """
                INSERT INTO gac_matches 
                (round_id, is_attack, attacker_team, defender_team, banners, outcome, format, zone)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (round_id, match["is_attack"], attacker_json, defender_json, 
                 match.get("banners", 0), match.get("outcome", "Unknown"), detected_format, match.get("zone", "unknown"))
            )
        
        log.info(f"✅ {len(parsed_data['matches'])} matchs sauvegardés en BDD pour {real_ally_code} (Round ID: {round_id})")

async def save_counters_to_db(season_id: str, format_type: str, def_leader_id: str, counters_data: list[dict]):
    """
    Sauvegarde les counters extraits de swgoh.gg en base de données.
    """
    async with get_db() as db:
        for counter in counters_data:
            def_members_json = json.dumps(counter.get("def_members_ids", []))
            atk_leader_id = counter.get("atk_leader_id", "")
            atk_members_json = json.dumps(counter.get("atk_members_ids", []))
            
            # Upsert
            await db.execute(
                """
                INSERT INTO gac_counters (
                    season_id, format, def_leader_id, def_members_ids,
                    atk_leader_id, atk_members_ids, seen, win_pct, avg_banners, last_updated
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
                ON CONFLICT(season_id, format, def_leader_id, def_members_ids, atk_leader_id, atk_members_ids)
                DO UPDATE SET
                    seen = excluded.seen,
                    win_pct = excluded.win_pct,
                    avg_banners = excluded.avg_banners,
                    last_updated = excluded.last_updated
                """,
                (
                    season_id, format_type, def_leader_id, def_members_json,
                    atk_leader_id, atk_members_json, counter.get("seen", 0),
                    counter.get("win_pct", 0.0), counter.get("avg_banners", 0.0)
                )
            )

async def get_player_feedback_teams(def_leader_id: str, format_type: str) -> list[dict]:
    """Équipes d'attaque jouées par les joueurs contre ce leader, avec leurs victoires."""
    async with get_db() as db:
        cursor = await db.execute(
            """
            SELECT atk_leader_id, atk_members_ids,
                   COUNT(*) as total,
                   SUM(CASE WHEN outcome = 'win' THEN 1 ELSE 0 END) as wins
            FROM counter_feedback
            WHERE def_leader_id = ? AND format = ?
            GROUP BY atk_leader_id, atk_members_ids
            """,
            (def_leader_id, format_type)
        )
        rows = await cursor.fetchall()
    return [
        {
            "atk_leader_id": r["atk_leader_id"],
            "atk_members_ids": json.loads(r["atk_members_ids"] or "[]"),
            "total": r["total"],
            "wins": r["wins"] or 0,
        }
        for r in rows
    ]

async def get_counters_from_db(def_leader_id: str, format_type: str) -> list[dict]:
    """
    Récupère tous les counters pour un leader défensif donné.
    Retourne les données aggrégées/les plus récentes.
    """
    async with get_db() as db:
        cursor = await db.execute(
            """
            SELECT season_id, def_members_ids, atk_leader_id, atk_members_ids, seen, win_pct, avg_banners
            FROM gac_counters
            WHERE def_leader_id = ? AND format = ?
            ORDER BY seen DESC
            """,
            (def_leader_id, format_type)
        )
        rows = await cursor.fetchall()
        
    results = []
    max_atk_members = 2 if format_type == "3v3" else 4  # leader + N members
    for row in rows:
        atk_members = json.loads(row["atk_members_ids"])
        # Filtrer strictement : un contre 5v5 ne doit pas apparaitre en 3v3 et vice-versa
        if len(atk_members) > max_atk_members:
            continue
        results.append({
            "season_id": row["season_id"],
            "def_leader_id": def_leader_id,
            "def_members_ids": json.loads(row["def_members_ids"]),
            "atk_leader_id": row["atk_leader_id"],
            "atk_members_ids": atk_members,
            "seen": row["seen"],
            "win_pct": row["win_pct"],
            "avg_banners": row["avg_banners"]
        })
    return results

async def record_counter_feedback(def_leader_id: str, def_members_ids: list[str], atk_leader_id: str, atk_members_ids: list[str], format_type: str, outcome: str, player_discord_id: str):
    async with get_db() as db:
        await db.execute(
            """
            INSERT INTO counter_feedback (
                def_leader_id, def_members_ids, format,
                atk_leader_id, atk_members_ids, outcome, player_discord_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                def_leader_id, json.dumps(sorted(def_members_ids)), format_type,
                atk_leader_id, json.dumps(sorted(atk_members_ids)), outcome, player_discord_id
            )
        )
        await db.commit()

async def get_counter_feedback_stats(atk_leader_id: str, def_leader_id: str, format_type: str) -> dict:
    async with get_db() as db:
        cursor = await db.execute(
            """
            SELECT 
                COUNT(*) as total,
                SUM(CASE WHEN outcome = 'win' THEN 1 ELSE 0 END) as wins
            FROM counter_feedback
            WHERE atk_leader_id = ? AND def_leader_id = ? AND format = ?
            """,
            (atk_leader_id, def_leader_id, format_type)
        )
        row = await cursor.fetchone()
        
    total = row["total"] if row else 0
    wins = row["wins"] if row else 0
    win_rate = (wins / total) if total > 0 else None
    
    return {
        "total": total,
        "wins": wins,
        "win_rate": win_rate
    }

async def add_used_units(discord_id: str, base_ids: list[str], used_type: str = "attack", zone: str = None, slot_index: int = None):
    """Enregistre une liste d'unités comme brûlées/utilisées pour le round en cours."""
    if not base_ids or not discord_id:
        return
    async with get_db() as db:
        for bid in base_ids:
            if not bid or bid in ["USED", "None", "EMPTY"]:
                continue
            await db.execute(
                """
                INSERT INTO active_round_units (discord_id, base_id, used_type, zone, slot_index)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(discord_id, base_id, used_type) DO UPDATE SET
                    used_type = excluded.used_type,
                    zone = excluded.zone,
                    slot_index = excluded.slot_index
                """,
                (discord_id, bid.upper(), used_type, zone, slot_index)
            )
        await db.commit()

async def get_used_units(discord_id: str) -> set[str]:
    """Retourne l'ensemble des base_ids des personnages brûlés/utilisés par le joueur (défense et attaques) dans le round actif."""
    if not discord_id:
        return set()
    async with get_db() as db:
        cursor = await db.execute(
            "SELECT base_id FROM active_round_units WHERE discord_id = ? AND used_type IN ('defense', 'attack')",
            (discord_id,)
        )
        rows = await cursor.fetchall()
    return {row["base_id"].upper() for row in rows}

async def get_attack_team_by_slot(discord_id: str) -> dict:
    """
    Retourne un dictionnaire {(zone, slot_index): [base_id, ...]} avec les unités
    utilisées en attaque pour chaque secteur (pour afficher la team victorieuse sur les CLEARED).
    """
    if not discord_id:
        return {}
    async with get_db() as db:
        cursor = await db.execute(
            """SELECT base_id, zone, slot_index
               FROM active_round_units
               WHERE discord_id = ? AND used_type = 'attack' AND zone IS NOT NULL AND slot_index IS NOT NULL
               ORDER BY zone, slot_index, id""",
            (discord_id,)
        )
        rows = await cursor.fetchall()
    result = {}
    for row in rows:
        key = (row["zone"], row["slot_index"])
        if key not in result:
            result[key] = []
        result[key].append(row["base_id"].upper())
    return result

async def clear_used_units(discord_id: str | None = None):
    """Réinitialise les unités brûlées et les états de secteurs pour un joueur ou pour tous les joueurs."""
    async with get_db() as db:
        if discord_id:
            await db.execute("DELETE FROM active_round_units WHERE discord_id = ?", (discord_id,))
            await db.execute("DELETE FROM active_sector_status WHERE discord_id = ?", (discord_id,))
        else:
            await db.execute("DELETE FROM active_round_units")
            await db.execute("DELETE FROM active_sector_status")
        await db.commit()
    log.info(f"Unités brûlées et secteurs réinitialisés ({'joueur ' + discord_id if discord_id else 'tous les joueurs'}).")

async def set_sector_status(discord_id: str, zone: str, slot_index: int, status: str, counter_offset: int | None = None):
    """Met à jour le statut d'un secteur (OPEN, CLEARED, FAILED) et optionnellement son offset de contre."""
    async with get_db() as db:
        if counter_offset is not None:
            await db.execute(
                """
                INSERT INTO active_sector_status (discord_id, zone, slot_index, status, counter_offset)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(discord_id, zone, slot_index) DO UPDATE SET
                    status = excluded.status,
                    counter_offset = excluded.counter_offset
                """,
                (discord_id, zone, slot_index, status, counter_offset)
            )
        else:
            await db.execute(
                """
                INSERT INTO active_sector_status (discord_id, zone, slot_index, status)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(discord_id, zone, slot_index) DO UPDATE SET
                    status = excluded.status
                """,
                (discord_id, zone, slot_index, status)
            )
        await db.commit()

async def cycle_sector_counter_offset(discord_id: str, zone: str, slot_index: int) -> int:
    """Incrémente l'offset du contre pour ce secteur (Option #1 -> Option #2...) et retourne la nouvelle valeur."""
    async with get_db() as db:
        cursor = await db.execute(
            "SELECT counter_offset FROM active_sector_status WHERE discord_id = ? AND zone = ? AND slot_index = ?",
            (discord_id, zone, slot_index)
        )
        row = await cursor.fetchone()
        current_offset = row["counter_offset"] if row else 0
        new_offset = (current_offset + 1) % 5
        
        await db.execute(
            """
            INSERT INTO active_sector_status (discord_id, zone, slot_index, status, counter_offset)
            VALUES (?, ?, ?, 'OPEN', ?)
            ON CONFLICT(discord_id, zone, slot_index) DO UPDATE SET
                counter_offset = excluded.counter_offset
            """,
            (discord_id, zone, slot_index, new_offset)
        )
        await db.commit()
    return new_offset

async def get_active_sector_statuses(discord_id: str) -> dict:
    """Retourne un dictionnaire {(zone, slot_index): {'status': status, 'counter_offset': offset}}."""
    if not discord_id:
        return {}
    async with get_db() as db:
        cursor = await db.execute(
            "SELECT zone, slot_index, status, counter_offset FROM active_sector_status WHERE discord_id = ?",
            (discord_id,)
        )
        rows = await cursor.fetchall()
    return {(row["zone"], row["slot_index"]): {"status": row["status"], "counter_offset": row["counter_offset"]} for row in rows}


async def save_user_defense_slot(discord_id: str, zone: str, slot_index: int, leader_id: str, members_ids: list[str]):
    """Remplace l'équipe posée sur un emplacement (zone + slot_index) spécifique."""
    async with get_db() as db:
        await db.execute(
            "DELETE FROM active_round_units WHERE discord_id = ? AND zone = ? AND slot_index = ? AND used_type = 'defense'",
            (discord_id, zone, slot_index)
        )
        all_units = [leader_id] + [m for m in members_ids if m]
        for bid in all_units:
            if not bid or bid in ["USED", "None", "EMPTY"]:
                continue
            await db.execute(
                """
                INSERT INTO active_round_units (discord_id, base_id, used_type, zone, slot_index)
                VALUES (?, ?, 'defense', ?, ?)
                ON CONFLICT(discord_id, base_id, used_type) DO UPDATE SET
                    used_type = 'defense',
                    zone = excluded.zone,
                    slot_index = excluded.slot_index
                """,
                (discord_id, bid.upper(), zone, slot_index)
            )
        await db.commit()


async def save_user_defense_zones(discord_id: str, zones_dict: dict, used_type: str = "defense"):

    """Enregistre l'ensemble des zones de défense (joueur ou ennemie) dans active_round_units."""
    async with get_db() as db:
        await db.execute(
            "DELETE FROM active_round_units WHERE discord_id = ? AND used_type = ?",
            (discord_id, used_type)
        )
        for zone, teams in zones_dict.items():
            for idx, team in enumerate(teams, 1):
                leader = team.get("leader_id")
                members = team.get("members_ids", [])
                all_units = [leader] + [m for m in members if m]
                for bid in all_units:
                    if not bid or bid in ["USED", "None", "EMPTY"]:
                        continue
                    await db.execute(
                        """
                        INSERT INTO active_round_units (discord_id, base_id, used_type, zone, slot_index)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(discord_id, base_id, used_type) DO UPDATE SET
                            used_type = excluded.used_type,
                            zone = excluded.zone,
                            slot_index = excluded.slot_index
                        """,
                        (discord_id, bid.upper(), used_type, zone, idx)
                    )
        await db.commit()

async def record_counter_feedback(def_leader_id: str, def_members_ids: list[str], atk_leader_id: str, atk_members_ids: list[str], format_type: str, outcome: str, player_discord_id: str):
    async with get_db() as db:
        await db.execute(
            """
            INSERT INTO counter_feedback (
                def_leader_id, def_members_ids, format,
                atk_leader_id, atk_members_ids, outcome, player_discord_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                def_leader_id, json.dumps(sorted(def_members_ids)), format_type,
                atk_leader_id, json.dumps(sorted(atk_members_ids)), outcome, player_discord_id
            )
        )
        await db.commit()

async def get_counter_feedback_stats(atk_leader_id: str, def_leader_id: str, format_type: str) -> dict:
    async with get_db() as db:
        cursor = await db.execute(
            """
            SELECT 
                COUNT(*) as total,
                SUM(CASE WHEN outcome = 'win' THEN 1 ELSE 0 END) as wins
            FROM counter_feedback
            WHERE atk_leader_id = ? AND def_leader_id = ? AND format = ?
            """,
            (atk_leader_id, def_leader_id, format_type)
        )
        row = await cursor.fetchone()
        
    total = row["total"] if row else 0
    wins = row["wins"] if row else 0
    win_rate = (wins / total) if total > 0 else None
    
    return {
        "total": total,
        "wins": wins,
        "win_rate": win_rate
    }

async def add_used_units(discord_id: str, base_ids: list[str], used_type: str = "attack", zone: str = None, slot_index: int = None):
    """Enregistre une liste d'unités comme brûlées/utilisées pour le round en cours."""
    if not base_ids or not discord_id:
        return
    async with get_db() as db:
        for bid in base_ids:
            if not bid or bid in ["USED", "None", "EMPTY"]:
                continue
            await db.execute(
                """
                INSERT INTO active_round_units (discord_id, base_id, used_type, zone, slot_index)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(discord_id, base_id, used_type) DO UPDATE SET
                    used_type = excluded.used_type,
                    zone = excluded.zone,
                    slot_index = excluded.slot_index
                """,
                (discord_id, bid.upper(), used_type, zone, slot_index)
            )
        await db.commit()


async def set_sector_status(discord_id: str, zone: str, slot_index: int, status: str, counter_offset: int | None = None):
    """Met à jour le statut d'un secteur (OPEN, CLEARED, FAILED) et optionnellement son offset de contre."""
    async with get_db() as db:
        if counter_offset is not None:
            await db.execute(
                """
                INSERT INTO active_sector_status (discord_id, zone, slot_index, status, counter_offset)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(discord_id, zone, slot_index) DO UPDATE SET
                    status = excluded.status,
                    counter_offset = excluded.counter_offset
                """,
                (discord_id, zone, slot_index, status, counter_offset)
            )
        else:
            await db.execute(
                """
                INSERT INTO active_sector_status (discord_id, zone, slot_index, status)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(discord_id, zone, slot_index) DO UPDATE SET
                    status = excluded.status
                """,
                (discord_id, zone, slot_index, status)
            )
        await db.commit()

async def cycle_sector_counter_offset(discord_id: str, zone: str, slot_index: int) -> int:
    """Incrémente l'offset du contre pour ce secteur (Option #1 -> Option #2...) et retourne la nouvelle valeur."""
    async with get_db() as db:
        cursor = await db.execute(
            "SELECT counter_offset FROM active_sector_status WHERE discord_id = ? AND zone = ? AND slot_index = ?",
            (discord_id, zone, slot_index)
        )
        row = await cursor.fetchone()
        current_offset = row["counter_offset"] if row else 0
        new_offset = (current_offset + 1) % 5
        
        await db.execute(
            """
            INSERT INTO active_sector_status (discord_id, zone, slot_index, status, counter_offset)
            VALUES (?, ?, ?, 'OPEN', ?)
            ON CONFLICT(discord_id, zone, slot_index) DO UPDATE SET
                counter_offset = excluded.counter_offset
            """,
            (discord_id, zone, slot_index, new_offset)
        )
        await db.commit()
    return new_offset

async def get_active_sector_statuses(discord_id: str) -> dict:
    """Retourne un dictionnaire {(zone, slot_index): {'status': status, 'counter_offset': offset}}."""
    if not discord_id:
        return {}
    async with get_db() as db:
        cursor = await db.execute(
            "SELECT zone, slot_index, status, counter_offset FROM active_sector_status WHERE discord_id = ?",
            (discord_id,)
        )
        rows = await cursor.fetchall()
    return {(row["zone"], row["slot_index"]): {"status": row["status"], "counter_offset": row["counter_offset"]} for row in rows}


async def save_user_defense_slot(discord_id: str, zone: str, slot_index: int, leader_id: str, members_ids: list[str], used_type: str = "defense"):
    """Remplace l'équipe posée sur un emplacement (zone + slot_index) spécifique (defense ou enemy_defense)."""
    async with get_db() as db:
        await db.execute(
            "DELETE FROM active_round_units WHERE discord_id = ? AND zone = ? AND slot_index = ? AND used_type = ?",
            (discord_id, zone, slot_index, used_type)
        )
        all_units = [leader_id] + [m for m in members_ids if m]
        for bid in all_units:
            if not bid or bid in ["USED", "None", "EMPTY"]:
                continue
            await db.execute(
                """
                INSERT INTO active_round_units (discord_id, base_id, used_type, zone, slot_index)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(discord_id, base_id, used_type) DO UPDATE SET
                    used_type = excluded.used_type,
                    zone = excluded.zone,
                    slot_index = excluded.slot_index
                """,
                (discord_id, bid.upper(), used_type, zone, slot_index)
            )
        await db.commit()


async def save_user_defense_zones(discord_id: str, zones_dict: dict, used_type: str = "defense"):

    """Enregistre l'ensemble des zones de défense (joueur ou ennemie) dans active_round_units."""
    async with get_db() as db:
        await db.execute(
            "DELETE FROM active_round_units WHERE discord_id = ? AND used_type = ?",
            (discord_id, used_type)
        )
        for zone, teams in zones_dict.items():
            for idx, team in enumerate(teams, 1):
                leader = team.get("leader_id")
                members = team.get("members_ids", [])
                all_units = [leader] + [m for m in members if m]
                for bid in all_units:
                    if not bid or bid in ["USED", "None", "EMPTY"]:
                        continue
                    await db.execute(
                        """
                        INSERT INTO active_round_units (discord_id, base_id, used_type, zone, slot_index)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(discord_id, base_id, used_type) DO UPDATE SET
                            used_type = excluded.used_type,
                            zone = excluded.zone,
                            slot_index = excluded.slot_index
                        """,
                        (discord_id, bid.upper(), used_type, zone, idx)
                    )
        await db.commit()

KNOWN_LEADERS = {
    "GRIEVOUS", "JEDIKNIGHTREVAN", "DARTHTRAYA", "BOSSK", "VEERS", "COMMANDERLUKESKYWALKER",
    "GRANDINQUISITOR", "EMPERORPALPATINE", "SUPREMELEADERKYLOREN", "SITHPALPATINE", "JEDIMASTERKENOBI",
    "GLREY", "LORDVADER", "JEDIMASTERLUKE", "JABBATHEHUTT", "IDENVERSIOEMPIRE", "HEROAMIRAL",
    "GEONOSIANBROODALPHA", "MOTHERTALZIN", "NIGHTSISTERMOTHER", "NUTEGUNRAY", "QIRA", "CARTHONASI",
    "FINN", "PADMEAMIDALA", "GARSAXON", "MANDALORIAN", "GREEFCARGA", "JANGOFETT", "MARAJADE", "MONMOTHMA", "SECONDSISTER"
}

async def load_user_defense_zones(discord_id: str, used_type: str = "defense") -> dict:
    """Reconstruit le dictionnaire de zones (North, South, Back, Fleet) depuis active_round_units."""
    zones = {"North": [], "South": [], "Back": [], "Fleet": []}
    async with get_db() as db:
        cursor = await db.execute(
            """
            SELECT zone, slot_index, base_id
            FROM active_round_units
            WHERE discord_id = ? AND used_type = ?
            ORDER BY zone, slot_index, id ASC
            """,
            (discord_id, used_type)
        )
        rows = await cursor.fetchall()
        
    slots_map = {}
    for r in rows:
        key = (r["zone"], r["slot_index"])
        if key not in slots_map:
            slots_map[key] = []
        slots_map[key].append(r["base_id"])
        
    for (z, s_idx), units in slots_map.items():
        if z in zones:
            if z == "Fleet":
                # Auto-correction Flotte : Le Vaisseau Amiral (CAPITAL) doit TOUJOURS être le Leader en position 0 (haut gauche)
                for idx, u in enumerate(units):
                    if "CAPITAL" in u.upper():
                        capital_ship = units.pop(idx)
                        units.insert(0, capital_ship)
                        break

            leader = units[0] if units else None
            members = units[1:] if len(units) > 1 else []
            zones[z].append({
                "leader_id": leader,
                "members_ids": members,
                "slot_index": s_idx
            })
    return zones


async def load_manual_enemy_slots(discord_id: str) -> dict:
    """Charge UNIQUEMENT les slots de défense adverse modifiés manuellement via /gac-edit-slot.
    Ces slots ont used_type='enemy_defense_manual' et ne doivent pas être confondus avec
    les zones enemy_defense auto-sauvegardées lors d'un scout précédent."""
    return await load_user_defense_zones(discord_id, used_type="enemy_defense_manual")




async def save_active_gac_session(discord_id: str, enemy_code: str, enemy_name: str, my_name: str, league: str, fmt: str, enemy_roster_index: dict = None):
    """Enregistre en mémoire active le profil et les reliques de l'adversaire pour les conserver lors des réactualisations d'image."""
    if not discord_id:
        return
    roster_json = json.dumps(enemy_roster_index) if enemy_roster_index else "{}"
    async with get_db() as db:
        await db.execute(
            """
            INSERT INTO active_gac_session (discord_id, enemy_code, enemy_name, my_name, league, format, enemy_roster_json, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))
            ON CONFLICT(discord_id) DO UPDATE SET
                enemy_code = excluded.enemy_code,
                enemy_name = excluded.enemy_name,
                my_name = excluded.my_name,
                league = excluded.league,
                format = excluded.format,
                enemy_roster_json = excluded.enemy_roster_json,
                updated_at = datetime('now')
            """,
            (discord_id, enemy_code, enemy_name, my_name, league, fmt, roster_json)
        )
        await db.commit()


async def load_active_gac_session(discord_id: str) -> dict:
    """Charge la session GAC active (nom, code, ligue, format et roster reliques de l'adversaire)."""
    if not discord_id:
        return {}
    async with get_db() as db:
        cursor = await db.execute(
            "SELECT enemy_code, enemy_name, my_name, league, format, enemy_roster_json FROM active_gac_session WHERE discord_id = ?",
            (discord_id,)
        )
        row = await cursor.fetchone()
        if not row:
            return {}
        try:
            enemy_roster = json.loads(row["enemy_roster_json"]) if row["enemy_roster_json"] else {}
        except Exception:
            enemy_roster = {}
        return {
            "enemy_code": row["enemy_code"],
            "enemy_name": row["enemy_name"],
            "my_name": row["my_name"],
            "league": row["league"],
            "format": row["format"],
            "enemy_roster_index": enemy_roster,
        }


async def save_gac_valid_omicrons(omicrons_list: list[dict]) -> int:
    """Sauvegarde ou met à jour la liste des Omicrons spécifiques à la GAC."""
    if not omicrons_list:
        return 0
    saved = 0
    async with get_db() as db:
        for item in omicrons_list:
            base_id = item.get("base_id", "").strip().upper()
            ability_name = item.get("ability_name", "").strip()
            skill_id = item.get("skill_id", "")
            icon_url = item.get("icon_url", "")
            if not base_id or not ability_name:
                continue

            await db.execute(
                """
                INSERT INTO gac_valid_omicrons (base_id, ability_name, skill_id, icon_url, updated_at)
                VALUES (?, ?, ?, ?, datetime('now'))
                ON CONFLICT(base_id, ability_name) DO UPDATE SET
                    skill_id = COALESCE(excluded.skill_id, gac_valid_omicrons.skill_id),
                    icon_url = COALESCE(excluded.icon_url, gac_valid_omicrons.icon_url),
                    updated_at = datetime('now')
                """,
                (base_id, ability_name, skill_id, icon_url)
            )
            saved += 1
        await db.commit()
    return saved


async def get_gac_valid_omicrons() -> dict[str, list[dict]]:
    """
    Retourne la liste des Omicrons valides pour la GAC sous forme de dictionnaire :
    {
        "WAMPA": [{"ability_name": "Cornered Beast", "skill_id": "...", "icon_url": "..."}],
        ...
    }
    """
    result: dict[str, list[dict]] = {}
    async with get_db() as db:
        cursor = await db.execute("SELECT base_id, ability_name, skill_id, icon_url FROM gac_valid_omicrons")
        rows = await cursor.fetchall()
        for row in rows:
            bid = row["base_id"].upper()
            if bid not in result:
                result[bid] = []
            result[bid].append({
                "ability_name": row["ability_name"],
                "skill_id": row["skill_id"],
                "icon_url": row["icon_url"],
            })
    return result


async def save_datacron_data(sets_list: list[dict]) -> int:
    """Sauvegarde ou met à jour les sets, templates et affixes de Datacrons."""
    if not sets_list:
        return 0
    total_templates = 0
    async with get_db() as db:
        for s in sets_list:
            set_id = s.get("set_id")
            if not set_id:
                continue
            name = s.get("name", f"Set {set_id}")
            is_active = bool(s.get("is_active"))
            exp_date = s.get("expiration_date")
            icon_url = s.get("icon_url", "")

            await db.execute(
                """
                INSERT INTO datacron_sets (set_id, name, is_active, expiration_date, icon_url, updated_at)
                VALUES (?, ?, ?, ?, ?, datetime('now'))
                ON CONFLICT(set_id) DO UPDATE SET
                    name = excluded.name,
                    is_active = excluded.is_active,
                    expiration_date = excluded.expiration_date,
                    icon_url = excluded.icon_url,
                    updated_at = datetime('now')
                """,
                (set_id, name, is_active, exp_date, icon_url)
            )

            # Templates / Variantes
            for tpl in s.get("templates", []):
                t_id = tpl.get("template_id")
                if not t_id:
                    continue
                is_foc = bool(tpl.get("is_focused"))
                target_char_id = tpl.get("target_character_id")
                target_char_name = tpl.get("target_character_name")
                target_char_icon = tpl.get("target_character_icon")
                max_tiers = tpl.get("max_tiers", 3)
                tpl_icon = tpl.get("icon_url") or icon_url
                tiers_json = json.dumps(tpl.get("tiers", []), ensure_ascii=False)

                await db.execute(
                    """
                    INSERT INTO datacron_templates (
                        template_id, set_id, title, is_focused, target_character_id,
                        target_character_name, target_character_icon, max_tiers, icon_url, tiers_data, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
                    ON CONFLICT(template_id) DO UPDATE SET
                        title = excluded.title,
                        is_focused = excluded.is_focused,
                        target_character_id = excluded.target_character_id,
                        target_character_name = excluded.target_character_name,
                        target_character_icon = excluded.target_character_icon,
                        max_tiers = excluded.max_tiers,
                        icon_url = excluded.icon_url,
                        tiers_data = excluded.tiers_data,
                        updated_at = datetime('now')
                    """,
                    (t_id, set_id, tpl.get("title") or t_id, is_foc, target_char_id, target_char_name, target_char_icon, max_tiers, tpl_icon, tiers_json)
                )

                # Nettoyage et insertion des affixes détaillés
                await db.execute("DELETE FROM datacron_affixes WHERE template_id = ?", (t_id,))
                for aff in tpl.get("tiers", []):
                    await db.execute(
                        """
                        INSERT INTO datacron_affixes (
                            template_id, tier, scope, scope_name, target_unit_id,
                            target_alignment, target_faction, target_role,
                            stat_type, stat_value, ability_id, description, icon_url
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            t_id,
                            aff.get("tier", 1),
                            aff.get("scope", 1),
                            aff.get("scope_name"),
                            aff.get("target_unit_id"),
                            aff.get("target_alignment"),
                            aff.get("target_faction"),
                            aff.get("target_role"),
                            aff.get("stat_type"),
                            aff.get("stat_value", 0.0),
                            aff.get("ability_id"),
                            aff.get("description"),
                            aff.get("icon_url")
                        )
                    )
                total_templates += 1

        await db.commit()
    return total_templates


async def get_active_datacron_sets() -> list[dict]:
    """Retourne la liste des sets de Datacrons actifs avec leurs templates."""
    sets = []
    async with get_db() as db:
        cursor = await db.execute("SELECT * FROM datacron_sets WHERE is_active = TRUE ORDER BY set_id DESC")
        rows = await cursor.fetchall()
        for r in rows:
            s_dict = dict(r)
            c_tpl = await db.execute("SELECT * FROM datacron_templates WHERE set_id = ?", (r["set_id"],))
            tpl_rows = await c_tpl.fetchall()
            s_dict["templates"] = [dict(t) for t in tpl_rows]
            sets.append(s_dict)
    return sets


async def get_datacron_template(template_id: str) -> dict | None:
    """Retourne les informations complètes d'un template de Datacron."""
    if not template_id:
        return None
    async with get_db() as db:
        cursor = await db.execute("SELECT * FROM datacron_templates WHERE template_id = ?", (template_id,))
        row = await cursor.fetchone()
        if not row:
            return None
        res = dict(row)
        if res.get("tiers_data"):
            try:
                res["tiers"] = json.loads(res["tiers_data"])
            except Exception:
                res["tiers"] = []
        return res


async def get_datacrons_for_character(base_id: str) -> list[dict]:
    """Trouve les Datacrons (actifs) qui ciblent spécifiquement un personnage donné (L9 ou focused)."""
    if not base_id:
        return []
    bid = base_id.strip().upper()
    results = []
    async with get_db() as db:
        cursor = await db.execute(
            """
            SELECT dt.template_id, dt.set_id, dt.is_focused, dt.max_tiers, dt.icon_url, da.tier, da.description, da.scope_name
            FROM datacron_affixes da
            JOIN datacron_templates dt ON da.template_id = dt.template_id
            JOIN datacron_sets ds ON dt.set_id = ds.set_id
            WHERE ds.is_active = TRUE AND UPPER(da.target_unit_id) = ?
            ORDER BY da.tier DESC
            """,
            (bid,)
        )
        rows = await cursor.fetchall()
        for r in rows:
            results.append(dict(r))
    return results


async def get_character_metadata(base_id: str) -> dict | None:
    """Récupère les métadonnées enrichies d'un personnage (alignement, rôle, factions, GL, Leader)."""
    if not base_id:
        return None
    async with get_db() as db:
        cursor = await db.execute(
            "SELECT base_id, name, alignment, role, factions, is_galactic_legend, is_leader FROM game_characters WHERE UPPER(base_id) = ?",
            (base_id.strip().upper(),)
        )
        row = await cursor.fetchone()
        if not row:
            return None
        res = dict(row)
        try:
            res["factions"] = json.loads(res.get("factions") or "[]")
        except Exception:
            res["factions"] = []
        return res


# ─── GESTION DES ABRÉVIATIONS / ALIASES D'UNITÉS ──────────────────────────────

DEFAULT_UNIT_ALIASES: dict[str, str] = {
    # Légendes Galactiques (GL)
    "SLKR": "SUPREMELEADERKYLOREN",
    "JMK": "JEDIMASTERKENOBI",
    "JML": "JEDIMASTERLUKE",
    "SEE": "SITHPALPATINE",
    "LV": "LORDVADER",
    "REY": "GLREY",
    "JABBA": "JABBATHEHUTT",
    "LEIA": "LEIAORGANA",
    "GLAT": "GLAHSOKATANO",
    
    # Leaders & Personnages Majeurs
    "CLS": "COMMANDERLUKESKYWALKER",
    "GAS": "GENERALSKYWALKER",
    "DR": "DARTHREVAN",
    "JKR": "JEDIKNIGHTREVAN",
    "JKL": "JEDIKNIGHTLUKE",
    "MALAK": "DARTHMALAK",
    "BANE": "DARTHBANE",
    "MALICOS": "TARONMALICOS",
    "REVA": "THIRDSISTER",
    "3S": "THIRDSISTER",
    "GI": "GRANDINQUISITOR",
    "BKM": "BOKATANMANDALOR",
    "DTMG": "DARKTROOPERMOFFGIDEON",
    "SK": "STARKILLER",
    "CAT": "COMMANDERAHSOKA",
    "ATF": "FULCRUMAHSOKA",
    "FULCRUM": "FULCRUMAHSOKA",
    "SNIPS": "AHSOKATANO",
    "MAUL": "MAULS7",
    "EP": "EMPERORPALPATINE",
    "PALP": "EMPERORPALPATINE",
    "DV": "VADER",
    "VADER": "VADER",
    "GBA": "GEONOSIANBROODALPHA",
    "KRU": "KYLORENUNMASKED",
    "OGKYLO": "KYLOREN",
    "PADME": "PADMEAMIDALA",
    "GG": "GRIEVOUS",
    "WAT": "WATTAMBOR",
    "JTR": "REYJEDITRAINING",
    "RJT": "REYJEDITRAINING",
    "SCAV": "REYSCAVENGER",
    "SCAVREY": "REYSCAVENGER",
    "ZORII": "ZORIIBLISS",
    "BAM": "MANDALORIANBESKAR",
    "MANDO": "THEMANDALORIAN",
    "BOSSK": "BOSSK",
    "QIRA": "QIRA",
    "DASH": "DASHRENDAR",
    "MARA": "MARAJADE",
    "C3PO": "C3PO",
    "R2": "R2D2_LEGENDARY",
    "CHEWIE": "CHEWBACCALEGENDARY",
    "HERA": "HERASYNDULLAS3",
    "CREX": "CAPTAINREX",
    "FENNEC": "FENNECSHAND",
    "GIDEON": "MOFFGIDEONS1",
    "PIETT": "ADMIRALPIETT",
    "VEERS": "GENERALVEERS",
    "STAP": "STAP",
    "SAVAGE": "SAVAGEOPRESS",
    "TRAYA": "DARTHTRAYA",
    "SION": "DARTHSION",
    "NIHILUS": "DARTHNIHILUS",
    "TALZIN": "MOTHERTALZIN",
    "MERRIN": "MERRIN",
    "DROGAN": "CAPTAINDROGAN",
    "KELLERAN": "KELLERANBEQ",
    "WAMPA": "WAMPA",
    
    # Flottes & Vaisseaux Amiraux
    "EXEC": "CAPITALEXECUTOR",
    "EXECUTOR": "CAPITALEXECUTOR",
    "PROF": "CAPITALPROFUNDITY",
    "PROFUNDITY": "CAPITALPROFUNDITY",
    "LEVI": "CAPITALLEVIATHAN",
    "LEVIATHAN": "CAPITALLEVIATHAN",
    "NEGO": "CAPITALNEGOTIATOR",
    "NEGOTIATOR": "CAPITALNEGOTIATOR",
    "MALEV": "CAPITALMALEVOLENCE",
    "MALEVOLENCE": "CAPITALMALEVOLENCE",
    "RADDUS": "CAPITALRADDUS",
    "FINALIZER": "CAPITALFINALIZER",
    "CHIMAERA": "CAPITALCHIMAERA",
    "EXECU": "CAPITALSTARDESTROYER",
    "HOMEONE": "CAPITALMONCALAMARICRUISER",
    "ENDURANCE": "CAPITALJEDICRUISER",
    "FURY": "CAPITALFURY",
}


async def add_unit_alias(alias: str, base_id: str) -> None:
    """Ajoute ou met à jour une abréviation pour un personnage ou vaisseau."""
    if not alias or not base_id:
        return
    clean_alias = alias.strip().upper()
    clean_bid = base_id.strip().upper()
    async with get_db() as db:
        await db.execute(
            """
            INSERT INTO unit_aliases (alias, base_id)
            VALUES (?, ?)
            ON CONFLICT(alias) DO UPDATE SET base_id = excluded.base_id
            """,
            (clean_alias, clean_bid)
        )


async def remove_unit_alias(alias: str) -> bool:
    """Supprime une abréviation."""
    if not alias:
        return False
    clean_alias = alias.strip().upper()
    async with get_db() as db:
        await db.execute("DELETE FROM unit_aliases WHERE UPPER(alias) = ?", (clean_alias,))
        return True


async def get_all_unit_aliases() -> list[dict]:
    """Retourne la liste de toutes les abréviations enregistrées."""
    async with get_db() as db:
        cursor = await db.execute(
            """
            SELECT a.alias, a.base_id, c.name, c.type
            FROM unit_aliases a
            LEFT JOIN game_characters c ON a.base_id = c.base_id
            ORDER BY a.alias ASC
            """
        )
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]


async def seed_default_unit_aliases() -> None:
    """Initialise les abréviations par défaut si elles ne sont pas déjà en base."""
    async with get_db() as db:
        for al, bid in DEFAULT_UNIT_ALIASES.items():
            await db.execute(
                """
                INSERT INTO unit_aliases (alias, base_id)
                VALUES (?, ?)
                ON CONFLICT(alias) DO UPDATE SET base_id = excluded.base_id
                """,
                (al.upper(), bid.upper())
            )



# --- FLEET TIER LIST ---

async def save_fleet_tier_list(entries: list[dict]) -> int:
    """Sauvegarde les entrees de la tier list fleet en base."""
    saved = 0
    async with get_db() as db:
        for e in entries:
            members_json = json.dumps(e.get("members_ids", []))
            await db.execute(
                """
                INSERT INTO fleet_tier_list (
                    tier, rank, side, league, season, format,
                    capital_ship, members_ids,
                    elo, win_pct, hold_pct, battles, builds_count,
                    last_updated
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
                ON CONFLICT(side, league, season, capital_ship, members_ids)
                DO UPDATE SET
                    tier         = excluded.tier,
                    rank         = excluded.rank,
                    elo          = excluded.elo,
                    win_pct      = excluded.win_pct,
                    hold_pct     = excluded.hold_pct,
                    battles      = excluded.battles,
                    builds_count = excluded.builds_count,
                    last_updated = excluded.last_updated
                """,
                (
                    e.get("tier", ""),
                    e.get("rank", 0),
                    e.get("side", "offense"),
                    e.get("league", "kyber"),
                    e.get("season", "current"),
                    e.get("format", "5v5"),
                    e.get("capital_ship", ""),
                    members_json,
                    e.get("elo"),
                    e.get("win_pct"),
                    e.get("hold_pct"),
                    e.get("battles"),
                    e.get("builds_count"),
                )
            )
            saved += 1
    return saved


async def get_fleet_tier_list(
    side: str = "offense",
    league: str = "kyber",
    season: str = "current",
    format_type: str = "5v5",
    limit: int = 30,
) -> list[dict]:
    """Recupere la tier list fleet pour un cote/ligue/saison donnes."""
    async with get_db() as db:
        cursor = await db.execute(
            """
            SELECT tier, rank, side, league, season, format,
                   capital_ship, members_ids,
                   elo, win_pct, hold_pct, battles, builds_count, last_updated
            FROM fleet_tier_list
            WHERE side = ? AND league = ? AND season = ? AND format = ?
            ORDER BY rank ASC
            LIMIT ?
            """,
            (side, league, season, format_type, limit),
        )
        rows = await cursor.fetchall()

    results = []
    for row in rows:
        results.append({
            "tier":         row["tier"],
            "rank":         row["rank"],
            "side":         row["side"],
            "league":       row["league"],
            "season":       row["season"],
            "format":       row["format"],
            "capital_ship": row["capital_ship"],
            "members_ids":  json.loads(row["members_ids"] or "[]"),
            "elo":          row["elo"],
            "win_pct":      row["win_pct"],
            "hold_pct":     row["hold_pct"],
            "battles":      row["battles"],
            "builds_count": row["builds_count"],
            "last_updated": row["last_updated"],
        })
    return results


# --- SHIP COUNTERS ---

async def save_ship_counters(season_id: str, def_capital: str, counters_data: list[dict]) -> int:
    """Sauvegarde les ship counters pour un vaisseau mere defensif."""
    saved = 0
    async with get_db() as db:
        for c in counters_data:
            def_members_json = json.dumps(c.get("def_members_ids", []))
            atk_members_json = json.dumps(c.get("atk_members_ids", []))
            await db.execute(
                """
                INSERT INTO ship_counters (
                    season_id, def_capital, def_members_ids,
                    atk_capital, atk_members_ids,
                    seen, win_pct, avg_banners, last_updated
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
                ON CONFLICT(season_id, def_capital, def_members_ids, atk_capital, atk_members_ids)
                DO UPDATE SET
                    seen         = excluded.seen,
                    win_pct      = excluded.win_pct,
                    avg_banners  = excluded.avg_banners,
                    last_updated = excluded.last_updated
                """,
                (
                    season_id,
                    def_capital,
                    def_members_json,
                    c.get("atk_capital", ""),
                    atk_members_json,
                    c.get("seen", 0),
                    c.get("win_pct", 0.0),
                    c.get("avg_banners", 0.0),
                )
            )
            saved += 1
    return saved


async def get_scraped_fleet_usage(capital: str, side: str = "attack") -> tuple[list[str], list[str]]:
    """
    Vaisseaux les plus joués avec ce vaisseau amiral dans les flottes scrapées.
    side = "attack" (amiral attaquant) ou "defense" (amiral en défense).
    Retourne (classement pour les 3 titulaires, classement pour les renforts).
    """
    capital_col, members_col = (
        ("def_capital", "def_members_ids") if side == "defense" else ("atk_capital", "atk_members_ids")
    )
    async with get_db() as db:
        cursor = await db.execute(
            f"SELECT {members_col} as members, seen FROM ship_counters WHERE UPPER({capital_col}) = UPPER(?)",
            (capital,),
        )
        rows = await cursor.fetchall()

    front: dict[str, int] = {}
    overall: dict[str, int] = {}
    for row in rows:
        try:
            members = json.loads(row["members"] or "[]")
        except ValueError:
            continue
        weight = row["seen"] or 1
        for position, ship in enumerate(members):
            ship = ship.upper()
            overall[ship] = overall.get(ship, 0) + weight
            if position < 3:
                front[ship] = front.get(ship, 0) + weight
    return (
        sorted(front, key=front.get, reverse=True),
        sorted(overall, key=overall.get, reverse=True),
    )


async def get_ship_counters(def_capital: str, season_id: str = "current") -> list[dict]:
    """Recupere les ship counters pour un capital ship defensif donne."""
    async with get_db() as db:
        cursor = await db.execute(
            """
            SELECT season_id, def_capital, def_members_ids,
                   atk_capital, atk_members_ids,
                   seen, win_pct, avg_banners, last_updated
            FROM ship_counters
            WHERE UPPER(def_capital) = UPPER(?)
            ORDER BY win_pct DESC, seen DESC
            LIMIT 150
            """,
            (def_capital,),
        )
        rows = await cursor.fetchall()

    results = []
    for row in rows:
        results.append({
            "season_id":       row["season_id"],
            "def_capital":     row["def_capital"],
            "def_members_ids": json.loads(row["def_members_ids"] or "[]"),
            "atk_capital":     row["atk_capital"],
            "atk_members_ids": json.loads(row["atk_members_ids"] or "[]"),
            "seen":            row["seen"],
            "win_pct":         row["win_pct"],
            "avg_banners":     row["avg_banners"],
            "last_updated":    row["last_updated"],
        })
    return results


async def get_known_def_capitals() -> list[str]:
    """Retourne la liste des capital ships defensifs deja scrapes."""
    async with get_db() as db:
        cursor = await db.execute(
            "SELECT DISTINCT def_capital FROM ship_counters ORDER BY def_capital"
        )
        rows = await cursor.fetchall()
    return [r["def_capital"] for r in rows]


# ─── GAC LOCKED ROSTERS & BRACKETS ──────────────────────────────────────────

async def save_locked_roster(ally_code: str, player_name: str, season_id: str, event_id: str, profile_dict: dict) -> bool:
    """Sauvegarde le snapshot verrouille du profil d'un joueur."""
    clean = str(ally_code).replace("-", "").strip()
    roster_json = json.dumps(profile_dict.get("rosterUnit", []))
    datacrons_json = json.dumps(profile_dict.get("datacron", []))
    
    async with get_db() as db:
        await db.execute(
            """
            INSERT INTO gac_locked_rosters (
                ally_code, player_name, season_id, event_id,
                roster_json, datacrons_json, locked_at
            ) VALUES (?, ?, ?, ?, ?, ?, datetime('now'))
            ON CONFLICT(ally_code, season_id, event_id)
            DO UPDATE SET
                player_name    = excluded.player_name,
                roster_json    = excluded.roster_json,
                datacrons_json = excluded.datacrons_json,
                locked_at      = excluded.locked_at
            """,
            (clean, player_name, season_id, event_id, roster_json, datacrons_json)
        )
    return True


async def get_locked_roster(ally_code: str, season_id: str = None) -> dict | None:
    """Recupere le snapshot verrouille d'un joueur (reconstruit le profil pour scouting)."""
    clean = str(ally_code).replace("-", "").strip()
    async with get_db() as db:
        if season_id:
            cursor = await db.execute(
                """
                SELECT ally_code, player_name, season_id, event_id, roster_json, datacrons_json, locked_at
                FROM gac_locked_rosters
                WHERE ally_code = ? AND season_id = ?
                ORDER BY id DESC LIMIT 1
                """,
                (clean, season_id)
            )
        else:
            cursor = await db.execute(
                """
                SELECT ally_code, player_name, season_id, event_id, roster_json, datacrons_json, locked_at
                FROM gac_locked_rosters
                WHERE ally_code = ?
                ORDER BY id DESC LIMIT 1
                """,
                (clean,)
            )
        row = await cursor.fetchone()

    if not row:
        return None

    return {
        "name": row["player_name"],
        "allyCode": row["ally_code"],
        "rosterUnit": json.loads(row["roster_json"] or "[]"),
        "datacron": json.loads(row["datacrons_json"] or "[]"),
        "is_locked_snapshot": True,
        "locked_at": row["locked_at"],
        "season_id": row["season_id"],
    }


async def save_bracket_opponents(owner_code: str, season_id: str, round_num: int, opponents: list[dict]) -> int:
    """Sauvegarde la liste des adversaires d'une poule de GAC."""
    clean_owner = str(owner_code).replace("-", "").strip()
    saved = 0
    async with get_db() as db:
        for opp in opponents:
            opp_code = str(opp.get("ally_code", "")).replace("-", "").strip()
            if not opp_code:
                continue
            await db.execute(
                """
                INSERT INTO gac_brackets (owner_code, season_id, round_number, opponent_code, opponent_name, created_at)
                VALUES (?, ?, ?, ?, ?, datetime('now'))
                ON CONFLICT(owner_code, season_id, round_number, opponent_code)
                DO UPDATE SET opponent_name = excluded.opponent_name
                """,
                (clean_owner, season_id, round_num, opp_code, opp.get("name", ""))
            )
            saved += 1
    return saved


async def get_bracket_opponents(owner_code: str, season_id: str = None) -> list[dict]:
    """Recupere les adversaires de la poule GAC d'un joueur."""
    clean_owner = str(owner_code).replace("-", "").strip()
    async with get_db() as db:
        if season_id:
            cursor = await db.execute(
                """
                SELECT opponent_code, opponent_name, season_id, round_number, created_at
                FROM gac_brackets
                WHERE owner_code = ? AND season_id = ?
                ORDER BY id ASC
                """,
                (clean_owner, season_id)
            )
        else:
            cursor = await db.execute(
                """
                SELECT opponent_code, opponent_name, season_id, round_number, created_at
                FROM gac_brackets
                WHERE owner_code = ?
                ORDER BY id DESC LIMIT 8
                """,
                (clean_owner,)
            )
        rows = await cursor.fetchall()

    return [dict(r) for r in rows]


async def cleanup_old_gac_locks(current_season_id: str = None) -> None:
    """
    Nettoie les anciens snapshots de rosters verrouillés et anciennes poules GAC.
    Supprime les données des anciennes saisons pour éviter d'alourdir la base de données.
    """
    async with get_db() as db:
        if current_season_id:
            await db.execute(
                "DELETE FROM gac_brackets WHERE season_id != ?",
                (current_season_id,)
            )
            await db.execute(
                "DELETE FROM gac_locked_rosters WHERE season_id != ?",
                (current_season_id,)
            )
        else:
            if is_postgres():
                await db.execute("DELETE FROM gac_brackets WHERE created_at < NOW() - INTERVAL '14 days'")
                await db.execute("DELETE FROM gac_locked_rosters WHERE locked_at < NOW() - INTERVAL '14 days'")
            else:
                await db.execute("DELETE FROM gac_brackets WHERE created_at < datetime('now', '-14 days')")
                await db.execute("DELETE FROM gac_locked_rosters WHERE locked_at < datetime('now', '-14 days')")
        await db.commit()
    log.info("[GacLock] 🧹 Nettoyage des anciens snapshots terminé (Saison active: %s).", current_season_id or "auto")


async def get_all_registered_players() -> list[dict]:
    """Retourne la liste de tous les joueurs enregistres sur le bot."""
    async with get_db() as db:
        cursor = await db.execute("SELECT discord_id, ally_code, username FROM players")
        rows = await cursor.fetchall()
    return [dict(r) for r in rows]


# ──────────────────────────────────────────────────────────────────────────────
# Forum Discord — Gestion des fils personnels par joueur
# ──────────────────────────────────────────────────────────────────────────────

async def get_player_by_thread_id(thread_id: str) -> dict | None:
    """Retourne le joueur associé à un fil de forum Discord."""
    async with get_db() as db:
        cursor = await db.execute(
            "SELECT discord_id, ally_code, username, forum_thread_id FROM players WHERE forum_thread_id = ?",
            (str(thread_id),)
        )
        row = await cursor.fetchone()
    return dict(row) if row else None


async def set_player_forum_thread(discord_id: str, thread_id: str, ally_code: str | None = None) -> None:
    """Enregistre l'ID du fil Forum Discord lié à un compte spécifique d'un joueur."""
    clean_code = ally_code.replace("-", "").strip() if ally_code else None
    async with get_db() as db:
        if clean_code:
            await db.execute(
                "UPDATE players SET forum_thread_id = ? WHERE discord_id = ? AND REPLACE(ally_code, '-', '') = ?",
                (str(thread_id), str(discord_id), clean_code)
            )
        else:
            await db.execute(
                "UPDATE players SET forum_thread_id = ? WHERE discord_id = ?",
                (str(thread_id), str(discord_id))
            )
        await db.commit()


async def get_player_for_interaction(interaction: Any) -> dict | None:
    """
    Retourne le compte joueur lié au contexte de l'interaction (Multi-compte) :
    1. Si la commande est exécutée dans un fil Forum, retourne le compte SWGOH associé à ce fil.
    2. Sinon, retourne le dernier compte actif/enregistré pour cet utilisateur Discord.
    """
    channel_id = str(interaction.channel_id) if hasattr(interaction, "channel_id") else None
    user_id = str(interaction.user.id) if hasattr(interaction, "user") else str(interaction)

    async with get_db() as db:
        # 1. Vérification par fil de forum
        if channel_id:
            cursor = await db.execute(
                "SELECT discord_id, ally_code, username, forum_thread_id FROM players WHERE forum_thread_id = ?",
                (channel_id,)
            )
            row = await cursor.fetchone()
            if row:
                return dict(row)

        # 2. Fallback par discord_id (compte le plus récemment mis à jour)
        cursor = await db.execute(
            "SELECT discord_id, ally_code, username, forum_thread_id FROM players WHERE discord_id = ? ORDER BY updated_at DESC LIMIT 1",
            (user_id,)
        )
        row = await cursor.fetchone()
        if row:
            return dict(row)

    return None


async def save_tb_results(guild_id: str, results: list[dict]) -> None:
    """
    Enregistre des bilans de Bataille de Territoire.
    Le premier enregistrement est conservé : ses membres sont les plus proches de la fin de la BT.
    """
    async with get_db() as db:
        for r in results:
            await db.execute(
                """
                INSERT OR IGNORE INTO tb_results
                    (instance_id, guild_id, definition_id, start_time, end_time, total_stars, payload)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (r["instance_id"], guild_id, r["definition_id"], r["start_time"], r["end_time"],
                 r["total_stars"], json.dumps(r["payload"])),
            )
        await db.commit()


async def get_tb_results(guild_id: str) -> list[dict]:
    """Bilans de BT enregistrés pour la guilde, du plus récent au plus ancien."""
    async with get_db() as db:
        cursor = await db.execute(
            "SELECT instance_id, definition_id, start_time, end_time, total_stars, payload "
            "FROM tb_results WHERE guild_id = ? ORDER BY end_time DESC",
            (guild_id,),
        )
        rows = await cursor.fetchall()
    return [{**{k: row[k] for k in ("instance_id", "definition_id", "start_time", "end_time", "total_stars")},
             "payload": json.loads(row["payload"])} for row in rows]

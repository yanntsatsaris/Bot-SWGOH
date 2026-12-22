"""
check_sql_pg.py — Fait préparer par PostgreSQL chaque requête SQL fixe du bot, sans l'exécuter.

PREPARE détecte les erreurs de syntaxe, les tables ou colonnes absentes et les types incompatibles
(ex: booléen = entier). Il ne détecte pas les erreurs sur les VALEURS passées en paramètre : le script
liste donc les requêtes qui attendent un booléen ou une date, à relire à la main.

Usage (depuis la racine du projet, sur le serveur) :
    python scripts/check_sql_pg.py          # vérification contre la base (lecture seule)
    python scripts/check_sql_pg.py --list   # liste les requêtes trouvées, sans connexion
"""
import ast
import asyncio
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from config import DATABASE_URL  # noqa: E402
from database.db import _translate_sql_to_pg  # noqa: E402

# Scripts qui utilisent volontairement SQLite, et définitions de schéma
EXCLUDED = {
    "sync_meta.py",
    "scripts/sync_portraits_swgoh.py",
    "scripts/migrate_sqlite_to_postgres.py",
    "scripts/check_sql_pg.py",
    "database/models.py",
}
EXCLUDED_DIRS = {"_archive"}
SQL_VERBS = ("SELECT", "INSERT", "UPDATE", "DELETE", "WITH")


def _queries_in(path: Path):
    """Retourne (lignes + SQL des requêtes fixes, lignes des requêtes dynamiques)."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    assigned: dict[str, list[tuple[int, ast.expr]]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assigned.setdefault(target.id, []).append((node.lineno, node.value))

    static, dynamic = [], []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("execute", "executemany") and node.args):
            continue
        arg = node.args[0]
        if isinstance(arg, ast.Name):
            previous = [(line, v) for line, v in assigned.get(arg.id, []) if line <= node.lineno]
            arg = max(previous, key=lambda x: x[0])[1] if previous else arg
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            sql = arg.value.strip()
            # DDL, PRAGMA et branches propres à SQLite ignorés
            if sql.upper().startswith(SQL_VERBS) and "datetime('now'," not in sql:
                static.append((node.lineno, sql))
        else:
            dynamic.append(node.lineno)
    return sorted(static), sorted(dynamic)


def _collect():
    static, dynamic = [], []
    # Uniquement les fichiers suivis par git : ignore les environnements virtuels et leurs sauvegardes
    tracked = subprocess.check_output(["git", "ls-files", "*.py"], cwd=ROOT, text=True).splitlines()
    for rel in sorted(tracked):
        path = ROOT / rel
        if rel in EXCLUDED or EXCLUDED_DIRS & set(Path(rel).parts) or not path.exists():
            continue
        s, d = _queries_in(path)
        static += [(rel, line, sql) for line, sql in s]
        dynamic += [(rel, line) for line in d]
    return static, dynamic


async def main() -> int:
    static, dynamic = _collect()
    print(f"{len(static)} requêtes fixes, {len(dynamic)} requêtes construites dynamiquement.")

    if "--list" in sys.argv:
        for rel, line, sql in static:
            print(f"{rel}:{line} : {' '.join(sql.split())[:90]}")
        return 0

    if not (DATABASE_URL or "").startswith(("postgresql://", "postgres://")):
        print("DATABASE_URL ne désigne pas une base PostgreSQL. Arrêt.")
        return 1

    import asyncpg

    conn = await asyncpg.connect(DATABASE_URL.replace("postgres://", "postgresql://", 1))
    errors, to_review = [], []
    try:
        for rel, line, sql in static:
            try:
                stmt = await conn.prepare(_translate_sql_to_pg(sql))
            except Exception as e:
                errors.append(f"{rel}:{line} : {type(e).__name__} : {e}")
                continue
            types = {p.name for p in stmt.get_parameters()}
            sensitive = types & {"bool", "timestamptz", "timestamp"}
            if sensitive:
                to_review.append(f"{rel}:{line} : paramètres {', '.join(sorted(sensitive))}")
    finally:
        await conn.close()

    print(f"\n--- Erreurs : {len(errors)} ---")
    print("\n".join(errors) or "Aucune.")
    print(f"\n--- Paramètres booléens ou dates à relire : {len(to_review)} ---")
    print("\n".join(to_review) or "Aucune.")
    print(f"\n--- Requêtes dynamiques non vérifiées : {len(dynamic)} ---")
    print("\n".join(f"{rel}:{line}" for rel, line in dynamic) or "Aucune.")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

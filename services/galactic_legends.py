"""
services/galactic_legends.py — Liste des Légendes Galactiques, partagée par l'affichage et le choix des contres.
"""
import json
import logging
from pathlib import Path

log = logging.getLogger(__name__)

# Généré par sync_all_units.py depuis Comlink
GL_FILE = Path("data/galactic_legends.json")

# Liste de secours tant que le fichier n'a pas été généré
_GL_FALLBACK = frozenset({
    "JEDIMASTERKENOBI", "LORDVADER", "JABBATHEHUTT", "SUPREMELEADERKYLOREN",
    "SITHPALPATINE", "GLREY", "GRANDMASTERLUKE", "GLLEIA", "GLHONDO",
    "GLAHSOKATANO", "GLMANDOGROGU",
})
_cache: frozenset[str] = frozenset()


def get_galactic_legends() -> frozenset[str]:
    """Retourne les base_id des GL (en majuscules)."""
    global _cache
    if not _cache:
        try:
            _cache = frozenset(b.upper() for b in json.loads(GL_FILE.read_text(encoding="utf-8")))
        except Exception as e:
            log.warning("Impossible de charger les Légendes Galactiques: %s", e)
    return _cache or _GL_FALLBACK


def is_galactic_legend(base_id: str) -> bool:
    return (base_id or "").upper() in get_galactic_legends()

"""
Which site to look at for a class. A teacher always uses the same one, but we only learn
which after the first session. Most use lms.aut.ac.ir (Nima), so that one goes first.
"""
import json
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

FILE = Path(__file__).parent / "cache" / "sites.json"   # {class name: "nima" | "main"}
NAMES = {"nima": "lms.aut.ac.ir", "main": "lmshome.aut.ac.ir"}


def _load() -> dict:
    try:
        return json.loads(FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        logger.warning(f"[sites] cannot read {FILE.name}: {e}")
        return {}


def usual(name: str) -> str:
    """The site this class was held on last time, or lms.aut.ac.ir if we don't know yet."""
    site = _load().get(name)
    return site if site in NAMES else "nima"


def pick(name: str, look: int) -> str:
    """Site for look number 1, 2, 3...: the usual one twice, then the other one, repeated."""
    first = usual(name)
    if look % 3:
        return first
    return "main" if first == "nima" else "nima"


def remember(name: str, site: str):
    data = _load()
    if data.get(name) == site:
        return
    data[name] = site
    FILE.parent.mkdir(exist_ok=True)
    tmp = FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, FILE)

"""
On/off switches for what the bot does inside a class: answering polls and saying
خسته نباشید. Change them from Bale (/poll, /khaste) or with start flags (--no-poll,
--no-khaste). They are read again on every look at the room, so a change also works
in the middle of a class.
"""
import json
import logging
import os
from pathlib import Path

import notify

logger = logging.getLogger(__name__)

FILE = Path(__file__).parent / "cache" / "switches.json"   # {chat_id: {"poll": bool, ...}}
NAMES = {"poll": "جواب خودکار به نظرسنجی", "khaste": "گفتن «خسته نباشید»"}

# For everyone who has not chosen for themselves. --serve start flags change these.
defaults = {"poll": True, "khaste": True}


def _key(chat_id) -> str:
    """Single-user mode has no chat_id in its calls: that is the owner."""
    return str(chat_id or notify.bound_chat() or os.getenv("BALE_CHAT_ID", "").strip() or "owner")


def _load() -> dict:
    try:
        return json.loads(FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        logger.warning(f"[switches] cannot read {FILE.name}: {e}")
        return {}


def is_on(name: str, chat_id=None) -> bool:
    return _load().get(_key(chat_id), {}).get(name, defaults[name])


def set_on(name: str, on: bool, chat_id=None):
    data = _load()
    data.setdefault(_key(chat_id), {})[name] = on
    FILE.parent.mkdir(exist_ok=True)
    tmp = FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, FILE)


def describe(chat_id=None) -> str:
    return "\n".join(f"{'🟢' if is_on(n, chat_id) else '🔴'} {label}: {'روشن' if is_on(n, chat_id) else 'خاموش'}"
                     for n, label in NAMES.items())


def command(text: str, chat_id) -> str | None:
    """Handle "/poll", "/poll on", "/poll off" (same for /khaste). None = not ours."""
    words = text.lower().split()
    name = words[0].split("@")[0].lstrip("/") if words and words[0].startswith("/") else ""
    if name not in NAMES:
        return None
    if len(words) == 1:
        on = not is_on(name, chat_id)
    elif words[1] in ("on", "روشن"):
        on = True
    elif words[1] in ("off", "خاموش"):
        on = False
    else:
        return f"بفرست /{name} on یا /{name} off"
    set_on(name, on, chat_id)
    return describe(chat_id)

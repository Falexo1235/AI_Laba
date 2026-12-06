"""Directory grants are independent of what a chat calls a folder."""
import os
from pathlib import Path
import re

from sandbox.scope import owner_directory

MODES = {"read", "write"}
INTENT = {"game": "read", "mods": "read", "workspace": "write", "source": "read", "assets": "read"}
LABELS = {"игра": "game", "папка игры": "game", "game": "game", "моды": "mods", "папка модов": "mods",
          "mods": "mods", "рабочая папка": "workspace", "папка проекта": "workspace", "workspace": "workspace",
          "путь к игре": "game", "путь к модам": "mods"}
LABEL_PATTERN = "|".join(re.escape(label) for label in sorted(LABELS, key=len, reverse=True))
LOCATION = re.compile(
    rf"\b(?P<label>{LABEL_PATTERN})\b"
    r"(?:[ \t]*[:=,]\s*|[ \t]+(?:(?:находится|находятся|лежит|лежат|хранится|хранятся|отдельно|будет)[ \t]+)?"
    r"(?:в|по пути)[ \t]+(?:папке[ \t]+)?|[ \t]+)"
    r"(?:(?P<quote>[\"`'])(?P<quoted>[^\r\n]+?)(?P=quote)|«(?P<guillemet>[^»\r\n]+)»"
    r"|(?P<bare>(?:[A-Za-z]:[\\/]|/)[^\r\n;,`\"«»]*?)"
    rf"(?=$|[\r\n;,`\"«»]|\.\s|\s+(?:(?:а|и)\s+)?(?:{LABEL_PATTERN})\b"
    r"|\s+(?:сделай|измени|исправь|создай|собери)\b))",
    re.IGNORECASE,
)


def path_key(path):
    return os.path.normcase(os.path.normpath(str(path)))


def allowed(grants, target, mode):
    child = Path(path_key(target))
    return any(child.is_relative_to(Path(path_key(root))) and (mode == "read" or grant == "write")
               for root, grant in grants)


def directory(path):
    if not isinstance(path, str) or not path or len(path) > 1000 or any(ord(char) < 32 for char in path):
        raise ValueError("Укажите абсолютный локальный путь к папке.")
    target = Path(path)
    if not target.is_absolute() or ".." in target.parts:
        raise ValueError("Укажите абсолютный локальный путь к папке без '..'.")
    if os.name == "nt" and not re.fullmatch(r"[A-Za-z]:", target.drive):
        raise ValueError("Выберите папку на локальном диске.")
    return owner_directory(target)


def labelled_locations(task):
    locations = {}
    for match in LOCATION.finditer(task):
        quoted = match["quoted"] or match["guillemet"]
        candidate = quoted if quoted is not None else match["bare"].rstrip().removesuffix(".")
        if Path(candidate).is_absolute():
            locations[LABELS[match["label"].lower()]] = candidate
    return list(locations.items())


def archive_only(task):
    return bool(re.search(r"(?i)без\s+установк|не\s+(?:надо\s+|нужно\s+)?(?:устанавливай|устанавливать|установи|трогай\s+игр|меняй\s+файл.*игр)|только\s+(?:zip|архив|сборк|исходник)", task))

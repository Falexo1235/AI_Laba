"""Generate a Unity player marker from a verified static property."""

import re


SHAPES = {"cube": "Cube", "sphere": "Sphere", "capsule": "Capsule", "cylinder": "Cylinder"}
PLAYER_QUERIES = {
    "player character": "get_playercharacter",
    "current player": "get_currentplayer",
    "local player": "get_localplayer",
}
TYPE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:[.+][A-Za-z_][A-Za-z0-9_]*)*")
RU_SHAPES = {"куб": "cube", "кубик": "cube", "шар": "sphere", "сферу": "sphere",
             "капсулу": "capsule", "цилиндр": "cylinder"}
SHAPE_WORD = r"(?:небольш(?:ой|ую)|маленьк(?:ий|ую))?\s*(" + "|".join(RU_SHAPES) + ")"
ABOVE_PLAYER = r"над\s+(?:игроком|персонажем(?:\s+игрока)?|головой\s+(?:игрока|персонажа))"
SIMPLE_MARKER = re.compile(
    r"(?:пожалуйста,\s*)?(?:сделай|создай|напиши)\s+(?:мод|плагин)"
    r"(?:\s+(?:на|для)\s+(?:игру\s+|игры\s+)?(?P<game>[^,.!?]+))?"
    r",?\s+который\s+(?:прикрепит|добавит|покажет|разместит)\s+(?:"
    + ABOVE_PLAYER + r"\s+" + SHAPE_WORD + "|" + SHAPE_WORD + r"\s+" + ABOVE_PLAYER + r")"
    r"(?:[.!]\s*)?(?:(?:подготовь|собери|пришли)\s+(?:готовый\s+)?(?:архив|zip)[,.]?\s*)?"
    r"(?:(?:пока\s+)?не\s+устанавливай(?:\s+мод)?[.!]?)?", re.IGNORECASE,
)


def requested_marker(task, game_name):
    """Recognize an explicit request for one primitive and no other behavior."""
    match = SIMPLE_MARKER.fullmatch(task.strip())
    if not match:
        return None
    requested_game, shape_after, shape_before = match.groups()
    prefix = re.sub(r"[^A-Za-z0-9]", "", game_name)[:28]
    if requested_game and re.sub(r"[^\w]", "", requested_game).casefold() != re.sub(r"[^\w]", "", game_name).casefold():
        return None
    shape = RU_SHAPES[(shape_after or shape_before).lower()]
    if not prefix or not prefix[0].isalpha():
        prefix = "Game" + prefix
    return {"shape": shape, "name": prefix + SHAPES[shape] + "Marker"}


def source_name(name, shape, height_cm, size_cm):
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,47}", name):
        raise ValueError("Укажите имя нового DLL без расширения, например PlayerMarker.")
    if shape not in SHAPES or not -500 <= height_cm <= 2000 or not 1 <= size_cm <= 500:
        raise ValueError("Укажите поддерживаемую форму, высоту от -500 до 2000 см и размер от 1 до 500 см.")
    return name + ".cs"


def find_target(call, full_source):
    for query, getter in PLAYER_QUERIES.items():
        search = call("search_symbols", {"query": query})
        if not search["ok"]:
            raise ValueError(search["error"])
        candidates = {(item["assembly"], item["type"], item["method"][4:])
                      for item in search["result"]["matches"]
                      if (item.get("method") or "").lower() == getter
                      and item.get("parameters") == 0 and TYPE_NAME.fullmatch(item["type"])}
        if len(candidates) > 4:
            continue
        confirmed = []
        for assembly, type_name, member in sorted(candidates):
            decompiled = call("decompile_type", {"assembly": assembly, "type_name": type_name})
            if not decompiled["ok"]:
                # The owner may have denied decompilation.
                raise ValueError(decompiled["error"])
            data = decompiled["result"]
            text = full_source(assembly, type_name) if data.get("next_offset") is not None else data["text"]
            pattern = rf"\bpublic\s+static\s+[A-Za-z_][A-Za-z0-9_.]*\s+{re.escape(member)}\s*(?:\{{|=>)"
            if re.search(pattern, text):
                confirmed.append({"assembly": assembly, "type": type_name, "property": member})
        if len(confirmed) == 1:
            return confirmed[0]
        if confirmed:
            raise ValueError("Найдено несколько подходящих свойств игрока. Проверьте игровой класс через декомпиляцию.")
    raise ValueError("Не найдено однозначное публичное статическое свойство игрока. Проверьте игровой класс вручную.")


def render(template, name, shape, height_cm, size_cm, target):
    type_name = target["type"].replace("+", ".")
    property_name = target["property"]
    placeholder = "// Return a Transform from the game's verified API, or null until the object exists.\n        return null;"
    if placeholder not in template:
        raise ValueError("В шаблоне отсутствует место для привязки к игроку.")
    return (template.replace("VisualMarkerExample", name.replace("-", "_") + "Plugin")
            .replace("local.komoder.marker-example", "local.komoder." + name.lower().replace("_", "-"))
            .replace("Visual Marker Example", name)
            .replace("PrimitiveType.Sphere", "PrimitiveType." + SHAPES[shape])
            .replace("Vector3.up * 1.5f", f"Vector3.up * {height_cm / 100:g}f")
            .replace("Vector3.one * 0.2f", f"Vector3.one * {size_cm / 100:g}f")
            .replace(placeholder, f"var player = global::{type_name}.{property_name};\n"
                     "        return player == null ? null : player.transform;"))

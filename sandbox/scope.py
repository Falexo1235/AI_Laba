"""Owner-selected inputs are copied before starting the sandbox."""

import json
import os
from pathlib import Path
import re
import stat

MAX_FILE = 96 * 1024 * 1024
MAX_INPUT = 384 * 1024 * 1024
MAX_ENTRIES = 5000
ASSETS = {".png", ".jpg", ".jpeg", ".bundle", ".unity3d"}
IGNORED = {".git", ".vs", "bin", "obj", "packages", "node_modules", "__pycache__"}
SAFE_COMPONENT = re.compile(r"[A-Za-z0-9_. +()-]{1,120}")
RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(10)),
            *(f"LPT{i}" for i in range(10))}


def safe_component(name):
    return (SAFE_COMPONENT.fullmatch(name) and name not in {".", ".."}
            and not name.endswith((".", " ")) and name.split(".")[0].upper() not in RESERVED)


def check_entry(path):
    info = path.lstat()
    reparse = getattr(info, "st_file_attributes", 0) & 0x400
    if reparse or stat.S_ISLNK(info.st_mode):
        raise ValueError(f"Ссылка или точка повторной обработки запрещена: {path}")
    if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
        raise ValueError(f"Жёсткая ссылка запрещена: {path}")
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        raise ValueError(f"Специальный файл запрещён: {path}")
    return info


def owner_directory(value):
    path = Path(os.path.abspath(value))
    for parent in reversed([path, *path.parents]):
        check_entry(parent)
    if not path.is_dir():
        raise ValueError(f"Ожидается папка: {path}")
    return path


def optional_dir(parent, name):
    path = parent / name
    try:
        info = check_entry(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Ожидается папка: {path}")
    return path


def profile(game):
    data_folders = []
    for entry in game.iterdir():
        if entry.name.casefold().endswith("_data"):
            data = optional_dir(game, entry.name)
            if data:
                data_folders.append(data)
    managed = [(data, optional_dir(data, "Managed")) for data in data_folders]
    mono = [(data, directory) for data, directory in managed if directory]
    il2cpp = any(optional_dir(data, "il2cpp_data") for data in data_folders)
    il2cpp = il2cpp or ((game / "GameAssembly.dll").is_file() and bool(data_folders))
    bepinex = optional_dir(game, "BepInEx")
    core = optional_dir(bepinex, "core") if bepinex else None
    core_names = {item.name.casefold() for item in core.iterdir()} if core else set()
    supported = (not il2cpp and len(mono) == 1
                 and {"bepinex.dll", "0harmony.dll"} <= core_names)
    return {
        "name": game.name,
        "engine": "Unity" if data_folders else "unknown",
        "runtime": "IL2CPP" if il2cpp else "Mono" if len(mono) == 1 else "unknown",
        "bepinex": ("5-style" if "bepinex.dll" in core_names
                    else "6-style" if "bepinex.core.dll" in core_names else "not_detected"),
        "build_supported": supported,
        "managed_folder": mono[0][1].relative_to(game).as_posix() if len(mono) == 1 else None,
        "tools": ["ILSpy", "PEReader", ".NET SDK", "HarmonyX"] if supported else [],
    }


class Snapshot:
    def __init__(self, target):
        self.target = target
        self.bytes = 0
        self.entries = 0
        self.files = set()

    def copy_tree(self, source, group, suffixes, recursive):
        for folder, dirs, files in os.walk(source, followlinks=False):
            dirs[:] = sorted(name for name in dirs if name.casefold() not in IGNORED) if recursive else []
            base = Path(folder)
            for name in dirs:
                self.count_entry(base / name)
            for name in sorted(files):
                if Path(name).suffix.lower() in suffixes:
                    path = base / name
                    self.copy_file(path, Path(group) / path.relative_to(source))

    def count_entry(self, path):
        self.entries += 1
        if self.entries > MAX_ENTRIES:
            raise ValueError("Входные папки содержат слишком много файлов и каталогов.")
        return check_entry(path)

    def copy_file(self, source, relative):
        info = self.count_entry(source)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Ожидается обычный файл: {source}")
        if not all(safe_component(part) for part in relative.parts):
            raise ValueError(f"Имя файла несовместимо с песочницей: {relative}")
        key = relative.as_posix().casefold()
        if key in self.files:
            raise ValueError(f"Имена файлов совпадают без учёта регистра: {relative}")
        self.files.add(key)
        if info.st_size > MAX_FILE or self.bytes + info.st_size > MAX_INPUT:
            raise ValueError(f"Превышен размер снимка входных файлов: {relative}")
        destination = self.target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        with source.open("rb") as original, destination.open("xb") as copy:
            size = os.fstat(original.fileno()).st_size
            if size != info.st_size:
                raise ValueError(f"Размер изменился при чтении: {source}")
            remaining = size
            while remaining:
                block = original.read(min(remaining, 1024 * 1024))
                if not block:
                    raise ValueError(f"Файл изменился при чтении: {source}")
                copy.write(block)
                remaining -= len(block)
            if original.read(1):
                raise ValueError(f"Файл вырос при чтении: {source}")
        self.bytes += size


def stage(game, project, assets, target, analyze_plugins=False):
    info = profile(game)
    snapshot = Snapshot(target)
    if info["managed_folder"]:
        snapshot.copy_tree(game / info["managed_folder"], "managed", {".dll"}, False)
    bepinex = optional_dir(game, "BepInEx")
    if bepinex:
        core = optional_dir(bepinex, "core")
        if core:
            snapshot.copy_tree(core, "core", {".dll"}, False)
        if analyze_plugins:
            plugins = optional_dir(bepinex, "plugins")
            if plugins:
                snapshot.copy_tree(plugins, "plugins", {".dll"}, True)
    if project:
        snapshot.copy_tree(project, "source", {".cs", *ASSETS}, True)
    if assets:
        snapshot.copy_tree(assets, "assets", ASSETS, True)
    (target / "profile.json").write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
    return info

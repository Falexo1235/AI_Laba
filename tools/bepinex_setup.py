"""Install the pinned official Windows Mono loader for a selected game."""
import hashlib
from io import BytesIO
import os
from pathlib import Path
import struct
import tempfile
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request
from zipfile import ZipFile

from tools.history import ABSENT, inspect
from tools.project_paths import project_path
from sandbox.scope import check_entry, owner_directory, profile

VERSION = "5.4.23.6"
RELEASE = "https://github.com/BepInEx/BepInEx/releases/download/v" + VERSION
ARTIFACTS = {
    "x64": "6c57a714a892efb4e9e1fef63d608a3391f30ec984031c465404e4ee381a0755",
    "x86": "a4024dafaca5d3784097e34b3c2921415030c0b461e52f30053ed8914be9622d",
}
CORE = (
    "0Harmony.dll", "0Harmony.xml", "0Harmony20.dll", "BepInEx.dll", "BepInEx.Harmony.dll",
    "BepInEx.Harmony.xml", "BepInEx.Preloader.dll", "BepInEx.Preloader.xml", "BepInEx.xml",
    "HarmonyXInterop.dll", "Mono.Cecil.dll", "Mono.Cecil.Mdb.dll", "Mono.Cecil.Pdb.dll", "Mono.Cecil.Rocks.dll",
    "MonoMod.RuntimeDetour.dll", "MonoMod.RuntimeDetour.xml", "MonoMod.Utils.dll", "MonoMod.Utils.xml",
)
# The root loader files are copied after their dependencies. Skip the generic changelog filename.
FILES = tuple("BepInEx/core/" + name for name in CORE) + (".doorstop_version", "doorstop_config.ini", "winhttp.dll")
MAX_DOWNLOAD = 2 * 1024 * 1024
CDN = {"release-assets.githubusercontent.com", "objects.githubusercontent.com"}


class ReleaseRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, message, headers, new_url):
        parsed = urlsplit(new_url)
        if (parsed.scheme != "https" or parsed.hostname not in CDN or parsed.port not in {None, 443}
                or parsed.username or parsed.password):
            raise ValueError("GitHub перенаправил загрузку на неодобренный сервер.")
        return super().redirect_request(req, fp, code, message, headers, new_url)


def executable_architecture(path):
    check_entry(path)
    with path.open("rb") as stream:
        header = stream.read(64)
        if len(header) != 64 or header[:2] != b"MZ":
            raise ValueError("Не найдено поддерживаемое Windows-приложение Unity.")
        offset = struct.unpack_from("<I", header, 60)[0]
        if not 64 <= offset <= 2 * 1024 * 1024:
            raise ValueError("Некорректный заголовок игрового EXE.")
        stream.seek(offset)
        header = stream.read(6)
    if len(header) == 6 and header[:4] == b"PE\0\0":
        machine = struct.unpack_from("<H", header, 4)[0]
        if machine in {0x14C, 0x8664}:
            return "x86" if machine == 0x14C else "x64"
    raise ValueError("Поддерживаются только Windows-версии Unity Mono с игровым EXE x86 или x64.")


def download_url(arch):
    return RELEASE + f"/BepInEx_win_{arch}_{VERSION}.zip"


def preview(root):
    root = owner_directory(root)
    game = profile(root)
    if game["runtime"] != "Mono":
        raise ValueError("Установщик рассчитан на Windows-игры Unity Mono.")
    if game["bepinex"] != "not_detected":
        raise ValueError("В папке уже есть BepInEx. Установщик предназначен для первой установки.")
    managed = project_path(root, game["managed_folder"], directory=True)
    if not any((managed / marker).is_file() for marker in ("UnityEngine.dll", "UnityEngine.CoreModule.dll")):
        raise ValueError("Не удалось подтвердить, что это папка Unity Mono.")
    exe = managed.parent.name[:-5] + ".exe"
    target = project_path(root, exe)
    if not target.is_file():
        raise ValueError("Игровой EXE должен находиться рядом с папкой игры, имя которой заканчивается на _Data.")
    arch = executable_architecture(target)
    collisions = [name for name in FILES if project_path(root, name).exists()]
    if collisions:
        raise ValueError("Найдены файлы, которые нельзя заменить: " + ", ".join(collisions[:5]))
    return {"directory": str(root), "executable": exe, "architecture": arch, "version": VERSION,
            "url": download_url(arch), "sha256": ARTIFACTS[arch], "files": list(FILES)}


def fetch(arch):
    request = Request(download_url(arch), headers={"User-Agent": "Komoder-BepInEx-Setup"})
    try:
        with build_opener(ReleaseRedirect()).open(request, timeout=30) as response:
            data = response.read(MAX_DOWNLOAD + 1)
    except (OSError, URLError) as error:
        raise ValueError("Не удалось скачать официальный BepInEx с GitHub.") from error
    return verified_files(arch, data)


def verified_files(arch, archive):
    if len(archive) > MAX_DOWNLOAD or hashlib.sha256(archive).hexdigest() != ARTIFACTS[arch]:
        raise ValueError("SHA-256 архива BepInEx не совпал с закреплённым релизом.")
    with ZipFile(BytesIO(archive)) as package:
        return {name: package.read(name) for name in FILES}


def apply(root, plan, payload):
    if preview(root) != plan:
        raise ValueError("Папка игры изменилась. Откройте свежий план установки.")
    created = []
    with tempfile.TemporaryDirectory(dir=root, prefix="komoder-setup-") as temporary:
        staging = Path(temporary)
        for index, name in enumerate(FILES):
            (staging / str(index)).write_bytes(payload[name])
        try:
            for index, name in enumerate(FILES):
                target = project_path(root, name)
                target.parent.mkdir(parents=True, exist_ok=True)
                owner_directory(target.parent)
                staged = staging / str(index)
                if os.name == "nt":
                    staged.rename(target)  # On Windows rename preserves an existing destination.
                else:
                    os.link(staged, target)
                created.append((name, hashlib.sha256(payload[name]).hexdigest()))
                if os.name != "nt":
                    staged.unlink()
        except (OSError, ValueError) as error:
            for name, digest in reversed(created):
                try:
                    target = project_path(root, name)
                    if inspect(target).digest == digest != ABSENT:
                        target.unlink()
                except (OSError, ValueError):
                    pass
            raise ValueError("Установка прервалась. Проверьте текущее состояние папки игры.") from error
    return {"installed": len(created), "version": VERSION, "directory": str(root)}

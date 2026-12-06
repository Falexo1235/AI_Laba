"""Stage a single owner-approved mod in a private, bounded snapshot."""
from pathlib import Path
import os
import shutil
import stat
import tempfile
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile

from sandbox.scope import IGNORED, RESERVED, Snapshot, check_entry, owner_directory, safe_component

LIMIT = 48 * 1024 * 1024
ENTRY_LIMIT = 500
EXTENSIONS = {".zip", ".dll"}


def components(path):
    parts = path.split("/")
    if len(parts) > 20 or not all(safe_component(part) and not part.startswith(".")
                                 and part.split(".", 1)[0].rstrip().upper() not in RESERVED
                                 and part.casefold() not in IGNORED for part in parts):
        raise ValueError(f"Недопустимый путь в моде: {path[:160]}")
    return parts


def list_packages(root, *, filename=None):
    result = []
    root = owner_directory(root)
    checked = 0
    for folder, dirs, names in os.walk(root, followlinks=False):
        base = Path(folder)
        children = []
        for name in sorted(dirs):
            if safe_component(name) and name.casefold() not in IGNORED and not name.startswith("."):
                try:
                    check_entry(base / name)
                    children.append(name)
                except (ValueError, OSError):
                    continue
        dirs[:] = children if len(base.relative_to(root).parts) < 8 else []
        for name in sorted(names):
            checked += 1
            if checked > 5000:
                return {"files": result[:100], "total": len(result), "truncated": True}
            path = base / name
            if (path.suffix.casefold() in EXTENSIONS and safe_component(name)
                    and (filename is None or filename.casefold() == name.casefold())):
                try:
                    if stat.S_ISREG(check_entry(path).st_mode):
                        result.append(path.relative_to(root).as_posix())
                except (ValueError, OSError):
                    continue
    return {"files": result[:100], "total": len(result), "truncated": len(result) > 100}


def stage_package(root, path, snapshot):
    source = owner_directory(root).joinpath(*components(path))
    owner_directory(source.parent)
    info = check_entry(source)
    if (source.suffix.casefold() not in EXTENSIONS or not stat.S_ISREG(info.st_mode)
            or info.st_size > LIMIT):
        raise ValueError("Выберите обычный файл ZIP или DLL размером до 48 МиБ.")
    target = snapshot / "mod"
    if target.exists():
        raise ValueError("В этом поручении мод уже открыт. Для другого файла начните новое поручение.")
    with tempfile.TemporaryDirectory(dir=snapshot.parent, prefix="komoder-mod-") as temporary:
        staging = Path(temporary)
        Snapshot(staging).copy_file(source, Path("input") / source.name)
        staged = staging / "input" / source.name
        content = staging / "content"
        content.mkdir()
        is_zip = source.suffix.casefold() == ".zip"
        if is_zip:
            try:
                with ZipFile(staged) as archive:
                    names = unpack(archive, content)
            except (BadZipFile, NotImplementedError, RuntimeError) as error:
                raise ValueError("ZIP повреждён либо использует неподдерживаемый формат.") from error
        else:
            names = [source.name]
            staged.replace(content / source.name)
        if not any(Path(name).suffix.casefold() in {".dll", ".cs"} for name in names):
            raise ValueError("Мод должен содержать DLL или исходники C#.")
        # This marker is outside the untrusted paths and cannot collide with ZIP members.
        (content / ".komoder-package-format").write_text("zip" if is_zip else "dll", encoding="ascii")
        content.rename(target)
    return {"file": source.name, "format": "zip" if is_zip else "dll", "files": names[:100],
            "assemblies": ["mod/" + name for name in names if Path(name).suffix.casefold() == ".dll"][:100],
            "sources": [name for name in names if Path(name).suffix.casefold() == ".cs"][:100],
            "total": len(names)}


def zip_entries(archive):
    entries = archive.infolist()
    if len(entries) > ENTRY_LIMIT or sum(entry.file_size for entry in entries) > LIMIT:
        raise ValueError("Лимит ZIP после распаковки: 500 записей и 48 МиБ.")
    paths = {}
    files = []
    for entry in entries:
        if entry.orig_filename != entry.filename:
            raise ValueError("Некорректное имя записи ZIP.")
        directory = entry.is_dir()
        parts = components(entry.filename[:-1] if directory else entry.filename)
        mode = stat.S_IFMT(entry.external_attr >> 16)
        if mode not in {0, stat.S_IFDIR if directory else stat.S_IFREG} or entry.flag_bits & 1:
            raise ValueError("Ссылки, специальные и зашифрованные записи ZIP не поддерживаются.")
        if entry.compress_type not in {ZIP_DEFLATED, ZIP_STORED}:
            raise ValueError("Поддерживаются сохранённые и Deflate-записи ZIP.")
        for depth in range(1, len(parts) + 1):
            prefix = "/".join(parts[:depth])
            leaf = depth == len(parts)
            key = prefix.casefold()
            prior = paths.get(key)
            is_dir = not leaf or directory
            if prior and (prior[:2] != (prefix, is_dir) or leaf and prior[2]):
                raise ValueError(f"Конфликт имён в ZIP: {prefix[:160]}")
            paths[key] = (prefix, is_dir, leaf or bool(prior and prior[2]))
        if not directory:
            files.append((entry, parts))
    return files


def unpack(archive, destination):
    files = zip_entries(archive)
    for entry, parts in files:
        target = destination.joinpath(*parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(entry) as source, target.open("xb") as output:
            shutil.copyfileobj(source, output, length=64 * 1024)
        if target.stat().st_size != entry.file_size:
            raise ValueError("Размер записи ZIP не совпадает с заявленным.")
    return [entry.filename for entry, _ in files]

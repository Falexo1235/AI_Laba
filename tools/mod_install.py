"""Review and install a BepInEx plugin and its files from a chat build."""
from io import BytesIO
import hashlib
from pathlib import Path
import tempfile
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

from tools.history import ABSENT, FILE_LIMIT, STORE_LIMIT, inspect
from tools.mod_package import LIMIT, components, zip_entries
from tools.project_paths import project_path
from sandbox.scope import check_entry, owner_directory, profile

ACTION = "Установка BepInEx"
CONFIG = {".cfg", ".ini", ".json", ".toml", ".yaml", ".yml", ".xml"}
RUNTIME = {".dll", ".bundle", ".unity3d", ".assets", ".resource", ".ress", ".bytes",
           ".assetbundle", ".png", ".jpg", ".jpeg", ".webp", ".dds", ".ogg", ".wav", ".csv", ".txt"} | CONFIG
META_FILES = {"manifest.json", "build-report.json", "komoder-build-report.json", "readme.txt", "readme.md",
              "changelog.txt", "license.txt", "license.md", "license", "icon.png"}
INSTALL_FILE_LIMIT = 48


def plugin_path(entry):
    parts = components(entry)
    normalized = [part.casefold() for part in parts]
    if normalized[:2] == ["bepinex", "plugins"] and len(parts) >= 3:
        parts = parts[2:]
    elif normalized[0] == "plugins" and len(parts) >= 2:
        parts = parts[1:]
    elif len(parts) == 1:
        parts = [Path(parts[0]).stem, parts[0]]
    elif normalized[0] == "bepinex":
        raise ValueError("DLL лежит вне папки плагинов BepInEx.")
    if Path(parts[-1]).suffix.casefold() != ".dll":
        raise ValueError("Автоматическая установка поддерживает собранную DLL.")
    return "/".join(["BepInEx", "plugins", *parts])


def package_files(archive, build, *, external=False):
    if not isinstance(build, dict) or not build.get("packaged") or len(archive) > LIMIT:
        raise ValueError("Доступна только успешная поддерживаемая сборка до 48 МиБ.")
    entry = build["install_path"]
    prefix = "" if external else "BepInEx/plugins/"
    if build.get("opened", {}).get("format") == "dll":
        direct = build["opened"]["path"]
        components(direct)
        if Path(direct).suffix.casefold() != ".dll":
            raise ValueError("У исходного файла мода должно быть расширение DLL.")
        relative = prefix + direct
    else:
        relative = plugin_path(entry)
        if external:
            relative = relative.removeprefix("BepInEx/plugins/")
    files = {}
    skipped = []
    try:
        with ZipFile(BytesIO(archive)) as package:
            entries = zip_entries(package)
            matches = [item for item, _ in entries if item.filename.casefold() == entry.casefold()]
            if len(matches) != 1 or matches[0].filename != entry or not 1 <= matches[0].file_size <= LIMIT:
                raise ValueError("Собранная DLL отсутствует в ZIP или имеет неоднозначное имя.")
            files[relative] = package.read(matches[0])
            if build.get("opened", {}).get("format") == "zip":
                seen = {relative.casefold()}
                main = components(entry)
                for item, parts in entries:
                    if item.filename == entry or parts[-1].casefold() in META_FILES:
                        continue
                    destination = companion_path(main, parts, relative)
                    if not destination or Path(parts[-1]).suffix.casefold() not in RUNTIME:
                        if Path(parts[-1]).suffix.casefold() in RUNTIME:
                            skipped.append(item.filename)
                        continue
                    if destination.casefold() in seen:
                        raise ValueError("Два файла архива указывают на один путь установки.")
                    if len(files) >= INSTALL_FILE_LIMIT:
                        raise ValueError("В пакете больше 48 файлов установки. Используйте ZIP вручную.")
                    seen.add(destination.casefold())
                    files[destination] = package.read(item)
    except (BadZipFile, RuntimeError, NotImplementedError) as error:
        raise ValueError("Не удалось прочитать DLL из ZIP.") from error
    if hashlib.sha256(files[relative]).hexdigest() != build["sha256"]:
        raise ValueError("Хеш DLL не совпадает с зарегистрированной сборкой.")
    return relative, files, skipped[:30]


def plugin_parts(parts):
    lowered = [part.casefold() for part in parts]
    if lowered[:2] == ["bepinex", "plugins"] and len(parts) >= 3:
        return parts[2:]
    if lowered[0] == "plugins" and len(parts) >= 2:
        return parts[1:]
    return None


def companion_path(main, candidate, installed_main):
    path_prefix = "BepInEx/plugins/" if installed_main.startswith("BepInEx/plugins/") else ""
    if plugin_parts(main) is not None:
        relative = plugin_parts(candidate)
        return path_prefix + "/".join(relative) if relative is not None else None
    source_parent = main[:-1]
    if candidate[:len(source_parent)] != source_parent:
        return None
    remaining = candidate[len(source_parent):]
    if not remaining or remaining[0].casefold() in {"bepinex", "plugins", "source", "sources", "src"}:
        return None
    return installed_main.rsplit("/", 1)[0] + "/" + "/".join(remaining)


def package_dll(archive, build, *, external=False):
    selected, files, _ = package_files(archive, build, external=external)
    return selected, files[selected]


def game_root(value):
    if not value:
        raise ValueError("Сначала подключите папку игры в доступах чата.")
    root = owner_directory(value)
    if not profile(root)["build_supported"]:
        raise ValueError("Установка поддерживает Unity Mono с BepInEx 5 в выбранной папке игры.")
    return root


def review(root, relative, data):
    target = project_path(root, relative)
    if target.exists() and check_entry(target).st_size > LIMIT:
        raise ValueError("Текущая DLL превышает допустимый размер.")
    current = inspect(target)
    proposed = hashlib.sha256(data).hexdigest()
    return {"path": str(target), "relative": relative, "current": current.digest, "proposed": proposed,
            "replace": current.digest != ABSENT, "same": current.digest == proposed,
            "backup": current.digest == ABSENT or current.size <= LIMIT, "bytes": len(data), "old_bytes": current.size}


def install(history, chat, root, relative, data, expected, *, batch=(None, None)):
    plan = review(root, relative, data)
    if plan["current"] != expected:
        raise ValueError("DLL изменилась после просмотра. Откройте свежий план установки.")
    if plan["same"]:
        return {"installed": False, "same": True, "path": plan["path"]}
    if not plan["backup"]:
        raise ValueError("Прежняя DLL превышает лимит резервной копии. Сохраните её и установите новую DLL вручную.")
    target = project_path(root, relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    owner_directory(target.parent)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix="komoder-install-") as temporary:
        payload = Path(temporary) / "plugin.dll"
        payload.write_bytes(data)
        changed = history.change(chat, root, target, payload, expected, ACTION, backup_limit=LIMIT, batch=batch)
    return {"installed": changed is not None, "version": changed[0] if changed else None,
            "path": plan["path"]}


def review_package(root, main, payload, skipped):
    preserved = []
    checks = []
    for relative, data in payload.items():
        if relative != main and Path(relative).suffix.casefold() in CONFIG and project_path(root, relative).exists():
            preserved.append(relative)
            continue
        checks.append(review(root, relative, data))
    primary = next(item for item in checks if item["relative"] == main)
    edits = [item for item in checks if not item["same"]]
    backup_size = sum(item["old_bytes"] + (item["bytes"] if item["bytes"] <= FILE_LIMIT else 0) for item in edits)
    return primary | {"same": not edits, "backup": backup_size <= STORE_LIMIT,
                      "files": checks, "preserved": preserved, "skipped": skipped, "changes": len(edits)}


def install_package(history, chat, root, main, payload, skipped, plan):
    if review_package(root, main, payload, skipped) != plan:
        raise ValueError("Файлы изменились после просмотра. Откройте свежий план установки.")
    if not plan["backup"]:
        raise ValueError("Резервная копия пакета превышает общий лимит истории.")
    edits = sorted((item for item in plan["files"] if not item["same"]), key=lambda item: item["relative"] == main)
    applied = []
    batch = (uuid4().hex, len(edits)) if len(edits) > 1 else (None, None)
    try:
        for item in edits:
            relative = item["relative"]
            result = install(history, chat, root, relative, payload[relative], item["current"], batch=batch)
            if result["installed"]:
                applied.append((result["version"], item))
    except (OSError, ValueError) as failure:
        remaining = []
        for version, item in reversed(applied):
            try:
                history.restore(chat, root, version, item["proposed"], "restore", backup_limit=0)
            except (OSError, ValueError):
                remaining.append(item["relative"])
        detail = (" Откат не завершился для «" + ", ".join(remaining) + "»." if remaining else
                  " Уже записанные файлы откатились." if applied else "")
        raise ValueError(str(failure) + detail) from failure
    return {"installed": bool(applied), "version": applied[-1][0] if applied else None,
            "path": plan["path"], "files": [item["path"] for _, item in applied], "preserved": plan["preserved"],
            "skipped": plan["skipped"]}


def package_rollback(history, chat, root, versions):
    views = [history.preview(chat, root, row["id"]) | {"version": row["id"]} for row in versions]
    return views[0] | {"files": views, "changed": any(view["changed"] and not view["already"] for view in views),
                       "already": all(view["already"] for view in views)}


def restore_package(history, chat, root, view):
    # Load every prior copy before writing. Retention may remove old rows during the rollback itself.
    restore = []
    for file in view["files"]:
        target, original, _, current = history.states(chat, root, file["version"])
        if current.digest != file["current"]:
            raise ValueError("Файл изменился после просмотра. Откройте свежий план отката.")
        if current.digest != original.digest:
            restore.append((target, original, current))
    done = []
    for target, original, current in restore:
        try:
            if original.digest == ABSENT:
                history.change(chat, root, target, None, current.digest, "Откат установки", backup_limit=LIMIT)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                owner_directory(target.parent)
                with tempfile.TemporaryDirectory(dir=target.parent, prefix="komoder-rollback-") as temporary:
                    payload = Path(temporary) / "backup"
                    payload.write_bytes(original.data)
                    history.change(chat, root, target, payload, current.digest, "Откат установки", backup_limit=LIMIT)
            done.append(target.relative_to(root).as_posix())
        except (OSError, ValueError) as failure:
            suffix = " Уже восстановлены «" + ", ".join(done) + "»." if done else ""
            raise ValueError("Откат остановлен." + suffix + " " + str(failure)) from failure

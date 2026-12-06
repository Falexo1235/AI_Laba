"""Runs inside the offline container. Stdout carries JSON lines only."""

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

from sandbox.scope import ASSETS, IGNORED, check_entry, owner_directory

INPUT = Path("/inputs")
JOB = Path("/job")
FRAMEWORK = Path("/opt/net472/build/.NETFramework/v4.7.2")
SDK = Path("/usr/share/dotnet/sdk")
INSPECTOR = Path("/opt/inspector/Inspector.dll")
DECOMPILER = Path("/opt/decompiler/Decompiler.dll")
FILE_NAME = re.compile(r"[A-Za-z0-9_. +()-]{1,120}")
ASSEMBLY_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,59}")
TYPE_NAME = re.compile(r"[\w.$+<>`-]{1,300}")
TOOL_TIMEOUT = 45
RESULT_LIMIT = 16000
EXPORT_LIMIT = 48 * 1024 * 1024
DECOMPILE_LIMIT = 8 * 1024 * 1024


def build_name(value):
    name = re.sub(r"(?:\.dll)+$", "", value, flags=re.IGNORECASE)
    if not ASSEMBLY_NAME.fullmatch(name) or name.endswith("."):
        raise ValueError("Укажите имя сборки из букв ASCII, цифр, точек, дефисов и подчёркиваний.")
    return name


def files(root, extensions):
    return [item for item in sorted(root.rglob("*")) if item.is_file()
            and item.suffix.lower() in extensions]


def scoped_file(root, relative, extensions):
    owner_directory(root)
    parts = relative.split("/")
    reserved = {"CON", "PRN", "AUX", "NUL"}
    for part in parts:
        stem = part.split(".")[0].upper()
        if (not FILE_NAME.fullmatch(part) or part.casefold() in IGNORED or part.endswith((".", " "))
                or stem in reserved or re.fullmatch(r"(COM|LPT)[0-9]", stem)):
            raise ValueError("Ожидается безопасный относительный путь с разделителем /.")
    path = root.joinpath(*parts)
    current = root
    for part in parts:
        current = current / part
        try:
            check_entry(current)
        except FileNotFoundError:
            break
    if path.suffix.lower() not in extensions or not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("Тип файла или путь вне области инструмента.")
    return path


def source_files(root, extensions):
    owner_directory(root)
    result = []
    for directory, subdirs, names in os.walk(root, followlinks=False):
        base = Path(directory)
        subdirs[:] = sorted(name for name in subdirs if name.casefold() not in IGNORED)
        for name in subdirs:
            check_entry(base / name)
        for name in names:
            if Path(name).suffix.lower() in extensions:
                relative = (base / name).relative_to(root).as_posix()
                result.append(scoped_file(root, relative, extensions))
    return sorted(result)


def command(arguments, output_limit=256000, *, require_complete=False):
    with tempfile.TemporaryFile(dir=JOB) as stdout, tempfile.TemporaryFile(dir=JOB) as stderr:
        result = subprocess.run(arguments, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                                timeout=TOOL_TIMEOUT, cwd=JOB, check=False)
        stdout.seek(0)
        stderr.seek(0)
        data = stdout.read(output_limit + int(require_complete))
        if require_complete and len(data) > output_limit:
            raise ValueError("Декомпилированный исходник превышает лимит 8 МиБ.")
        return result.returncode, data.decode("utf-8", "replace"), stderr.read(16000).decode("utf-8", "replace")


def replace_file(destination, write):
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
        temporary = Path(directory) / "content"
        write(temporary)
        temporary.replace(destination)


class SourceFiles:
    def __init__(self, source, asset_root):
        self.source = source
        self.asset_root = asset_root

    def read_source(self, path, offset):
        if offset < 0:
            raise ValueError("Смещение должно быть неотрицательным.")
        source = scoped_file(self.source, path, {".cs"})
        if source.stat().st_size > 2 * 1024 * 1024:
            raise ValueError("Исходный файл превышает 2 МиБ.")
        with source.open(encoding="utf-8-sig", newline="") as stream:
            return page(stream.read(), offset)

    def search_source(self, query):
        if not query.strip():
            raise ValueError("Введите текст для поиска.")
        matches = []
        for source in source_files(self.source, {".cs"}):
            if source.stat().st_size > 2 * 1024 * 1024:
                continue
            with source.open(encoding="utf-8-sig", errors="replace") as stream:
                for number, line in enumerate(stream, start=1):
                    if query.casefold() in line.casefold():
                        matches.append({"path": source.relative_to(self.source).as_posix(),
                                        "line": number, "text": line.strip()[:240]})
                        if len(matches) >= 40:
                            return {"matches": matches, "limitReached": True}
        return {"matches": matches, "limitReached": False}

    def write_source(self, path, content):
        data = content.encode("utf-8")
        if not data.strip() or len(data) > 96000:
            raise ValueError("Исходник должен содержать от 1 байта до 96 КБ.")
        dest = scoped_file(self.source, path, {".cs"})
        for existing in source_files(self.source, {".cs"}):
            if existing != dest and existing.as_posix().casefold() == dest.as_posix().casefold():
                raise ValueError("Путь совпадает с существующим файлом без учёта регистра.")
        self.update_source(dest, lambda temporary: temporary.write_bytes(data))
        return {"path": path, "bytes": len(data)}

    def patch_source(self, path, before, after):
        dest = scoped_file(self.source, path, {".cs"})
        if not before.strip() or dest.stat().st_size > 2 * 1024 * 1024:
            raise ValueError("Нужен непустой фрагмент в файле размером до 2 МиБ.")
        data = dest.read_bytes()
        original = data.decode("utf-8")
        if b"\r\n" in data:
            before = before.replace("\r\n", "\n").replace("\n", "\r\n")
            after = after.replace("\r\n", "\n").replace("\n", "\r\n")
        start = original.find(before)
        if start == -1 or original.find(before, start + 1) != -1:
            raise ValueError("Фрагмент должен встречаться ровно один раз. Уточните его через read_source.")
        updated = original[:start] + after + original[start + len(before):]
        self.update_source(dest, lambda temporary: temporary.write_bytes(updated.encode("utf-8")))
        return {"path": path, "changed": True}

    def attach_asset(self, path):
        asset = scoped_file(self.asset_root, path, ASSETS)
        asset.stat()
        dest = scoped_file(self.source, f"ModAssets/{path}", ASSETS)
        self.update_source(dest, lambda temporary: shutil.copyfile(asset, temporary))
        return {"path": dest.relative_to(self.source).as_posix(), "resource": resource_name(dest, self.source)}

    def update_source(self, destination, write):
        replace_file(destination, write)

    def import_tree(self, seed):
        extensions = {".cs", *ASSETS}
        incoming = source_files(seed, extensions)
        targets = [(path, scoped_file(self.source, path.relative_to(seed).as_posix(), extensions))
                   for path in incoming]
        existing = {path.relative_to(self.source).as_posix().casefold()
                    for path in source_files(self.source, extensions)}
        if any(target.relative_to(self.source).as_posix().casefold() in existing for _, target in targets):
            raise ValueError("Импорт пересекается с файлами в рабочей папке.")
        created = []
        try:
            for original, target in targets:
                target.parent.mkdir(parents=True, exist_ok=True)
                with original.open("rb") as data, target.open("xb") as destination:
                    created.append(target)
                    shutil.copyfileobj(data, destination)
        except OSError:
            for path in created:
                path.unlink(missing_ok=True)
            raise
        return len(created)

class Job(SourceFiles):
    def __init__(self):
        self.live_source = os.environ.get("MOD_ASSISTANT_LIVE_SOURCE") == "1"
        source = Path("/workspace-source") if self.live_source else JOB / "source"
        super().__init__(source, INPUT / "assets")
        if not self.live_source:
            self.source.mkdir()
        self.source_imported = (INPUT / "source").is_dir()
        if self.source_imported and not self.live_source:
            shutil.copytree(INPUT / "source", self.source, dirs_exist_ok=True)
        self.profile_data = json.loads((INPUT / "profile.json").read_text(encoding="utf-8"))
        self.profile_data["decompile_ready"] = DECOMPILER.is_file()
        self.artifact = JOB / "mod.zip"
        self.decompiled = None
        self.assemblies = {
            path.relative_to(INPUT).as_posix(): path
            for group in ("managed", "core", "plugins") for path in files(INPUT / group, {".dll"})
        }

    def game_profile(self):
        return self.profile_data

    def import_source(self):
        if self.live_source:
            raise ValueError("Импорт в рабочую папку выполняет хост.")
        if self.source_imported:
            raise ValueError("Исходники уже включены в задание.")
        incoming = INPUT / "source"
        if not incoming.is_dir():
            raise ValueError("Согласованная папка исходников не найдена в снимке.")
        originals = files(incoming, {".cs", *ASSETS})
        current = {p.relative_to(self.source).as_posix().casefold()
                   for p in self.source.rglob("*")}
        for path in originals:
            target = path.relative_to(incoming)
            if target.as_posix().casefold() in current:
                raise ValueError("Входные исходники пересекаются с уже созданными файлами.")
        with tempfile.TemporaryDirectory(dir=JOB) as directory:
            merged = Path(directory) / "merged"
            shutil.copytree(self.source, merged)
            shutil.copytree(incoming, merged, dirs_exist_ok=True)
            backup = Path(directory) / "prior"
            self.source.rename(backup)
            try:
                merged.rename(self.source)
            except OSError:
                backup.rename(self.source)
                raise
        self.source_imported = True
        self.artifact.unlink(missing_ok=True)
        return {"imported": len(originals)}

    def list_files(self, area, query):
        self.add_mod_assemblies()
        areas = {
            "assemblies": sorted(self.assemblies),
            "source": [p.relative_to(self.source).as_posix() for p in source_files(self.source, {".cs", *ASSETS})],
            "assets": [p.relative_to(INPUT / "assets").as_posix() for p in files(INPUT / "assets", ASSETS)],
        }
        if area not in areas:
            raise ValueError("Области поиска: assemblies, source, assets.")
        matches = [name for name in areas[area] if query.casefold() in name.casefold()]
        return {"files": matches[:100], "total": len(matches)}

    def assembly(self, path):
        self.add_mod_assemblies()
        if path in self.assemblies:
            return self.assemblies[path]
        requested = path.replace("\\", "/").casefold()
        matches = [target for identity, target in self.assemblies.items()
                   if identity.casefold() == requested or target.name.casefold() == requested]
        if len(matches) == 1:
            return matches[0]
        raise ValueError("Укажите точный assembly из search_symbols или list_files.")

    def search_symbols(self, query, assembly=""):
        self.add_mod_assemblies()
        if not query.strip() or len(query) > 160:
            raise ValueError("Длина запроса от 1 до 160 символов.")
        paths = [self.assembly(assembly)] if assembly else list(self.assemblies.values())
        if not paths:
            return {"matches": [], "skipped": [], "limitReached": False}
        paths.sort(key=lambda path: (path.parent.name == "core",
                                     framework_reference(path.name), path.as_posix()))
        status, result, error = command(["dotnet", INSPECTOR, "search", query.strip(), *paths])
        if status != 0:
            raise ValueError(f"Ошибка чтения метаданных: {error[:2000]}")
        return json.loads(result)

    def decompile_type(self, assembly, type_name, offset=0):
        if not TYPE_NAME.fullmatch(type_name) or offset < 0:
            raise ValueError("Укажите точное имя типа и неотрицательное смещение.")
        if not self.profile_data["decompile_ready"]:
            raise ValueError("ILSpy отсутствует в этом образе. Пересоберите образ с WITH_ILSPY=1.")
        target = self.assembly(assembly)
        key = (assembly, type_name)
        if self.decompiled is None or self.decompiled[0] != key:
            self.decompiled = None
            directories = self.resolver_dirs(target)
            status, result, error = command(["dotnet", DECOMPILER, target, type_name,
                                             *(path for path in directories if path.is_dir())],
                                            DECOMPILE_LIMIT, require_complete=True)
            if status != 0:
                raise ValueError(f"ILSpy не смог декомпилировать тип: {error[:2500]}")
            self.decompiled = (key, result)
        response = page(self.decompiled[1], offset, length=5000)
        response["assembly"] = target.relative_to(INPUT).as_posix()
        response["capture_limit_reached"] = False
        return response

    def add_mod_assemblies(self):
        for path in files(INPUT / "mod", {".dll"}):
            self.assemblies[path.relative_to(INPUT).as_posix()] = path

    def resolver_dirs(self, target):
        return dict.fromkeys([target.parent, INPUT / "managed", INPUT / "core",
                              *[path.parent for key, path in self.assemblies.items() if key.startswith("mod/")]])

    def select_mod_assembly(self, assembly):
        target = self.assembly(assembly)
        if not assembly.startswith("mod/"):
            raise ValueError("Выберите DLL из открытого мода (ID mod/…).")
        status, result, error = command(["dotnet", INSPECTOR, "verify-plugin", target])
        if status != 0 or not json.loads(result)["plugins"]:
            raise ValueError("В выбранной DLL не найден плагин BepInEx: " + error[:600])
        self.mod_assembly = assembly
        self.invalidate_build()
        return {"assembly": assembly, "name": target.stem}

    def recover_mod_source(self, assembly):
        if not self.profile_data["decompile_ready"]:
            raise ValueError("ILSpy отсутствует в образе сборки.")
        self.select_mod_assembly(assembly)
        target = self.assembly(assembly)
        status, result, error = command(["dotnet", DECOMPILER, target, "--mod-sources",
                                         *(path for path in self.resolver_dirs(target) if path.is_dir())],
                                        2 * 1024 * 1024, require_complete=True)
        if status != 0 or not result.strip():
            raise ValueError("ILSpy не восстановил исходники мода: " + error[:1800])
        return {"content": base64.b64encode(result.encode("utf-8")).decode("ascii")}

    def export_decompiled(self, assembly, type_name):
        if self.decompiled is None or self.decompiled[0] != (assembly, type_name):
            raise ValueError("Запрошенный исходник отсутствует в результатах декомпиляции.")
        return {"content": base64.b64encode(self.decompiled[1].encode("utf-8")).decode("ascii")}

    def invalidate_build(self):
        self.artifact.unlink(missing_ok=True)
        return {}

    def update_source(self, destination, write):
        self.invalidate_build()
        super().update_source(destination, write)

    def build_bepinex(self, name):
        self.artifact.unlink(missing_ok=True)
        name = build_name(name)
        scoped_file(JOB, f"{name}.dll", {".dll"})
        if not self.profile_data["build_supported"]:
            raise ValueError("Сборка поддерживает Unity Mono с установленным BepInEx 5.")
        package_root = INPUT / "mod"
        selected = getattr(self, "mod_assembly", None)
        mod_target = self.assembly(selected) if selected else None
        if (package_root / ".komoder-package-format").exists() and not mod_target:
            self.add_mod_assemblies()
            if any(key.startswith("mod/") for key in self.assemblies):
                raise ValueError("Выберите заменяемую DLL через select_mod_assembly или recover_mod_source.")
        if mod_target and name != build_name(mod_target.stem):
            raise ValueError(f"Для пересборки используйте исходное имя DLL: {mod_target.stem}.")
        sources = source_files(self.source, {".cs"})
        if not sources:
            raise ValueError("Для сборки нужен хотя бы один .cs-файл.")
        assets = source_files(self.source, ASSETS)
        if sum(item.stat().st_size for item in [*sources, *assets]) > 24 * 1024 * 1024:
            raise ValueError("Лимит для исходников и ресурсов плагина — 24 МиБ.")
        resources = {resource_name(asset, self.source): asset for asset in assets}
        if len(resources) != len(assets):
            raise ValueError("Имена встроенных ресурсов совпадают.")
        native_helpers = {"System.EnterpriseServices.Wrapper.dll", "System.EnterpriseServices.Thunk.dll"}
        refs = sorted(path for path in [*FRAMEWORK.glob("*.dll"), *FRAMEWORK.glob("Facades/*.dll")]
                      if path.name not in native_helpers)
        if not refs:
            raise ValueError("В образе отсутствуют эталонные сборки .NET Framework 4.7.2.")
        framework_names = {path.name.casefold() for path in refs}
        game_refs = [path for key, path in self.assemblies.items()
                     if (key.startswith("managed/") and path.name.casefold() not in framework_names)
                     or key.casefold() in {"core/bepinex.dll", "core/0harmony.dll"}]
        if mod_target:
            existing_refs = framework_names | {ref.name.casefold() for ref in game_refs} | {mod_target.name.casefold()}
            game_refs += [path for key, path in self.assemblies.items()
                          if key.startswith("mod/") and path.name.casefold() not in existing_refs]
        status, references, error = command(["dotnet", INSPECTOR, "managed", *game_refs])
        if status != 0:
            raise ValueError(f"Не удалось прочитать зависимости: {error[:2500]}")
        game_refs = json.loads(references)
        compiler = next(SDK.glob("8.*/Roslyn/bincore/csc.dll"), None)
        if compiler is None:
            raise ValueError("В образе отсутствует компилятор Roslyn из .NET 8 SDK.")
        with tempfile.TemporaryDirectory(dir=JOB) as directory:
            dll = Path(directory) / f"{name}.dll"
            status, output, error = command([
                "dotnet", str(compiler), "-nologo", "-nostdlib+", "-target:library",
                "-deterministic+", "-optimize+", "-langversion:latest", f"-out:{dll}",
                *(f"-reference:{ref}" for ref in [*refs, *game_refs]),
                *(f"-resource:{path},{resource}" for resource, path in resources.items()),
                *map(str, sources),
            ])
            diagnostics = (output + error)[-10000:]
            if status != 0 or not dll.is_file():
                return {"compiled": False, "diagnostics": diagnostics}
            status, inspection, error = command(["dotnet", INSPECTOR, "verify-plugin", str(dll)])
            if status != 0:
                return {"compiled": True, "packaged": False, "diagnostics": error[:3000]}
            plugin = json.loads(inspection)
            if not plugin["plugins"]:
                return {"compiled": True, "packaged": False, "diagnostics": "В сборке нет класса с атрибутом BepInPlugin."}
            with dll.open("rb") as stream:
                checksum = hashlib.file_digest(stream, "sha256").hexdigest()
            metadata = {
                "name": name,
                "game": self.profile_data["name"],
                "plugins": plugin["plugins"],
                "sha256": checksum,
                "compiled": True,
                "loaded_in_game": None,
                "behavior_verified": None,
            }
            package = Path(directory) / "mod.zip"
            with zipfile.ZipFile(package, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                report = "build-report.json"
                marker = package_root / ".komoder-package-format"
                if mod_target and marker.read_text(encoding="ascii") == "zip":
                    entries = [path for path in sorted(package_root.rglob("*")) if path.is_file() and path != marker]
                    for entry in entries:
                        archive.write(dll if entry == mod_target else entry, entry.relative_to(package_root).as_posix())
                    names = {path.relative_to(package_root).as_posix().casefold() for path in entries}
                    while report in names:
                        report = "komoder-" + report
                    metadata["install_path"] = mod_target.relative_to(package_root).as_posix()
                else:
                    metadata["install_path"] = f"BepInEx/plugins/{name}/{dll.name}"
                    archive.write(dll, metadata["install_path"])
                archive.writestr(report, json.dumps(metadata, ensure_ascii=False, indent=2))
                if not self.live_source:
                    for path in [*sources, *assets]:
                        archive.write(path, "source/" + path.relative_to(self.source).as_posix())
            package.replace(self.artifact)
        return {"compiled": True, "packaged": True, "diagnostics": diagnostics, **metadata}

    def export(self):
        if not self.artifact.is_file():
            return {}
        if self.artifact.stat().st_size > EXPORT_LIMIT:
            raise ValueError("Архив превышает предел экспорта.")
        return {"zip": base64.b64encode(self.artifact.read_bytes()).decode("ascii")}


def resource_name(path, source):
    return "ModResource." + path.relative_to(source).as_posix().replace("/", ".")


def framework_reference(name):
    lower = name.casefold()
    return (lower in {"mscorlib.dll", "netstandard.dll", "microsoft.csharp.dll", "system.dll"}
            or lower.startswith("system."))


def page(content, offset, length=RESULT_LIMIT):
    result = content[offset:offset + length]
    return {"text": result, "offset": offset, "next_offset": offset + len(result)
            if offset + len(result) < len(content) else None,
            "capture_limit_reached": len(content.encode("utf-8")) >= 255990}


def main():
    job = Job()
    methods = {
        "game_profile": job.game_profile, "list_files": job.list_files,
        "search_symbols": job.search_symbols, "decompile_type": job.decompile_type,
        "read_source": job.read_source, "search_source": job.search_source,
        "write_source": job.write_source, "patch_source": job.patch_source,
        "attach_asset": job.attach_asset, "build_bepinex": job.build_bepinex,
        "_export": job.export,
        "_export_decompiled": job.export_decompiled,
        "_select_mod_assembly": job.select_mod_assembly,
        "_recover_mod_source": job.recover_mod_source,
        "_import_source": job.import_source,
        "_invalidate_build": job.invalidate_build,
    }
    for line in sys.stdin:
        try:
            request = json.loads(line)
            response = {"ok": True, "result": methods[request["name"]](**request["arguments"])}
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
            response = {"ok": False, "error": str(error)}
        print(json.dumps(response, ensure_ascii=True), flush=True)


if __name__ == "__main__":
    main()

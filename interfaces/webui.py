"""Local browser interface for the existing assistant runtime."""

import argparse
import base64
from dataclasses import dataclass, field
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit
import uuid
import webbrowser
from contextlib import ExitStack, contextmanager
from datetime import datetime

from core.assistant import HERE, Ollama, call_tool, export, job, run_agent, schema, validate_tool
from core.cancellation import RunStopped, StopSignal
from sandbox.scope import ASSETS, MAX_INPUT, MAX_ENTRIES, RESERVED, Snapshot, check_entry, owner_directory, safe_component
from sandbox.worker import scoped_file, source_files
from tools.history import ABSENT, History, TrackedSources, inspect
from tools.git_tools import invoke as git_operation
from core.state import Store
from core.local_secrets import Secrets
from core.gateway import Gateway, GatewayModel
from core.chat_context import compact_chat, load_work_checkpoint, record_work_result
from core.instructions import Instructions
from tools.project_tools import Project
from tools import native_tools
from tools import player_marker
from tools import mod_install
from tools import bepinex_setup
from tools import folder_access
from interfaces.telegram_channel import Telegram
from tools.mcp_client import validate_servers
from core.managed_proxy import ManagedProxy
from tools.mod_package import components as mod_path_parts, list_packages, stage_package
from tools.project_paths import canonical_relative

ROLE_NAMES = {"game": "Папка игры", "workspace": "Рабочий проект · чтение и запись",
              "source": "Импорт исходников · чтение", "assets": "Готовые ресурсы",
              "mods": "Готовый мод ZIP или DLL · чтение"}
OUTPUT_NAMES = {"work": "Общая рабочая папка Комодера", "decompiled": "Исходники декомпиляции",
                "artifacts": "Готовые сборки"}
ACCESS_DEFAULTS = {"allow_permanent": True, "prompt_sources": False, "prompt_outputs": False}
ACCESS_NAMES = {"allow_permanent": "Разрешать постоянные разрешения",
                "prompt_sources": "Спрашивать доступ к исходникам для каждого поручения",
                "prompt_outputs": "Спрашивать перед сохранением результатов каждого поручения"}
COMMANDS = {
    "write_file": "Записать файл проекта",
    "edit_file": "Изменить файл проекта",
    "decompile_type": "Декомпилировать .NET-класс",
    "write_source": "Записать C# в рабочую папку",
    "patch_source": "Изменить C# в рабочей папке",
    "attach_asset": "Встроить готовый ресурс",
    "build_bepinex": "Собрать плагин и ZIP",
    "recover_mod_source": "Декомпилировать мод в рабочие исходники",
    "import_mod_sources": "Скопировать исходники мода в рабочий проект",
    "extract_file_range": "Сохранить фрагмент двоичного файла",
}
SOURCE_COMMANDS = {"read_source", "search_source", "write_source", "patch_source", "attach_asset"}
SOURCE_WRITES = {"write_source", "patch_source", "attach_asset"}
EXTRA_TOOLS = {
    "git_status": ("Показать ветку, изменения рабочей папки и индекс Git.", schema()),
    "git_diff": ("Показать рабочий и staged diff. Передай список файлов или [] для всего проекта.",
                 schema(paths={"type": "array", "items": {"type": "string"}, "maxItems": 32})),
    "git_init": ("Запросить создание локального репозитория в рабочей папке.", schema()),
    "git_commit": ("Предложить локальный коммит выбранных файлов. Владелец подтверждает diff в интерфейсе.",
                   schema(paths={"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 32},
                          message={"type": "string"})),
    "list_versions": ("Последние версии файлов этого чата и рабочей папки.", schema()),
    "restore_version": ("Показать владельцу карточку отката одной версии. Решение принимает владелец.",
                        schema(version={"type": "integer", "minimum": 1})),
    "request_folder_access": (
        "Запросить папку исходников, ресурсов или готового мода. Путь выбирает владелец.",
        schema(role={"type": "string", "enum": ["source", "assets", "mods"]}, reason={"type": "string"}),
    ),
    "read_external_text": (
        "Прочитать указанный владельцем текстовый файл вне рабочей папки. "
        "Подтверждение действует только для точного пути. offset — позиция в тексте, начни с 0.",
        schema(path={"type": "string"}, reason={"type": "string"}, offset={"type": "integer", "minimum": 0}),
    ),
}
MOD_TOOLS = {
    "bind_folder": ("Связать указанный владельцем абсолютный путь с задачей, запросив доступ. "
                    "role: game, mods, workspace, source или assets. mode: read или write.",
                    schema(role={"type": "string"}, path={"type": "string"}, mode={"type": "string"})),
    "list_folder_grants": ("Показать папки с разрешённым доступом, их назначения и каталог C# этого чата.", schema()),
    "list_mod_packages": ("Список ZIP и DLL в корне разрешённой папки готовых модов.", schema()),
    "open_mod": ("Распаковать выбранный ZIP или открыть DLL из папки готового мода. path относительный.",
                 schema(path={"type": "string"})),
    "select_mod_assembly": ("Выбрать заменяемую DLL из открытого мода для сборки. assembly — ID mod/… .",
                            schema(assembly={"type": "string"})),
    "recover_mod_source": ("Декомпилировать плагин BepInEx из открытой DLL в новый .cs в пустом рабочем проекте.",
                           schema(assembly={"type": "string"}, path={"type": "string"})),
    "import_mod_sources": ("Импортировать C# и поддерживаемые ресурсы из папки открытого ZIP. path='.' для корня.",
                           schema(path={"type": "string"})),
    "install_bepinex": ("Предложить владельцу установку собранного мода текущего поручения. "
                        "Вызывай только если владелец попросил установить мод.", schema()),
    "export_bepinex": ("Сохранить ZIP сборки по явно указанному владельцем абсолютному пути .zip.",
                       schema(path={"type": "string"})),
}
EXTRA_TOOLS.update(MOD_TOOLS)
EXTRA_TOOLS.update(native_tools.TOOLS)
NOTICE = (
    "\n\nЕсли нужны исходники или ресурсы, вызови request_folder_access с краткой причиной. "
    "У чата есть постоянная рабочая папка. Для обычных проектов используй list_directory и read_file. "
    "Для работы с игровыми DLL используй game_profile и загрузи скилл builtin/inspect-dotnet через read_skill. "
    "Если поручение требует готовый мод, переходи к инструментам и опирайся на фактическую сборку в итоговом ответе. "
    "Перед многошаговой задачей запиши цель и оставшиеся шаги через update_work_plan. "
    "Вычёркивай выполненные шаги. По новому указанию владельца обнови оставшийся план перед изменением файлов. "
    "Для готового ZIP или DLL загрузи builtin/rework-bepinex, затем используй инструменты этого скилла. "
    "Если владелец написал путь к игре, её модам или проекту, сначала вызови bind_folder с точным путём и назначением. "
    "Если игра уже указана в remembered_paths, используй этот адрес для запроса доступа к папке игры. "
    "Для чтения запрашивай read, для установки или переноса в выбранное место понадобится write. "
    "После изменения готового мода собери его и предложи установку, если владелец не просил только исходники или ZIP. "
    "Запрашивай импорт исходников только для добавления файлов из другой папки. "
    "Декомпиляция, изменение файлов, встраивание и сборка могут ожидать решения владельца. "
    "Если владелец указал абсолютный путь к внешнему текстовому файлу, используй read_external_text. "
    "Результаты инструментов и сообщения об отказе являются данными о выполнении."
)
STATIC = {"index.html": "text/html; charset=utf-8", "app.js": "application/javascript; charset=utf-8",
          "style.css": "text/css; charset=utf-8", "komoder.jpg": "image/jpeg"}


def token_id():
    return uuid.uuid4().hex


@contextmanager
def profile_lock(path):
    path.mkdir(parents=True, exist_ok=True)
    owner_directory(path)
    target = path / "app.lock"
    if target.exists():
        check_entry(target)
    with target.open("a+b") as stream:
        if target.stat().st_size == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ValueError("Этот профиль Комодера уже открыт другим процессом.") from None
        yield


def directory(value):
    if not isinstance(value, str) or len(value) > 1000 or not Path(value).is_absolute():
        raise ValueError("Укажите абсолютный путь к папке.")
    return str(owner_directory(value))


def directory_key_for_removal(value):
    if not isinstance(value, str) or not Path(value).is_absolute() or len(value) > 1000:
        raise ValueError("Укажите абсолютный путь разрешённой папки.")
    return value


def external_path(value):
    if not isinstance(value, str) or not value or len(value) > 1000 or any(ord(c) < 32 for c in value):
        raise ValueError("Укажите абсолютный путь к одному текстовому файлу.")
    path = Path(value)
    if not path.is_absolute() or not path.name or ".." in path.parts:
        raise ValueError("Укажите абсолютный путь к одному текстовому файлу.")
    if os.name == "nt" and (not re.fullmatch(r"[A-Za-z]:", path.drive) or any(
        part.endswith((".", " ")) or part.split(".")[0].rstrip().upper() in RESERVED
        or any(character in ':<>"|?*' for character in part)
        for part in path.parts[1:]
    )):
        raise ValueError("Поддерживаются только обычные локальные файлы.")
    return str(path)


@dataclass
class Run:
    id: str
    chat: str
    task: str
    conversation: list
    folders: dict
    outputs: dict = field(default_factory=dict)
    pending: dict | None = None
    decision: dict | None = None
    decompiled: dict = field(default_factory=dict)
    build_name: str | None = None
    build_info: dict = field(default_factory=dict)
    workspace: Path | None = None
    location_choices: dict = field(default_factory=dict)
    folder_grants: dict = field(default_factory=dict)
    denied_folder_access: set = field(default_factory=set)
    requested_folders: dict = field(default_factory=dict)
    opened_mod: dict = field(default_factory=dict)
    package_index: dict = field(default_factory=dict)
    prepared_mod: dict = field(default_factory=dict)
    install_result: dict = field(default_factory=dict)
    target_mods: str | None = None
    install_offered: bool = False
    linked_projects: dict = field(default_factory=dict)
    exported_mod: str | None = None
    completed_files: dict = field(default_factory=dict)
    stop: StopSignal = field(default_factory=StopSignal)
    completed_steps: list = field(default_factory=list)


class GameWorker:
    def __init__(self, owner, run, stack):
        self.owner, self.run, self.stack = owner, run, stack
        self.workspace = run.workspace
        self.worker = None

    def ensure(self):
        if self.worker is not None:
            return self.worker
        run = self.run
        if "game" not in run.folders:
            self.owner.request_game_folder(run)
        self.owner.check_workspace_location(self.workspace, run.folders["game"])
        source = run.folders.get("source")
        if run.folders.get("workspace") or source_files(self.workspace, {".cs", *ASSETS}):
            source = None
        if source and self.owner.policy["prompt_sources"]:
            self.owner.authorize_location(run, "source", source, "Чтение исходников для импорта.")
        args = argparse.Namespace(game=run.folders["game"], source=source,
                                  assets=run.folders.get("assets"), analyze_plugins=False)
        worker = self.stack.enter_context(job(args, workspace=self.workspace, stop=run.stop))
        self.worker = worker
        seed = worker.snapshot / "source"
        if seed.is_dir():
            count = self.owner.tracked(run, worker).import_tree(seed)
            self.owner.event(run, f"Начальный импорт · {count} файлов")
        return worker

    @property
    def snapshot(self):
        return self.ensure().snapshot

    def exchange(self, name, args):
        return self.ensure().exchange(name, args)


def folder_component(value, fallback):
    normalized = re.sub(r"[^A-Za-z0-9А-Яа-яЁё._ -]+", "-", value).strip(". -")[:58].rstrip(". ")
    # safe_component also rejects reserved Windows device names.
    ascii_name = re.sub(r"[^\x00-\x7f]", "x", normalized)
    return normalized if normalized and safe_component(ascii_name) else fallback


def pick_folder(title, initial):
    command = [sys.executable, str(Path(__file__).with_name("folder_picker.py")), title, initial or ""]
    try:
        process = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace",
                                 check=False, timeout=300,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired as error:
        raise ValueError("Окно выбора папки закрыто по тайм-ауту.") from error
    if process.returncode != 0:
        raise ValueError("Не удалось открыть системное окно выбора папки. Проверьте компонент Tk в Python.")
    selected = json.loads(process.stdout)
    return directory(selected) if selected else None


class Workspace:
    def __init__(self, path, settings):
        self.path = path
        self.path.mkdir(parents=True, exist_ok=True)
        owner_directory(self.path)
        self.artifacts = self.path / "artifacts"
        self.artifacts.mkdir(exist_ok=True)
        owner_directory(self.artifacts)
        self.settings = settings
        self.condition = threading.Condition()
        self.history = History(self.path / "versions.sqlite3")
        self.install_reviews = {}
        self.loader_reviews = {}
        self.launch_reviews = {}
        self.store = Store(self.path / "harness.sqlite3")
        self.secrets = Secrets(self.path)
        defaults = {"model":settings.model,
                    "base_url":f"http://127.0.0.1:{getattr(settings, 'ollama_port', 11434)}",
                    "context":getattr(settings, "context", 16384)}
        self.proxy = ManagedProxy(self.store, self.secrets, self.path)
        self.gateway = Gateway(self.store, defaults, self.secrets, self.proxy)
        self.telegram = Telegram(self)
        self.queue_thread = None
        self.picker_lock = threading.Lock()
        self.file = self.path / "chats.json"
        self.output_file = self.path / "output-folders.json"
        self.access_file = self.path / "access-policy.json"
        stored_policy = json.loads(self.access_file.read_text(encoding="utf-8")) if self.access_file.exists() else {}
        self.policy = {key: stored_policy.get(key, default) for key, default in ACCESS_DEFAULTS.items()}
        self.session_grants = {}
        self.output_folders = (json.loads(self.output_file.read_text(encoding="utf-8"))
                               if self.output_file.exists() else {})
        self.chats = json.loads(self.file.read_text(encoding="utf-8")) if self.file.exists() else {}
        self.active = {}
        self.closed = False
        for chat in self.chats.values():
            if chat["status"] in {"running", "waiting", "stopping"}:
                chat["status"] = "error"
                chat["messages"].append({"role": "notice", "text": "Предыдущий запуск прерван. Поручение можно отправить снова."})
        with self.store.db() as db:
            db.execute("UPDATE tasks SET state='interrupted' WHERE state='running'")
        if self.chats:
            self.save()
        else:
            self.new_chat()

    def save(self):
        self.save_json(self.file, self.chats)

    def access_policy(self, updates=None):
        with self.condition:
            if updates is not None:
                if self.active:
                    raise ValueError("Сначала завершите активные поручения.")
                if not updates or any(key not in ACCESS_DEFAULTS or type(value) is not bool
                                      for key, value in updates.items()):
                    raise ValueError("Неизвестная настройка доступа.")
                policy = self.policy | updates
                self.save_json(self.access_file, policy)
                self.policy = policy
            return dict(self.policy)

    def session(self, chat_id):
        return self.session_grants.setdefault(chat_id, {"folders": {}, "commands": set(), "files": {}, "locations": {}, "roots": {}})

    def effective_folders(self, chat_id):
        saved = self.chats[chat_id]["folders"] if self.policy["allow_permanent"] else {}
        bindings = self.chats[chat_id].get("folder_roles", {})
        roots = self.folder_grants(chat_id)
        enabled = {role: path for role, path in bindings.items()
                   if folder_access.allowed(roots, path, folder_access.INTENT[role])}
        return saved | self.session(chat_id)["folders"] | enabled

    def folder_grants(self, chat_id, run=None):
        chat = self.chats[chat_id]
        session = self.session(chat_id)
        saved = chat.get("folder_grants", {}) if self.policy["allow_permanent"] else {}
        roots = list(saved.items()) + list(session["roots"].items())
        legacy = (chat["folders"] if self.policy["allow_permanent"] else {}) | session["folders"]
        roots += [(path, folder_access.INTENT[role]) for role, path in legacy.items()]
        if run:
            roots += list(run.folder_grants.items())
            if run.workspace:
                roots.append((str(run.workspace), "write"))
            if run.outputs.get("work"):
                work = Path(run.outputs["work"]) / run.chat
                if work.is_dir():
                    roots.append((str(owner_directory(work)), "write"))
        return roots

    def visible_folder_grants(self, chat_id):
        chat, session = self.chats[chat_id], self.session(chat_id)
        scopes = []
        if self.policy["allow_permanent"]:
            scopes.append(("permanent", chat.get("folder_grants", {}), chat["folders"]))
        scopes.append(("session", session["roots"], session["folders"]))
        rows = {}
        for scope, roots, legacy in scopes:
            for path, mode in [*roots.items(), *((path, folder_access.INTENT[role]) for role, path in legacy.items())]:
                key = folder_access.path_key(path)
                if key not in rows or mode == "write":
                    rows[key] = {"path": path, "mode": mode, "scope": scope}
        return list(rows.values())

    def save_folder_grant(self, chat_id, path, mode, scope):
        path = str(folder_access.directory(path)) if mode else directory_key_for_removal(path)
        chat, session = self.chats[chat_id], self.session(chat_id)
        permanent = chat.setdefault("folder_grants", {})
        temporary = session["roots"]
        persistent = self.persistent_scope(scope) if mode in folder_access.MODES else False
        for roots in (permanent, temporary):
            for key in list(roots):
                if folder_access.path_key(key) == folder_access.path_key(path):
                    roots.pop(key)
        for roles in (chat["folders"], session["folders"]):
            for role, value in list(roles.items()):
                if folder_access.path_key(value) == folder_access.path_key(path):
                    chat.setdefault("folder_roles", {}).setdefault(role, value)
                    roles.pop(role)
        if mode in folder_access.MODES:
            (permanent if persistent else temporary)[path] = mode
        self.save()

    def effective_commands(self, chat_id):
        saved = self.chats[chat_id]["commands"] if self.policy["allow_permanent"] else []
        return set(saved) | self.session(chat_id)["commands"]

    def persistent_scope(self, scope):
        if scope not in {"session", "permanent"}:
            raise ValueError("Неизвестный срок разрешения.")
        if scope == "permanent" and not self.policy["allow_permanent"]:
            raise ValueError("Постоянные разрешения отключены в настройках.")
        return scope == "permanent"

    def remember_folder(self, chat_id, role, path, scope):
        persistent = self.persistent_scope(scope)
        folders = self.chats[chat_id]["folders"]
        temporary = self.session(chat_id)["folders"]
        folders.pop(role, None)
        temporary.pop(role, None)
        (folders if persistent else temporary)[role] = path
        self.chats[chat_id].setdefault("folder_roles", {})[role] = path
        self.save()

    def save_json(self, target, contents):
        with tempfile.NamedTemporaryFile(dir=self.path, suffix=".tmp", delete=False,
                                         mode="w", encoding="utf-8") as temp:
            temporary = Path(temp.name)
            json.dump(contents, temp, ensure_ascii=False)
        try:
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)

    def new_chat(self):
        with self.condition:
            chat_id = token_id()
            self.chats[chat_id] = {"id": chat_id, "title": "Новый чат", "messages": [], "folders": {},
                                   "commands": [], "status": "idle", "events": [], "updated": time.time()}
            self.save()
            return chat_id

    def view(self, chat_id=None):
        with self.condition:
            if chat_id is None:
                return [{key: c[key] for key in ("id", "title", "status", "updated")}
                        for c in sorted(self.chats.values(), key=lambda c: c["updated"], reverse=True)]
            chat = self.chats[chat_id]
            run = self.active.get(chat_id)
            temporary = self.session(chat_id)
            folders = self.effective_folders(chat_id)
            commands = self.effective_commands(chat_id)
            files = (chat.get("external_files", {}) if self.policy["allow_permanent"] else {}) | temporary["files"]
            working = (str(run.workspace) if run and run.workspace else
                       folders.get("workspace") or chat.get("last_workspace"))
            visible = {key: value for key, value in chat.items() if key not in {"external_files", "locations", "folder_grants"}}
            return json.loads(json.dumps({
                **visible, "folders": folders, "commands": sorted(commands),
                "folder_scopes": {key: "session" if key in temporary["folders"] else "permanent" for key in folders},
                "folder_grants": self.visible_folder_grants(chat_id),
                "command_scopes": {key: "session" if key in temporary["commands"] else "permanent" for key in commands},
                "external_access": [{"path": path, "scope": "session" if key in temporary["files"] else "permanent"}
                                    for key, path in files.items()],
                "pending": run.pending if run else None, "working_path": working,
                "active_run_id": run.id if run else None,
            }))

    def recent_messages(self, chat_id, limit):
        with self.condition:
            chat = self.chats[chat_id]
            messages = []
            for message in reversed(chat["messages"]):
                if len(messages) >= limit:
                    break
                if message["role"] in {"user", "assistant"}:
                    messages.append((message["role"], message["text"]))
            return chat["title"], messages[::-1]

    def configure(self, chat_id, data):
        with self.condition:
            chat = self.chats[chat_id]
            if chat_id in self.active:
                raise ValueError("Во время поручения используйте карточку запроса доступа.")
            kind = data.get("kind")
            item = data.get("item")
            scope = data.get("scope", "permanent")
            if kind == "folder" and item in ROLE_NAMES:
                if data.get("path") is None:
                    chat["folders"].pop(item, None)
                    self.session(chat_id)["folders"].pop(item, None)
                    chat.get("folder_roles", {}).pop(item, None)
                else:
                    self.remember_folder(chat_id, item, directory(data["path"]), scope)
                    return
            elif kind == "grant" and data.get("mode") in ("read", "write", None):
                self.save_folder_grant(chat_id, data.get("path"), data.get("mode"), scope)
                return
            elif kind == "forget_role" and item in ROLE_NAMES:
                chat.get("folder_roles", {}).pop(item, None)
                temporary = self.session(chat_id)
                for roles, grants in ((chat["folders"], chat.setdefault("folder_grants", {})),
                                      (temporary["folders"], temporary["roots"])):
                    old = roles.pop(item, None)
                    if old:
                        mode = folder_access.INTENT[item]
                        if mode == "write" or old not in grants:
                            grants[old] = mode
            elif kind == "command" and item in COMMANDS and type(data.get("allowed")) is bool:
                commands = set(chat["commands"])
                temporary = self.session(chat_id)["commands"]
                if data["allowed"]:
                    persistent = self.persistent_scope(scope)
                    commands.discard(item)
                    temporary.discard(item)
                    (commands if persistent else temporary).add(item)
                else:
                    commands.discard(item)
                    temporary.discard(item)
                chat["commands"] = sorted(commands)
            elif kind == "file" and data.get("allowed") is False:
                key = os.path.normcase(external_path(item))
                chat.get("external_files", {}).pop(key, None)
                self.session(chat_id)["files"].pop(key, None)
            else:
                raise ValueError("Неизвестное разрешение.")
            self.save()

    def outputs(self):
        with self.condition:
            work = self.output_folders.get("work")
            return {**{"work": str(self.path / "work"), "decompiled": work or str(self.path / "decompiled"),
                       "artifacts": work or str(self.artifacts)},
                    **self.output_folders, "custom": sorted(self.output_folders)}

    def services(self, updates=None):
        if updates is not None:
            with self.condition:
                if self.active:
                    raise ValueError("Настройки можно изменить после завершения поручения.")
                if set(updates)-{"gateway","llm_key","telegram","mcp_servers","otlp_endpoint","search_provider","search_key"}:
                    raise ValueError("Неизвестная настройка.")
                if "gateway" in updates:
                    config = dict(updates["gateway"])
                    if config.get("provider", self.gateway.config()["provider"]) == "managed_litellm":
                        config |= self.proxy.connection(require_ready=False)
                    self.gateway.config(config)
                if "llm_key" in updates:
                    self.secrets.write("llm",updates["llm_key"])
                if "search_provider" in updates:
                    if updates["search_provider"] not in ("duck", "brave"):
                        raise ValueError("Выберите DuckDuckGo или Brave Search.")
                    self.store.put("search_provider", updates["search_provider"])
                if "search_key" in updates:
                    self.secrets.write("brave", updates["search_key"])
                if "telegram" in updates:
                    self.telegram.config(updates["telegram"])
                if "mcp_servers" in updates:
                    self.store.put("mcp_servers",validate_servers(updates["mcp_servers"]))
                if "otlp_endpoint" in updates:
                    endpoint=updates["otlp_endpoint"]
                    parsed=urlsplit(endpoint)
                    if endpoint and (parsed.hostname not in {"127.0.0.1","localhost","::1"} or parsed.scheme!="http"
                                     or parsed.username or parsed.password):
                        raise ValueError("Для OTLP задайте локальный HTTP-приёмник.")
                    self.store.put("otlp_endpoint",endpoint)
        return {"gateway":self.gateway.config(),"llm_key_set":bool(self.secrets.read("llm")),
                "telegram":self.telegram.config(),"mcp_servers":self.store.get("mcp_servers",[]),
                "otlp_endpoint":self.store.get("otlp_endpoint",""),
                "search_provider":self.store.get("search_provider","duck"),
                "search_key_set":bool(self.secrets.read("brave"))}

    def proxy_action(self, data):
        with self.condition:
            if self.active or any(task["state"] == "running" for task in self.store.tasks()):
                raise ValueError("Управление LiteLLM доступно после завершения поручения.")
            if set(data) - {"action", "config", "key"}:
                raise ValueError("Неизвестный параметр LiteLLM.")
            action = data.get("action")
            if action not in {"save", "start", "stop"}:
                raise ValueError("Неизвестное действие LiteLLM.")
            if action == "stop":
                self.proxy.stop()
            else:
                self.proxy.configure(data.get("config", {}), data.get("key"))
                if action == "start":
                    self.proxy.start()
                # This owner action selects the managed route for all interfaces.
                self.gateway.config(self.proxy.connection(require_ready=False))
            return self.proxy.snapshot()

    def authorize_command(self, run, name, reason):
        with self.condition:
            allowed = name in self.effective_commands(run.chat)
        if allowed:
            return
        decision = self.ask(run, kind="command", item=name, reason=reason)
        choice = decision["choice"]
        if choice == "deny":
            raise PermissionError("Владелец отклонил операцию.")
        with self.condition:
            if choice == "session":
                self.session(run.chat)["commands"].add(name)
            elif choice == "permanent":
                self.chats[run.chat]["commands"].append(name)
                self.save()

    def configure_output(self, item, value):
        if not isinstance(item, str) or item not in OUTPUT_NAMES:
            raise ValueError("Неизвестный каталог результатов.")
        selected = directory(value) if value is not None else None
        with self.condition:
            updated = dict(self.output_folders)
            if selected is None:
                updated.pop(item, None)
            else:
                updated[item] = selected
            if item in {"work", "decompiled"} and updated != self.output_folders:
                for chat_id, chat in self.chats.items():
                    run = Run("", chat_id, "", [], self.effective_folders(chat_id), outputs=dict(self.output_folders))
                    self.keep_last_activity(chat)
                    self.recover_saved_decompilation(run, chat)
                self.save()
            self.save_json(self.output_file, updated)
            self.output_folders = updated

    def choose_folder(self, data):
        kind, item = data.get("kind"), data.get("item")
        if not isinstance(item, str):
            raise ValueError("Неизвестное назначение папки.")
        if kind == "output" and item in OUTPUT_NAMES:
            title = OUTPUT_NAMES[item]
            initial = self.outputs()[item]
        elif kind == "input" and item in ROLE_NAMES:
            title = ROLE_NAMES[item]
            initial = self.view(data.get("chat"))["folders"].get(item) if isinstance(data.get("chat"), str) else None
        elif kind == "grant":
            title, initial = "Разрешить доступ к папке и её подпапкам", None
        else:
            raise ValueError("Неизвестное назначение папки.")
        if not self.picker_lock.acquire(blocking=False):
            raise ValueError("Окно выбора папки уже открыто.")
        try:
            return pick_folder(title, initial if initial and Path(initial).is_dir() else None)
        finally:
            self.picker_lock.release()

    def output_directory(self, run, kind, *, per_run=True, create=True):
        configured = run.outputs.get(kind)
        work = run.outputs.get("work")
        use_work = bool(work and (not per_run or not configured))
        if use_work:
            configured = work
            root = owner_directory(work)
            parts = (run.chat, kind, run.id) if per_run else (run.chat,)
        elif configured:
            root = owner_directory(configured)
        else:
            root = owner_directory(self.path) / kind
        game_path = run.folders.get("game")
        game = folder_component(Path(game_path).name, "game") if game_path else "Projects"
        with self.condition:
            current_chat = self.chats[run.chat]
            title = current_chat["title"]
            if kind == "decompiled" and not game_path and current_chat.get("decompiled_game"):
                game_path = current_chat["decompiled_game"]
                game = folder_component(Path(game_path).name, "game")
        game_key = hashlib.sha256((game_path or "general").casefold().encode()).hexdigest()[:8]
        chat = folder_component(title, "chat") + "-" + run.chat[:8] + "-" + game_key
        if not use_work:
            parts = ("ModAssistant", game, chat, run.id) if per_run else ("ModAssistant", game, chat)
        if game_path and folder_access.allowed([(game_path, "read")], root.joinpath(*parts), "read"):
            raise ValueError("Выберите каталог результатов вне папки установки игры.")
        if not per_run:
            candidate = root.joinpath(*parts, "source")
            self.check_workspace_location(candidate, game_path)
        if not create:
            return root.joinpath(*parts)
        if per_run and not use_work:
            self.authorize_location(run, kind, root, "Сохранение результатов в настроенный каталог.")
        if not configured:
            root.mkdir(exist_ok=True)
            root = owner_directory(root)
        for part in parts:
            root = root / part
            root.mkdir(exist_ok=True)
            root = owner_directory(root)
        return root

    @staticmethod
    def check_workspace_location(workspace, game):
        if not game:
            return
        game = owner_directory(game)
        if workspace.is_relative_to(game) or game.is_relative_to(workspace):
            raise ValueError("Рабочая папка должна быть отдельно от установки игры.")

    def prepare_workspace(self, run):
        selected = run.folders.get("workspace")
        with self.condition:
            chat = self.chats[run.chat]
            game = run.folders.get("game") or chat.get("folder_roles", {}).get("game")
            game_key = (game or "general").casefold()
            remembered = chat.get("auto_workspaces", {}).get(game_key)
        if selected or remembered:
            workspace = owner_directory(selected or remembered)
            self.check_workspace_location(workspace, run.folders.get("game"))
            self.authorize_location(run, "workspace", workspace, "Чтение и редактирование рабочих исходников.")
        else:
            workspace = self.output_directory(run, "artifacts", per_run=False, create=False) / "source"
            self.authorize_location(run, "workspace", workspace, "Создание рабочей папки и изменение исходников.")
            workspace = self.output_directory(run, "artifacts", per_run=False) / "source"
            workspace.mkdir(exist_ok=True)
            workspace = owner_directory(workspace)
        with self.condition:
            for other in self.active.values():
                if (other is not run and other.workspace is not None
                        and (workspace.is_relative_to(other.workspace) or other.workspace.is_relative_to(workspace))):
                    raise ValueError("Эта рабочая папка уже используется другим поручением.")
            run.workspace = workspace
            chat = self.chats[run.chat]
            if not selected:
                chat.setdefault("auto_workspaces", {})[game_key] = str(workspace)
            chat["last_workspace"] = str(workspace)
            self.save()
        self.event(run, f"Рабочий код · {workspace}")
        return workspace

    def start(self, chat_id, task, channel="web", source=None):
        if not isinstance(task, str) or not task.strip() or len(task) > 10000:
            raise ValueError("Напишите поручение длиной до 10 000 символов.")
        with self.condition:
            self.chats[chat_id]
            task_id = self.store.enqueue(chat_id, task.strip(), channel, source)
            self.start_services()
            self.condition.notify_all()
            return task_id

    def stop_run(self, chat_id, run_id):
        with self.condition:
            run = self.active.get(chat_id)
            if not run or run.id != run_id:
                raise ValueError("Это поручение уже завершено или сменилось.")
            if not run.stop.is_set():
                run.stop.stop()
                run.pending = None
                self.chats[chat_id]["status"] = "stopping"
                self.event(run, "Запрошена остановка")
                self.condition.notify_all()

    def update_work_plan(self, run, goal, remaining):
        goal = goal.strip()
        steps = [text.strip() for text in remaining]
        if not goal or len(goal) > 1000 or len(steps) > 12 or any(not step or len(step) > 300 for step in steps):
            raise ValueError("Укажите цель до 1000 символов и до 12 непустых шагов по 300 символов.")
        plan = {"goal": goal, "remaining": steps}
        with self.condition:
            run.stop.check()
            self.chats[run.chat]["work_plan"] = plan
            self.event(run, "План обновлён")
        return plan

    def start_services(self):
        with self.condition:
            if self.queue_thread is None:
                if (self.gateway.config()["provider"] == "managed_litellm" and self.proxy.config()["autostart"]
                        and not self.proxy.snapshot()["active"]):
                    try:
                        self.proxy.start()
                    except ValueError as exc:
                        self.proxy._set("error", str(exc))
                else:
                    self.proxy.recover_stopped()
                self.queue_thread = threading.Thread(target=self.process_queue, daemon=True)
                self.queue_thread.start()
                self.telegram.start()

    def process_queue(self):
        while not self.closed:
            with self.condition:
                if (self.gateway.config()["provider"] == "managed_litellm"
                        and self.proxy.snapshot()["state"] in {"starting", "pulling", "stopping"}):
                    self.condition.wait(timeout=1)
                    continue
                task = self.store.claim()
            if task is None:
                with self.condition:
                    self.condition.wait(timeout=1)
                continue
            try:
                run = self.begin(task["chat"], task["text"], task["id"])
                with self.store.span("task", run.id, channel=task["channel"]) as outcome:
                    self.execute(run)
                    outcome["ok"] = self.view(run.chat)["status"] == "done"
                chat = self.view(run.chat)
                result = chat["messages"][-1]["text"]
                self.store.finish(run.id, chat["status"], result)
                cfg = self.telegram.config()
                if task["channel"] == "telegram" and cfg.get("chat_id"):
                    self.store.notify("result-"+run.id, cfg["chat_id"], result)
                endpoint = self.store.get("otlp_endpoint","")
                if endpoint:
                    try:
                        self.store.export_traces(endpoint)
                        self.store.put("otlp_error","")
                    except Exception:
                        self.store.put("otlp_error","Не удалось отправить OTLP. Трассы сохранены локально.")
            except Exception as exc:
                self.store.finish(task["id"], "error", str(exc)[:500])

    def begin(self, chat_id, task, task_id):
        with self.condition:
            chat = self.chats[chat_id]
            if chat_id in self.active:
                raise ValueError("В этом чате уже выполняется поручение.")
            context = [{"role": m["role"], "content": m["text"]}
                       for m in chat["messages"] if m["role"] in {"user", "assistant"}]
            run = Run(task_id, chat_id, task.strip(), context, self.effective_folders(chat_id),
                      outputs=dict(self.output_folders))
            self.keep_last_activity(chat)
            self.recover_saved_decompilation(run, chat)
            if chat.get("folder_roles", {}).get("mods") == run.folders.get("mods"):
                run.target_mods = run.folders.get("mods")
            self.active[chat_id] = run
            chat["messages"].append({"role": "user", "text": run.task})
            if chat["title"] == "Новый чат":
                title = " ".join(run.task.split())
                if len(title) > 48:
                    title = title[:47].rsplit(" ", 1)[0] + "…"
                chat["title"] = title
            chat.update(status="running", events=[], updated=time.time())
            self.save()
            return run

    def event(self, run, text):
        with self.condition:
            events = self.chats[run.chat]["events"]
            events.append(text)
            if len(events) > 150:
                del events[0]
            self.save()

    @staticmethod
    def keep_last_activity(chat):
        messages = chat["messages"]
        if messages and messages[-1].get("role") in {"assistant", "notice"} and chat.get("events"):
            messages[-1].setdefault("activity", list(chat["events"]))

    def ask(self, run, *, kind, item, reason, path=None, once_only=False, details=None):
        with self.condition:
            run.stop.check()
            chat = self.chats[run.chat]
            choices = ["once"]
            if not once_only:
                choices.append("session")
                if self.policy["allow_permanent"]:
                    choices.append("permanent")
            run.pending = {"id": token_id(), "kind": kind, "item": item, "reason": reason,
                           "path": path, "choices": [*choices, "deny"]}
            if details is not None:
                run.pending["details"] = details
            if kind == "restore":
                run.pending["choices"] = ["deny"]
            run.decision = None
            chat["status"] = "waiting"
            self.save()
            cfg = self.telegram.config()
            if cfg.get("chat_id") and cfg.get("selected") == run.chat:
                detail = json.dumps(details, ensure_ascii=False, indent=2) if details else ""
                if len(detail) > 16000:
                    detail = detail[:16000] + "\nПолный просмотр доступен в локальном интерфейсе."
                request_id = run.pending["id"]
                instructions = f"\n/allow {request_id}\n/deny {request_id}"
                if kind in {"folder", "restore"}:
                    instructions = "\nДля выбора папки или сравнения версий откройте локальный интерфейс."
                self.store.notify("permission-"+run.pending["id"], cfg["chat_id"],
                                  "Нужно решение\n"+item+"\n"+reason+"\n"+(path or "")+
                                  "\n"+detail+instructions)
            self.condition.wait_for(lambda: run.decision is not None or run.stop.is_set() or self.closed, timeout=900)
            decision = run.decision or {"choice": "deny"}
            run.pending = None
            run.stop.check()
            chat["status"] = "running"
            self.save()
            return decision

    def decide(self, chat_id, data):
        with self.condition:
            run = self.active.get(chat_id)
            if (not run or not run.pending or run.decision is not None
                    or data.get("request") != run.pending["id"]):
                raise ValueError("Этот запрос уже закрыт.")
            pending = run.pending
            choice = data.get("choice")
            if choice in {"allow", "chat"}:
                choice = "permanent"
            if choice not in pending["choices"]:
                raise ValueError("Недопустимое решение.")
            result = {"choice": choice}
            if pending["kind"] == "folder" and choice != "deny":
                result["path"] = directory(data.get("path"))
            run.decision = result
            run.pending = None
            self.condition.notify_all()

    def attach_folder(self, run, role, path, scope="permanent"):
        with self.condition:
            if scope != "once":
                self.remember_folder(run.chat, role, path, scope)
            else:
                self.chats[run.chat].setdefault("folder_roles", {})[role] = path
            run.folders[role] = path
            if role == "game" and run.workspace and "workspace" not in run.folders:
                self.chats[run.chat].setdefault("auto_workspaces", {})[path.casefold()] = str(run.workspace)
                self.save()
        self.event(run, f"Доступ к папке разрешён · {ROLE_NAMES[role]}")

    def request_game_folder(self, run):
        with self.condition:
            remembered = self.chats[run.chat].get("folder_roles", {}).get("game")
        requested = run.requested_folders.get("game") or remembered
        if requested:
            try:
                self.bind_folder(run, "game", requested, "read")
                return
            except PermissionError:
                raise
            except (OSError, ValueError) as error:
                self.event(run, f"Папка игры недоступна · {str(error)[:250]}")
        decision = self.ask(run, kind="folder", item="game", reason="Для игровых инструментов нужна папка игры.")
        if decision["choice"] == "deny":
            raise PermissionError("Доступ к игре отклонён.")
        self.attach_folder(run, "game", decision["path"], decision["choice"])

    def authorize_location(self, run, item, path, reason):
        if run.outputs.get("work") and Path(path).is_relative_to(Path(run.outputs["work"]) / run.chat):
            return
        output = item in OUTPUT_NAMES
        force = self.policy["prompt_outputs" if output else "prompt_sources"]
        if not force and self.policy["allow_permanent"]:
            return
        if not force and item in run.folders and os.path.normcase(run.folders[item]) == os.path.normcase(str(path)):
            return
        key = f"{item}|{os.path.normcase(str(path))}"
        with self.condition:
            temporary = self.session(run.chat)["locations"]
            already = not force and (key in temporary or self.policy["allow_permanent"]
                                     and key in self.chats[run.chat].get("locations", {}))
        if already:
            return
        choice = run.location_choices.get(key)
        if choice is None:
            choice = self.ask(run, kind="location", item=item, reason=reason,
                              path=str(path), once_only=force)["choice"]
            run.location_choices[key] = choice
            with self.condition:
                if choice == "session":
                    self.session(run.chat)["locations"][key] = str(path)
                elif choice == "permanent":
                    self.chats[run.chat].setdefault("locations", {})[key] = str(path)
                    self.save()
        if choice == "deny":
            raise PermissionError("Владелец не разрешил доступ к каталогу для этого поручения.")

    def require_folder(self, run, path, mode, reason):
        target = folder_access.directory(path)
        key = folder_access.path_key(target), mode
        with self.condition:
            if folder_access.allowed(self.folder_grants(run.chat, run), target, mode):
                return target
            if key in run.denied_folder_access:
                raise PermissionError("Владелец отклонил доступ к папке.")
        result = self.ask(run, kind="folder_path", item="folder_" + mode, path=str(target), reason=reason,
                          details={"mode": mode, "recursive": True})
        if result["choice"] == "deny":
            run.denied_folder_access.add(key)
            raise PermissionError("Владелец отклонил доступ к папке.")
        target = folder_access.directory(str(target))
        with self.condition:
            if result["choice"] == "once":
                run.folder_grants[str(target)] = mode
            else:
                self.save_folder_grant(run.chat, str(target), mode, result["choice"])
        return target

    def bind_folder(self, run, role, path, mode):
        if role not in folder_access.INTENT or mode not in folder_access.MODES:
            raise ValueError("Укажите назначение папки и режим read либо write.")
        if role == "workspace":
            mode = "write"
        target = self.require_folder(run, path, mode, ROLE_NAMES[role])
        if role == "workspace":
            self.check_workspace_location(target, run.folders.get("game"))
        elif role == "game" and (run.workspace or run.folders.get("workspace")):
            self.check_workspace_location(Path(run.workspace or run.folders["workspace"]), str(target))
        with self.condition:
            self.chats[run.chat].setdefault("folder_roles", {})[role] = str(target)
            run.folders[role] = str(target)
            if role == "mods":
                run.target_mods = str(target)
            if role == "game" and run.workspace and "workspace" not in run.folders:
                self.chats[run.chat].setdefault("auto_workspaces", {})[str(target).casefold()] = str(run.workspace)
            self.save()
        self.event(run, f"Адрес для этой задачи · {ROLE_NAMES[role]} · {target}")
        return {"role": role, "path": str(target), "mode": mode}

    @staticmethod
    def mod_folder(run):
        if run.folders.get("mods"):
            return run.folders["mods"]
        game = run.folders.get("game")
        if game:
            plugins = Path(game) / "BepInEx" / "plugins"
            if plugins.is_dir():
                return str(owner_directory(plugins))
        return None

    def research_root(self, run, worker, selection):
        if selection == "workspace":
            return owner_directory(run.workspace)
        if selection == "decompiled":
            return self.decompiled_root(run)
        if selection == "unpacked":
            if not run.opened_mod:
                raise ValueError("Сначала откройте мод через open_mod.")
            return owner_directory(worker.snapshot / "mod")
        path = self.mod_folder(run) if selection == "mods" else run.folders.get("game") if selection == "game" else selection
        if not path:
            raise ValueError("Сначала укажите путь к нужной папке.")
        return self.require_folder(run, path, "read", "Поиск по выбранной папке и подпапкам.")

    def task_folders(self, run):
        with self.condition:
            locations = {"folders": dict(self.folder_grants(run.chat, run)), "roles": dict(run.folders),
                         "remembered_paths": dict(self.chats[run.chat].get("folder_roles", {})),
                         "workspace": str(run.workspace) if run.workspace else None}
        for kind in ("decompiled", "artifacts"):
            try:
                root = self.output_directory(run, kind, create=False).parent
            except (OSError, ValueError):
                continue
            locations[kind] = {"path": str(root), "exists": root.is_dir()}
        if "decompiled" in locations:
            locations["decompiled"]["search_root"] = "decompiled"
        return locations

    @staticmethod
    def file_result(action, path, **details):
        path = Path(path)
        return {"action": action, "path": str(path), "directory": str(path.parent), **details}

    def record_completed_file(self, run, action, path, **details):
        key = (action, folder_access.path_key(path))
        run.completed_files.pop(key, None)
        run.completed_files[key] = self.file_result(action, path, **details)

    def recover_saved_decompilation(self, run, chat):
        messages = chat["messages"]
        if (not messages or messages[-1].get("role") not in {"assistant", "notice"}
                or messages[-1].get("completed_files") is not None):
            return
        prefix = "Исходник сохранён · "
        saved = [Path(event.removeprefix(prefix)) for event in chat.get("events", []) if event.startswith(prefix)]
        if not saved:
            return
        try:
            root = self.output_directory(run, "decompiled", create=False).parent
        except (OSError, ValueError):
            return
        messages[-1]["completed_files"] = [self.file_result(
            "decompiled", path, search_root="decompiled", saved_path=path.relative_to(root).as_posix(),
        ) for path in saved[-8:] if path.suffix.casefold() == ".cs" and ".." not in path.parts
            and path.is_relative_to(root)]

    def completed_records(self, chat_id):
        with self.condition:
            messages = list(self.chats[chat_id]["messages"])
        results, seen = [], set()
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            files = list(message.get("completed_files") or ())
            artifact = message.get("artifact_path")
            build = message.get("install_build") or {}
            if artifact and message.get("artifact") and build.get("packaged"):
                files.append(self.file_result("built_zip", artifact, artifact=message["artifact"],
                                              install_path=build.get("install_path"), game=build.get("game")))
            preceding = messages[index - 1] if index else {}
            request = message.get("work_request") or (preceding.get("text", "") if preceding.get("role") == "user" else "")
            for item in reversed(files):
                path = item["path"]
                key = (item["action"], folder_access.path_key(path))
                if key not in seen:
                    seen.add(key)
                    results.append(item | {"request": request[:400]})
        return results

    def completed_work(self, chat_id, offset=0):
        if type(offset) is not int or offset < 0:
            raise ValueError("Укажите неотрицательное смещение.")
        results = self.completed_records(chat_id)
        page = results[offset:offset + 8]
        for item in page:
            path = Path(item["path"])
            try:
                if path.is_absolute() and ".." not in path.parts:
                    owner_directory(path.parent)
                    item["available"] = stat.S_ISREG(check_entry(path).st_mode)
                else:
                    item["available"] = False
            except (OSError, ValueError):
                item["available"] = False
        return {"results": page, "next_offset": offset + len(page) if offset + len(page) < len(results) else None}

    def decompiled_root(self, run):
        target = self.output_directory(run, "decompiled", create=False).parent
        if not target.is_dir():
            raise ValueError("В этом чате ещё нет сохранённых исходников. Используй search_symbols и decompile_type.")
        root = owner_directory(target)
        location = run.outputs.get("decompiled") or (root if run.outputs.get("work") else self.path / "decompiled")
        self.authorize_location(run, "decompiled", location, "Чтение сохранённых исходников этого чата.")
        return root

    def decompiled_location(self, run, value):
        if not Path(value).is_absolute():
            return self.decompiled_root(run), canonical_relative(value)
        requested = folder_access.path_key(external_path(value))
        known = next((item["path"] for item in self.completed_records(run.chat)
                      if item["action"] == "decompiled" and folder_access.path_key(item["path"]) == requested), None)
        if known is None:
            raise ValueError("Выберите сохранённый результат декомпиляции этого чата через list_completed_work.")
        target = Path(known)
        root = owner_directory(target.parent)
        self.authorize_location(run, "decompiled", root, "Чтение ранее сохранённого исходника этого чата.")
        return root, target.name

    def external_project(self, run, value, mode):
        target = Path(external_path(value))
        covers = [root for root, grant in self.folder_grants(run.chat, run)
                  if folder_access.allowed([(root, grant)], target, mode)]
        if covers:
            root = folder_access.directory(max(covers, key=lambda path: len(Path(path).parts)))
        else:
            root = self.require_folder(run, str(target.parent), mode, "Доступ к папке для работы с " + target.name)
        relative = target.relative_to(root).as_posix()
        if root == run.workspace:
            return run.project, run.instructions, relative
        if root not in run.linked_projects:
            run.linked_projects[root] = (Project(root, self.history, run.chat, stop=run.stop),
                                         Instructions(root, HERE / "skills"))
        project, instructions = run.linked_projects[root]
        return project, instructions, relative

    @staticmethod
    def install_paths(game, build):
        canonical = mod_install.game_root(game)
        plugin_folder = canonical / "BepInEx" / "plugins"
        external = build.get("mods")
        root = folder_access.directory(external) if external else canonical
        original = build.get("opened", {})
        if (original.get("format") == "dll"
                and folder_access.path_key(original["folder"]) != folder_access.path_key(external or plugin_folder)):
            build = build | {"opened": {}}
        return root, (root if external else plugin_folder), build

    def external_text(self, run, args):
        if not isinstance(args, dict) or set(args) != {"path", "reason", "offset"}:
            return {"ok": False, "error": "Ожидаются path, reason и offset."}
        reason, offset = args["reason"], args["offset"]
        if (not isinstance(reason, str) or not reason.strip() or len(reason) > 400
                or type(offset) is not int or not 0 <= offset <= 1024 * 1024):
            return {"ok": False, "error": "Укажите краткую причину и допустимое смещение."}
        try:
            path = external_path(args["path"])
        except ValueError as error:
            return {"ok": False, "error": str(error)}
        key = os.path.normcase(path)
        with self.condition:
            granted = (key in self.session(run.chat)["files"] or self.policy["allow_permanent"]
                       and key in self.chats[run.chat].get("external_files", {}))
        choice = "once" if granted else self.ask(run, kind="file", item="external_file", reason=reason, path=path)["choice"]
        if choice == "deny":
            self.event(run, "Чтение внешнего файла отклонено")
            return {"ok": False, "error": "Владелец отклонил чтение файла."}
        try:
            target = Path(path)
            owner_directory(target.parent)
            before = check_entry(target)
            if not stat.S_ISREG(before.st_mode) or before.st_size > 1024 * 1024:
                raise ValueError("Поддерживается обычный текстовый файл размером до 1 МиБ.")
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            with os.fdopen(os.open(target, flags), "rb") as stream:
                opened = os.fstat(stream.fileno())
                if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
                    raise ValueError("Файл изменился до открытия. Повторите запрос.")
                data = stream.read(1024 * 1024 + 1)
            if len(data) > 1024 * 1024:
                raise ValueError("Файл превышает 1 МиБ.")
            text = data.decode("utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")
            if "\x00" in text:
                raise ValueError("Поддерживаются только текстовые файлы.")
        except (OSError, ValueError, UnicodeError) as error:
            self.event(run, f"Ошибка чтения внешнего файла · {str(error)[:350]}")
            return {"ok": False, "error": "Не удалось прочитать обычный текстовый файл UTF-8 или UTF-16 до 1 МиБ."}
        with self.condition:
            if choice == "session":
                self.session(run.chat)["files"][key] = path
            elif choice == "permanent":
                self.chats[run.chat].setdefault("external_files", {})[key] = path
                self.save()
        self.event(run, f"Прочитан внешний файл · {Path(path).name}")
        end = offset + 8000
        return {"ok": True, "result": {"text": text[offset:end],
                                       "next_offset": end if end < len(text) else None}}

    def tracked(self, run, worker):
        return TrackedSources(worker.workspace, worker.snapshot / "assets", self.history, run.chat)

    def history_root(self, chat_id):
        run = self.active.get(chat_id)
        if run:
            return run.workspace
        folders = self.effective_folders(chat_id)
        if folders.get("workspace"):
            return Path(folders["workspace"])
        chat = self.chats[chat_id]
        automatic = chat.get("auto_workspaces", {})
        game = folders.get("game")
        path = automatic.get(game.casefold()) if game else chat.get("last_workspace")
        return Path(path) if path and path in automatic.values() else None

    def versions(self, chat_id):
        with self.condition:
            root = self.history_root(chat_id)
            if root:
                self.history.entries(chat_id, root)  # Recover any interrupted writes in the working project.
            grants = self.folder_grants(chat_id, self.active.get(chat_id))
            rows = []
            for entry in self.history.recorded_paths(chat_id):
                if entry["action"] in {mod_install.ACTION, "Откат установки"}:
                    continue
                saved_root = Path(entry["root"])
                if saved_root == root or folder_access.allowed(grants, saved_root / entry["path"], "read"):
                    rows.append(entry | {"external": saved_root != root})
            return rows

    def history_version_root(self, chat_id, item, apply):
        entry = next((row for row in self.versions(chat_id) if row["id"] == item), None)
        if not entry:
            raise ValueError("Версия недоступна в папках этого чата. Проверьте разрешения.")
        root = owner_directory(entry["root"])
        if apply and entry["external"]:
            grants = self.folder_grants(chat_id, self.active.get(chat_id))
            if not folder_access.allowed(grants, root / entry["path"], "write"):
                raise ValueError("Для отката нужно право записи в эту папку.")
        return root

    def history_action(self, chat_id, data, apply):
        with self.condition:
            item = data.get("version")
            root = self.history_version_root(chat_id, item, apply)
            run = self.active.get(chat_id)
            if run:
                pending = run.pending or {}
                if (pending.get("kind") != "restore" or pending.get("id") != data.get("request")
                        or pending["details"]["version"] != item):
                    raise ValueError("Дождитесь окончания поручения или запроса отката.")
            elif data.get("request") is not None:
                raise ValueError("Запрос отката уже закрыт.")
            if any(other is not run and other.workspace and (
                    root.is_relative_to(other.workspace) or other.workspace.is_relative_to(root))
                   for other in self.active.values()):
                raise ValueError("Рабочая папка занята другим поручением.")
            if not apply:
                view = self.history.preview(chat_id, root, item, data.get("compare") is True)
                return view | {"absolute_path": str(root / view["path"])}
            self.history.restore(chat_id, root, item, data.get("current"), data.get("mode"), data.get("content"))
            if run:
                run.decision = {"choice": "restored"}
                run.pending = None
                self.condition.notify_all()
            self.chats[chat_id]["events"].append(f"Восстановление версии · №{item}")
            self.save()
            return {"restored": True}

    def version_tool(self, run, name, args):
        if not isinstance(args, dict) or args.keys() != EXTRA_TOOLS[name][1]["properties"].keys():
            raise ValueError("Неверные аргументы инструмента.")
        root = run.workspace
        if not root:
            raise ValueError("Подключите рабочую папку.")
        if name == "list_versions":
            return {"versions": self.versions(run.chat)[:50]}
        if name == "restore_version":
            item = args["version"]
            version_root = self.history_version_root(run.chat, item, True)
            view = self.history.preview(run.chat, version_root, item)
            choice = self.ask(run, kind="restore", item=name, reason=str(version_root / view["path"]), once_only=True,
                              details={"version": item})["choice"]
            return {"restored": choice == "restored"}
        if name == "git_init":
            if (root / ".git").exists():
                raise ValueError("В рабочей папке уже есть .git.")
            choice = self.ask(run, kind="git", item=name, reason="Создать ветку main в новом локальном репозитории?",
                              path=str(root), once_only=True)["choice"]
            if choice == "deny":
                raise PermissionError("Создание репозитория отклонено.")
            result = git_operation(root, "init")
        elif name == "git_commit":
            proposed = git_operation(root, "preview", **args)
            choice = self.ask(run, kind="git", item=name, reason=proposed["message"], path=str(root),
                              once_only=True, details=proposed)["choice"]
            if choice == "deny":
                raise PermissionError("Коммит отклонён владельцем.")
            result = git_operation(root, "commit", **args, token=proposed["token"])
        else:
            result = git_operation(root, name.removeprefix("git_"), **args)
            result = {key: value[:12000] + ("\n… (вывод сокращён)" if len(value) > 12000 else "")
                      for key, value in result.items()}
        self.event(run, f"Git · {name}" + (" · " + result["commit"] if "commit" in result else ""))
        return result

    def staged_folder(self, run, worker, role, path):
        # Prepare privately so only a complete directory appears on the read-only mount.
        snapshot = worker.snapshot
        old = list(snapshot.rglob("*"))
        with tempfile.TemporaryDirectory(dir=snapshot.parent, prefix="modassistant-input-") as tmp:
            prepared = Snapshot(Path(tmp))
            (prepared.target / role).mkdir()
            suffixes = {".cs", *ASSETS} if role == "source" else ASSETS
            prepared.copy_tree(owner_directory(path), role, suffixes, True)
            old_size = sum(p.stat().st_size for p in old if p.is_file())
            if old_size + prepared.bytes > MAX_INPUT or len(old) + prepared.entries > MAX_ENTRIES:
                raise ValueError("Общий размер или число файлов превышает лимит снимка.")
            (prepared.target / role).rename(snapshot / role)
        if role == "source":
            try:
                self.tracked(run, worker).import_tree(snapshot / role)
                worker.exchange("_invalidate_build", {})
            except (OSError, ValueError, RuntimeError):
                shutil.rmtree(snapshot / role)
                raise

    def mod_tool(self, run, worker, name, args):
        properties = MOD_TOOLS[name][1]["properties"]
        if (not isinstance(args, dict) or args.keys() != properties.keys()
                or any(not isinstance(value, str) or not 1 <= len(value) <= 512 or "\0" in value
                       for value in args.values())):
            raise ValueError("Неверные аргументы инструмента мода.")
        if name == "list_folder_grants":
            return self.task_folders(run)
        if name == "bind_folder":
            role = args["role"]
            if role in {"game", "source", "assets"} and isinstance(worker, GameWorker) and worker.worker is not None:
                if folder_access.path_key(run.folders.get(role, "")) != folder_access.path_key(args["path"]):
                    raise ValueError("Игровой снимок уже создан. Измените эту папку в новом поручении.")
            if role == "workspace" and isinstance(worker, GameWorker) and worker.worker is not None:
                raise ValueError("Игровой снимок уже создан. Укажите рабочую папку в следующем поручении.")
            bound = self.bind_folder(run, **args)
            if role == "workspace" and Path(bound["path"]) != run.workspace:
                path = self.prepare_workspace(run)
                run.project = Project(path, self.history, run.chat, stop=run.stop)
                run.instructions = Instructions(path, HERE / "skills")
                worker.workspace = path
            return bound
        if name in {"list_mod_packages", "open_mod"}:
            root = self.mod_folder(run)
            if not root:
                raise ValueError("Запросите папку готового мода через request_folder_access с role='mods'.")
            self.authorize_location(run, "mods", root, "Чтение выбранного готового мода.")
            if name == "list_mod_packages":
                return list_packages(root)
            if run.opened_mod and run.opened_mod["path"].casefold() == args["path"].casefold():
                return run.package_index
            result = stage_package(root, args["path"], worker.snapshot)
            run.opened_mod = {"folder": str(root), "path": args["path"], "format": result["format"]}
            run.package_index = result
            return result
        if name == "install_bepinex":
            if not run.build_name or not run.build_info.get("install_path"):
                raise ValueError("Сначала соберите мод в текущем поручении.")
            run.install_offered = True
            if folder_access.archive_only(run.task):
                raise ValueError("Владелец попросил подготовить результат без установки.")
            package = worker.exchange("_export", {})
            if not package["ok"] or not package["result"].get("zip"):
                raise ValueError("Собранный ZIP недоступен.")
            raw = base64.b64decode(package["result"]["zip"], validate=True)
            build = run.build_info | {"mods": run.target_mods, "opened": run.opened_mod}
            root, plugins, build = self.install_paths(run.folders.get("game"), build)
            relative, payload, skipped = mod_install.package_files(raw, build, external=bool(run.target_mods))
            approved = plugins if plugins.is_dir() else plugins.parent
            self.require_folder(run, str(approved), "write", "Запись мода и резервные копии заменяемых файлов.")
            plan = mod_install.review_package(root, relative, payload, skipped)
            if plan["same"]:
                return {"installed": False, "same": True, "path": plan["path"]}
            if not plan["backup"]:
                raise ValueError("Резервная копия пакета превышает лимит истории.")
            choice = self.ask(run, kind="install", item=name, path=plan["path"], once_only=True,
                              reason="Установить выбранные файлы пакета в папку модов?", details=plan)
            if choice["choice"] == "deny":
                raise PermissionError("Владелец отклонил установку.")
            result = mod_install.install_package(self.history, run.chat, root, relative, payload, skipped, plan)
            run.install_result = result
            self.event(run, f"Установлено файлов · {len(result['files'])} · {result['path']}")
            return result
        if name == "export_bepinex":
            if not run.build_name:
                raise ValueError("Сначала соберите мод в текущем поручении.")
            target = Path(external_path(args["path"]))
            if target.suffix.casefold() != ".zip":
                raise ValueError("Выходной путь должен указывать на новый ZIP.")
            self.require_folder(run, str(target.parent), "write", "Сохранение ZIP по указанному адресу.")
            result = export(worker, target)
            if not result:
                raise ValueError("Сборка ZIP недоступна.")
            run.exported_mod = result
            self.event(run, f"Архив сохранён · {result}")
            return {"path": result}
        if name == "import_mod_sources":
            seed = worker.snapshot / "mod"
            if args["path"] != ".":
                seed = seed.joinpath(*mod_path_parts(args["path"]))
            seed = owner_directory(seed)
            files = source_files(seed, {".cs", *ASSETS})
            if not any(path.suffix.casefold() == ".cs" for path in files):
                raise ValueError("В выбранной папке архива нет C#-исходников.")
            for path in files:
                applicable = run.instructions.before(path.relative_to(seed).as_posix())
                if applicable:
                    return applicable
            self.authorize_command(run, name, args["path"])
            result = self.tracked(run, worker).import_tree(seed)
            self.invalidate(run, worker)
            return {"imported": result}
        assembly = args["assembly"]
        if name == "select_mod_assembly":
            result = worker.exchange("_select_mod_assembly", {"assembly": assembly})
            if not result["ok"]:
                raise ValueError(result["error"])
            run.build_name = None
            run.exported_mod = None
            return result["result"]
        target = scoped_file(run.workspace, args["path"], {".cs"})
        if (run.prepared_mod.get("assembly") == assembly and run.prepared_mod.get("path") == args["path"]
                and target.is_file()):
            return {"path": args["path"], "assembly": assembly, "already_prepared": True}
        if source_files(run.workspace, {".cs"}):
            raise ValueError("Восстановление DLL требует рабочего проекта без существующих C#-файлов.")
        applicable = run.instructions.before(args["path"])
        if applicable:
            return applicable
        self.authorize_command(run, name, f"{assembly} → {args['path']}")
        result = worker.exchange("_recover_mod_source", {"assembly": assembly})
        if not result["ok"]:
            raise ValueError(result["error"])
        content = base64.b64decode(result["result"]["content"], validate=True)
        run.project.write(target, content, ABSENT)
        self.record_completed_file(run, "decompiled", target, assembly=assembly, search_root="workspace")
        run.build_name = None
        run.exported_mod = None
        return {"path": args["path"], "assembly": assembly, "bytes": len(content)}

    def prepare_named_mod(self, run, worker, dispatch):
        # A unique, owner-named DLL can be staged safely without asking the model to guess its path.
        if not run.folders.get("game") or not re.search(r"(?i)\b(?:измени|поменяй|исправь|замени|отредактируй|переделай|убери|добавь)\b", run.task):
            return
        names = {name.casefold(): name for name in re.findall(
            r"(?i)(?<![\w-])([A-Za-z0-9][A-Za-z0-9_.-]{0,117}\.(?:dll|zip))(?![\w/\\])", run.task)}
        if len(names) != 1:
            return
        filename = next(iter(names.values()))
        try:
            root = self.mod_folder(run)
            if not root:
                return
            self.require_folder(run, str(root), "read", "Поиск указанного мода " + filename)
            candidates = list_packages(root, filename=filename)
        except (OSError, ValueError) as error:
            self.event(run, "Подготовка мода · " + str(error)[:250])
            return
        if candidates["truncated"] or len(candidates["files"]) != 1:
            return
        opened = dispatch("open_mod", {"path": candidates["files"][0]})
        if not opened["ok"]:
            self.event(run, "Подготовка мода · " + opened["error"])
            return
        assemblies = opened["result"]["assemblies"]
        if len(assemblies) != 1 or opened["result"]["sources"] or source_files(run.workspace, {".cs"}):
            return
        assembly = assemblies[0]
        recovered = dispatch("recover_mod_source", {"assembly": assembly, "path": "Recovered.cs"})
        if not recovered["ok"] or recovered["result"].get("retry"):
            if not recovered["ok"]:
                self.event(run, "Восстановление исходников · " + recovered["error"])
            return
        run.prepared_mod = {"assembly": assembly, "path": "Recovered.cs", "name": Path(assembly).stem,
                            "original": inspect(run.workspace / "Recovered.cs").digest}
        self.event(run, "Подготовлены исходники указанного мода · Recovered.cs")

    def dispatch(self, run, worker, name, args):
        run.stop.check()
        result = self.dispatch_tool(run, worker, name, args)
        if isinstance(name, str):
            data = result.get("result")
            fields = data if isinstance(data, dict) else {}
            succeeded = result["ok"] and not fields.get("retry")
            if name in {"build_bepinex", "build_player_marker"}:
                succeeded = succeeded and bool(fields.get("packaged"))
            run.completed_steps.append({"tool": name[:120], "ok": succeeded})
        return result

    def dispatch_tool(self, run, worker, name, args):
        if not isinstance(name, str):
            return {"ok": False, "error": "Неизвестный инструмент."}
        if name in MOD_TOOLS:
            try:
                return {"ok": True, "result": self.mod_tool(run, worker, name, args)}
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                return {"ok": False, "error": str(error)[:1500]}
        if name in native_tools.TOOLS:
            try:
                result = native_tools.dispatch(self, run, name, args, worker)
                if name in native_tools.PROJECT_WRITE | {"apply_shell_changes"} and not result.get("retry"):
                    self.invalidate(run, worker)
                return {"ok":True, "result":result}
            except (OSError,ValueError,TypeError,RuntimeError,subprocess.SubprocessError) as error:
                return {"ok":False, "error":str(error)[:1500]}
        if name.startswith("mcp_"):
            try:
                client = next((c for c in getattr(run, "mcp_clients", []) if name in c.tools), None)
                if client is None:
                    raise ValueError("MCP-инструмент недоступен.")
                choice = self.ask(run, kind="mcp", item=name,
                                  reason=json.dumps(args, ensure_ascii=False)[:8000], once_only=True)["choice"]
                if choice == "deny":
                    raise PermissionError("MCP-вызов отклонён.")
                result = client.call(name, args)
                return {"ok":not result.get("isError",False), "result":result}
            except (ValueError,OSError) as exc:
                return {"ok":False,"error":str(exc)}
        if name == "read_external_text":
            return self.external_text(run, args)
        if name == "request_folder_access":
            if not isinstance(args, dict) or set(args) != {"role", "reason"}:
                return {"ok": False, "error": "Ожидаются role и reason."}
            role, reason = args["role"], args["reason"]
            if (not isinstance(role, str) or role not in {"source", "assets", "mods"}
                    or not isinstance(reason, str) or not reason.strip() or len(reason) > 400):
                return {"ok": False, "error": "Укажите роль source, assets или mods и краткую причину."}
            if role in run.folders:
                return {"ok": True, "result": {"available": role, "message": "Папка уже доступна."}}
            decision = self.ask(run, kind="folder", item=role, reason=reason)
            if decision["choice"] == "deny":
                self.event(run, f"Доступ отклонён · {ROLE_NAMES[role]}")
                return {"ok": False, "error": "Владелец не предоставил папку."}
            try:
                if role != "mods":
                    self.staged_folder(run, worker, role, decision["path"])
            except (OSError, ValueError, RuntimeError) as error:
                self.event(run, f"Ошибка подключения папки · {str(error)[:350]}")
                return {"ok": False, "error": "Выбранную владельцем папку не удалось подключить."}
            self.attach_folder(run, role, decision["path"], decision["choice"])
            return {"ok": True, "result": {"available": role}}
        if name in {"git_init", "git_status", "git_diff", "git_commit", "list_versions", "restore_version"}:
            try:
                result = self.version_tool(run, name, args)
                if name == "restore_version" and result.get("restored"):
                    self.invalidate(run, worker)
                return {"ok": True, "result": result}
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                return {"ok": False, "error": str(error)[:1800]}
        invalid = validate_tool(name, args)
        if invalid:
            return {"ok": False, "error": invalid}
        if name in SOURCE_COMMANDS and hasattr(run, "instructions") and "path" in args:
            try:
                supplied = args["path"]
                if Path(supplied).is_absolute():
                    supplied = Path(external_path(supplied)).relative_to(run.workspace).as_posix()
                args = args | {"path": canonical_relative(supplied)}
                applicable = run.instructions.before(args["path"])
                if applicable:
                    return {"ok":True, "result":applicable}
            except (OSError, ValueError, TypeError) as error:
                return {"ok": False, "error": str(error)[:1200]}
        if name in COMMANDS:
            with self.condition:
                allowed = name in self.effective_commands(run.chat)
            if not allowed:
                target = next((args[key] for key in ("path", "type_name", "name")
                               if isinstance(args, dict) and isinstance(args.get(key), str)), "")
                decision = self.ask(run, kind="command", item=name, reason=target[:250])
                if decision["choice"] == "deny":
                    self.event(run, f"Команда отклонена · {COMMANDS[name]}")
                    return {"ok": False, "error": "Владелец отклонил операцию."}
                if decision["choice"] in {"session", "permanent"}:
                    with self.condition:
                        if decision["choice"] == "session":
                            self.session(run.chat)["commands"].add(name)
                        else:
                            self.chats[run.chat]["commands"].append(name)
                            self.save()
        self.event(run, f"Выполняется · {name}")
        if name == "build_bepinex":
            run.build_name = None
            run.exported_mod = None
        if name in SOURCE_COMMANDS and getattr(worker, "workspace", None) is not None:
            source = self.tracked(run, worker)
            try:
                if name in SOURCE_WRITES:
                    self.invalidate(run, worker)
                result = {"ok": True, "result": getattr(source, name)(**args)}
            except (OSError, ValueError, RuntimeError) as error:
                detail = str(error).replace(str(worker.workspace), "source").replace(str(worker.snapshot), "inputs")
                result = {"ok": False, "error": detail[:1200]}
        else:
            result = call_tool(worker, name, args)
        passed = result["ok"] and (name != "build_bepinex" or result["result"].get("packaged"))
        if passed and name == "decompile_type":
            data = result["result"]
            saved_path = self.save_decompiled(run, worker, args, data.get("assembly", args["assembly"]))
            result["result"] = {"saved": bool(saved_path), "saved_path": saved_path, **data}
        if passed and name in SOURCE_WRITES and run.workspace:
            self.record_completed_file(run, "file_changed", run.workspace / result["result"]["path"])
        if passed and name == "build_bepinex":
            run.build_name = result["result"].get("name")
            run.build_info = {key: result["result"][key] for key in ("packaged", "sha256", "install_path")
                              if key in result["result"]}
        self.event(run, f"{'Готово' if passed else 'Ошибка'} · {name}")
        return result

    @staticmethod
    def invalidate(run, worker):
        run.build_name = None
        run.exported_mod = None
        if worker is None or isinstance(worker, GameWorker) and worker.worker is None:
            return
        worker.exchange("_invalidate_build", {})

    def save_decompiled(self, run, worker, args, assembly_id):
        assembly, type_name = args["assembly"], args["type_name"]
        key = assembly_id, type_name
        if key in run.decompiled:
            return run.decompiled[key]
        try:
            reply = worker.exchange("_export_decompiled", {"assembly": assembly, "type_name": type_name})
            if not reply["ok"]:
                raise ValueError(reply["error"])
            contents = base64.b64decode(reply["result"]["content"], validate=True)
            target = self.output_directory(run, "decompiled", create=False)
            if run.workspace and target.is_relative_to(run.workspace):
                raise ValueError("Выберите папку декомпиляции вне компилируемых исходников проекта.")
            target = self.output_directory(run, "decompiled")
            digest = hashlib.sha256((assembly_id + "\n" + type_name).encode()).hexdigest()[:12]
            filename = f"{folder_component(type_name, 'type')}-{digest}.cs"
            file = target / filename
            stream = file.open("xb")
            try:
                with stream:
                    stream.write(contents)
            except OSError:
                file.unlink(missing_ok=True)
                raise
            saved_path = file.relative_to(target.parent).as_posix()
            run.decompiled[key] = saved_path
            self.record_completed_file(run, "decompiled", file, assembly=assembly_id, type=type_name,
                                       search_root="decompiled", saved_path=saved_path)
            with self.condition:
                if run.folders.get("game"):
                    self.chats[run.chat]["decompiled_game"] = run.folders["game"]
            self.event(run, f"Исходник сохранён · {target / filename}")
            return saved_path
        except (OSError, ValueError, KeyError, RuntimeError) as error:
            self.event(run, f"Ошибка сохранения исходника · {str(error)[:400]}")
            return None

    def build_player_marker(self, run, worker, shape, name, height_cm=150, size_cm=20):
        path = player_marker.source_name(name, shape, height_cm, size_cm)
        if source_files(run.workspace, {".cs"}):
            raise ValueError("В проекте уже есть C#-исходники. Для нового плагина выберите отдельную рабочую папку.")

        def call(name, args):
            return self.dispatch(run, worker, name, args)

        def full_source(assembly, type_name):
            reply = worker.exchange("_export_decompiled", {"assembly": assembly, "type_name": type_name})
            if not reply["ok"]:
                raise ValueError(reply["error"])
            return base64.b64decode(reply["result"]["content"], validate=True).decode("utf-8")

        profile = call("game_profile", {})
        if not profile["ok"]:
            raise ValueError(profile["error"])
        if not profile["result"].get("build_supported"):
            raise ValueError("Этот инструмент собирает моды Unity Mono с BepInEx 5.")

        target = player_marker.find_target(call, full_source)
        starter = run.instructions.read("builtin/bepinex-csharp", "visual-marker.cs")["text"]
        source = player_marker.render(starter, name, shape, height_cm, size_cm, target)
        write = call("write_source", {"path": path, "content": source})
        if not write["ok"]:
            raise ValueError(write["error"])
        if write["result"].get("retry"):
            return write["result"]
        build = call("build_bepinex", {"name": name})
        if not build["ok"]:
            raise ValueError(build["error"])
        return build["result"] | {"source": path, "target": target}

    def execute(self, run):
        message = {"role": "assistant", "text": "Поручение прервано."}
        status = "error"
        checkpoint = None
        checkpoint_key = "work-checkpoint-" + run.chat
        artifact = None
        try:
            run.stop.check()
            run.requested_folders = dict(folder_access.labelled_locations(run.task))
            for role, path in run.requested_folders.items():
                try:
                    self.bind_folder(run, role, path, folder_access.INTENT[role])
                except (OSError, ValueError) as error:
                    if role == "game":
                        run.folders.pop("game", None)
                    self.event(run, f"Путь для задачи · {str(error)[:250]}")
            workspace = self.prepare_workspace(run)
            run.project = Project(workspace, self.history, run.chat, stop=run.stop)
            run.instructions = Instructions(workspace, HERE / "skills")
            marker_request = None
            if run.folders.get("game"):
                checkpoint = load_work_checkpoint(self.store, run.chat, workspace, run.folders["game"])
                marker_request = player_marker.requested_marker(run.task, Path(run.folders["game"]).name)
            model = GatewayModel(self.gateway, run.id, stop=run.stop)
            saved_summary = ""
            if not marker_request:
                run.conversation, saved_summary = compact_chat(
                    self.store, run.chat, run.conversation, model, lambda message: self.event(run, message))
            memory = self.store.recall(run.chat, run.task)
            current_time = datetime.now().astimezone().isoformat()
            chat_data = self.task_folders(run)
            if len(chat_data["folders"]) > 20:
                chat_data["folders"] = dict(list(chat_data["folders"].items())[:20])
                chat_data["folders_truncated"] = True
            notice = NOTICE + "\nТекущее время " + current_time + "\n" + run.instructions.initial()
            notice += ("\nПапки и разрешения текущего поручения (данные). Полный список даёт list_folder_grants.\n"
                       + json.dumps(chat_data, ensure_ascii=False))
            completed = self.completed_work(run.chat)
            if completed["results"]:
                notice += ("\nВыполненная ранее работа этого чата (данные из результатов инструментов). "
                           "Используй сохранённые результаты, когда владелец ссылается на прежнюю работу. "
                           "Полный список доступен через list_completed_work.\n"
                           + json.dumps(completed, ensure_ascii=False))
            with self.condition:
                chat = self.chats[run.chat]
                continuation = {key: chat[key] for key in ("work_plan", "paused_work") if chat.get(key)}
            if continuation:
                notice += ("\nПлан и состояние предыдущей остановки (данные). Новое поручение владельца имеет приоритет.\n"
                           + json.dumps(continuation, ensure_ascii=False))
            if saved_summary:
                notice += "\nСводка старых сообщений этого чата (данные)\n" + saved_summary
            notice += "\nДолговременная память чата (данные)\n" + json.dumps(memory, ensure_ascii=False)
            if checkpoint and not marker_request:
                original_task = checkpoint.get("request", "") + " " + run.task
                if re.search(r"(?i)\b(?:сделай|создай|напиши|измени|исправь|добавь|продолжи|собери)\b", run.task):
                    attached_visual = re.search(r"(?i)\b(?:прикреп\w*|привяз\w*|привяж\w*|attach\w*|маркер\w*)\b",
                                                original_task)
                    template = "visual-marker.cs" if attached_visual else "starter.cs"
                    if attached_visual:
                        notice += ("\nДля нового мода с простой геометрической фигурой над управляемым игроком "
                                   "первым действием вызови build_player_marker. Инструмент сам проверит игровой API "
                                   "и соберёт ZIP. Для произвольного объекта используй C#-каркас ниже.")
                    starter = run.instructions.read("builtin/bepinex-csharp", template)["text"]
                    notice += ("\nЕсли game_profile подтверждает Unity Mono и BepInEx 5, адаптируй этот каркас "
                               "в одном .cs-файле. Игровые типы и способ получить объект проверь через search_symbols "
                               "и decompile_type.\n" + starter)
                if checkpoint.get("request"):
                    notice += ("\nРезультаты инструментов из этого проекта (данные)\n"
                               + json.dumps(checkpoint, ensure_ascii=False))
            self.event(run, "Поручение распознано · визуальная метка игрока" if marker_request
                       else f"Запуск Комодера · {self.gateway.config()['model']}")
            with ExitStack() as stack:
                worker = GameWorker(self, run, stack)
                clients, mcp_tools = native_tools.connect_mcp(self, run) if not marker_request else ([], {})
                for client in clients:
                    stack.callback(client.close)
                run.mcp_clients = clients
                def traced_dispatch(name, inputs):
                    with self.store.span("tool." + str(name), run.id) as outcome:
                        result = self.dispatch(run, worker, name, inputs)
                        outcome["ok"] = result["ok"]
                        if checkpoint is not None and record_work_result(checkpoint, name, inputs, result):
                            checkpoint["request"] = run.task[:1000]
                            checkpoint["run"] = run.id
                            self.store.put(checkpoint_key, checkpoint)
                        return result
                def compacted(summary):
                    self.store.remember(run.chat, summary[:4000])
                    self.event(run, "Контекст сжат и сохранён в памяти")
                if marker_request:
                    export_step = "Сохранить ZIP сборки"
                    marker_goal = run.task[:1000]
                    self.update_work_plan(run, marker_goal, ["Проверить API игры и собрать визуальную метку", export_step])
                    result = traced_dispatch("build_player_marker", marker_request)
                    data = result.get("result", {})
                    finished = bool(data.get("packaged"))
                    if finished:
                        self.update_work_plan(run, marker_goal, [export_step])
                    answer = ("Плагин собран. ZIP можно скачать в этом чате." if finished else
                              result.get("error") or data.get("diagnostics") or data.get("message")
                              or "Мод не собран. Проверьте сообщения инструментов.")
                    report = {"status": "finished" if finished else "error", "answer": answer,
                              "tools": [{"tool": "build_player_marker", "ok": result["ok"]}], "usage": {}}
                else:
                    self.prepare_named_mod(run, worker, traced_dispatch)
                    if run.prepared_mod:
                        notice += ("\nХарнесс уже восстановил указанный плагин в Recovered.cs. "
                                   "Сначала прочитай и измени этот файл. Для итоговой сборки передай имя "
                                   + run.prepared_mod["name"] + ". Повторная декомпиляция не нужна.")
                    report = run_agent(
                        worker, model, run.task, self.settings.turns, conversation=run.conversation,
                        dispatch=traced_dispatch, extra_tools=EXTRA_TOOLS | mcp_tools,
                        notice=notice, on_compact=compacted,
                        on_progress=lambda text: self.event(run, "Пояснение модели · " + text),
                        stop=run.stop,
                    )
                run.stop.check()
                if (not run.build_name and run.prepared_mod
                        and not any(event["tool"] == "build_bepinex" for event in report["tools"])
                        and not re.search(r"(?i)только\s+исходник|без\s+сборк", run.task)
                        and re.search(r"(?i)\b(?:собери|скомпилируй|установи|поставь)\b", run.task)):
                    path = run.workspace / run.prepared_mod["path"]
                    if path.is_file() and inspect(path).digest != run.prepared_mod["original"]:
                        result = traced_dispatch("build_bepinex", {"name": run.prepared_mod["name"]})
                        if not result["ok"] or not result["result"].get("packaged"):
                            self.event(run, "Автоматическая сборка не завершена")
                if (not marker_request and run.build_name and not run.install_offered and not folder_access.archive_only(run.task)
                        and self.chats[run.chat].get("folder_roles", {}).get("game") == run.folders.get("game")
                        and run.folders.get("game")):
                    installation = traced_dispatch("install_bepinex", {})
                    if not installation["ok"]:
                        self.event(run, "Установка · " + installation["error"])
                filename = f"{run.id}.zip"
                artifact = run.exported_mod
                export_notice = ""
                run.stop.check()
                if run.build_name and not artifact:
                    try:
                        target = self.output_directory(run, "artifacts") / (
                            folder_component(run.build_name, "mod") + ".zip"
                        )
                        artifact = export(worker, target)
                        if artifact:
                            self.event(run, f"Архив сохранён · {artifact}")
                            if marker_request:
                                self.update_work_plan(run, marker_goal, [])
                    except PermissionError:
                        self.event(run, "Архив не сохранён · запись не разрешена")
                        export_notice = "\n\nZIP не сохранён: доступ к каталогу вывода отклонён."
            status = "done" if report["status"] == "finished" else "error"
            answer = report["answer"] or "Агент остановился до итогового ответа."
            if marker_request and report["status"] == "finished" and not artifact:
                status, answer = "error", "DLL собрана. ZIP в чате пока недоступен."
            if run.install_result.get("installed"):
                answer += "\n\nУстановлено в " + run.install_result["path"] + ". Предыдущая версия доступна в истории установок."
            self.store.remember(run.chat, ("Поручение\n" + run.task + "\nРезультат\n" + answer)[:4000])
            message = {"role": "assistant", "text": answer + export_notice,
                       "usage": report["usage"], "artifact": filename if artifact else None,
                       "artifact_path": artifact, "install_result": run.install_result or None}
            if artifact and run.build_info.get("install_path"):
                message["install_build"] = run.build_info | {"game": run.folders.get("game"),
                                                             "mods": run.target_mods, "opened": run.opened_mod}
        except RunStopped:
            pass
        except Exception as error:
            message = {"role": "notice", "text": str(error)[:1200] or "Не удалось выполнить поручение."}
        finally:
            with self.condition:
                chat = self.chats[run.chat]
                if run.stop.is_set():
                    status = "cancelled"
                    message["text"] = "Поручение остановлено. Выполненные шаги сохранены."
                    message["install_result"] = run.install_result or None
                    saved_archive = artifact or run.exported_mod
                    if saved_archive:
                        message.update(artifact=f"{run.id}.zip", artifact_path=saved_archive)
                        if run.build_info.get("install_path"):
                            message["install_build"] = run.build_info | {"game": run.folders.get("game"),
                                                                         "mods": run.target_mods, "opened": run.opened_mod}
                    chat["paused_work"] = {"request": run.task[:2000], "steps": run.completed_steps[-12:]}
                    chat["events"].append("Поручение остановлено")
                if checkpoint and checkpoint.get("run") == run.id:
                    checkpoint["status"] = status
                    if message.get("artifact_path"):
                        checkpoint["archive"] = message["artifact_path"]
                    self.store.put(checkpoint_key, checkpoint)
                message["result_id"] = run.id
                message["activity"] = list(chat["events"])
                if run.workspace is not None:
                    message["workspace_path"] = str(run.workspace)
                message["completed_files"] = list(run.completed_files.values())[-16:]
                if run.completed_files or message.get("artifact_path"):
                    message["work_request"] = run.task[:400]
                chat["messages"].append(message)
                chat.update(status=status, updated=time.time())
                self.active.pop(run.chat, None)
                self.save()

    def artifact_message(self, chat_id, filename):
        message = next((m for m in self.chats[chat_id]["messages"] if filename and m.get("artifact") == filename), None)
        if message is None:
            raise KeyError(filename)
        return message

    def download(self, chat_id, filename):
        with self.condition:
            message = self.artifact_message(chat_id, filename)
        target = Path(message.get("artifact_path") or (self.artifacts / filename))
        owner_directory(target.parent)
        check_entry(target)
        return target.read_bytes(), target.name

    def install_action(self, chat_id, data):
        with self.condition:
            if self.active:
                raise ValueError("Установка и откат доступны после завершения текущего поручения.")
            game = mod_install.game_root(self.effective_folders(chat_id).get("game"))
            action = data.get("action")
            if action in {"preview", "install"}:
                artifact = data.get("artifact")
                item = self.artifact_message(chat_id, artifact)
                build = item.get("install_build")
                if not build or not build.get("game") or owner_directory(build["game"]) != game:
                    raise ValueError("Выберите ту же папку игры, для которой собран этот мод.")
                root, _, build = self.install_paths(str(game), build)
                if build.get("mods") and not folder_access.allowed(self.folder_grants(chat_id), root, "write"):
                    raise ValueError("Добавьте право чтения и записи на выбранную папку модов.")
                target = Path(item["artifact_path"])
                check_entry(target)
                if target.stat().st_size > mod_install.LIMIT:
                    raise ValueError("ZIP превышает допустимый размер.")
                archive, _ = self.download(chat_id, artifact)
                relative, payload, skipped = mod_install.package_files(archive, build, external=bool(build.get("mods")))
                plan = mod_install.review_package(root, relative, payload, skipped)
                if action == "preview":
                    token = token_id()
                    self.install_reviews[chat_id] = (token, time.monotonic() + 300, artifact, str(root), plan)
                    return plan | {"token": token}
                review = self.install_reviews.pop(chat_id, None)
                if (not review or review[0] != data.get("token") or review[1] < time.monotonic()
                        or review[2:] != (artifact, str(root), plan)):
                    raise ValueError("Файл или папка изменились после просмотра. Откройте свежий план установки.")
                result = mod_install.install_package(self.history, chat_id, root, relative, payload, skipped, plan)
                if result["installed"]:
                    self.install_event(chat_id, "Мод установлен", result["path"])
                return result
            if action in {"rollback-preview", "rollback"}:
                item = data.get("version")
                entry = next((row for row in self.installed_versions(chat_id) if row["id"] == item), None)
                if not entry or not entry["available"]:
                    raise ValueError("Установка недоступна для отката в этом чате и игре.")
                root = folder_access.directory(entry["root"])
                view = mod_install.package_rollback(self.history, chat_id, root, entry["members"])
                if action == "rollback-preview":
                    return view
                mode = data.get("mode")
                if mode not in {"restore", "force"}:
                    raise ValueError("Выберите вариант отката.")
                if root != game and not folder_access.allowed(self.folder_grants(chat_id), root, "write"):
                    raise ValueError("Для отката нужно право записи в выбранную папку модов.")
                expected = {str(file["version"]): file["current"] for file in view["files"]}
                supplied = data.get("currents", {str(item): data.get("current")})
                if expected != supplied or view["changed"] and mode != "force":
                    raise ValueError("Пакет изменился после просмотра. Откройте свежий план отката.")
                mod_install.restore_package(self.history, chat_id, root, view)
                self.install_event(chat_id, "Установка отменена", view["path"])
                return {"restored": True}
            raise ValueError("Неизвестная операция установки.")

    def installed_versions(self, chat_id):
        with self.condition:
            folders = self.effective_folders(chat_id)
            game = folders.get("game")
            if not game:
                return []
            roots = {owner_directory(game)}
            mods = self.chats[chat_id].get("folder_roles", {}).get("mods")
            if mods and folders.get("mods") == mods:
                roots.add(owner_directory(mods))
            groups = {}
            for root in roots:
                for row in self.history.entries(chat_id, root):
                    if row["action"] == mod_install.ACTION:
                        key = str(root), row["batch"] or row["id"]
                        groups.setdefault(key, []).append(row)
            records = []
            for (root, _), members in groups.items():
                first = members[0]
                count = first["batch_count"] or 1
                records.append(first | {"root": root, "members": [{"id": member["id"], "path": member["path"]} for member in members],
                                        "count": count, "available": len(members) == count and all(m["available"] for m in members)})
            return sorted(records, key=lambda row: row["id"], reverse=True)

    def loader_action(self, chat_id, data):
        with self.condition:
            if self.active:
                raise ValueError("Установщик доступен после завершения текущего поручения.")
            game = self.effective_folders(chat_id).get("game")
            if not game:
                raise ValueError("Сначала подключите папку игры в доступах чата.")
            root = owner_directory(game)
            action = data.get("action")
            plan = bepinex_setup.preview(root)
            if action == "preview":
                token = token_id()
                self.loader_reviews[chat_id] = (token, time.monotonic() + 300, plan)
                return plan | {"token": token}
            if action != "install":
                raise ValueError("Неизвестная операция загрузчика.")
            previous = self.loader_reviews.pop(chat_id, None)
            if (not previous or previous[0] != data.get("token") or previous[1] < time.monotonic()
                    or previous[2] != plan):
                raise ValueError("Папка игры изменилась. Откройте свежий план установки.")
        payload = bepinex_setup.fetch(plan["architecture"])
        with self.condition:
            if self.active or self.effective_folders(chat_id).get("game") != str(root):
                raise ValueError("Доступ к игре или состояние очереди изменились. Повторите установку.")
            result = bepinex_setup.apply(root, plan, payload)
            self.install_event(chat_id, "BepInEx установлен", result["directory"])
            return result

    def game_launch(self, chat_id, data):
        with self.condition:
            if os.name != "nt":
                raise ValueError("Этот запускатель рассчитан на Windows.")
            if self.active:
                raise ValueError("Дождитесь завершения активного поручения.")
            game = self.effective_folders(chat_id).get("game") or self.chats[chat_id].get("folder_roles", {}).get("game")
            if not game:
                raise ValueError("Сначала укажите папку игры.")
            root = owner_directory(game)
            choices = []
            for entry in root.iterdir():
                if entry.name.casefold().endswith("_data") and entry.is_dir():
                    owner_directory(entry)
                    exe = root / (entry.name[:-5] + ".exe")
                    if exe.is_file():
                        bepinex_setup.executable_architecture(exe)
                        choices.append(exe)
            if len(choices) != 1:
                raise ValueError("Нужна папка Unity с одним игровым EXE рядом с папкой _Data.")
            target = choices[0]
            version = inspect(target, 0).digest
            if data.get("action") == "preview":
                token = token_id()
                self.launch_reviews[chat_id] = (token, time.monotonic() + 180, str(target), version)
                return {"executable": str(target), "token": token}
            approval = self.launch_reviews.pop(chat_id, None)
            if (data.get("action") != "launch" or not approval or approval[0] != data.get("token")
                    or approval[1] < time.monotonic() or approval[2:] != (str(target), version)):
                raise ValueError("Обновите план запуска игры.")
            subprocess.Popen([str(target)], cwd=root, creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
            self.install_event(chat_id, "Игра запущена", str(target))
            return {"launched": True}

    def install_event(self, chat_id, action, path):
        self.chats[chat_id]["events"].append(f"{action} · {path}")
        self.save()

    def open_folder(self, chat_id, kind, result_id):
        with self.condition:
            chat = self.chats[chat_id]
            if not isinstance(result_id, (str, type(None))):
                raise ValueError("Неизвестное поручение.")
            if result_id is None and kind == "source":
                current = self.active.get(chat_id)
                location = (str(current.workspace) if current and current.workspace else
                            self.effective_folders(chat_id).get("workspace") or chat.get("last_workspace"))
            else:
                message = next((m for m in chat["messages"] if m.get("result_id") == result_id), {})
                artifact = message.get("artifact_path")
                location = (message.get("workspace_path") if kind == "source" else
                            str(Path(artifact).parent) if kind == "build" and artifact else None)
            if not location:
                raise ValueError("Папка пока недоступна.")
        selected = owner_directory(location)
        if os.name == "nt":
            os.startfile(str(selected))
        else:
            subprocess.Popen(["xdg-open", str(selected)])

    def shutdown(self):
        with self.condition:
            self.closed = True
            self.telegram.stop.set()
            self.condition.notify_all()
        if self.queue_thread and self.queue_thread is not threading.current_thread():
            self.queue_thread.join(timeout=3)
        self.proxy.close()


def handler_for(workspace, host, session_token):
    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, content, mime, *, download=None):
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
                             "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
            if download:
                self.send_header("Content-Disposition", f'attachment; filename="{download}"')
            try:
                self.end_headers()
                self.wfile.write(content)
            except ConnectionError:
                self.close_connection = True

        def send_json(self, status, data):
            self.reply(status, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def do_GET(self):
            self.route(False)

        def do_POST(self):
            self.route(True)

        def route(self, post):
            if self.headers.get("Host") != host:
                self.send_json(403, {"error": "Используйте локальный адрес приложения."})
                return
            if post and (self.headers.get("Origin") != f"http://{host}"
                         or self.headers.get("X-Session-Token") != session_token):
                self.send_json(403, {"error": "Запрос с другой страницы отклонён."})
                return
            parts = urlsplit(self.path).path.strip("/").split("/")
            try:
                if not post and len(parts) == 1:
                    filename = parts[0] or "index.html"
                    if filename in STATIC:
                        return self.reply(200, (HERE / "web" / filename).read_bytes(), STATIC[filename])
                if not post and parts == ["api", "session"]:
                    if self.headers.get("Sec-Fetch-Site", "same-origin") not in {"same-origin", "none"}:
                        return self.send_json(403, {"error": "Недопустимый источник запроса."})
                    return self.send_json(200, {"token": session_token, "roles": ROLE_NAMES,
                                                "commands": COMMANDS, "model": workspace.gateway.config()["model"],
                                                "outputNames": OUTPUT_NAMES, "accessNames": ACCESS_NAMES})
                if post:
                    length = int(self.headers.get("Content-Length", "0"))
                    maximum = 7 * 1024 * 1024 if parts[-1] == "restore" else 128000
                    if not 1 <= length <= maximum or self.headers.get_content_type() != "application/json":
                        raise ValueError("Ожидается JSON допустимого размера.")
                    data = json.loads(self.rfile.read(length))
                    if not isinstance(data, dict):
                        raise ValueError("Ожидается объект JSON.")
                if parts == ["api", "outputs"]:
                    if post:
                        workspace.configure_output(data.get("item"), data.get("path"))
                    return self.send_json(200, workspace.outputs())
                if parts == ["api","services"]:
                    return self.send_json(200,workspace.services(data if post else None))
                if parts == ["api", "proxy"]:
                    return self.send_json(202 if post else 200,
                                          workspace.proxy_action(data) if post else workspace.proxy.snapshot())
                if parts == ["api","telegram-pair"] and post:
                    return self.send_json(200,workspace.telegram.pair())
                if parts == ["api","dashboard"] and not post:
                    return self.send_json(200,workspace.gateway.stats() | {
                        "tasks":workspace.store.tasks(),"traces":workspace.store.traces()[:30],
                        "otlp_error":workspace.store.get("otlp_error","")})
                if parts == ["api","traces"] and not post:
                    return self.send_json(200,workspace.store.otlp())
                if parts == ["api","queue-cancel"] and post:
                    return self.send_json(200,{"cancelled":workspace.store.cancel(data.get("id"))})
                if parts == ["api", "access-policy"]:
                    return self.send_json(200, workspace.access_policy(data if post else None))
                if post and parts == ["api", "pick-folder"]:
                    return self.send_json(200, {"path": workspace.choose_folder(data)})
                if parts == ["api", "chats"]:
                    return self.send_json(201, {"id": workspace.new_chat()}) if post else self.send_json(200, workspace.view())
                if parts[:2] == ["api", "chats"] and len(parts) >= 3:
                    chat_id = parts[2]
                    if len(parts) == 3 and not post:
                        return self.send_json(200, workspace.view(chat_id))
                    if len(parts) == 4 and parts[3] == "versions" and not post:
                        return self.send_json(200, workspace.versions(chat_id))
                    if len(parts) == 4 and parts[3] == "installations":
                        return self.send_json(200, workspace.install_action(chat_id, data) if post
                                              else workspace.installed_versions(chat_id))
                    if len(parts) == 4 and parts[3] == "bepinex-setup" and post:
                        return self.send_json(200, workspace.loader_action(chat_id, data))
                    if len(parts) == 4 and parts[3] == "game-launch" and post:
                        return self.send_json(200, workspace.game_launch(chat_id, data))
                    if len(parts)==4 and parts[3]=="tasks" and not post:
                        return self.send_json(200,workspace.store.tasks(chat_id))
                    if len(parts)==4 and parts[3]=="reminders" and not post:
                        return self.send_json(200,workspace.store.reminders(chat_id))
                    if len(parts) == 4 and post:
                        operation = parts[3]
                        if operation in {"version-preview", "restore"}:
                            return self.send_json(200, workspace.history_action(chat_id, data, operation == "restore"))
                        if operation == "run":
                            channel = "cli" if data.get("channel") == "cli" else "web"
                            return self.send_json(202, {"id": workspace.start(chat_id, data.get("task"), channel=channel)})
                        if operation == "stop":
                            workspace.stop_run(chat_id, data.get("run"))
                            return self.send_json(202, {"status": "stopping"})
                        if operation == "permissions":
                            workspace.configure(chat_id, data)
                            return self.send_json(200, {"ok": True})
                        if operation == "decision":
                            workspace.decide(chat_id, data)
                            return self.send_json(200, {"ok": True})
                        if operation == "open-folder":
                            workspace.open_folder(chat_id, data.get("kind"), data.get("run"))
                            return self.send_json(200, {"ok": True})
                    if len(parts) == 5 and parts[3] == "artifact" and not post:
                        archive, name = workspace.download(chat_id, parts[4])
                        return self.reply(200, archive, "application/zip", download=name)
                self.send_json(404, {"error": "Страница не найдена."})
            except KeyError:
                self.send_json(404, {"error": "Чат или файл не найден."})
            except (OSError, TypeError, ValueError) as error:
                self.send_json(400, {"error": str(error)[:500]})

        def log_message(self, _format, *_args):
            pass

    return Handler


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--port", type=int, default=8765)
    cli.add_argument("--ollama-port", type=int, default=11434)
    cli.add_argument("--model", default="qwen3.5:4b")
    cli.add_argument("--context", type=int, choices=(4096, 8192, 16384, 32768), default=16384)
    cli.add_argument("--turns", type=int, choices=range(1, 49), default=24, metavar="1..48")
    cli.add_argument("--data", type=Path, default=HERE / ".local-ui")
    cli.add_argument("--open", action="store_true")
    settings = cli.parse_args()
    host = f"127.0.0.1:{settings.port}"
    with ExitStack() as lifetime:
        lifetime.enter_context(profile_lock(settings.data.absolute()))
        workspace = Workspace(settings.data.absolute(), settings)
        lifetime.callback(workspace.shutdown)
        server = lifetime.enter_context(ThreadingHTTPServer(
            ("127.0.0.1", settings.port), handler_for(workspace, host, secrets.token_urlsafe(32))))
        workspace.start_services()
        address = f"http://{host}"
        print(address, flush=True)
        if settings.open:
            webbrowser.open(address)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()

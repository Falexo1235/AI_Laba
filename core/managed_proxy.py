"""Owner-controlled LiteLLM lifecycle. No agent tool can configure this service."""
from collections import deque
import hashlib
import json
import os
import re
import secrets
import socket
import subprocess
import threading
import time
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, urlopen

from core.gateway import LOCAL_MODEL_TIMEOUT
from sandbox.scope import check_entry, owner_directory

# Official multi-architecture v1.112.1 release, pinned rather than following a mutable tag.
IMAGE = "ghcr.io/berriai/litellm@sha256:2a7674629d3fe9307c7906a2d72488de6a875e27228fbe0332756753ec4d24b2"
VERSION = "1.112.1"
LABEL = "io.komoder.proxy-owner"
DEFAULT = {"backend": "ollama", "model": "qwen3.5:4b", "api_base": "http://127.0.0.1:11434",
           "port": 4000, "autostart": True, "context": 16384}


def validate(value):
    if set(value) != set(DEFAULT):
        raise ValueError("Неизвестная настройка встроенного LiteLLM.")
    if value["backend"] not in {"ollama", "openai", "anthropic", "compatible"}:
        raise ValueError("Выберите источник модели.")
    model = value["model"]
    if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/@+-]{0,149}", model):
        raise ValueError("Укажите идентификатор модели без пробелов и служебных символов.")
    if value["backend"] == "ollama" and "cloud" in model.lower():
        raise ValueError("Для Ollama выберите локальную модель.")
    if type(value["port"]) is not int or not 1024 <= value["port"] <= 65535:
        raise ValueError("Порт LiteLLM должен быть от 1024 до 65535.")
    if type(value["autostart"]) is not bool:
        raise ValueError("Некорректный автозапуск.")
    if type(value["context"]) is not int or not 4096 <= value["context"] <= 1048576:
        raise ValueError("Окно контекста должно быть от 4096 до 1048576.")
    base = value["api_base"]
    if not isinstance(base, str) or len(base) > 500:
        raise ValueError("Некорректный адрес сервера модели.")
    if value["backend"] in {"ollama", "compatible"}:
        parsed = urlsplit(base)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment or any(ord(c) < 33 for c in base)):
            raise ValueError("Укажите HTTP(S)-адрес без ключей и параметров.")
        local = parsed.hostname in {"localhost", "127.0.0.1", "::1", "host.docker.internal"}
        if value["backend"] == "ollama" and not local:
            raise ValueError("Для Ollama задайте адрес сервера на этом компьютере.")
        if parsed.scheme == "http" and not local:
            raise ValueError("Для удалённого провайдера требуется HTTPS.")
        _ = parsed.port  # Reject invalid port syntax before saving.
    elif base:
        raise ValueError("Для выбранного провайдера адрес определяется автоматически.")
    return value


def container_url(base):
    parsed = urlsplit(base)
    if parsed.hostname in {"localhost", "127.0.0.1", "::1"}:
        host = "host.docker.internal" + (":" + str(parsed.port) if parsed.port else "")
        return urlunsplit((parsed.scheme, host, parsed.path, "", ""))
    return base


def proxy_document(cfg):
    prefix = {"ollama": "ollama_chat", "compatible": "openai"}.get(cfg["backend"], cfg["backend"])
    params = {"model": prefix + "/" + cfg["model"]}
    if cfg["backend"] in {"ollama", "compatible"}:
        params["api_base"] = container_url(cfg["api_base"])
    if cfg["backend"] != "ollama":
        params["api_key"] = "os.environ/KOMODER_PROVIDER_KEY"
    else:
        params["num_ctx"] = cfg["context"]
        params["timeout"] = LOCAL_MODEL_TIMEOUT
        if cfg["model"].startswith("qwen3.5"):
            params["think"] = False
    return {"model_list": [{"model_name": cfg["model"], "litellm_params": params,
                            "model_info": {"supports_function_calling": True}}],
            "general_settings": {"master_key": "os.environ/LITELLM_MASTER_KEY"},
            "litellm_settings": {"telemetry": False, "set_verbose": False}}


class Cancelled(Exception):
    pass


class ManagedProxy:
    def __init__(self, store, secret_store, root):
        self.store, self.secrets, self.root = store, secret_store, root
        self.name = "komoder-litellm-" + hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:16]
        self.owner = store.get("proxy_owner") or secrets.token_hex(24)
        store.put("proxy_owner", self.owner)
        self.lock = threading.RLock()
        self.cancel = threading.Event()
        self.thread = None
        self.closed = False
        self.state, self.message = "stopped", "Прокси остановлен."
        self.logs = deque(maxlen=30)

    def config(self):
        return DEFAULT | self.store.get("managed_proxy", {})

    def snapshot(self):
        with self.lock:
            return {"config": self.config(), "state": self.state, "message": self.message,
                    "busy": self.state in {"starting", "pulling", "stopping"},
                    "active": bool(self.thread and self.thread.is_alive()), "logs": list(self.logs),
                    "key_set": bool(self.secrets.read("proxy_provider")), "version": VERSION,
                    "url": f"http://127.0.0.1:{self.config()['port']}/v1"}

    def configure(self, updates, key=None):
        with self.lock:
            if self.thread and self.thread.is_alive():
                raise ValueError("Остановите LiteLLM перед изменением его настроек.")
            cfg = validate(self.config() | updates)
            old = self.config()
            if key is None and (cfg["backend"], cfg["api_base"]) != (old["backend"], old["api_base"]):
                key = ""  # Never forward a previous provider's secret to a new endpoint.
            if key is not None:
                self.secrets.write("proxy_provider", key)
            self.store.put("managed_proxy", cfg)
            return cfg

    def connection(self, require_ready=True):
        with self.lock:
            if require_ready and self.state != "running":
                raise ValueError("Встроенный LiteLLM не готов. Откройте настройки и запустите прокси.")
            cfg = self.config()
            return {"provider": "managed_litellm", "base_url": f"http://127.0.0.1:{cfg['port']}/v1",
                    "model": cfg["model"], "summary_model": "", "context": cfg["context"]}

    def _set(self, state, message):
        with self.lock:
            self.state, self.message = state, message
            self.logs.append(time.strftime("%H:%M:%S") + " · " + message)

    def start(self):
        with self.lock:
            if self.closed:
                raise ValueError("Комодер завершает работу.")
            if self.thread and self.thread.is_alive():
                raise ValueError("LiteLLM уже запущен или меняет состояние.")
            cfg = validate(self.config())
            if cfg["backend"] in {"openai", "anthropic"} and not self.secrets.read("proxy_provider"):
                raise ValueError("Введите ключ выбранного облачного провайдера.")
            if not self.secrets.read("proxy_master"):
                self.secrets.write("proxy_master", "sk-" + secrets.token_urlsafe(36))
            self.cancel.clear()
            self._set("starting", "Проверяю Docker и готовлю LiteLLM…")
            self.thread = threading.Thread(target=self._serve, args=(cfg,), daemon=True, name="komoder-proxy")
            self.thread.start()

    def stop(self):
        with self.lock:
            if self.thread and self.thread.is_alive():
                self._set("stopping", "Останавливаю LiteLLM…")
                self.cancel.set()

    def recover_stopped(self):
        """Clean up an owned orphan after a crash when autostart is disabled."""
        with self.lock:
            if self.store.get("managed_proxy") is None or self.thread and self.thread.is_alive():
                return
            self._set("stopping", "Проверяю остановку прежнего контейнера LiteLLM…")
            self.thread = threading.Thread(target=self._recover_stopped, daemon=True)
            self.thread.start()

    def _recover_stopped(self):
        try:
            self._remove_owned()
            self._set("stopped", "LiteLLM остановлен.")
        except ValueError as exc:
            self._set("error", str(exc))

    def close(self):
        with self.lock:
            self.closed = True
            self.stop()
            thread = self.thread
        if thread and thread is not threading.current_thread():
            thread.join(timeout=25)

    def _docker(self, args, timeout=15, *, cleanup=False, env=None):
        try:
            process = subprocess.Popen(["docker", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       encoding="utf-8", errors="replace", env=env,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError:
            raise ValueError("Docker не найден. Установите и запустите Docker Desktop.") from None
        deadline = time.monotonic() + timeout
        try:
            while True:
                if not cleanup and self.cancel.is_set():
                    raise Cancelled()
                if time.monotonic() > deadline:
                    raise ValueError("Docker не ответил вовремя. Проверьте Docker Desktop и соединение с реестром образов.")
                try:
                    output, error = process.communicate(timeout=.25)
                    return subprocess.CompletedProcess(args, process.returncode, output[-12000:], error[-12000:])
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()

    def _owned(self, cleanup=False):
        result = self._docker(["inspect", "--type", "container", "--format",
                               '{{json .Id}} {{json .Config.Labels}} {{json .State.Running}}', self.name], cleanup=cleanup)
        if result.returncode:
            if "no such" in result.stderr.lower():
                return None
            raise ValueError("Не удалось проверить контейнер. Убедитесь, что Docker Desktop работает.")
        decoder = json.JSONDecoder()
        values, remaining = [], result.stdout.strip()
        for _ in range(3):
            value, end = decoder.raw_decode(remaining)
            values.append(value)
            remaining = remaining[end:].lstrip()
        identifier, labels, running = values
        if (labels or {}).get(LABEL) != self.owner:
            raise ValueError("Имя контейнера занято другим сервисом. Чужой контейнер не изменён.")
        return {"id": identifier, "running": running}

    def _remove_owned(self):
        owned = self._owned(cleanup=True)
        if owned:
            result = self._docker(["rm", "--force", owned["id"]], timeout=10, cleanup=True)
            if result.returncode:
                raise ValueError("Не удалось остановить контейнер LiteLLM. Проверьте Docker Desktop.")

    def _ready(self, cfg):
        # Listing routes is authenticated and performs no paid model inference.
        req = Request(f"http://127.0.0.1:{cfg['port']}/v1/models",
                      headers={"Authorization": "Bearer " + self.secrets.read("proxy_master")})
        try:
            with urlopen(req, timeout=2) as response:
                data = json.loads(response.read(65536))
                return any(item.get("id") == cfg["model"] for item in data.get("data", []))
        except (OSError, ValueError, TypeError):
            return False

    def _diagnostic(self):
        try:
            owned = self._owned(cleanup=True)
            if not owned:
                return
            result = self._docker(["logs", "--tail", "12", owned["id"]], cleanup=True)
            text = result.stdout + result.stderr
            for name in ("proxy_master", "proxy_provider"):
                key = self.secrets.read(name)
                if key:
                    text = text.replace(key, "[ключ скрыт]")
            text = re.sub(r"\x1b\[[0-9;]*m", "", text)
            text = re.sub(r"sk-[A-Za-z0-9_-]+", "[ключ скрыт]", text)
            with self.lock:
                self.logs.extend(line[:500] for line in text.splitlines()[-12:])
        except Exception:
            pass

    def _serve(self, cfg):
        failure, docker_ready = None, False
        try:
            info = self._docker(["info", "--format", "{{.OSType}}"])
            if info.returncode or info.stdout.strip() != "linux":
                raise ValueError("Запустите Docker Desktop в режиме Linux-контейнеров.")
            docker_ready = True
            self._remove_owned()  # Recover our container after a previous process crash.
            with socket.socket() as probe:
                try:
                    probe.bind(("127.0.0.1", cfg["port"]))
                except OSError:
                    raise ValueError("Порт LiteLLM занят. Выберите другой порт в настройках.") from None
            if self._docker(["image", "inspect", IMAGE, "--format", "{{.Id}}"]).returncode:
                self._set("pulling", "Скачиваю официальный образ LiteLLM. Первый запуск может занять несколько минут…")
                if self._docker(["pull", IMAGE], timeout=900).returncode:
                    raise ValueError("Не удалось скачать LiteLLM с ghcr.io. Проверьте интернет и повторите запуск.")
            if self.cancel.is_set():
                raise Cancelled()
            self._set("starting", "Запускаю LiteLLM и проверяю готовность…")
            directory = self.root / "litellm"
            directory.mkdir(exist_ok=True)
            owner_directory(directory)
            config = directory / "config.yaml"
            if config.exists():
                check_entry(config)
            # JSON is a YAML subset. Only environment variable references are stored here.
            config.write_text(json.dumps(proxy_document(cfg), ensure_ascii=False), encoding="utf-8")
            env = os.environ.copy()
            env["LITELLM_MASTER_KEY"] = self.secrets.read("proxy_master")
            env["KOMODER_PROVIDER_KEY"] = self.secrets.read("proxy_provider") or "unused-local-key"
            command = ["run", "--detach", "--name", self.name, "--label", LABEL + "=" + self.owner,
                       "--restart", "no", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                       "--memory", "2g", "--cpus", "2", "--pids-limit", "256",
                       "--log-opt", "max-size=2m", "--log-opt", "max-file=1",
                       "--publish", f"127.0.0.1:{cfg['port']}:4000",
                       "--add-host", "host.docker.internal:host-gateway",
                       "--mount", f"type=bind,source={config},target=/app/komoder.yaml,readonly",
                       "--env", "LITELLM_MASTER_KEY", "--env", "KOMODER_PROVIDER_KEY",
                       "--env", "LITELLM_TELEMETRY_DISABLED=true", "--env", "LITELLM_LOCAL_MODEL_COST_MAP=True",
                       IMAGE, "--config", "/app/komoder.yaml", "--host", "0.0.0.0", "--port", "4000"]
            result = self._docker(command, timeout=45, env=env)
            if result.returncode:
                raise ValueError("Docker не запустил LiteLLM. Проверьте свободный порт, память и доступ к папке приложения.")
            deadline = time.monotonic() + 150
            while not self._ready(cfg):
                if self.cancel.wait(1):
                    raise Cancelled()
                owned = self._owned()
                if not owned or not owned["running"] or time.monotonic() > deadline:
                    self._diagnostic()
                    raise ValueError("LiteLLM не перешёл в готовое состояние. Подробности ниже в журнале.")
            self._set("running", "LiteLLM готов. Маршрут модели доступен, расход токенов учитывается.")
            failures = 0
            while not self.cancel.wait(3):
                failures = 0 if self._ready(cfg) else failures + 1
                if failures >= 3:
                    self._diagnostic()
                    raise ValueError("Связь с LiteLLM потеряна. Повторите запуск.")
        except Cancelled:
            pass
        except Exception as exc:
            failure = str(exc) if isinstance(exc, ValueError) else "Не удалось запустить LiteLLM. Проверьте Docker и настройки."
        finally:
            if docker_ready:
                try:
                    self._remove_owned()
                except ValueError as exc:
                    failure = failure or str(exc)
            self._set("error" if failure else "stopped", failure or "LiteLLM остановлен.")

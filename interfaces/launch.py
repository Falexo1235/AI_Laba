"""Start the Windows dependencies installed for this Komoder profile."""
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time
from urllib.parse import urlsplit
from urllib.request import build_opener, ProxyHandler

HERE = Path(__file__).resolve().parents[1]
DATA = HERE / ".local-ui"
HTTP = build_opener(ProxyHandler({}))


def local_json(port, path):
    try:
        with HTTP.open(f"http://127.0.0.1:{port}{path}", timeout=1) as response:
            return json.loads(response.read(65536))
    except (OSError, ValueError):
        return {}


def settings():
    database = DATA / "harness.sqlite3"
    if not database.is_file():
        return {}, {}
    try:
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1) as db:
            rows = dict(db.execute("SELECT key,value FROM kv WHERE key IN ('gateway','managed_proxy')"))
        return json.loads(rows.get("gateway", "{}")), json.loads(rows.get("managed_proxy", "{}"))
    except (sqlite3.Error, ValueError):
        return {}, {}


def launch_ollama(gateway, proxy):
    source = gateway.get("provider", "ollama")
    if source == "managed_litellm" and proxy.get("backend", "ollama") == "ollama":
        base = proxy.get("api_base", "http://127.0.0.1:11434")
    elif source == "ollama":
        base = gateway.get("base_url", "http://127.0.0.1:11434")
    else:
        return
    url = urlsplit(base)
    if url.scheme != "http" or url.hostname not in {"127.0.0.1", "localhost"} or url.port != 11434:
        return
    if local_json(11434, "/api/version").get("version"):
        return
    install = Path(os.environ["LOCALAPPDATA"]) / "Programs" / "Ollama"
    executable = install / "ollama.exe"
    if not executable.is_file():
        print("Ollama пока не найдена в папке установки Windows.", flush=True)
        return
    config = os.environ | {"OLLAMA_HOST": "127.0.0.1:11434", "OLLAMA_NO_CLOUD": "1"}
    DATA.mkdir(exist_ok=True)
    with (DATA / "ollama-launch.log").open("ab") as log:
        subprocess.Popen([str(executable), "serve"], cwd=install, env=config, stdout=log, stderr=log,
                         creationflags=subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS)
    print("Запускаю локальную Ollama…", flush=True)


def docker_ready(executable):
    try:
        result = subprocess.run([executable, "info", "--format", "{{.OSType}}"], capture_output=True,
                                timeout=5, creationflags=subprocess.CREATE_NO_WINDOW)
        return result.returncode == 0 and result.stdout.strip() == b"linux"
    except (OSError, subprocess.TimeoutExpired):
        return False


def launch_docker():
    executable = shutil.which("docker.exe")
    desktop = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Docker" / "Docker" / "Docker Desktop.exe"
    if not executable and desktop.is_file():
        executable = str(desktop.parent / "resources" / "bin" / "docker.exe")
    if not executable or docker_ready(executable) or not desktop.is_file():
        return
    # Docker Desktop's single-instance mechanism also handles a service that is still starting.
    subprocess.Popen([str(desktop)], cwd=desktop.parent, creationflags=subprocess.CREATE_NO_WINDOW)
    print("Жду Docker Desktop…", flush=True)
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        if docker_ready(executable):
            return
        time.sleep(1)
    print("Docker ещё запускается. Прокси можно запустить из настроек, когда Docker будет готов.", flush=True)


def main():
    if "roles" in local_json(8765, "/api/session"):
        import webbrowser
        webbrowser.open("http://127.0.0.1:8765")
        return 0
    if os.name == "nt":
        gateway, proxy = settings()
        for operation, args in ((launch_ollama, (gateway, proxy)), (launch_docker, ())):
            try:
                operation(*args)
            except (OSError, ValueError) as error:
                print(str(error), flush=True)
    return subprocess.call([sys.executable, str(HERE / "webui.py"), "--open"], cwd=HERE)


if __name__ == "__main__":
    raise SystemExit(main())

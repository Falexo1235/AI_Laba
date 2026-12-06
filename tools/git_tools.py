"""Launch a fixed Git CLI operation with only the approved repository mounted."""
import json
from pathlib import Path
import os
import subprocess
import uuid

from core.assistant import HERE, IMAGE
from sandbox.scope import IGNORED, check_entry, owner_directory, safe_component


def select_paths(root, paths, *, required):
    if not isinstance(paths, list) or len(paths) > 32 or (required and not paths):
        raise ValueError("Выберите до 32 конкретных файлов.")
    seen = set()
    for path in paths:
        if not isinstance(path, str) or len(path) > 480:
            raise ValueError("Нужен относительный путь к файлу.")
        parts = path.split("/")
        if any(not safe_component("".join("x" if c.isalnum() and not c.isascii() else c for c in p))
               or p.casefold() in IGNORED for p in parts):
            raise ValueError("Путь Git выходит за область разрешённых файлов.")
        if path.casefold() in seen:
            raise ValueError("Один файл указан дважды.")
        seen.add(path.casefold())
        target = root
        for part in parts:
            if target != root and (target / ".git").exists():
                raise ValueError("Файл находится во вложенном репозитории.")
            target = target / part
            try:
                check_entry(target)
            except FileNotFoundError:
                pass
        if target.is_dir():
            raise ValueError("Укажите отдельный файл.")
    return paths


def mount(path, target, readonly=True):
    if any(c in str(path) for c in (',', '"', '\n', '\r')):
        raise ValueError("Путь несовместим с параметрами подключения Docker.")
    return ["--mount", f"type=bind,source={path},target={target}" + (",readonly" if readonly else "")]


def invoke(root, op, paths=None, message="", token=""):
    root = owner_directory(root)
    meta = root / ".git"
    if op in {"preview", "commit", "diff"}:
        select_paths(root, paths, required=op != "diff")
    if op in {"preview", "commit"} and (not isinstance(message, str) or not message.strip()
            or len(message) > 500 or any(ord(ch) < 32 and ch != "\n" for ch in message)):
        raise ValueError("Укажите сообщение коммита длиной до 500 символов.")
    if op == "init":
        meta.mkdir()  # Exclusive: never reinitialize an existing repository.
    try:
        owner_directory(meta)
        if op == "commit":
            # Reject host links before giving Git write access to the metadata directory.
            for directory, subdirs, files in os.walk(meta):
                for name in [*subdirs, *files]:
                    check_entry(Path(directory, name))
        name = "mod-assistant-git-" + uuid.uuid4().hex
        command = ["docker", "run", "--rm", "-i", "--name", name, "--pull=never", "--network=none",
                   "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                   "--pids-limit=32", "--memory=512m", "--cpus=1", "--log-driver=none",
                   "--tmpfs=/tmp:rw,nosuid,nodev,size=160m,mode=1777", *mount(root, "/repo"),
                   *mount(HERE / "sandbox" / "git_worker.py", "/tool.py"), "--entrypoint", "python3"]
        if op in {"init", "commit"}:
            command.extend(mount(meta, "/repo/.git", False))
        command.extend([IMAGE, "-B", "/tool.py"])
        args = {"op": op, "paths": paths, "message": message, "token": token, "windows": os.name == "nt"}
        try:
            reply = subprocess.run(command, input=json.dumps(args).encode(), capture_output=True,
                                   timeout=80, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=10, check=False)
            raise ValueError("Git превысил время выполнения. Проверьте статус репозитория.")
        if reply.returncode:
            raise ValueError("Ошибка контейнера Git: " + reply.stderr.decode("utf-8", "replace")[-900:])
        data = json.loads(reply.stdout)
        if not data["ok"]:
            raise ValueError(data["error"])
        return data["result"]
    except Exception:
        if op == "init" and meta.is_dir() and not any(meta.iterdir()):
            meta.rmdir()
        raise

"""Fixed Git CLI operations. Executed in an offline, short-lived container."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path("/repo")
META = ROOT / ".git"
LIMIT = 120_000
SAFE_KEYS = re.compile(r"core\.(repositoryformatversion|filemode|bare|logallrefupdates|symlinks|ignorecase|autocrlf|eol|precomposeunicode|protectntfs)|user\.(name|email)|remote\..+\.(url|pushurl|fetch)|branch\..+\.(remote|merge|description|vscode-merge-base)|gui\..+")
BASE = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
            GIT_DIR=str(META), GIT_WORK_TREE=str(ROOT), GIT_LITERAL_PATHSPECS="1",
            GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1",
            GIT_ATTR_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="", LC_ALL="C.UTF-8")


def git(*args, env=None, data=None, codes=(0,), truncate=False):
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        result = subprocess.run(["git", "--no-pager", "-c", "safe.directory=/repo",
                                 "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                                 "-c", "core.untrackedCache=false", "-c", "gc.auto=0",
                                 "-c", "core.quotePath=false", *args], env=BASE | (env or {}),
                                cwd=ROOT, input=data, stdout=out, stderr=err, timeout=20)
        err.seek(0)
        if result.returncode not in codes:
            raise ValueError(err.read(1400).decode("utf-8", "replace").strip() or "Команда Git отклонена.")
        out.seek(0)
        answer = out.read(LIMIT + 1)
        if len(answer) > LIMIT:
            if not truncate:
                raise ValueError("Вывод Git слишком велик. Выберите меньше файлов.")
            return answer[:LIMIT] + "\n… (вывод сокращён)".encode()
        return answer


def check_repo():
    if not (META / "HEAD").is_file() or not (META / "config").is_file():
        raise ValueError("В корне рабочей папки нужен обычный репозиторий с каталогом .git.")
    keys = git("config", "--file", str(META / "config"), "--no-includes", "--name-only", "--list")
    for key in keys.decode().splitlines():
        if not SAFE_KEYS.fullmatch(key):
            raise ValueError("Конфигурация Git требует отдельной поддержки: " + key)
    if any((META / name).exists() for name in ("commondir", "objects/info/alternates", "shallow")):
        raise ValueError("Эта операция поддерживает автономный обычный репозиторий.")


def branch_head():
    branch = git("symbolic-ref", "HEAD").decode().strip()
    if not branch.startswith("refs/heads/"):
        raise ValueError("Выберите локальную ветку Git.")
    head = git("rev-parse", "--verify", "--quiet", "HEAD", codes=(0, 1)).decode().strip()
    return branch, head


def proposal(paths, message, tmp, preview):
    if any((META / flag).exists() for flag in (
        "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer"
    )) or git("ls-files", "-u"):
        raise ValueError("Сначала завершите текущую операцию Git и разрешите конфликты индекса.")
    branch, head = branch_head()
    if git("diff", "--cached", "--name-only", "--no-renames", "--", *paths):
        raise ValueError("Выбранный файл уже содержит staged-изменения владельца. Исключите его или завершите работу с индексом.")
    attrs = git("check-attr", "-z", "filter", "--", *paths).split(b"\0")
    if any(value not in {b"unspecified", b"unset"} for value in attrs[2::3]):
        raise ValueError("Выбранный файл использует внешний Git-фильтр. Подготовьте его через обычный Git.")
    for p in paths:
        target = ROOT / p
        if target.exists() and (not target.is_file() or target.stat().st_size > 32 * 1024 * 1024):
            raise ValueError("Выберите обычные файлы размером до 32 МиБ.")
    env = {"GIT_INDEX_FILE": str(tmp / "proposal")}
    if preview:
        (tmp / "objects").mkdir()
        env.update(GIT_OBJECT_DIRECTORY=str(tmp / "objects"), GIT_ALTERNATE_OBJECT_DIRECTORIES=str(META / "objects"))
    git("read-tree", head or "--empty", env=env)
    git("add", "-A", "--", *paths, env=env)
    changed = git("diff", "--cached", "--name-only", "-z", "--no-renames", env=env)
    if not changed:
        raise ValueError("В выбранных файлах нет изменений для коммита.")
    names = [p.decode("utf-8") for p in changed.rstrip(b"\0").split(b"\0")]
    if not set(names) <= set(paths):
        raise ValueError("Git выбрал дополнительные пути. Укажите точные имена файлов.")
    tree = git("write-tree", env=env).decode().strip()
    patch = git("diff", "--cached", "--no-ext-diff", "--no-textconv", "--no-renames", "--color=never", env=env)
    name = git("config", "--get", "user.name", codes=(0, 1)).decode().strip() or "Комодер"
    email = git("config", "--get", "user.email", codes=(0, 1)).decode().strip() or "komoder@localhost"
    env.update(GIT_AUTHOR_NAME=name, GIT_COMMITTER_NAME=name, GIT_AUTHOR_EMAIL=email, GIT_COMMITTER_EMAIL=email)
    signature = hashlib.sha256(json.dumps([branch, head, tree, paths, message, name, email]).encode()).hexdigest()
    details = {"branch": branch.removeprefix("refs/heads/"), "author": f"{name} <{email}>",
               "message": message, "files": names, "diff": patch.decode("utf-8", "replace"), "token": signature}
    return details, env, branch, head, tree


def commit(paths, message, expected, tmp):
    # The same index lock is used by git add and checkout. Keep unrelated staged entries.
    lock = META / "index.lock"
    with lock.open("xb") as stream:
        pass
    retain_lock = False
    try:
        details, env, branch, head, tree = proposal(paths, message, tmp, False)
        if details["token"] != expected:
            raise ValueError("Состав коммита изменился после просмотра. Запросите новое подтверждение.")
        real = META / "index"
        next_index = tmp / "next-index"
        actual = {"GIT_INDEX_FILE": str(next_index)}
        if real.exists():
            shutil.copyfile(real, next_index)
        else:
            git("read-tree", head or "--empty", env=actual)
        changed = details["files"]
        entries = git("ls-files", "--stage", "-z", "--", *changed, env=env)
        git("update-index", "--force-remove", "--", *changed, env=actual)
        git("update-index", "-z", "--index-info", env=actual, data=entries)
        with next_index.open("rb") as source, lock.open("wb") as target:
            shutil.copyfileobj(source, target)
            target.flush()
            os.fsync(target.fileno())
        oid = git("commit-tree", tree, *(["-p", head] if head else []), "-F", "-",
                  env=env, data=(message+"\n").encode()).decode().strip()
        if branch_head() != (branch, head):
            raise ValueError("Ветка изменилась. Повторите просмотр.")
        zero = "0" * len(oid)
        git("update-ref", "-m", "Mod Assistant commit", branch, oid, head or zero)
        try:
            lock.replace(real)
        except OSError:
            try:
                git("update-ref", branch, head or zero, oid)
            except ValueError:
                retain_lock = True
                raise ValueError("Не удалось завершить запись индекса. Сохранён подготовленный .git/index.lock. Проверьте git status.")
            raise
        return {"commit": oid, "branch": details["branch"], "files": changed}
    finally:
        if not retain_lock:
            lock.unlink(missing_ok=True)


def execute(args):
    if args["windows"]:
        BASE.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.filemode", GIT_CONFIG_VALUE_0="false")
    op = args["op"]
    if op == "init":
        if any(META.iterdir()):
            raise ValueError("Каталог .git уже занят.")
        git("init", "--template=", "--initial-branch=main")
        if args["windows"]:
            git("config", "core.filemode", "false")
            git("config", "core.ignorecase", "true")
        return {"branch": "main"}
    check_repo()
    if op == "status":
        return {"status": git("status", "--short", "--branch", "--ignore-submodules=all",
                              "--untracked-files=normal", truncate=True).decode("utf-8", "replace")}
    if op == "diff":
        paths = args["paths"]
        return {key: git("diff", *flags, "--no-ext-diff", "--no-textconv", "--ignore-submodules=all",
                         "--no-renames", "--color=never", "--", *paths, truncate=True).decode("utf-8", "replace")
                for key, flags in (("working", []), ("staged", ["--cached"]))}
    with tempfile.TemporaryDirectory() as folder:
        tmp = Path(folder)
        if op == "preview":
            return proposal(args["paths"], args["message"], tmp, True)[0]
        if op == "commit":
            return commit(args["paths"], args["message"], args["token"], tmp)
    raise ValueError("Недоступная операция Git.")


if __name__ == "__main__":
    try:
        print(json.dumps({"ok": True, "result": execute(json.load(sys.stdin))}))
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(json.dumps({"ok": False, "error": str(exc)[:1800]}))

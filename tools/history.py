"""Bounded local history of individual writes to a chat's approved working directory."""

from dataclasses import dataclass
from contextlib import closing, contextmanager
import difflib
import hashlib
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time

from sandbox.scope import ASSETS, check_entry, owner_directory
from sandbox.worker import SourceFiles, scoped_file, source_files
from tools.project_paths import project_path

FILE_LIMIT = 1024 * 1024
STORE_LIMIT = 64 * 1024 * 1024
ENTRY_LIMIT = 500
EXTENSIONS = {".cs", *ASSETS}
ABSENT = "missing"


@dataclass
class Version:
    digest: str
    size: int
    data: bytes | None


def inspect(path, limit=FILE_LIMIT):
    try:
        info = check_entry(path)
    except FileNotFoundError:
        return Version(ABSENT, 0, None)
    digest = hashlib.sha256()
    buffer = bytearray()
    size = 0
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
            raise ValueError("Файл заменён до чтения.")
        while chunk := stream.read(128 * 1024):
            size += len(chunk)
            digest.update(chunk)
            if size <= limit:
                buffer.extend(chunk)
        end = os.fstat(stream.fileno())
        if (size, end.st_mtime_ns) != (opened.st_size, opened.st_mtime_ns):
            raise ValueError("Файл изменился во время чтения. Повторите действие.")
    return Version(digest.hexdigest(), size, bytes(buffer) if size <= limit else None)


def as_text(version):
    if version.digest == ABSENT:
        return ""
    if version.data is None or b"\0" in version.data:
        return None
    try:
        return version.data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def difference(before, after, left, right):
    if before == after:
        return "Содержимое совпадает."
    if max(len(before), len(after)) > 128000 or max(before.count("\n"), after.count("\n")) > 2000:
        return "Для большого текста ниже доступны полные версии."
    lines = difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                                 fromfile=left, tofile=right)
    output = []
    size = 0
    for line in lines:
        if size + len(line) > 18000 or len(output) >= 240:
            output.append("… Показана часть отличий.")
            break
        output.append(line.rstrip("\r\n"))
        size += len(line)
    return "\n".join(output)


def merged_text(current, after, before):
    if current == after or current == before:
        return before, False
    if after == before:
        return current, False
    # Standalone three-file merge. The scratch directory is outside the user's repository.
    git = shutil.which("git")
    if not git:
        return None, True
    with tempfile.TemporaryDirectory() as folder:
        paths = []
        for name, contents in (("current", current), ("agent", after), ("previous", before)):
            target = Path(folder, name)
            target.write_bytes(contents.encode("utf-8"))
            paths.append(str(target))
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_CEILING_DIRECTORIES=str(Path(folder).parent))
        try:
            result = subprocess.run([git, "--no-pager", "merge-file", "-p", "--diff3",
                                     "-L", "CURRENT", "-L", "AGENT", "-L", "PREVIOUS", *paths],
                                    cwd=folder, env=env, capture_output=True, timeout=12,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired):
            return None, True
    if not 0 <= result.returncode <= 127:
        return None, True
    return result.stdout.decode("utf-8"), bool(result.returncode)


class History:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        with self.connect() as db:
            db.execute("PRAGMA auto_vacuum=FULL")
            db.execute("""CREATE TABLE IF NOT EXISTS versions (
                id INTEGER PRIMARY KEY AUTOINCREMENT, chat TEXT, root TEXT, path TEXT, action TEXT,
                created REAL, old_hash TEXT, old_size INTEGER, old_data BLOB,
                new_hash TEXT, new_size INTEGER, new_data BLOB, applied INTEGER DEFAULT 1)""")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(versions)")}
            if "batch" not in columns:
                db.execute("ALTER TABLE versions ADD COLUMN batch TEXT")
            if "batch_count" not in columns:
                db.execute("ALTER TABLE versions ADD COLUMN batch_count INTEGER")
            self.prune(db)

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, timeout=15)) as db:
            db.row_factory = sqlite3.Row
            with db:
                yield db

    def record(self, chat, root, relative, action, old, new, batch=(None, None)):
        with self.connect() as db:
            return db.execute("""INSERT INTO versions
                              (chat,root,path,action,created,old_hash,old_size,old_data,new_hash,new_size,new_data,applied,batch,batch_count)
                              VALUES(?,?,?,?,?,?,?,?,?,?,?,0,?,?)""",
                              (chat, str(root), relative, action, time.time(), old.digest, old.size,
                               old.data, new.digest, new.size, new.data, *batch)).lastrowid

    @staticmethod
    def prune(db):
        db.execute("""DELETE FROM versions WHERE id IN (
            SELECT id FROM (SELECT id, row_number() OVER (ORDER BY id DESC) AS n,
            sum(coalesce(length(old_data),0)+coalesce(length(new_data),0))
                OVER (ORDER BY id DESC) AS size FROM versions)
            WHERE n > ? OR size > ?)""", (ENTRY_LIMIT, STORE_LIMIT))

    @staticmethod
    def recover(db, chat, root):
        pending = db.execute("SELECT id,path,old_hash FROM versions WHERE chat=? AND root=? AND applied=0",
                             (chat, str(root))).fetchall()
        for row in pending:
            path = project_path(root, row["path"])
            # A crash before replace leaves the old file intact. Preserve the backup
            # whenever the file has changed, including subsequent edits by the owner.
            if inspect(path).digest == row["old_hash"]:
                db.execute("DELETE FROM versions WHERE id=?", (row["id"],))
            else:
                db.execute("UPDATE versions SET applied=1 WHERE id=?", (row["id"],))

    def entries(self, chat, root):
        with self.lock, self.connect() as db:
            self.recover(db, chat, root)
            return [dict(row) for row in db.execute("""SELECT id,path,action,created,old_size,new_size,batch,batch_count,
                (old_hash=? OR old_data IS NOT NULL) AS available,
                (old_size>? OR new_size>?) AS skipped FROM versions WHERE chat=? AND root=?
                ORDER BY id DESC""", (ABSENT, FILE_LIMIT, FILE_LIMIT, chat, str(root)))]

    def recorded_paths(self, chat):
        with self.lock, self.connect() as db:
            return [dict(row) for row in db.execute("""SELECT id,root,path,action,created,
                (old_hash=? OR old_data IS NOT NULL) AS available,
                (old_data IS NULL AND old_size>? OR new_data IS NULL AND new_size>?) AS skipped
                FROM versions WHERE chat=? AND applied=1 ORDER BY id DESC""", (ABSENT, FILE_LIMIT, FILE_LIMIT, chat))]

    def states(self, chat, root, item):
        if type(item) is not int:
            raise ValueError("Выберите версию файла.")
        with self.connect() as db:
            row = db.execute("SELECT * FROM versions WHERE id=? AND chat=? AND root=?",
                             (item, chat, str(root))).fetchone()
        if not row:
            raise ValueError("Версия недоступна в этой рабочей папке.")
        target = project_path(root, row["path"])
        old = Version(row["old_hash"], row["old_size"], row["old_data"])
        agent = Version(row["new_hash"], row["new_size"], row["new_data"])
        if old.digest != ABSENT and old.data is None:
            raise ValueError("Предыдущий файл превышал лимит. В истории сохранён только SHA-256.")
        return target, old, agent, inspect(target)

    def preview(self, chat, root, item, compare=False):
        with self.lock:
            target, old, agent, current = self.states(chat, root, item)
        result = {"path": target.relative_to(root).as_posix(), "current": current.digest,
                  "agent": agent.digest, "previous": old.digest, "current_size": current.size,
                  "previous_size": old.size, "changed": current.digest != agent.digest,
                  "remove": old.digest == ABSENT, "already": current.digest == old.digest}
        if compare:
            texts = [as_text(v) for v in (current, agent, old)]
            if target.suffix.lower() in ASSETS or any(t is None for t in texts):
                result["merge_note"] = "Для двоичных файлов и пропущенных больших версий доступны сравнение хешей и выбор целого файла."
            else:
                current_text, agent_text, old_text = texts
                proposed, conflict = merged_text(*texts)
                result.update(current_text=current_text, previous_text=old_text, agent_text=agent_text,
                              user_diff=difference(agent_text, current_text, "После агента", "Сейчас"),
                              agent_diff=difference(old_text, agent_text, "До правки", "После агента"),
                              merged=current_text if proposed is None else proposed, conflict=conflict)
                if proposed is None:
                    result["merge_note"] = "Автослияние недоступно. Перенесите нужные строки в итоговый текст вручную."
        return result

    def change(self, chat, root, target, temporary, expected, action, *, backup_limit=FILE_LIMIT, batch=(None, None)):
        relative = target.relative_to(root).as_posix()
        with self.lock:
            target = project_path(root, relative)
            old = inspect(target, backup_limit)
            if old.digest != expected:
                raise ValueError("Файл снова изменился. Откройте актуальное сравнение.")
            new = inspect(temporary) if temporary is not None else Version(ABSENT, 0, None)
            if old.digest == new.digest:
                return
            # Persist the before-image before touching the working file, also on forced restores.
            item = self.record(chat, root, relative, action, old, new, batch)
            try:
                project_path(root, relative)
                if inspect(target).digest != expected:
                    raise ValueError("Файл снова изменился. Откройте актуальное сравнение.")
                if temporary is None:
                    target.unlink()
                elif expected == ABSENT and os.name == "nt":
                    temporary.rename(target)  # On Windows rename refuses an existing destination.
                elif expected == ABSENT:
                    # Atomic create without overwriting a file that appeared meanwhile.
                    os.link(temporary, target)
                    temporary.unlink()
                else:
                    temporary.replace(target)
            except Exception:
                with self.connect() as db:
                    db.execute("DELETE FROM versions WHERE id=?", (item,))
                raise
            with self.connect() as db:
                db.execute("UPDATE versions SET applied=1 WHERE id=?", (item,))
                self.prune(db)
            return item, new.digest

    def restore(self, chat, root, item, current_hash, mode, content=None, *, backup_limit=FILE_LIMIT):
        with self.lock:
            target, old, agent, current = self.states(chat, root, item)
            if current_hash != current.digest:
                raise ValueError("Файл снова изменился. Откройте актуальное сравнение.")
            data = old.data
            if mode == "merge":
                if (target.suffix.lower() in ASSETS or any(as_text(v) is None for v in (current, agent, old))
                        or not isinstance(content, str) or "\x00" in content):
                    raise ValueError("Для этой версии текстовое слияние недоступно.")
                if any(line.startswith(("<<<<<<< CURRENT", "||||||| AGENT", ">>>>>>> PREVIOUS"))
                       for line in content.splitlines()):
                    raise ValueError("Разрешите отмеченные конфликты перед сохранением.")
                data = content.encode("utf-8")
                if len(data) > FILE_LIMIT:
                    raise ValueError("Итоговый текст превышает 1 МиБ.")
            elif mode != "force" and (mode != "restore" or current.digest != agent.digest):
                raise ValueError("Текущая версия отличается. Выберите способ отката.")
            if current.digest == old.digest and mode != "merge":
                return
            action = "Перенос правок" if mode == "merge" else "Откат"
            if data is None:
                self.change(chat, root, target, None, current.digest, action, backup_limit=backup_limit)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                owner_directory(target.parent)
                with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
                    prepared = Path(tmp, "content")
                    prepared.write_bytes(data)
                    self.change(chat, root, target, prepared, current.digest, action, backup_limit=backup_limit)


class TrackedSources(SourceFiles):
    def __init__(self, root, assets, history, chat):
        super().__init__(root, assets)
        self.history = history
        self.chat = chat

    def patch_source(self, path, before, after):
        self.expected = inspect(scoped_file(self.source, path, {".cs"})).digest
        try:
            return super().patch_source(path, before, after)
        finally:
            del self.expected

    def update_source(self, destination, write):
        expected = getattr(self, "expected", None)
        if expected is None:
            expected = inspect(destination).digest
        destination.parent.mkdir(parents=True, exist_ok=True)
        owner_directory(destination.parent)
        with tempfile.TemporaryDirectory(dir=destination.parent) as folder:
            temp = Path(folder, "content")
            write(temp)
            return self.history.change(self.chat, self.source, destination, temp, expected, "Правка агента")

    def import_tree(self, seed):
        inputs = source_files(seed, EXTENSIONS)
        pairs = [(p, scoped_file(self.source, p.relative_to(seed).as_posix(), EXTENSIONS)) for p in inputs]
        existing = {p.relative_to(self.source).as_posix().casefold() for p in source_files(self.source, EXTENSIONS)}
        if any(target.relative_to(self.source).as_posix().casefold() in existing for _, target in pairs):
            raise ValueError("Импорт пересекается с файлами в рабочей папке.")
        created = []
        self.expected = ABSENT
        try:
            for src, target in pairs:
                item, digest = self.update_source(target, lambda tmp: shutil.copyfile(src, tmp))
                created.append((target, item, digest))
        except (ValueError, OSError):
            with self.history.lock, self.history.connect() as db:
                for target, item, digest in reversed(created):
                    target = scoped_file(self.source, target.relative_to(self.source).as_posix(), EXTENSIONS)
                    if inspect(target).digest == digest:
                        target.unlink()
                        db.execute("DELETE FROM versions WHERE id=?", (item,))
            raise
        finally:
            del self.expected
        return len(pairs)

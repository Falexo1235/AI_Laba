"""Bounded file, text and string searches within an approved directory."""
import os
from contextlib import contextmanager
from pathlib import Path
import stat

from tools.project_paths import EXCLUDED, project_path
from sandbox.scope import check_entry, owner_directory

MiB = 1024 * 1024
ENTRY_LIMIT = 5000
BYTE_LIMIT = 64 * MiB
WINDOW_LIMIT = 32 * MiB


@contextmanager
def checked_binary(root, relative):
    target = project_path(root, relative)
    entry = check_entry(target)
    if not stat.S_ISREG(entry.st_mode):
        raise ValueError("Укажите обычный файл в разрешённой папке.")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(target, flags), "rb") as stream:
        start = os.fstat(stream.fileno())
        if (start.st_dev, start.st_ino) != (entry.st_dev, entry.st_ino):
            raise ValueError("Файл заменён после проверки пути.")
        yield stream, start.st_size
        end = os.fstat(stream.fileno())
        if (start.st_size, start.st_mtime_ns) != (end.st_size, end.st_mtime_ns):
            raise ValueError("Файл изменился во время чтения. Повторите поиск.")


def binary_window(root, path, query, offset):
    if not isinstance(query, str) or not 1 <= len(query) <= 180 or type(offset) is not int or offset < 0:
        raise ValueError("Укажите буквальную строку и неотрицательное смещение.")
    patterns = [(encoding, query.encode(encoding).lower()) for encoding in ("utf-8", "utf-16-le")]
    overlap = max(len(pattern) for _, pattern in patterns) - 1
    found = []
    with checked_binary(root, path) as (stream, size):
        if offset > size:
            raise ValueError("Смещение выходит за пределы файла.")
        limit = min(offset + WINDOW_LIMIT, size)
        scan_to = min(limit + overlap, size)
        stream.seek(offset)
        position, carry = offset, b""
        while position < scan_to:
            chunk = stream.read(min(1024 * 1024, scan_to - position))
            if not chunk:
                break
            data = (carry + chunk).lower()
            base = position - len(carry)
            block = []
            for encoding, pattern in patterns:
                index = max(0, position - len(pattern) + 1 - base)
                for _ in range(30):
                    index = data.find(pattern, index)
                    if index < 0 or base + index >= limit:
                        break
                    block.append({"offset": base + index, "encoding": encoding})
                    index += 1
            found.extend(sorted(block, key=lambda match: match["offset"]))
            if len(found) >= 30:
                break
            position += len(chunk)
            carry = data[-overlap:] if overlap else b""
    hits = found[:30]
    next_offset = hits[-1]["offset"] + 1 if len(found) >= 30 else limit if limit < size else None
    return {"path": path, "size": size, "matches": hits, "next_offset": next_offset}


def sample(root, path, offset, length):
    if type(offset) is not int or offset < 0 or type(length) is not int or not 1 <= length <= MiB:
        raise ValueError("Размер копии от 1 байта до 1 МиБ и неотрицательное смещение.")
    with checked_binary(root, path) as (stream, size):
        if offset + length > size:
            raise ValueError("Диапазон выходит за пределы файла.")
        stream.seek(offset)
        data = stream.read(length)
        if len(data) != length:
            raise ValueError("Файл изменился во время чтения.")
    return data


def files_beneath(root, start):
    visited = 0
    pending = [start]
    while pending and visited < ENTRY_LIMIT:
        folder = pending.pop()
        owner_directory(folder)
        with os.scandir(folder) as entries:
            for entry in entries:
                visited += 1
                if visited > ENTRY_LIMIT or entry.name.casefold() in EXCLUDED:
                    continue
                if entry.name.startswith("."):
                    continue
                path = Path(entry.path)
                try:
                    info = check_entry(path)
                except (OSError, ValueError):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    pending.append(path)
                else:
                    yield path
    yield None if visited >= ENTRY_LIMIT else False


def contains(root, path, query, mode, size):
    with checked_binary(root, path) as (stream, opened_size):
        if opened_size != size:
            raise ValueError("Файл изменился до начала поиска. Повторите поиск.")
        data = stream.read(size + 1)
    if len(data) != size:
        return []
    if mode == "strings":
        needle = query.encode("utf-8").lower()
        offset = data.lower().find(needle)
        encoding = "UTF-8"
        if offset < 0:
            offset = data.find(query.encode("utf-16-le"))
            encoding = "UTF-16LE"
        return [{"offset": offset, "encoding": encoding}] if offset >= 0 else []
    encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    try:
        text = data.decode(encoding)
    except UnicodeError:
        return []
    if "\0" in text:
        return []
    matches = []
    needle = query.casefold()
    for index, line in enumerate(text.splitlines(), 1):
        lower = line.casefold()
        offset = lower.find(needle)
        if offset >= 0:
            matches.append({"line": index, "text": line[max(0, offset - 100):offset + len(query) + 180]})
        if len(matches) >= 5:
            break
    return matches


def text_lines(root, path, line):
    if type(line) is not int or line < 1 or Path(path).suffix.casefold() != ".cs":
        raise ValueError("Укажите .cs-файл из результатов поиска и номер строки от 1.")
    with checked_binary(root, path) as (stream, size):
        if size > 8 * MiB:
            raise ValueError("Исходник превышает 8 МиБ.")
        lines = stream.read().decode("utf-8-sig").splitlines()
    start = line - 1
    if start >= len(lines):
        raise ValueError("Номер строки выходит за пределы исходника.")
    stop = min(start + 24, len(lines))
    selected = lines[start:stop]
    return {"path": path, "line": line, "text": "\n".join(text[:250] for text in selected),
            "next_line": stop + 1 if stop < len(lines) else None,
            "clipped_lines": [line + index for index, text in enumerate(selected) if len(text) > 250]}


def search(root, path, query, mode, *, suffixes=None, match_limit=20, text_limit=2 * MiB):
    if not isinstance(query, str) or not 1 <= len(query) <= 180 or mode not in {"name", "text", "strings"}:
        raise ValueError("Укажите запрос до 180 символов и режим name, text или strings.")
    root = owner_directory(root)
    initial = project_path(root, path, directory=True if path == "." else None)
    candidates = files_beneath(root, initial) if initial.is_dir() else [initial, False]
    matches, checked, consumed, skipped = [], 0, 0, 0
    truncated = False
    for candidate in candidates:
        if candidate is None or candidate is False:
            truncated = candidate is None
            break
        if suffixes and candidate.suffix.casefold() not in suffixes:
            continue
        relative = candidate.relative_to(root).as_posix()
        checked += 1
        if mode == "name":
            if query.casefold() in relative.casefold():
                matches.append({"path": relative})
        else:
            checked_path = project_path(root, relative)
            size = check_entry(checked_path).st_size
            if size > (text_limit if mode == "text" else 16 * MiB):
                skipped += 1
                continue
            if consumed + size > BYTE_LIMIT:
                truncated = True
                break
            consumed += size
            hits = contains(root, relative, query, mode, size)
            if hits:
                matches.append({"path": relative, "hits": hits})
        if len(matches) >= match_limit:
            truncated = True
            break
    return {"matches": matches, "checked": checked, "skipped_large": skipped, "truncated": truncated}

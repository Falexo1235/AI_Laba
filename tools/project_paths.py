"""Checked project paths used by native filesystem tools and history."""
import os
from pathlib import Path
import re
import shutil
from sandbox.scope import check_entry, owner_directory, RESERVED

EXCLUDED = {".git", ".local-ui", "__pycache__", "node_modules", ".venv", "bin", "obj"}


def canonical_relative(value):
    """Accept harmless prompt spellings but let project_path reject traversal and absolute paths."""
    if not isinstance(value, str):
        return value
    result = value.replace("\\", "/")
    while result.startswith("./"):
        result = result[2:]
    return result or "."


def project_path(root, relative, directory=False):
    root=owner_directory(root)
    if relative=="." and directory:
        return root
    if not isinstance(relative,str) or not 1<=len(relative)<=800 or "\\" in relative:
        raise ValueError("Укажите относительный путь с разделителем /.")
    parts=relative.split("/")
    for part in parts:
        if (part in {"", ".", ".."} or part.casefold() in EXCLUDED or part.endswith((".", " "))
                or part.split(".")[0].rstrip().upper() in RESERVED or re.search(r'[\x00-\x1f:<>"|?*]',part)):
            raise ValueError("Недопустимый путь проекта.")
    target=root
    for part in parts:
        target=target/part
        try: check_entry(target)
        except FileNotFoundError: pass
    if target.exists() and directory is not None and directory!=target.is_dir():
        raise ValueError("Ожидается " + ("папка." if directory else "файл."))
    return target


def walk(root):
    count=0
    for parent,dirs,names in os.walk(owner_directory(root),followlinks=False):
        dirs[:]=sorted(x for x in dirs if x.casefold() not in EXCLUDED)
        for name in dirs:
            check_entry(Path(parent,name))
        for name in sorted(names):
            if name.casefold() in EXCLUDED: continue
            path=Path(parent,name)
            check_entry(path)
            count+=1
            if count>5000: raise ValueError("Проект превышает 5000 файлов. Выберите более узкую папку.")
            yield path


def snapshot(root, destination):
    total=0
    for path in walk(root):
        relative=path.relative_to(root)
        total+=path.stat().st_size
        if total>64*1024*1024:
            raise ValueError("Рабочий проект превышает 64 МиБ.")
        output=destination/relative
        output.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(path,output)

"""Native filesystem and shell tools for arbitrary source projects."""
import base64
from pathlib import Path
import json
import subprocess
import tempfile
import time
import uuid

from tools.project_paths import project_path, snapshot
from tools.history import inspect
from tools.git_tools import mount
from core.assistant import IMAGE, HERE
from core.cancellation import RunStopped
from sandbox.scope import Snapshot


class Project:
    def __init__(self, root, history, chat, stop=None):
        self.root=root
        self.history=history
        self.chat=chat
        self.stop=stop
        self.proposals={}

    def list_directory(self,path,depth):
        if type(depth) is not int or not 1<=depth<=4: raise ValueError("Глубина от 1 до 4.")
        start=project_path(self.root,path,True)
        entries=[]
        def visit(folder,level):
            for item in sorted(folder.iterdir(),key=lambda p:(not p.is_dir(),p.name.casefold())):
                from tools.project_paths import EXCLUDED
                if item.name.casefold() in EXCLUDED: continue
                target=project_path(self.root,item.relative_to(self.root).as_posix(),item.is_dir())
                entries.append({"path":target.relative_to(self.root).as_posix(),"type":"directory" if item.is_dir() else "file",
                                "depth":level})
                if len(entries)>=300: return
                if item.is_dir() and level<depth: visit(item,level+1)
                if len(entries)>=300: return
        visit(start,1)
        return {"entries":entries,"truncated":len(entries)>=300}

    def read_file(self,path,offset):
        target=project_path(self.root,path)
        if type(offset) is not int or not 0<=offset<=2*1024*1024: raise ValueError("Неверное смещение.")
        if target.stat().st_size>2*1024*1024: raise ValueError("Текст превышает 2 МиБ.")
        text=target.read_bytes().decode("utf-8-sig")
        if "\x00" in text: raise ValueError("Выберите текстовый файл UTF-8.")
        return {"text":text[offset:offset+10000],"next_offset":offset+10000 if len(text)>offset+10000 else None}

    def write_file(self,path,content):
        if not isinstance(content,str) or len(content.encode())>192000 or "\x00" in content:
            raise ValueError("Ожидается текст UTF-8 до 192 КБ.")
        target=project_path(self.root,path)
        self.write(target,content.encode(),inspect(target).digest)
        return {"path":path,"bytes":len(content.encode())}

    def edit_file(self,path,before,after):
        target=project_path(self.root,path)
        original=inspect(target)
        if original.data is None: raise ValueError("Выберите текстовый файл до 1 МиБ.")
        text=original.data.decode("utf-8")
        if not isinstance(before,str) or not before or text.count(before)!=1:
            raise ValueError("Фрагмент before должен встречаться ровно один раз.")
        if not isinstance(after,str): raise ValueError("after должен содержать текст.")
        data=text.replace(before,after,1).encode()
        if len(data)>2*1024*1024: raise ValueError("Файл превышает 2 МиБ.")
        self.write(target,data,original.digest)
        return {"path":path,"changed":True}

    def write(self,target,data,expected):
        if data is None:
            return self.history.change(self.chat,self.root,target,None,expected,"Shell")
        target.parent.mkdir(parents=True,exist_ok=True)
        project_path(self.root,target.relative_to(self.root).as_posix())
        with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
            prepared=Path(tmp,"content")
            prepared.write_bytes(data)
            return self.history.change(self.chat,self.root,target,prepared,expected,"Правка агента")

    def snapshot(self,target):
        snapshot(self.root,target)

    def run_shell_container(self, args, name, payload, timeout):
        if self.stop is None:
            try:
                return subprocess.run(args, input=payload, capture_output=True, timeout=timeout)
            except subprocess.TimeoutExpired:
                subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=10)
                raise
        self.stop.check()
        with tempfile.TemporaryFile() as command_input:
            command_input.write(payload)
            command_input.seek(0)
            with subprocess.Popen(args, stdin=command_input, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) as process:
                deadline = time.monotonic() + timeout
                try:
                    while True:
                        self.stop.check()
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise subprocess.TimeoutExpired(args, timeout)
                        try:
                            stdout, stderr = process.communicate(timeout=min(0.2, remaining))
                            return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)
                        except subprocess.TimeoutExpired:
                            continue
                except (RunStopped, subprocess.TimeoutExpired):
                    if process.poll() is None:
                        process.kill()
                    try:
                        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=10)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
                    raise

    def shell(self,shell,command,cwd,timeout, evidence=()):
        if shell not in {"bash","powershell"} or not isinstance(command,str) or not 1<=len(command)<=8000:
            raise ValueError("Выберите bash или powershell и команду до 8000 символов.")
        if type(timeout) is not int or not 1<=timeout<=120: raise ValueError("Тайм-аут от 1 до 120 секунд.")
        project_path(self.root,cwd,True)
        with tempfile.TemporaryDirectory() as tmp:
            snapshot=Path(tmp)/"project"
            snapshot.mkdir()
            self.snapshot(snapshot)
            mounts = mount(snapshot, "/snapshot")
            if evidence:
                sources = Path(tmp)/"evidence"
                sources.mkdir()
                staged = Snapshot(sources)
                for path, relative in evidence:
                    if staged.bytes + path.stat().st_size > 64 * 1024 * 1024:
                        raise ValueError("Образцы для анализа превышают 64 МиБ.")
                    staged.copy_file(path, Path(relative))
                mounts += mount(sources, "/evidence")
            name="komoder-shell-"+uuid.uuid4().hex
            args=["docker","run","--rm","-i","--name",name,"--pull=never","--network=none",
                  "--read-only","--cap-drop=ALL","--security-opt=no-new-privileges","--pids-limit=64",
                  "--memory=1g","--cpus=2","--log-driver=none",
                  "--tmpfs=/job:rw,nosuid,nodev,size=256m,uid=10001,gid=10001,mode=0700",
                  "--tmpfs=/tmp:rw,nosuid,nodev,size=64m,mode=1777",*mounts,
                  *mount(HERE/"sandbox"/"shell_worker.py","/shell.py"),"--entrypoint","python3",IMAGE,"-B","/shell.py"]
            try:
                payload = json.dumps({"shell": shell, "command": command, "cwd": cwd, "timeout": timeout}).encode()
                reply = self.run_shell_container(args, name, payload, timeout + 20)
            except subprocess.TimeoutExpired:
                raise ValueError("Команда остановлена по тайм-ауту.")
            if self.stop is not None:
                self.stop.check()
            if reply.returncode: raise ValueError("Контейнер shell недоступен. Проверьте Docker Desktop.")
            data=json.loads(reply.stdout)
            if not data["ok"]: raise ValueError(data["error"])
            result=data["result"]
            changes=result.pop("changes")
            token=uuid.uuid4().hex
            self.proposals={token:changes}
            return result|{"proposal":token if changes else None,
                           "changes":[{"path":c["path"],"deleted":c["data"] is None} for c in changes]}

    def apply_shell_changes(self,proposal):
        if proposal not in self.proposals: raise ValueError("Снимок команды устарел.")
        changes=self.proposals[proposal]
        for change in changes:
            path=project_path(self.root,change["path"])
            if inspect(path).digest!=change["before"]:
                raise ValueError("Файл изменён после запуска команды. Повторите команду на актуальном проекте.")
        applied=[]
        try:
            for change in changes:
                path=project_path(self.root,change["path"])
                data=base64.b64decode(change["data"],validate=True) if change["data"] is not None else None
                if data is not None and len(data)>2*1024*1024: raise ValueError("Изменённый файл превышает лимит.")
                self.write(path,data,change["before"])
                applied.append(change["path"])
        except (OSError,ValueError) as exc:
            self.proposals.pop(proposal,None)
            raise ValueError(f"Перенос остановлен. Уже записаны {applied}. Версии доступны в истории. {exc}")
        self.proposals.pop(proposal)
        return {"applied":applied}

"""Run a command in the container and report file changes without host write access."""
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile

IGNORE={".git",".local-ui","node_modules",".venv","__pycache__","bin","obj"}
ROOT=Path("/job/project")


def manifest(root):
    result={}
    size=0
    for folder,dirs,files in os.walk(root,followlinks=False):
        for name in [*dirs,*files]:
            if (Path(folder)/name).is_symlink():
                raise ValueError("Команда создала ссылку. Перенос результатов остановлен.")
        dirs[:]=[d for d in dirs if d not in IGNORE]
        for name in files:
            p=Path(folder,name)
            if not p.is_file(): raise ValueError("Специальные файлы запрещены.")
            length=p.stat().st_size
            size+=length
            if len(result)>=5000 or size>64*1024*1024:
                raise ValueError("Рабочий снимок превышает лимит 64 МиБ или 5000 файлов.")
            with p.open("rb") as f: digest=hashlib.file_digest(f,"sha256").hexdigest()
            result[p.relative_to(root).as_posix()]=(digest,length)
    return result


def main():
    request=json.load(sys.stdin)
    shutil.copytree("/snapshot",ROOT)
    before=manifest(ROOT)
    command=request["command"]
    if request["shell"]=="powershell":
        args=["pwsh","-NoLogo","-NoProfile","-NonInteractive","-Command",command]
    else:
        args=["bash","--noprofile","--norc","-c",command]
    with tempfile.TemporaryFile() as output:
        child=subprocess.Popen(args,cwd=ROOT/request["cwd"],stdin=subprocess.DEVNULL,
                               stdout=output,stderr=subprocess.STDOUT,start_new_session=True)
        timed_out=False
        try: child.wait(timeout=request["timeout"])
        except subprocess.TimeoutExpired: timed_out=True
        finally:
            try: os.killpg(child.pid,signal.SIGKILL)
            except ProcessLookupError: pass
            child.wait()
        output.seek(0)
        log=output.read(16001)
    after=manifest(ROOT)
    changes=[]
    total=0
    for name in sorted(before.keys()|after.keys()):
        old=before.get(name,("missing",0))
        new=after.get(name,("missing",0))
        if old==new: continue
        if new[1]>2*1024*1024: raise ValueError("Изменённый файл превышает 2 МиБ. Используйте сборку с отдельным экспортом.")
        total+=new[1]
        if len(changes)>=100 or total>12*1024*1024: raise ValueError("Слишком много изменений после команды.")
        changes.append({"path":name,"before":old[0],"after":new[0],
                        "data":base64.b64encode((ROOT/name).read_bytes()).decode() if name in after else None})
    return {"exit_code":child.returncode,"timeout":timed_out,
            "output":log[:16000].decode("utf-8","replace"),"truncated":len(log)>16000,"changes":changes}


if __name__=="__main__":
    try: result={"ok":True,"result":main()}
    except Exception as exc: result={"ok":False,"error":str(exc)}
    print(json.dumps(result))

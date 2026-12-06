"""MCP stdio client. Each configured server runs inside the offline sandbox."""
from collections import deque
import json
import queue
import re
import subprocess
import threading
import uuid
import tempfile
from pathlib import Path

from core.assistant import IMAGE
from tools.git_tools import mount
from tools.project_paths import snapshot


def validate_servers(items):
    if not isinstance(items,list) or len(items)>4: raise ValueError("Можно подключить до четырёх MCP-серверов.")
    names=set()
    for item in items:
        if not isinstance(item,dict) or set(item)!={"name","command"}:
            raise ValueError("Для MCP нужны name и command — список аргументов.")
        name=item["name"]
        args=item["command"]
        if not isinstance(name,str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,15}",name) or name in names:
            raise ValueError("Имена MCP-серверов должны быть уникальными.")
        names.add(name)
        if not isinstance(args,list) or not 1<=len(args)<=20 or any(not isinstance(a,str) or "\0" in a or len(a)>1000 for a in args):
            raise ValueError("command должен быть списком аргументов контейнера.")
    return items


class MCPClient:
    def __init__(self,spec,root):
        self.name="komoder-mcp-"+uuid.uuid4().hex
        self.counter=0
        self.messages=queue.Queue(maxsize=32)
        self.errors=deque(maxlen=10)
        self.scratch=tempfile.TemporaryDirectory()
        try:
            snapshot(root,Path(self.scratch.name))
        except Exception:
            self.scratch.cleanup()
            raise
        self.process=subprocess.Popen(
            ["docker","run","--rm","-i","--name",self.name,"--pull=never","--network=none",
             "--read-only","--cap-drop=ALL","--security-opt=no-new-privileges","--pids-limit=64",
             "--memory=512m","--cpus=1","--log-driver=none",
             "--tmpfs=/job:rw,nosuid,nodev,size=128m,uid=10001,gid=10001,mode=0700",
             "--tmpfs=/tmp:rw,nosuid,nodev,size=64m,mode=1777",*mount(Path(self.scratch.name),"/workspace"),
             "--entrypoint",spec["command"][0],IMAGE,*spec["command"][1:]],
            stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        threading.Thread(target=self.read,daemon=True).start()
        threading.Thread(target=self.read_errors,daemon=True).start()
        try:
            response=self.request("initialize",{"protocolVersion":"2025-11-25","capabilities":{},
                                               "clientInfo":{"name":"komoder","version":"0.2"}})
            if response["protocolVersion"] not in {"2024-11-05","2025-03-26","2025-06-18","2025-11-25"}:
                raise ValueError("MCP-сервер выбрал неподдерживаемый протокол.")
            self.send({"jsonrpc":"2.0","method":"notifications/initialized"})
            self.tools={}
            cursor=None
            for _ in range(5):
                page=self.request("tools/list",{"cursor":cursor} if cursor else {})
                for tool in page.get("tools",[]):
                    key="mcp_"+spec["name"]+"_"+tool["name"]
                    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}",key): continue
                    self.tools[key]=(tool["name"],str(tool.get("description",""))[:700],tool["inputSchema"])
                cursor=page.get("nextCursor")
                if not cursor: break
            if len(self.tools)>24: raise ValueError("Сервер объявляет слишком много инструментов для окна контекста.")
        except Exception:
            self.close()
            raise

    def read(self):
        while line:=self.process.stdout.readline(1024*1024+1):
            if len(line)>1024*1024: break
            try: self.messages.put(json.loads(line),timeout=2)
            except (ValueError,queue.Full): break
        try: self.messages.put(None,timeout=1)
        except queue.Full: pass

    def read_errors(self):
        while line:=self.process.stderr.readline(2048):
            self.errors.append(line.decode("utf-8","replace"))

    def send(self,data):
        self.process.stdin.write(json.dumps(data).encode()+b"\n")
        self.process.stdin.flush()

    def request(self,method,params):
        self.counter+=1
        wanted=self.counter
        self.send({"jsonrpc":"2.0","id":wanted,"method":method,"params":params})
        import time
        deadline=time.monotonic()+35
        while time.monotonic()<deadline:
            try: message=self.messages.get(timeout=max(.01,deadline-time.monotonic()))
            except queue.Empty: raise ValueError("Тайм-аут MCP-сервера.")
            if message is None: raise ValueError("MCP-сервер завершился.")
            if "method" in message:
                if "id" in message:
                    self.send({"jsonrpc":"2.0","id":message["id"],"error":{"code":-32601,"message":"Unsupported client request"}})
                continue
            if message.get("id")!=wanted: continue
            if "error" in message: raise ValueError("MCP сообщил ошибку "+str(message["error"])[:800])
            return message["result"]
        raise ValueError("Тайм-аут MCP-сервера.")

    def call(self,key,args):
        if not isinstance(args,dict): raise ValueError("Аргументы MCP должны быть объектом.")
        return self.request("tools/call",{"name":self.tools[key][0],"arguments":args})

    def close(self):
        try: self.process.stdin.close()
        except OSError: pass
        try: self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            subprocess.run(["docker","rm","-f",self.name],capture_output=True,timeout=10)
            self.process.wait(timeout=5)
        self.process.stdout.close()
        self.process.stderr.close()
        self.scratch.cleanup()

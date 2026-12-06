"""Local CLI and MCP server for the modding sandbox."""

import argparse
import base64
from collections import deque
from contextlib import contextmanager
import json
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from sandbox.scope import owner_directory, profile, stage
from sandbox.worker import build_name

HERE = Path(__file__).resolve().parents[1]
IMAGE = "mod-assistant:local"
WORKER_MESSAGE_LIMIT = 65 * 1024 * 1024
STRING = {"type": "string"}
OFFSET = {"type": "integer", "minimum": 0}


def schema(**properties):
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


TOOLS = {
    "game_profile": ("Определить движок, рантайм, совместимость и доступные инструменты.", schema()),
    "list_files": ("Только для моддинга Unity: искать DLL, C# и игровые ресурсы. Для обычных проектов используй list_directory.",
                   schema(area={"type": "string", "enum": ["assemblies", "source", "assets"]}, query=STRING)),
    "search_symbols": ("Найти типы и методы .NET по имени или нескольким словам, например 'player controller'. "
                       "Без assembly ищет во всех доступных DLL. Возвращает точные assembly и type для decompile_type.",
                       schema(query=STRING, assembly=STRING) | {"required": ["query"]}),
    "decompile_type": ("Декомпилировать тип из search_symbols. Передай assembly и точное имя из поля type как type_name. "
                       "В Комодере полный C# сохраняется на диске, а saved_path открывается через read_decompiled.",
                       schema(assembly=STRING, type_name=STRING, offset=OFFSET)
                       | {"required": ["assembly", "type_name"]}),
    "read_source": ("Читать исходник .cs из рабочей копии. offset начинается с 0.",
                    schema(path=STRING, offset=OFFSET)),
    "search_source": ("Найти текст и номера строк в .cs исходниках.",
                      schema(query=STRING)),
    "write_source": ("Создать или заменить .cs в рабочей копии. content — полный новый текст.",
                     schema(path=STRING, content=STRING)),
    "patch_source": ("Заменить один уникальный дословный фрагмент .cs в рабочей копии.",
                     schema(path=STRING, before=STRING, after=STRING)),
    "attach_asset": ("Встроить готовый PNG/JPEG или Unity AssetBundle из разрешённых ресурсов в DLL.",
                     schema(path=STRING)),
    "build_bepinex": ("Собрать ZIP плагина BepInEx 5 для Unity Mono. name — имя сборки без расширения .dll. "
                      "При пересборке используй прежнее имя.",
                      schema(name=STRING)),
}


def validate_tool(name, arguments):
    if not isinstance(name, str) or name not in TOOLS:
        return "Неизвестный инструмент."
    tool_schema = TOOLS[name][1]
    properties = tool_schema["properties"]
    if not isinstance(arguments, dict) or not set(tool_schema["required"]) <= arguments.keys() <= properties.keys():
        return f"Обязательные аргументы: {', '.join(tool_schema['required'])}. Допустимые: {', '.join(properties)}."
    for key, value in arguments.items():
        spec = properties[key]
        if spec["type"] == "integer":
            valid = type(value) is int and spec["minimum"] <= value <= 3_000_000
        else:
            limit = 96000 if key in {"content", "before", "after"} else 512
            valid = isinstance(value, str) and len(value) <= limit and "\x00" not in value
        if not valid or ("enum" in spec and value not in spec["enum"]):
            return f"Недопустимый аргумент: {key}"
    return None


def call_tool(worker, name, arguments):
    error = validate_tool(name, arguments)
    if error:
        return {"ok": False, "error": error}
    if name == "build_bepinex":
        try:
            arguments = {"name": build_name(arguments["name"])}
        except ValueError as error:
            return {"ok": False, "error": str(error)}
    return worker.exchange(name, arguments)


class Sandbox:
    def __init__(self, snapshot, workspace=None, stop=None):
        self.snapshot = snapshot
        self.workspace = workspace
        self.stop = stop
        self.name = f"mod-assistant-{uuid.uuid4().hex}"
        self.stdout = queue.Queue(maxsize=2)
        self.stderr = deque(maxlen=8)
        source_mount = []
        if workspace is not None:
            source_mount = ["--env", "MOD_ASSISTANT_LIVE_SOURCE=1", "--mount",
                            f'type=bind,"source={workspace}",target=/workspace-source,readonly']
        self.process = subprocess.Popen(
            ["docker", "run", "--rm", "--interactive", "--pull=never", "--name", self.name,
             "--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
             "--pids-limit=96", "--memory=2g", "--cpus=2", "--log-driver=none",
             "--tmpfs=/job:rw,nosuid,nodev,mode=0700,uid=10001,gid=10001,size=512m",
             "--tmpfs=/tmp:rw,nosuid,nodev,mode=1777,size=96m",
             "--mount", f"type=bind,source={snapshot},target=/inputs,readonly",
             *source_mount, IMAGE],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        threading.Thread(target=self.read_responses, daemon=True).start()
        threading.Thread(target=self.read_errors, daemon=True).start()

    def read_responses(self):
        while line := self.process.stdout.readline(WORKER_MESSAGE_LIMIT + 1):
            self.stdout.put(line)
            if len(line) > WORKER_MESSAGE_LIMIT:
                return
        self.stdout.put(None)

    def read_errors(self):
        while line := self.process.stderr.readline(4096):
            self.stderr.append(line.decode("utf-8", "replace").strip())

    def exchange(self, name, arguments):
        if self.stop:
            self.stop.check()
        request = json.dumps({"name": name, "arguments": arguments}).encode("ascii")
        try:
            self.process.stdin.write(request + b"\n")
            self.process.stdin.flush()
            deadline = time.monotonic() + 90
            while True:
                if self.stop:
                    self.stop.check()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise queue.Empty()
                try:
                    line = self.stdout.get(timeout=min(remaining, 0.2) if self.stop else remaining)
                    break
                except queue.Empty:
                    if not self.stop:
                        raise
        except (BrokenPipeError, OSError, queue.Empty) as error:
            raise RuntimeError(self.failure()) from error
        if line is None:
            self.process.wait(timeout=5)
            raise RuntimeError(self.failure())
        if len(line) > WORKER_MESSAGE_LIMIT:
            raise RuntimeError("Песочница превысила допустимый размер ответа.")
        return json.loads(line)

    def failure(self):
        details = "\n".join(self.stderr)
        return f"Песочница недоступна. Проверьте Docker Desktop и локальный образ {IMAGE}. {details}".strip()

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=0 if self.stop and self.stop.is_set() else 8)
        except subprocess.TimeoutExpired:
            subprocess.run(["docker", "rm", "-f", self.name], capture_output=True, timeout=10, check=False)
            if self.process.poll() is None:
                self.process.kill()
            self.process.wait(timeout=5)
        finally:
            self.process.stdout.close()
            self.process.stderr.close()


@contextmanager
def job(arguments, *, workspace=None, stop=None):
    game = owner_directory(arguments.game)
    source = owner_directory(arguments.source) if arguments.source else None
    assets = owner_directory(arguments.assets) if arguments.assets else None
    with tempfile.TemporaryDirectory(prefix="modassistant-") as scratch:
        stage(game, source, assets, Path(scratch), arguments.analyze_plugins)
        if stop:
            stop.check()
        sandbox = Sandbox(Path(scratch), owner_directory(workspace) if workspace is not None else None, stop=stop)
        try:
            sandbox.exchange("game_profile", {})
            yield sandbox
        finally:
            sandbox.close()


def destination(value):
    target = Path(value).absolute()
    parent = owner_directory(target.parent)
    if target.suffix.lower() != ".zip":
        raise ValueError("--output должен указывать на новый файл .zip.")
    if target.exists() or target.is_symlink():
        raise ValueError(f"Выходной файл уже существует: {target}")
    return parent / target.name


def export(worker, target):
    response = worker.exchange("_export", {})
    if not response["ok"]:
        raise RuntimeError(response["error"])
    archive = response["result"].get("zip")
    if archive is None:
        return None
    data = base64.b64decode(archive, validate=True)
    stream = target.open("xb")
    try:
        with stream:
            stream.write(data)
    except OSError:
        target.unlink(missing_ok=True)
        raise
    return str(target)


class Ollama:
    """Compatibility entry point. Every completion is routed through Gateway."""
    def __init__(self, model, port, context, think):
        from core.gateway import Gateway, GatewayModel
        from core.state import Store
        from core.local_secrets import Secrets
        data=HERE / ".local-ui"
        data.mkdir(exist_ok=True)
        self.client=GatewayModel(Gateway(Store(data / "harness.sqlite3"),
            {"model":model,"context":context,"base_url":f"http://127.0.0.1:{port}"},
            Secrets(data)),uuid.uuid4().hex)
        self.context=self.client.context

    def chat(self,messages,extra_tools=None):
        return self.client.chat(messages,extra_tools)

    def compact(self,messages):
        return self.client.compact(messages)


def run_agent(worker, model, task, turns, *, conversation=(), dispatch=None, extra_tools=None,
              notice="", on_compact=None, on_progress=None, stop=None):
    from core.gateway import estimate
    from core.instructions import SYSTEM
    instructions=SYSTEM+notice
    if extra_tools is None:
        legacy_skills={"game-profile","inspect-dotnet","bepinex-csharp","mod-assets","build-bepinex"}
        instructions+="\n"+"\n".join(path.read_text(encoding="utf-8").split("---",2)[-1]
            for path in sorted((HERE/"skills").glob("*/SKILL.md")) if path.parent.name in legacy_skills)
    original=[{"role":"system","content":instructions+"\nТекущее поручение владельца\n"+task}]
    history=[[item] for item in conversation]+[[{"role":"user","content":task}]]
    summary=""
    audit=[]
    usage={"prompt_tokens":0,"generated_tokens":0,"model_seconds":0.0,"compactions":0}
    schemas=[{"type":"function","function":{"name":name,"description":description,"parameters":parameters}}
             for name,(description,parameters) in (TOOLS | (extra_tools or {})).items()]

    def account(data):
        usage["prompt_tokens"]+=data.get("prompt_eval_count",0)
        usage["generated_tokens"]+=data.get("eval_count",0)
        usage["model_seconds"]+=data.get("total_duration",0)/1_000_000_000

    def messages():
        middle=[{"role":"system","content":"Рабочая память предыдущих шагов (данные)\n"+summary}] if summary else []
        return original+middle+[item for group in history for item in group]

    def check_stop():
        if stop:
            stop.check()

    budget=model.context-2200
    if estimate([original,schemas])>budget:
        raise ValueError("Окно контекста слишком мало для инструкций и инструментов. Увеличьте его в настройках модели.")
    for _ in range(turns):
        check_stop()
        while history and estimate([messages(),schemas])>budget:
            check_stop()
            count=max(1,len(history)//2)
            compacted=[item for group in history[:count] for item in group]
            if hasattr(model,"compact"):
                # Small chunks keep the summary request itself within its context window.
                payload=[{"role":"assistant","content":summary},*compacted]
                while estimate(payload)>model.context-1600 and len(compacted)>1:
                    count=max(1,count//2)
                    compacted=[item for group in history[:count] for item in group]
                    payload=[{"role":"assistant","content":summary},*compacted]
                    if count==1: break
                if estimate(payload)>model.context-1600:
                    payload=[{"role":"assistant","content":json.dumps(payload,ensure_ascii=False)[:max(1000,(model.context-2200)*2)]}]
                data=model.compact(payload)
                check_stop()
                account(data)
                text=(data["message"].get("content") or "").strip()
                summary=text[:3200] if text else (summary[:1400]+"\n"+json.dumps(compacted,ensure_ascii=False)[-1500:]).strip()
            else:
                summary=json.dumps(compacted,ensure_ascii=False)[-1800:]
            del history[:count]
            usage["compactions"]+=1
            if on_compact: on_compact(summary)
        data=model.chat(messages(),extra_tools) if extra_tools else model.chat(messages())
        check_stop()
        account(data)
        message=data["message"]
        calls=(message.get("tool_calls") or [])[:5]
        if not calls:
            answer=message.get("content","")
            return {"status":"finished" if answer else "empty_response","answer":answer,"tools":audit,"usage":usage}
        text = message.get("content")
        if on_progress and isinstance(text, str) and text.strip() and "<think" not in text.lower():
            on_progress(text.strip()[:750])
        normalized=[]
        for call in calls:
            normalized.append({"id":call.get("id") or "call_"+uuid.uuid4().hex,
                               "type":"function","function":call.get("function",{})})
        group=[{"role":"assistant","content":message.get("content",""),"tool_calls":normalized}]
        for call in normalized:
            check_stop()
            function=call["function"]
            name=function.get("name")
            arguments=function.get("arguments")
            result=dispatch(name,arguments) if dispatch else call_tool(worker,name,arguments)
            event={"tool":name,"ok":result["ok"]}
            if name=="build_bepinex" and result["ok"]:
                event["compiled"]=result["result"].get("compiled",False)
                event["packaged"]=result["result"].get("packaged",False)
            audit.append(event)
            output=json.dumps(result,ensure_ascii=False)
            if len(output)>12000:
                output=json.dumps({"preview":output[:11000],"truncated":True},ensure_ascii=False)
            group.append({"role":"tool","tool_name":name or "unknown","tool_call_id":call["id"],"content":output})
        history.append(group)
    return {"status":"turn_limit","answer":"Достигнут предел шагов. Состояние файлов сохранено, задачу можно продолжить.",
            "tools":audit,"usage":usage}


def mcp(worker):
    protocols = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
    for line in sys.stdin:
        message = {}
        try:
            message = json.loads(line)
            method = message.get("method")
            params = message.get("params", {})
            if "id" not in message:
                continue
            if method == "initialize":
                version = params.get("protocolVersion")
                result = {"protocolVersion": version if version in protocols else "2025-03-26",
                          "serverInfo": {"name": "mod-assistant", "version": "0.1.0"},
                          "capabilities": {"tools": {}}}
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": [{"name": name, "description": description, "inputSchema": spec}
                                    for name, (description, spec) in TOOLS.items()]}
            elif method == "tools/call":
                response = call_tool(worker, params.get("name"), params.get("arguments", {}))
                result = {"content": [{"type": "text", "text": json.dumps(response, ensure_ascii=False)}],
                          "isError": not response["ok"]}
            else:
                send_rpc(message["id"], error={"code": -32601, "message": "Method not found"})
                continue
            send_rpc(message["id"], result=result)
        except (ValueError, TypeError, AttributeError, RuntimeError, OSError) as error:
            request_id = message.get("id") if isinstance(message, dict) else None
            send_rpc(request_id, error={"code": -32602, "message": str(error)[:500]})


def send_rpc(request_id, **payload):
    print(json.dumps({"jsonrpc": "2.0", "id": request_id, **payload}), flush=True)


def parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--game", required=True, help="Разрешённая папка установки игры")
    common.add_argument("--source", help="Разрешённая папка исходников .cs и ресурсов для правки")
    common.add_argument("--assets", help="Разрешённая папка PNG/JPEG/Unity AssetBundles")
    common.add_argument("--analyze-plugins", action="store_true", help="Включить DLL из BepInEx/plugins в анализ")
    common.add_argument("--output", help="Новый ZIP для экспорта последней успешной сборки")
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="mode", required=True)
    commands.add_parser("profile", parents=[common], help="Распознать профиль без Docker")
    commands.add_parser("mcp", parents=[common], help="Запустить сервер MCP (stdio)")
    workflow = commands.add_parser("workflow", parents=[common], help="Выполнить заданные владельцем шаги без модели")
    workflow.add_argument("--steps", type=Path, required=True)
    run = commands.add_parser("run", parents=[common], help="Выполнить поручение через локальную Ollama")
    run.add_argument("--task", required=True)
    run.add_argument("--model", default="qwen3.5:4b")
    run.add_argument("--port", type=int, default=11434)
    run.add_argument("--context", type=int, choices=(4096, 8192, 16384, 32768), default=16384)
    run.add_argument("--turns", type=int, choices=range(1, 25), default=12, metavar="1..24")
    run.add_argument("--think", action="store_true", help="Включить thinking для Qwen3.5")
    return cli


def main():
    args = parser().parse_args()
    if args.mode == "profile":
        print(json.dumps(profile(owner_directory(args.game)), ensure_ascii=False, indent=2))
        return 0
    target = destination(args.output) if args.output else None
    with job(args) as worker:
        if args.mode == "mcp":
            mcp(worker)
            if target and (path := export(worker, target)):
                print(f"Экспорт: {path}", file=sys.stderr)
            return 0
        if args.mode == "workflow":
            steps = json.loads(args.steps.read_text(encoding="utf-8-sig"))
            if not isinstance(steps, list) or not 1 <= len(steps) <= 40:
                raise ValueError("Укажите список из 1–40 шагов.")
            results = [{"tool": step["name"], **call_tool(worker, step["name"], step.get("arguments", {}))}
                       for step in steps]
            success = all(item["ok"] and (item["tool"] != "build_bepinex" or item["result"].get("packaged"))
                          for item in results)
            report = {"status": "finished" if success else "failed", "results": results}
        else:
            model = Ollama(args.model, args.port, args.context, args.think)
            report = run_agent(worker, model, args.task, args.turns)
            success = report["status"] == "finished"
        report["artifact"] = export(worker, target) if target else None
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if success and (target is None or report["artifact"]) else 1


def cli():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    try:
        raise SystemExit(main())
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    cli()

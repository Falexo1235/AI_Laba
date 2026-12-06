"""Native extension tools for projects, skills, memory and reminders."""
from core.assistant import schema
from tools.project_paths import canonical_relative, project_path
from tools.mcp_client import MCPClient
from tools import github_public
from tools import web_search
from tools import file_research
from tools.player_marker import SHAPES
from tools.history import ABSENT
import shlex
from pathlib import Path

S={"type":"string"}
I={"type":"integer"}
TOOLS={
 "list_directory":("Прочитать дерево рабочей папки с глубиной 1–4. Для корня path='.'.",schema(path=S,depth=I)),
 "read_file":("Читать UTF-8 в рабочей папке или по разрешённому абсолютному пути. offset от 0.",schema(path=S,offset=I)),
 "write_file":("Записать текст в рабочую папку или в разрешённую папку по абсолютному пути.",schema(path=S,content=S)),
 "edit_file":("Заменить один фрагмент текста. Путь может быть абсолютным в разрешённой папке.",schema(path=S,before=S,after=S)),
 "read_skill":("Загрузить скилл по точному name из каталога, например builtin/bepinex-csharp. "
               "Без resource загружается SKILL.md.",schema(name=S,resource=S)|{"required":["name"]}),
 "shell":("Выполнить команду в офлайн-контейнере. shell=bash или powershell, cwd='.', timeout до 120 секунд. Для переноса изменений используй apply_shell_changes.",
          schema(shell={"type":"string","enum":["bash","powershell"]},command=S,cwd=S,timeout=I)),
 "apply_shell_changes":("Показать владельцу и перенести изменения предыдущей shell-команды в рабочую папку.",schema(proposal=S)),
 "remember":("Сохранить полезное решение или предпочтение владельца в долговременную память текущего чата.",schema(text=S)),
 "recall":("Искать по долговременной памяти текущего чата векторным поиском.",schema(query=S)),
 "list_completed_work":("Найти сохранённые результаты действий в текущем чате, включая ZIP, декомпиляцию и файлы проекта. "
                         "Для следующей страницы передай next_offset.",schema(offset=I)|{"required":[]}),
 "update_work_plan":("Сохранить цель и оставшиеся шаги работы. Обновляй после выполнения шагов "
                     "и при изменении задачи владельцем. Когда работа завершена, remaining — пустой список.",
                     schema(goal=S,remaining={"type":"array","items":S,"minItems":0,"maxItems":12})),
 "create_reminder":("Добавить напоминание в Telegram. when — ISO 8601 с часовым поясом, interval_seconds=0 для разового.",schema(text=S,when=S,interval_seconds=I)),
 "list_reminders":("Показать сохранённые напоминания этого чата.",schema()),
 "cancel_reminder":("Отменить напоминание этого чата.",schema(id=S)),
 "github_search_repos":("Искать публичные репозитории GitHub. Не включай личные данные в query.",schema(query=S)),
 "github_releases":("Показать публичные релизы GitHub и имена файлов. repository в формате owner/repo.",schema(repository=S)),
 "search_files":("Поиск по папке и подпапкам. root: workspace, game, mods, unpacked, decompiled или абсолютный путь. "
                  "Для сохранённого C# текущего чата используй root='decompiled', path='.', mode='text'.",
                  schema(root=S,path=S,query=S,mode=S)),
 "read_decompiled":("Прочитать строки сохранённого C# текущего чата. path из search_files с root='decompiled', "
                     "saved_path из decompile_type или абсолютный путь из list_completed_work. line от 1.",
                     schema(path=S,line=I) | {"required":["path"]}),
 "build_player_marker":("Создать новый мод BepInEx 5 для видимой метки над управляемым игроком Unity Mono. "
                        "Инструмент находит и проверяет свойство игрока по DLL, пишет один .cs и собирает ZIP. "
                        "shape — форма, name — имя DLL без расширения. height_cm и size_cm необязательны.",
                        schema(shape={"type":"string","enum":list(SHAPES)},name=S,height_cm=I,size_cm=I)
                        | {"required":["shape","name"]}),
 "analyze_files":("Запустить сохранённый Python-скрипт из рабочей папки с копиями выбранных файлов в /evidence. "
                   "root как search_files. paths — относительные пути. Офлайн-контейнер.",
                   schema(root=S,paths={"type":"array","items":S},script=S,timeout=I)),
 "search_binary_file":("Искать UTF-8/UTF-16LE в одном большом файле. root как search_files. "
                       "path относительный, offset=0 или next_offset.",schema(root=S,path=S,query=S,offset=I)),
 "extract_file_range":("Сохранить до 1 МиБ по смещению из разрешённого файла в новый .bin рабочего проекта.",
                        schema(root=S,path=S,offset=I,length=I,output=S)),
 "search_web":("Поиск публичных инструкций в интернете после согласования запроса.",schema(query=S)),
 "read_documentation":("Читать страницу документации с поддерживаемого HTTPS-сайта после согласования URL. "
                        "Без offset чтение начинается с начала.",schema(url=S,offset=I)|{"required":["url"]}),
}
PROJECT_READ={"list_directory","read_file"}
PROJECT_WRITE={"write_file","edit_file"}


def validate(name,args):
    tool_schema=TOOLS[name][1]
    properties=tool_schema["properties"]
    if not isinstance(args,dict) or not set(tool_schema["required"]) <= args.keys() <= properties.keys():
        raise ValueError("Неверные аргументы инструмента.")
    for key,value in args.items():
        spec=properties[key]
        kind=spec["type"]
        if kind=="string":
            if not isinstance(value,str) or "\0" in value or len(value)>192000:
                raise ValueError("Недопустимый текстовый аргумент.")
        elif kind=="array":
            if not isinstance(value,list) or not spec.get("minItems",1)<=len(value)<=spec.get("maxItems",20) or any(
                    not isinstance(item,str) or not 1<=len(item)<=800 or "\0" in item for item in value):
                raise ValueError("Недопустимый список строк.")
        elif type(value) is not int:
            raise ValueError("Ожидается целое число.")
        if "enum" in spec and value not in spec["enum"]: raise ValueError("Недопустимое значение.")


def dispatch(workspace,run,name,args,worker=None):
    validate(name,args)
    if name=="list_completed_work":
        return workspace.completed_work(run.chat,args.get("offset",0))
    if name=="update_work_plan":
        return workspace.update_work_plan(run,args["goal"],args["remaining"])
    project=run.project
    if name in PROJECT_READ|PROJECT_WRITE:
        instruction_scope = run.instructions
        if Path(args["path"]).is_absolute():
            project, instruction_scope, relative = workspace.external_project(
                run, args["path"], "write" if name in PROJECT_WRITE else "read")
            args = args | {"path": relative}
        else:
            args = args | {"path": canonical_relative(args["path"])}
        instructions=instruction_scope.before(args["path"])
        if instructions: return instructions
        if name in PROJECT_WRITE:
            workspace.authorize_command(run,name,args["path"])
        result = getattr(project,name)(**args)
        if name in PROJECT_WRITE:
            workspace.record_completed_file(run, "file_changed", project.root / result["path"])
        return result
    if name=="read_skill":
        return run.instructions.read(**args)
    if name=="read_decompiled":
        root, path = workspace.decompiled_location(run, args["path"])
        return file_research.text_lines(root, path, args.get("line", 1))
    if name=="build_player_marker":
        return workspace.build_player_marker(run, worker, **args)
    if name in {"search_files", "analyze_files", "search_binary_file", "extract_file_range"}:
        root = workspace.research_root(run, worker, args["root"])
        if name == "search_files":
            if args["root"] == "decompiled":
                return file_research.search(root, canonical_relative(args["path"]), args["query"], args["mode"],
                                            suffixes={".cs"}, match_limit=8, text_limit=8 * file_research.MiB)
            return file_research.search(root, canonical_relative(args["path"]), args["query"], args["mode"])
        if name == "search_binary_file":
            return file_research.binary_window(root, canonical_relative(args["path"]), args["query"], args["offset"])
        if name == "extract_file_range":
            relative = canonical_relative(args["output"])
            target = project_path(run.workspace, relative)
            if target.suffix.casefold() != ".bin" or target.exists():
                raise ValueError("Укажите новый .bin в рабочей папке.")
            instructions = run.instructions.before(relative)
            if instructions:
                return instructions
            workspace.authorize_command(run, name, relative)
            content = file_research.sample(root, canonical_relative(args["path"]), args["offset"], args["length"])
            project.write(target, content, ABSENT)
            workspace.record_completed_file(run, "file_extracted", target)
            return {"path": relative, "bytes": len(content), "offset": args["offset"]}
        script = project_path(run.workspace, args["script"])
        if script.suffix.casefold() != ".py" or not script.is_file():
            raise ValueError("Сначала сохраните Python-скрипт в рабочей папке.")
        instructions = run.instructions.before(args["script"])
        if instructions:
            return instructions
        if len(set(args["paths"])) != len(args["paths"]) or not 1 <= args["timeout"] <= 120:
            raise ValueError("Пути должны быть уникальны, тайм-аут от 1 до 120 секунд.")
        inputs = [(project_path(root, path), path) for path in args["paths"]]
        if any(not target.is_file() for target, _ in inputs):
            raise ValueError("Для скрипта можно выбрать только существующие файлы.")
        answer = workspace.ask(run, kind="shell", item=name, reason="Запустить " + args["script"],
                               path=str(root), once_only=True,
                               details={"shell":"Python", "cwd":"рабочий проект", "timeout":args["timeout"],
                                        "files":args["paths"]})
        if answer["choice"] == "deny":
            raise PermissionError("Проверка скриптом отклонена.")
        return project.shell("bash", "python3 -B " + shlex.quote("./" + args["script"]), ".", args["timeout"], evidence=inputs)
    if name=="shell":
        instructions=run.instructions.before(args["cwd"])
        if instructions: return instructions
        result=workspace.ask(run,kind="shell",item=name,reason=args["command"],path=str(run.workspace),
                             once_only=True,details={"shell":args["shell"],"cwd":args["cwd"],"timeout":args["timeout"]})
        if result["choice"]=="deny": raise PermissionError("Команда отклонена.")
        return project.shell(**args)
    if name=="apply_shell_changes":
        changes=project.proposals.get(args["proposal"])
        if changes is None: raise ValueError("Снимок команды устарел.")
        for item in changes:
            instructions=run.instructions.before(item["path"])
            if instructions: return instructions
        summary="\n".join(("Удалить " if item["data"] is None else "Записать ")+item["path"] for item in changes)
        decision=workspace.ask(run,kind="command",item=name,reason=summary,once_only=True)
        if decision["choice"]=="deny": raise PermissionError("Перенос результатов отклонён.")
        result = project.apply_shell_changes(**args)
        for relative in result["applied"]:
            target = project_path(project.root, relative)
            action = "file_changed" if target.is_file() else "file_deleted"
            workspace.record_completed_file(run, action, target)
        return result
    if name=="remember":
        return {"id":workspace.store.remember(run.chat,args["text"])}
    if name=="recall":
        return {"matches":workspace.store.recall(run.chat,args["query"])}
    if name=="create_reminder":
        cfg=workspace.telegram.config()
        if not cfg.get("chat_id") or not cfg["enabled"]:
            raise ValueError("Сначала подключите Telegram в настройках.")
        return workspace.store.reminder(run.chat,args["text"],args["when"],args["interval_seconds"])
    if name=="list_reminders": return {"reminders":workspace.store.reminders(run.chat)}
    if name=="cancel_reminder": return {"cancelled":workspace.store.cancel_reminder(run.chat,args["id"])}
    if name in {"search_web", "read_documentation"}:
        provider = workspace.store.get("search_provider", "duck")
        if name == "search_web":
            query = args["query"].strip()
            if not 2 <= len(query) <= 180 or any(ord(char) < 32 for char in query):
                raise ValueError("Укажите публичный запрос до 180 символов.")
            address = web_search.BRAVE if provider == "brave" else web_search.DUCK
            reason = query
        else:
            address = web_search.checked_doc(args["url"])
            reason = "Прочитать текст документации"
        answer = workspace.ask(run, kind="network", item=name, path=address, reason=reason, once_only=True)
        if answer["choice"] == "deny":
            raise PermissionError("Сетевой запрос отклонён.")
        if name == "search_web":
            return web_search.search(query, provider, workspace.secrets.read("brave"))
        return web_search.documentation(**args)
    if name in {"github_search_repos", "github_releases"}:
        value = next(iter(args.values())).strip()
        if name == "github_search_repos":
            if not 2 <= len(value) <= 180 or any(ord(char) < 32 for char in value):
                raise ValueError("Введите публичный поисковый запрос от 2 до 180 символов.")
            reader = github_public.search_repos
        else:
            if not github_public.REPO.fullmatch(value):
                raise ValueError("Укажите публичный репозиторий в формате owner/repo.")
            reader = github_public.releases
        choice = workspace.ask(run, kind="network", item=name, reason=value,
                               path=github_public.API, once_only=True)["choice"]
        if choice == "deny":
            raise PermissionError("Запрос к GitHub отклонён.")
        return reader(value)
    raise ValueError("Неизвестный инструмент.")


def connect_mcp(workspace,run):
    clients=[]
    tools={}
    try:
        for spec in workspace.store.get("mcp_servers",[]):
            answer=workspace.ask(run,kind="mcp",item="mcp_connect",reason=spec["name"]+"\n"+" ".join(spec["command"]),
                                 once_only=True)
            if answer["choice"]=="deny": continue
            client=MCPClient(spec,run.workspace)
            clients.append(client)
            for key,(_,description,parameters) in client.tools.items():
                tools[key]=(description,parameters)
    except Exception:
        for client in clients: client.close()
        raise
    return clients,tools

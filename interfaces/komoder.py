"""Интерактивный CLI Комодера и команды для сценариев."""
import argparse
import json
import os
from pathlib import Path
import sys
import time
from urllib.request import ProxyHandler, Request, build_opener
from urllib.error import HTTPError, URLError


CHATS_PER_PAGE = 7
ACCESS_LABELS = {
    "once": "Разрешить один раз",
    "session": "Разрешить до перезапуска",
    "permanent": "Разрешить постоянно для чата",
    "deny": "Отклонить",
}


def read_key(prompt):
    """Read one menu key in a terminal and a line from redirected input."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return input(prompt).strip().lower()

    print(prompt, end="", flush=True)
    if os.name == "nt":
        from msvcrt import getwch

        key = getwch()
        if key in {"\x00", "\xe0"}:
            getwch()
            key = "\x1b"
    else:
        import termios
        import tty

        fd = sys.stdin.fileno()
        settings = termios.tcgetattr(fd)
        try:
            tty.setcbreak(fd)
            key = sys.stdin.read(1)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, settings)

    print(key if key.isprintable() else "")
    if key == "\x03":
        raise KeyboardInterrupt
    if key in {"", "\x04", "\x1a"}:
        raise EOFError
    return key.lower()


class Client:
    def __init__(self,port):
        self.base=f"http://127.0.0.1:{port}"
        self.http = build_opener(ProxyHandler({}))
        self.token=self.call("/api/session")["token"]

    def call(self,path,data=None):
        headers={}
        payload=None
        if data is not None:
            payload=json.dumps(data).encode()
            headers={"Origin":self.base,"X-Session-Token":self.token,"Content-Type":"application/json"}
        try:
            with self.http.open(Request(self.base+path,payload,headers),timeout=15) as response:
                return json.load(response)
        except HTTPError as exc:
            detail=json.load(exc)
            raise ValueError(detail.get("error","Ошибка локального API.")) from None
        except URLError:
            raise ValueError("Комодер недоступен. Сначала запустите Start-Komoder.cmd.") from None

    def choose(self,value):
        chats=self.call("/api/chats")
        found=[c for c in chats if c["id"].startswith(value)]
        if len(found)!=1: raise ValueError("Укажите уникальный ID чата из команды chats.")
        return found[0]["id"]

    def answer_request(self, route, request):
        print("\nТребуется решение", request["item"])
        if request.get("reason"):
            print(request["reason"])
        if request.get("path"):
            print(request["path"])
        if request.get("details"):
            print(json.dumps(request["details"], ensure_ascii=False, indent=2))
        if request["kind"] == "restore":
            print("Сравнение и откат доступны в веб-интерфейсе.")

        options = {str(number): choice for number, choice in enumerate(request["choices"], 1)}
        for number, choice in options.items():
            print(f"{number} — {ACCESS_LABELS.get(choice, choice)}")
        print("0 — ждать решения в веб-интерфейсе")

        while True:
            answer = read_key("Ответ > ")
            if answer == "0":
                return
            choice = options.get(answer, answer)
            if choice not in request["choices"]:
                print("Выберите номер из списка.")
                continue
            data = {"request": request["id"], "choice": choice}
            if request["kind"] == "folder" and choice != "deny":
                path = input("Полный путь к папке > ").strip()
                if len(path) >= 2 and path[0] == path[-1] and path[0] in ('"', "'"):
                    path = path[1:-1]
                if not Path(path).is_absolute():
                    print("Укажите абсолютный путь к папке.")
                    continue
                data["path"] = path
            try:
                self.call(route + "/decision", data)
                return
            except ValueError as error:
                print(error)
                pending = self.call(route).get("pending")
                if not pending or pending["id"] != request["id"]:
                    return

    def wait(self, chat, task):
        route = "/api/chats/" + chat
        shown = None
        while True:
            entries = self.call(route + "/tasks")
            current = next((entry for entry in entries if entry["id"] == task), None)
            if current and current["state"] not in {"queued", "running"}:
                print(current["result"] or current["state"])
                return
            state = self.call(route)
            request = state.get("pending")
            if state.get("active_run_id") == task and request and request["id"] != shown:
                shown = request["id"]
                self.answer_request(route, request)
            time.sleep(.5)


def conversation(client, chat):
    """Return True to reopen the selection menu, or False to leave the CLI."""
    route = "/api/chats/" + chat
    state = client.call(route)
    print("\nКомодер ·", state["title"], "· /menu — выбор чата, /exit — выход")
    labels = {"user": "Ты", "assistant": "Комодер", "notice": "Сервис"}
    for message in state["messages"][-4:]:
        print(f'{labels.get(message["role"], message["role"])} > {message["text"]}')
    if active := state.get("active_run_id"):
        print("Ожидаю текущее поручение.")
        client.wait(chat, active)

    while True:
        text = input("\nТы > ").strip()
        if text == "/menu":
            return True
        if text in {"/exit", "/quit"}:
            return False
        if not text:
            continue
        try:
            task = client.call(route + "/run", {"task": text, "channel": "cli"})["id"]
            print("В очереди", task)
            client.wait(chat, task)
        except ValueError as error:
            print(error)


def chat_menu(client):
    page = 0
    while True:
        chats = client.call("/api/chats")
        last_page = max(0, (len(chats) - 1) // CHATS_PER_PAGE)
        page = min(page, last_page)
        start = page * CHATS_PER_PAGE
        visible = {str(number): chat for number, chat in enumerate(chats[start:start + CHATS_PER_PAGE], 2)}
        print(f"\nКомодер · чаты · страница {page + 1} из {last_page + 1}")
        print("1 — Новый чат")
        for number, chat in visible.items():
            print(f'{number} — {chat["title"]}')
        if page < last_page:
            print("9 — Следующая страница")
        if page:
            print("0 — Предыдущая страница")
        print("q — Выход")

        key = read_key("Чат > ")
        if key == "q":
            return
        if key == "9" and page < last_page:
            page += 1
            continue
        if key == "0" and page:
            page -= 1
            continue
        if key == "1":
            chat_id = client.call("/api/chats", {})["id"]
        elif key in visible:
            chat_id = visible[key]["id"]
        else:
            print("Выберите пункт из списка.")
            continue
        if not conversation(client, chat_id):
            return


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port",type=int,default=8765)
    sub=parser.add_subparsers(dest="command")
    sub.add_parser("chats")
    sub.add_parser("new")
    status=sub.add_parser("status")
    status.add_argument("chat")
    ask=sub.add_parser("ask")
    ask.add_argument("chat")
    ask.add_argument("text")
    ask.add_argument("--wait",action="store_true")
    chat=sub.add_parser("chat")
    chat.add_argument("chat")
    args=parser.parse_args()
    client=Client(args.port)
    if args.command is None:
        chat_menu(client)
    elif args.command=="chats":
        for item in client.call("/api/chats"):
            print(item["id"],item["status"],item["title"])
    elif args.command=="new":
        print(client.call("/api/chats",{})["id"])
    else:
        selected=client.choose(args.chat)
        route="/api/chats/"+selected
        if args.command=="status":
            print(json.dumps(client.call(route),ensure_ascii=False,indent=2))
        elif args.command=="ask":
            task=client.call(route+"/run",{"task":args.text,"channel":"cli"})["id"]
            print("В очереди",task)
            if args.wait: client.wait(selected,task)
        elif conversation(client, selected):
            chat_menu(client)


def cli():
    try:
        main()
    except ValueError as error:
        print(error)
    except (KeyboardInterrupt, EOFError):
        print()


if __name__ == "__main__":
    cli()

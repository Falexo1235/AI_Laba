"""Private Telegram channel with local pairing and durable delivery."""
from collections import Counter
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from urllib.request import Request, urlopen
from urllib.error import HTTPError


HISTORY_BUTTON = "История"
CHATS_BUTTON = "Выбрать чат"
MENU_KEYBOARD = {
    "keyboard": [[{"text": HISTORY_BUTTON}, {"text": CHATS_BUTTON}]],
    "resize_keyboard": True,
    "is_persistent": True,
}
CHATS_PER_PAGE = 7


class Telegram:
    def __init__(self,workspace):
        self.workspace=workspace
        self.store=workspace.store
        self.stop=threading.Event()
        self.thread=None
        self.error=""

    def config(self,updates=None):
        config=self.store.get("telegram",{"enabled":False,"owner":None,"chat_id":None,"selected":None,"username":""})
        if updates is not None:
            if "token" in updates:
                token=updates["token"].strip()
                if not re.fullmatch(r"[0-9]{5,15}:[A-Za-z0-9_-]{20,100}",token):
                    raise ValueError("Введите токен Telegram-бота от BotFather.")
                info=self.api("getMe",{},token=token)
                self.workspace.secrets.write("telegram",token)
                config.update(owner=None,chat_id=None,selected=None,username=info["username"],enabled=True)
                self.store.put("telegram_offset",0)
            if "enabled" in updates:
                if type(updates["enabled"]) is not bool: raise ValueError("Неверная настройка Telegram.")
                config["enabled"]=updates["enabled"]
            self.store.put("telegram",config)
        return config|{"token_set":bool(self.workspace.secrets.read("telegram")),"error":self.error}

    def pair(self):
        if not self.workspace.secrets.read("telegram"): raise ValueError("Сначала сохраните токен бота.")
        code=secrets.token_urlsafe(16)
        self.store.put("telegram_pair",{"digest":hashlib.sha256(code.encode()).hexdigest(),"expires":time.time()+600})
        return {"code":code,"url":"https://t.me/"+self.config()["username"]+"?start="+code}

    def api(self,method,body,token=None):
        token=token or self.workspace.secrets.read("telegram")
        try:
            request=Request("https://api.telegram.org/bot"+token+"/"+method,json.dumps(body).encode(),
                            {"Content-Type":"application/json"})
            with urlopen(request,timeout=35) as response:
                result=json.loads(response.read(2*1024*1024))
            if not result.get("ok"): raise ValueError("Telegram отклонил запрос.")
            return result["result"]
        except HTTPError as exc:
            raise ValueError(f"Telegram HTTP {exc.code}. Проверьте токен и доступ к сети.") from None
        except OSError:
            raise ValueError("Telegram недоступен. Доставка будет повторена.") from None

    def start(self):
        if self.thread is None:
            self.thread=threading.Thread(target=self.loop,daemon=True)
            self.thread.start()

    def chat_picker(self, page, selected):
        chats = self.workspace.view()
        last_page = max(0, (len(chats) - 1) // CHATS_PER_PAGE)
        page = min(page, last_page)
        titles = Counter(chat["title"] for chat in chats)
        first = page * CHATS_PER_PAGE
        rows = []
        for chat in chats[first:first + CHATS_PER_PAGE]:
            title = chat["title"]
            if titles[title] > 1:
                title += " · " + chat["id"][:6]
            if chat["id"] == selected:
                title = "✓ " + title
            rows.append([{"text": title, "callback_data": "chat:open:" + chat["id"]}])
        arrows = []
        if page > 0:
            arrows.append({"text": "←", "callback_data": f"chat:page:{page - 1}"})
        if page < last_page:
            arrows.append({"text": "→", "callback_data": f"chat:page:{page + 1}"})
        if arrows:
            rows.append(arrows)
        if not rows:
            return "Пока нет чатов. Новый чат можно создать командой /new.", {"inline_keyboard": []}
        return f"Выберите чат\nСтраница {page + 1} из {last_page + 1}", {"inline_keyboard": rows}

    def history(self, chat, limit, heading):
        title, messages = self.workspace.recent_messages(chat, limit)
        labels = {"user": "Пользователь", "assistant": "Комодер"}
        blocks = [f"{labels[role]}: {text}" for role, text in messages]
        return "\n\n".join([f"{heading} · {title}", *(blocks or ["В чате пока нет сообщений."])])

    def save_selection(self, config, chat):
        settings = {key: value for key, value in config.items() if key not in {"token_set", "error"}}
        settings["selected"] = chat
        self.store.put("telegram", settings)

    def callback(self, update):
        callback = update["callback_query"]
        message = callback.get("message", {})
        room = message.get("chat", {})
        sender = callback.get("from", {}).get("id")
        cfg = self.config()
        if (room.get("type") != "private" or not isinstance(sender, int)
                or sender != cfg.get("owner") or room.get("id") != cfg.get("chat_id")):
            return

        data = callback.get("data") or ""
        try:
            self.api("answerCallbackQuery", {"callback_query_id": callback["id"]})
        except ValueError:
            # The acknowledgement can expire while the requested work is still useful.
            pass

        key = "update-" + str(update["update_id"])
        if page := re.fullmatch(r"chat:page:([0-9]{1,8})", data):
            text, markup = self.chat_picker(int(page[1]), cfg.get("selected"))
            try:
                self.api("editMessageText", {"chat_id": room["id"], "message_id": message["message_id"],
                                             "text": text, "reply_markup": markup})
            except ValueError:
                self.store.notify(key, room["id"], text, reply_markup=markup)
        elif selection := re.fullmatch(r"chat:open:([0-9a-f]{32})", data):
            chat = selection[1]
            try:
                text = self.history(chat, 2, "Открыт чат")
            except KeyError:
                text = "Этот чат больше недоступен. Откройте список заново."
            else:
                self.save_selection(cfg, chat)
            self.store.notify(key, room["id"], text, reply_markup=MENU_KEYBOARD)

    def incoming(self,update):
        if "callback_query" in update:
            self.callback(update)
            return
        message=update.get("message",{})
        sender=message.get("from",{}).get("id")
        room=message.get("chat",{})
        text=message.get("text","")
        if room.get("type")!="private" or not isinstance(sender,int): return
        cfg=self.config()
        if text.startswith("/start "):
            pair=self.store.get("telegram_pair",{})
            provided=hashlib.sha256(text[7:].strip().encode()).hexdigest()
            if pair.get("expires",0)>time.time() and hmac.compare_digest(pair.get("digest",""),provided):
                cfg={k:v for k,v in cfg.items() if k not in {"token_set","error"}}
                selected=cfg.get("selected") or self.workspace.new_chat()
                cfg.update(owner=sender,chat_id=room["id"],selected=selected)
                self.store.put("telegram",cfg)
                self.store.put("telegram_pair",{})
                self.store.notify("pair-"+str(update["update_id"]), room["id"],
                                  "Комодер подключён. Используйте кнопки внизу или отправьте поручение сообщением.",
                                  reply_markup=MENU_KEYBOARD)
            return
        if sender!=cfg.get("owner") or room["id"]!=cfg.get("chat_id"): return
        selected=cfg.get("selected")
        response=None
        markup = MENU_KEYBOARD
        if text == CHATS_BUTTON:
            response, markup = self.chat_picker(0, selected)
        elif text in {HISTORY_BUTTON, "/history"}:
            response = self.history(selected, 10, "История") if selected else "Сначала выберите чат."
        elif text in {"/start", "/menu"}:
            response = "Меню Комодера"
        elif text=="/chats":
            response="\n".join(c["id"]+" "+c["title"] for c in self.workspace.view()[:20])
        elif text=="/new":
            # Use update ID as a durable idempotency key before creating a chat.
            key="telegram-new-"+str(update["update_id"])
            selected=self.store.get(key)
            if not selected:
                selected=self.workspace.new_chat()
                self.store.put(key,selected)
            self.save_selection(cfg, selected)
            response="Новый чат "+selected
        elif text.startswith("/use "):
            selected=text[5:].strip()
            response = self.history(selected, 2, "Открыт чат")
            self.save_selection(cfg, selected)
        elif text=="/status":
            response="\n".join(f"{r['id'][:8]} · {r['state']} · {r['text'][:100]}" for r in self.store.tasks(selected)[:10]) or "Очередь пуста."
        elif text=="/reminders":
            response="\n".join(f"{r['id']} · {r['state']} · {r['text']}" for r in self.store.reminders(selected)) or "Напоминаний нет."
        elif text.startswith(("/allow ", "/deny ")):
            parts=text.split()
            request_id=parts[1]
            state=self.workspace.view(selected)
            pending=state.get("pending")
            if not pending or pending["id"]!=request_id:
                raise ValueError("Запрос уже закрыт или принадлежит другому чату.")
            if text.startswith("/allow ") and pending["kind"] in {"folder","restore"}:
                raise ValueError("Для выбора папки или сравнения версий откройте локальный интерфейс.")
            choice="deny" if text.startswith("/deny ") else parts[2] if len(parts)>2 else "once"
            self.workspace.decide(selected,{"request":request_id,"choice":choice})
            response="Решение принято."
        elif text.startswith("/"):
            response="/menu · /history · /chats · /new · /use ID · /status · /reminders · /allow ID · /deny ID"
        elif text:
            task=self.workspace.start(selected,text,channel="telegram",source="telegram-"+str(update["update_id"]))
            response="Поручение в очереди · "+task[:8]
        if response:
            self.store.notify("update-"+str(update["update_id"]), room["id"], response, reply_markup=markup)

    def deliver(self):
        target = self.config().get("chat_id")
        if target is None:
            return
        with self.store.db() as db:
            rows=db.execute("SELECT * FROM outbox WHERE target=? AND sent IS NULL AND due<=? ORDER BY due,rowid LIMIT 8",
                            (target, time.time())).fetchall()
        for row in rows:
            try:
                body = {"chat_id": row["target"], "text": row["text"]}
                if row["reply_markup"]:
                    body["reply_markup"] = json.loads(row["reply_markup"])
                self.api("sendMessage", body)
                with self.store.db() as db:
                    db.execute("UPDATE outbox SET sent=?,error=NULL WHERE id=?",(time.time(),row["id"]))
                    if row["id"].startswith("reminder-"):
                        item=row["id"].split("-")[1]
                        db.execute("UPDATE reminders SET state='sent' WHERE id=? AND state='queued'",(item,))
            except ValueError as exc:
                with self.store.db() as db:
                    db.execute("UPDATE outbox SET attempts=attempts+1,due=?,error=? WHERE id=?",
                               (time.time()+min(300,2**min(row["attempts"]+2,8)),str(exc),row["id"]))

    def loop(self):
        while not self.stop.is_set():
            try:
                cfg=self.config()
                if not cfg["enabled"] or not cfg["token_set"]:
                    self.stop.wait(2)
                    continue
                if cfg.get("chat_id"):
                    self.store.due(cfg["chat_id"])
                    self.deliver()
                offset=self.store.get("telegram_offset",0)
                updates=self.api("getUpdates",{"offset":offset,"timeout":5,
                                               "allowed_updates":["message","callback_query"]})
                for update in updates:
                    try:
                        self.incoming(update)
                    except (ValueError,KeyError) as exc:
                        # An invalid user command must not permanently block later updates.
                        if update.get("message",{}).get("from",{}).get("id")==cfg.get("owner"):
                            self.store.notify("invalid-"+str(update["update_id"]),cfg["chat_id"],str(exc)[:400])
                    self.store.put("telegram_offset",update["update_id"]+1)
                self.error=""
            except Exception:
                self.error="Соединение с Telegram прервано. Повторная попытка выполняется автоматически."
                self.stop.wait(5)

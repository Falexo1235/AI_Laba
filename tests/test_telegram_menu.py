from argparse import Namespace
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from core.state import Store
from interfaces.telegram_channel import MENU_KEYBOARD
from interfaces.webui import Workspace


class TelegramMenuTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Workspace(Path(temporary.name), Namespace(model="fixture", context=16384))
        self.addCleanup(self.workspace.shutdown)
        self.bot = self.workspace.telegram
        self.chat = next(iter(self.workspace.chats))
        self.workspace.chats[self.chat]["title"] = "GRIME"
        self.workspace.store.put("telegram", {"owner": 123, "chat_id": 123, "selected": self.chat, "enabled": True})

    @staticmethod
    def message(text, item, sender=123):
        return {"update_id": item, "message": {"from": {"id": sender},
                                               "chat": {"id": sender, "type": "private"}, "text": text}}

    @staticmethod
    def callback(data, item, sender=123, room=123):
        return {"update_id": item, "callback_query": {"id": str(item), "from": {"id": sender}, "data": data,
                                                      "message": {"message_id": 456,
                                                                  "chat": {"id": room, "type": "private"}}}}

    def response(self, item):
        with self.workspace.store.db() as db:
            return db.execute("SELECT text,reply_markup FROM outbox WHERE id=?", (f"update-{item}-0",)).fetchone()

    def test_history_shows_the_last_ten_shared_messages_with_authors(self):
        messages = self.workspace.chats[self.chat]["messages"]
        for number in range(13):
            messages.append({"role": "user" if number % 2 == 0 else "assistant", "text": f"Message-{number:02}"})
        messages.append({"role": "notice", "text": "Hidden service notice"})
        self.bot.incoming(self.message("История", 1, sender=999))
        self.assertIsNone(self.response(1))

        self.bot.incoming(self.message("История", 2))
        row = self.response(2)
        expected = ["История · GRIME"] + [
            f"{'Пользователь' if number % 2 == 0 else 'Комодер'}: Message-{number:02}" for number in range(3, 13)
        ]
        self.assertEqual(row["text"].split("\n\n"), expected)
        self.assertEqual(json.loads(row["reply_markup"]), MENU_KEYBOARD)
        self.assertEqual(self.workspace.store.tasks(self.chat), [])
        self.workspace.store.notify("another-owner", 999, "Private queued message")
        with patch.object(self.bot, "api") as telegram:
            self.bot.deliver()
        telegram.assert_called_once_with("sendMessage", {"chat_id": 123, "text": row["text"],
                                                          "reply_markup": MENU_KEYBOARD})

    def test_chat_picker_pages_and_switch_shows_only_two_messages(self):
        new_chats = [self.workspace.new_chat() for _ in range(8)]
        for number, chat in enumerate(new_chats):
            self.workspace.chats[chat].update(title=f"Chat {number}", updated=number)
        chosen = new_chats[0]
        self.workspace.chats[chosen]["messages"] = [
            {"role": "user", "text": "old text"},
            {"role": "user", "text": "from computer"},
            {"role": "assistant", "text": "saved reply"},
        ]
        self.bot.incoming(self.message("Выбрать чат", 3))
        first = self.response(3)
        self.assertEqual(first["text"], "Выберите чат\nСтраница 1 из 2")
        buttons = json.loads(first["reply_markup"])["inline_keyboard"]
        self.assertEqual(buttons[-1], [{"text": "→", "callback_data": "chat:page:1"}])
        self.assertEqual(len(buttons[:-1]), 7)
        self.assertEqual(self.workspace.store.tasks(self.chat), [])

        with patch.object(self.bot, "api") as telegram:
            self.bot.incoming(self.callback("chat:page:1", 4))
            second = telegram.call_args.args[1]
            self.assertEqual(second["text"], "Выберите чат\nСтраница 2 из 2")
            buttons = second["reply_markup"]["inline_keyboard"]
            self.assertEqual(buttons[-1], [{"text": "←", "callback_data": "chat:page:0"}])
            choice = next(row[0]["callback_data"] for row in buttons if row[0]["text"] == "Chat 0")
            self.bot.incoming(self.callback(choice, 5, sender=999))
            self.bot.incoming(self.callback(choice, 6, room=999))
            self.assertEqual(self.bot.config()["selected"], self.chat)
            self.assertIsNone(self.response(5))
            self.assertIsNone(self.response(6))
            self.bot.incoming(self.callback(choice, 7))
            telegram.assert_called_with("answerCallbackQuery", {"callback_query_id": "7"})
        self.assertIsNone(self.response(4))
        self.assertEqual(self.bot.config()["selected"], chosen)
        self.assertEqual(self.response(7)["text"],
                         "Открыт чат · Chat 0\n\nПользователь: from computer\n\nКомодер: saved reply")

    def test_existing_owner_can_show_the_bottom_keyboard(self):
        self.bot.incoming(self.message("/menu", 8))
        self.assertEqual(json.loads(self.response(8)["reply_markup"]), MENU_KEYBOARD)


class TelegramOutboxTests(unittest.TestCase):
    def test_previous_outbox_migrates_and_long_history_keeps_unicode_and_markup(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary, "legacy.sqlite3")
            db = sqlite3.connect(path)
            try:
                db.execute("CREATE TABLE outbox(id TEXT PRIMARY KEY, target INTEGER, text TEXT, due REAL, "
                           "attempts INTEGER DEFAULT 0, sent REAL, error TEXT)")
                db.execute("INSERT INTO outbox(id,target,text,due) VALUES('legacy-0',123,'old',0)")
                db.commit()
            finally:
                db.close()
            store = Store(path)
            text = "Пользователь: " + "😀" * 2200 + "\nКомодер: ответ"
            store.notify("history", 123, text, reply_markup=MENU_KEYBOARD)
            store.notify("history", 123, text, reply_markup=MENU_KEYBOARD)
            with store.db() as db:
                rows = db.execute("SELECT text,reply_markup FROM outbox ORDER BY rowid").fetchall()
            self.assertEqual(rows[0]["text"], "old")
            self.assertIsNone(rows[0]["reply_markup"])
            self.assertEqual("".join(row["text"] for row in rows[1:]), text)
            self.assertEqual(len(rows), 3)
            self.assertTrue(all(len(row["text"].encode("utf-16-le")) // 2 <= 3500 for row in rows))
            self.assertEqual(json.loads(rows[1]["reply_markup"]), MENU_KEYBOARD)
            self.assertIsNone(rows[2]["reply_markup"])

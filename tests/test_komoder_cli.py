import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, call, patch

from interfaces import komoder


class InteractiveCliTests(unittest.TestCase):
    def setUp(self):
        stdout = patch("sys.stdout", new_callable=io.StringIO)
        stdout.start()
        self.addCleanup(stdout.stop)

    def test_menu_pages_and_opens_chats_by_number(self):
        client = Mock(spec=komoder.Client)
        chats = [{"id": str(number), "title": f"Чат {number}"} for number in range(10)]
        client.call.side_effect = lambda path, data=None: chats if data is None else {"id": "new"}
        with patch.object(komoder, "read_key", side_effect=["9", "2", "0", "8", "1", "q"]), \
                patch.object(komoder, "conversation", return_value=True) as conversation:
            komoder.chat_menu(client)
        self.assertEqual(conversation.call_args_list, [call(client, "7"), call(client, "6"), call(client, "new")])
        self.assertEqual([entry for entry in client.call.call_args_list if entry.args == ("/api/chats", {})],
                         [call("/api/chats", {})])

    def test_numbered_approval_accepts_a_pasted_absolute_folder(self):
        client = object.__new__(komoder.Client)
        request = {"id": "request", "item": "game", "kind": "folder", "choices": ["once", "session", "deny"]}
        route = "/api/chats/chat"
        folder = str(Path(tempfile.gettempdir()) / "My game")
        with patch.object(client, "call") as api, \
                patch.object(komoder, "read_key", side_effect=["8", "2", "2"]), \
                patch("builtins.input", side_effect=["relative", f'"{folder}"']):
            client.answer_request(route, request)
        api.assert_called_once_with(route + "/decision", {"request": "request", "choice": "session", "path": folder})

    def test_folder_denial_and_known_path_approval_do_not_ask_for_a_folder(self):
        client = object.__new__(komoder.Client)
        route = "/api/chats/chat"
        with patch.object(client, "call") as api, \
                patch.object(komoder, "read_key", side_effect=["2", "1"]), patch("builtins.input") as folder_input:
            client.answer_request(route, {"id": "folder", "item": "game", "kind": "folder",
                                          "choices": ["once", "deny"]})
            client.answer_request(route, {"id": "known", "item": "folder_read", "kind": "folder_path",
                                          "path": "known", "choices": ["once", "deny"]})
        folder_input.assert_not_called()
        self.assertEqual(api.call_args_list, [
            call(route + "/decision", {"request": "folder", "choice": "deny"}),
            call(route + "/decision", {"request": "known", "choice": "once"}),
        ])

    def test_wait_only_offers_permission_for_the_task_being_waited_on(self):
        client = object.__new__(komoder.Client)
        request = {"id": "request"}
        responses = [
            [{"id": "target", "state": "queued"}], {"active_run_id": "other", "pending": request},
            [{"id": "target", "state": "running"}], {"active_run_id": "target", "pending": request},
            [{"id": "target", "state": "done", "result": "Готово"}],
        ]
        with patch.object(client, "call", side_effect=responses), \
                patch.object(client, "answer_request") as answer, patch.object(komoder.time, "sleep"):
            client.wait("chat", "target")
        answer.assert_called_once_with("/api/chats/chat", request)

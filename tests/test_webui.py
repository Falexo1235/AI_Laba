from argparse import Namespace
import base64
import http.client
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from interfaces.webui import Run, Workspace, handler_for
from tools.folder_access import labelled_locations


class LocalWorkspaceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.settings = Namespace(model="fixture", ollama_port=12345, context=4096, turns=5)
        self.workspace = Workspace(self.root, self.settings)

    def test_folder_and_command_permissions_are_chat_specific_and_persistent(self):
        first = self.workspace.new_chat()
        second = self.workspace.new_chat()
        self.workspace.configure(first, {"kind": "folder", "item": "game", "path": str(self.root)})
        self.workspace.configure(first, {"kind": "command", "item": "build_bepinex", "allowed": True})
        restored = Workspace(self.root, self.settings)
        self.assertEqual(restored.view(first)["folders"]["game"], str(self.root))
        self.assertEqual(restored.view(first)["commands"], ["build_bepinex"])
        self.assertEqual(restored.view(second)["folders"], {})
        self.assertEqual(restored.view(second)["commands"], [])

    def test_temporary_scopes_expire_on_restart_and_saved_grants_follow_policy(self):
        first = self.workspace.new_chat()
        second = self.workspace.new_chat()
        self.workspace.configure(first, {"kind": "folder", "item": "game", "path": str(self.root),
                                         "scope": "session"})
        self.workspace.configure(first, {"kind": "command", "item": "build_bepinex", "allowed": True,
                                         "scope": "session"})
        self.workspace.configure(first, {"kind": "command", "item": "write_source", "allowed": True})
        self.assertEqual(self.workspace.view(first)["folder_scopes"], {"game": "session"})
        self.assertEqual(self.workspace.view(second)["commands"], [])
        self.workspace.access_policy({"allow_permanent": False})
        self.assertEqual(self.workspace.view(first)["commands"], ["build_bepinex"])
        with self.assertRaisesRegex(ValueError, "отключены"):
            self.workspace.configure(first, {"kind": "command", "item": "patch_source", "allowed": True})
        restored = Workspace(self.root, self.settings)
        self.assertEqual(restored.view(first)["folders"], {})
        self.assertEqual(restored.view(first)["commands"], [])
        restored.access_policy({"allow_permanent": True})
        self.assertEqual(restored.view(first)["commands"], ["write_source"])

    def test_external_file_once_and_session_grants_apply_to_exact_path(self):
        chat = self.workspace.new_chat()
        other = self.workspace.new_chat()
        requested = self.root / "requested.txt"
        adjacent = self.root / "adjacent.txt"
        requested.write_text("selected contents")
        adjacent.write_text("private neighbour")
        run = Run("run", chat, "test", [], {})
        self.workspace.active[chat] = run
        results = []

        def read(path):
            return self.workspace.external_text(run, {"path": str(path), "reason": "test", "offset": 0})

        def execute():
            results.extend([read(requested), read(requested), read(requested), read(adjacent)])

        thread = threading.Thread(target=execute, daemon=True)
        thread.start()
        first = self.wait_for_request(chat)
        self.assertEqual(first["path"], str(requested))
        self.workspace.decide(chat, {"request": first["id"], "choice": "once", "path": str(adjacent)})
        second = self.wait_for_request(chat)
        self.assertEqual(second["path"], str(requested))
        self.workspace.decide(chat, {"request": second["id"], "choice": "session"})
        third = self.wait_for_request(chat)
        self.assertEqual(third["path"], str(adjacent))
        self.workspace.decide(chat, {"request": third["id"], "choice": "deny"})
        thread.join(timeout=3)
        self.assertFalse(thread.is_alive())
        self.assertEqual([row["ok"] for row in results], [True, True, True, False])
        self.assertEqual([row["result"]["text"] for row in results[:3]], ["selected contents"] * 3)
        self.assertEqual(self.workspace.view(chat)["external_access"], [{"path": str(requested), "scope": "session"}])
        self.assertEqual(self.workspace.view(other)["external_access"], [])
        self.assertEqual(Workspace(self.root, self.settings).view(chat)["external_access"], [])

    def test_strict_locations_are_gated_before_directory_creation(self):
        game = self.root / "Game"
        game.mkdir()
        chat = self.workspace.new_chat()
        self.workspace.access_policy({"prompt_sources": True, "prompt_outputs": True})
        first = Run("first", chat, "test", [], {"game": str(game)})
        second = Run("second", chat, "test", [], {"game": str(game)})
        with patch.object(self.workspace, "ask", return_value={"choice": "deny"}) as ask:
            with self.assertRaises(PermissionError):
                self.workspace.prepare_workspace(first)
            self.assertFalse((self.workspace.artifacts / "ModAssistant").exists())
        ask.assert_called_once()
        self.assertTrue(ask.call_args.kwargs["once_only"])
        with patch.object(self.workspace, "ask", return_value={"choice": "once"}) as ask:
            self.assertTrue(self.workspace.output_directory(first, "artifacts").is_dir())
            self.assertTrue(self.workspace.output_directory(first, "artifacts").is_dir())
            self.assertTrue(self.workspace.output_directory(second, "artifacts").is_dir())
        self.assertEqual(ask.call_count, 2)

    def test_one_invocation_does_not_grant_second_invocation(self):
        chat = self.workspace.new_chat()
        run = Run("run", chat, "test", [], {})
        self.workspace.active[chat] = run
        calls = []
        results = []

        class Worker:
            def exchange(self, name, inputs):
                calls.append((name, inputs))
                return {"ok": True, "result": {"packaged": True}}

        def execute():
            for _ in range(2):
                results.append(self.workspace.dispatch(run, Worker(), "build_bepinex", {"name": "Demo"}))

        thread = threading.Thread(target=execute, daemon=True)
        thread.start()
        first = self.wait_for_request(chat)
        self.workspace.decide(chat, {"request": first["id"], "choice": "once"})
        second = self.wait_for_request(chat)
        self.assertNotEqual(first["id"], second["id"])
        self.workspace.decide(chat, {"request": second["id"], "choice": "deny"})
        thread.join(timeout=3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(calls), 1)
        self.assertEqual([result["ok"] for result in results], [True, False])
        self.assertEqual(self.workspace.view(chat)["commands"], [])

    def test_model_cannot_supply_folder_path_or_arbitrary_command(self):
        run = Run("run", self.workspace.new_chat(), "test", [], {})
        self.assertFalse(self.workspace.dispatch(run, None, "request_folder_access",
                                                {"role": "source", "reason": "test", "path": "C:/"})["ok"])
        self.assertFalse(self.workspace.dispatch(run, None, "shell", {"command": "dir"})["ok"])
        self.assertFalse(self.workspace.dispatch(run, None, "_export", {})["ok"])
        self.assertFalse(self.workspace.dispatch(run, None, "_import_source", {})["ok"])
        self.assertFalse(self.workspace.dispatch(run, None, "_export_decompiled", {})["ok"])

    def test_owner_folder_paths_in_prose_and_in_simple_labels(self):
        game = str(self.root / "Game, Deluxe")
        mods = str(self.root / "Mods")
        for task in (f'У тебя же уже есть папка игры, "{game}"', f'Вот путь к игре: «{game}».'):
            with self.subTest(task=task):
                self.assertEqual(labelled_locations(task), [("game", game)])
        self.assertEqual(labelled_locations(f'Игра находится в "{game}" и папка модов: {mods}'),
                         [("game", game), ("mods", mods)])
        self.assertEqual(labelled_locations(f'Путь к игре: "{game}", сделай мод.'), [("game", game)])
        self.assertEqual(labelled_locations(f'Сохрани результат в "{game}".'), [])

    def test_typed_game_folder_requests_access_to_the_exact_path(self):
        chat = self.workspace.new_chat()
        game = self.root / "Test game"
        game.mkdir()
        run = self.workspace.begin(chat, f'У тебя же уже есть папка игры, "{game}"', "first")
        used = []

        def fake_agent(worker, model, task, turns, *, dispatch, **_):
            used.append(dispatch("list_folder_grants", {})["result"]["roles"]["game"])
            return {"status": "finished", "answer": "Ready", "tools": [], "usage": {}}

        with patch("interfaces.webui.run_agent", side_effect=fake_agent):
            runner = threading.Thread(target=self.workspace.execute, args=(run,), daemon=True)
            runner.start()
            request = self.wait_for_request(chat)
            self.assertEqual(request["kind"], "folder_path")
            self.assertEqual(request["item"], "folder_read")
            self.assertEqual(request["path"], str(game))
            self.assertEqual(self.workspace.view(chat)["folder_grants"], [])
            self.workspace.decide(chat, {"request": request["id"], "choice": "once"})
            runner.join(3)
            self.assertFalse(runner.is_alive())
        self.assertEqual(used, [str(game)])
        self.assertEqual(self.workspace.view(chat)["folder_roles"]["game"], str(game))
        self.assertEqual(self.workspace.view(chat)["folder_grants"], [])

    def test_game_tool_reasks_for_access_to_a_remembered_folder_after_restart(self):
        chat = self.workspace.new_chat()
        game = self.root / "Test game"
        game.mkdir()
        self.workspace.configure(chat, {"kind": "folder", "item": "game", "path": str(game), "scope": "session"})
        reopened = Workspace(self.root, self.settings)
        self.addCleanup(reopened.shutdown)
        self.assertEqual(reopened.view(chat)["folders"], {})
        self.assertEqual(reopened.view(chat)["folder_roles"]["game"], str(game))
        run = reopened.begin(chat, "Продолжи с модом", "second")

        def fake_agent(worker, model, task, turns, *, dispatch, **_):
            for _ in range(2):
                with self.assertRaises(PermissionError):
                    dispatch("game_profile", {})
            return {"status": "finished", "answer": "Access denied", "tools": [], "usage": {}}

        with patch("interfaces.webui.run_agent", side_effect=fake_agent), patch("interfaces.webui.job") as sandbox:
            runner = threading.Thread(target=reopened.execute, args=(run,), daemon=True)
            runner.start()
            request = self.wait_for_request(chat, reopened)
            self.assertEqual((request["kind"], request["path"]), ("folder_path", str(game)))
            reopened.decide(chat, {"request": request["id"], "choice": "deny"})
            runner.join(3)
            self.assertFalse(runner.is_alive())
            sandbox.assert_not_called()
        self.assertEqual(reopened.view(chat)["status"], "done")
        self.assertNotIn("game", run.folders)

    def test_stop_api_keeps_completed_steps_and_allows_steering_in_same_chat(self):
        chat = self.workspace.new_chat()
        self.workspace.configure(chat, {"kind": "command", "item": "write_file", "allowed": True})
        run = self.workspace.begin(chat, "Create a report and publish it", "first")
        route = f"/api/chats/{chat}/stop"
        server = ThreadingHTTPServer(("127.0.0.1", 0), None)
        host = f"127.0.0.1:{server.server_port}"
        server.RequestHandlerClass = handler_for(self.workspace, host, "test-token")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def stop(run_id):
            connection = http.client.HTTPConnection(host, timeout=3)
            try:
                connection.request("POST", route, json.dumps({"run": run_id}), {
                    "Content-Type": "application/json", "Origin": f"http://{host}", "X-Session-Token": "test-token",
                })
                response = connection.getresponse()
                response.read()
                return response.status
            finally:
                connection.close()

        def first_agent(worker, model, task, turns, *, dispatch, **_):
            dispatch("update_work_plan", {"goal": task, "remaining": ["Draft report", "Publish report"]})
            dispatch("write_file", {"path": "report.md", "content": "The original draft"})
            dispatch("update_work_plan", {"goal": task, "remaining": ["Publish report"]})
            self.workspace.ask(run, kind="command", item="publish", reason="Publish report")
            return {"status": "finished", "answer": "Published", "tools": [], "usage": {}}

        with patch("interfaces.webui.run_agent", side_effect=first_agent):
            runner = threading.Thread(target=self.workspace.execute, args=(run,), daemon=True)
            runner.start()
            self.wait_for_request(chat)
            self.assertEqual(self.workspace.view(chat)["active_run_id"], run.id)
            self.assertEqual(stop("stale-run"), 400)
            self.assertIsNotNone(self.workspace.view(chat)["pending"])
            self.assertEqual(stop(run.id), 202)
            runner.join(3)
            self.assertFalse(runner.is_alive())
        stopped = self.workspace.view(chat)
        self.assertEqual(stopped["status"], "cancelled")
        self.assertIsNone(stopped["pending"])
        self.assertEqual(stopped["work_plan"]["remaining"], ["Publish report"])
        self.assertIn({"tool": "write_file", "ok": True}, stopped["paused_work"]["steps"])
        path = run.workspace / "report.md"
        self.assertEqual(stopped["messages"][-1]["completed_files"][0]["path"], str(path))

        reopened = Workspace(self.root, self.settings)
        self.addCleanup(reopened.shutdown)
        followup = reopened.begin(chat, "Continue and keep it private", "second")
        observed = []

        def redirected_agent(worker, model, task, turns, *, dispatch, notice, **_):
            observed.append(notice)
            dispatch("update_work_plan", {"goal": task, "remaining": ["Review the local draft"]})
            return {"status": "finished", "answer": "Kept private", "tools": [], "usage": {}}

        with patch("interfaces.webui.run_agent", side_effect=redirected_agent):
            reopened.execute(followup)
        self.assertEqual(reopened.view(chat)["status"], "done")
        self.assertIn(run.task, observed[0])
        self.assertIn("Publish report", observed[0])
        self.assertIn(json.dumps(str(path), ensure_ascii=False), observed[0])
        self.assertEqual(reopened.view(chat)["work_plan"],
                         {"goal": followup.task, "remaining": ["Review the local draft"]})
        self.assertEqual(path.read_text(encoding="utf-8"), "The original draft")

    def test_decompiled_source_is_searchable_in_later_runs_of_the_same_chat(self):
        chat = self.workspace.new_chat()
        other = self.workspace.new_chat()
        game = self.root / "Game"
        game.mkdir()
        project = self.root / "plugin"
        project.mkdir()
        self.workspace.configure(chat, {"kind": "command", "item": "decompile_type", "allowed": True})
        run = Run("first", chat, "find methods", [], {"game": str(game)}, workspace=project)
        source = "// earlier lines\n" * 500 + "public class PlayerController {}\n"
        sandbox = Mock()
        sandbox.exchange.side_effect = [
            {"ok": True, "result": {"text": source[:5000], "assembly": "managed/Game.dll"}},
            {"ok": True, "result": {"content": base64.b64encode(source.encode()).decode()}},
        ]
        result = self.workspace.dispatch(run, sandbox, "decompile_type", {
            "type_name": "PlayerController", "assembly": "managed/Game.dll",
        })
        self.assertTrue(result["ok"] and result["result"]["saved"])
        saved_path = result["result"]["saved_path"]
        path = self.workspace.decompiled_root(run) / saved_path
        self.assertEqual(path.read_text(encoding="utf-8"), source)
        self.assertEqual(list(project.iterdir()), [])
        self.workspace.save()

        reopened = Workspace(self.root, self.settings)
        run = Run("second", chat, "read saved code", [], {})
        run.project = None
        folders = reopened.dispatch(run, None, "list_folder_grants", {})["result"]
        self.assertEqual(folders["decompiled"], {
            "path": str(reopened.decompiled_root(run)), "search_root": "decompiled", "exists": True,
        })
        self.assertNotIn(str(game), folders["folders"])
        lookup = {"root": "decompiled", "path": ".", "query": "PlayerController", "mode": "text"}
        found = reopened.dispatch(run, None, "search_files", lookup)["result"]["matches"][0]
        self.assertEqual(found["path"], saved_path)
        self.assertEqual(found["hits"][0]["line"], 501)
        result = reopened.dispatch(run, None, "read_decompiled", {"path": saved_path, "line": 501})
        self.assertIn("public class PlayerController", result["result"]["text"])
        self.assertFalse(reopened.dispatch(run, None, "read_decompiled", {"path": "../secret.cs"})["ok"])

        isolated = Run("third", other, "other chat", [], {"game": str(game)})
        isolated.project = None
        self.assertFalse(reopened.dispatch(isolated, None, "search_files", lookup)["ok"])

    def test_completed_work_survives_restart_and_enters_the_next_model_context(self):
        chat = self.workspace.new_chat()
        other = self.workspace.new_chat()
        game = self.root / "Game"
        game.mkdir()
        self.workspace.configure(chat, {"kind": "folder", "item": "game", "path": str(game)})
        self.workspace.configure(chat, {"kind": "command", "item": "write_file", "allowed": True})
        previous = Run("previous", chat, "Find and build a plugin", [], {"game": str(game)})
        decompiled = self.workspace.output_directory(previous, "decompiled") / "Player.cs"
        decompiled.write_text("class Player {}", encoding="utf-8")
        archive = self.workspace.artifacts / "PlayerMarker.zip"
        archive.write_bytes(b"fixture")
        saved = self.workspace.chats[chat]
        saved["messages"].extend([
            {"role": "user", "text": previous.task},
            {"role": "assistant", "text": "Done", "artifact": "previous.zip", "artifact_path": str(archive),
             "install_build": {"packaged": True, "game": str(game), "install_path": "BepInEx/plugins/PlayerMarker.dll"}},
        ])
        saved["events"] = [f"Исходник сохранён · {decompiled}"]
        self.workspace.save()

        reopened = Workspace(self.root, self.settings)
        self.addCleanup(reopened.shutdown)
        run = reopened.begin(chat, "Сохрани заметку", "next")

        def fake_agent(worker, model, task, turns, *, dispatch, notice, **_):
            self.assertIn(json.dumps(str(archive), ensure_ascii=False), notice)
            self.assertIn(json.dumps(str(decompiled), ensure_ascii=False), notice)
            self.assertTrue(dispatch("write_file", {"path": "note.md", "content": "Saved"})["ok"])
            reopened.event(run, "Заметка записана")
            return {"status": "finished", "answer": "Saved", "tools": [], "usage": {}}

        with patch("interfaces.webui.run_agent", side_effect=fake_agent):
            reopened.execute(run)
        self.assertEqual(reopened.view(chat)["status"], "done")
        messages = reopened.view(chat)["messages"]
        self.assertEqual(messages[1]["activity"], [f"Исходник сохранён · {decompiled}"])
        self.assertIn("Заметка записана", messages[-1]["activity"])
        archive.unlink()
        work = reopened.dispatch(run, None, "list_completed_work", {})["result"]["results"]
        by_action = {item["action"]: item for item in work}
        self.assertFalse(by_action["built_zip"]["available"])
        self.assertEqual(by_action["built_zip"]["request"], previous.task)
        self.assertTrue(by_action["decompiled"]["available"])
        self.assertEqual(by_action["decompiled"]["directory"], str(decompiled.parent))
        self.assertEqual(by_action["file_changed"]["path"], str(run.workspace / "note.md"))
        self.assertEqual(reopened.completed_work(other)["results"], [])
        new_root = self.root / "Comoder"
        new_root.mkdir()
        reopened.configure_output("work", str(new_root))
        run = Run("after-change", chat, "read old decompilation", [], {"game": str(game)},
                  outputs=dict(reopened.output_folders))
        run.project = None
        old_source = reopened.dispatch(run, None, "read_decompiled", {"path": str(decompiled)})
        self.assertEqual(old_source["result"]["text"], "class Player {}")

    def test_shared_results_root_gives_each_chat_and_run_its_own_directory(self):
        root = self.root / "Comoder"
        root.mkdir()
        self.workspace.configure_output("work", str(root))
        first, second = self.workspace.new_chat(), self.workspace.new_chat()
        runs = [Run("first-run", chat, "same prompt", [], {}, outputs=dict(self.workspace.output_folders))
                for chat in (first, second)]
        for run in runs:
            run.workspace = self.workspace.prepare_workspace(run)
            folders = self.workspace.task_folders(run)
            self.assertEqual(run.workspace, root / run.chat / "source")
            self.assertEqual(folders["decompiled"]["path"], str(root / run.chat / "decompiled"))
            self.assertEqual(folders["artifacts"]["path"], str(root / run.chat / "artifacts"))
            self.assertEqual(self.workspace.output_directory(run, "artifacts"), root / run.chat / "artifacts" / run.id)
        later = Run("second-run", first, "next request", [], {}, outputs=dict(self.workspace.output_folders))
        self.assertEqual(self.workspace.output_directory(later, "artifacts"), root / first / "artifacts" / later.id)

    def test_output_folders_are_global_and_persist_after_restart(self):
        selected = self.root / "Result"
        selected.mkdir()
        game = self.root / "Game"
        game.mkdir()
        self.workspace.configure_output("artifacts", str(selected))
        restored = Workspace(self.root, self.settings)
        self.assertEqual(restored.outputs()["artifacts"], str(selected))
        first = restored.new_chat()
        second = restored.new_chat()
        output_snapshot = dict(restored.output_folders)
        before = Run("first-run", first, "test", [], {"game": str(game)}, output_snapshot)
        later = Run("second-run", second, "test", [], {"game": str(game)}, output_snapshot)
        restored.configure_output("artifacts", None)
        first_dir = restored.output_directory(before, "artifacts")
        second_dir = restored.output_directory(later, "artifacts")
        self.assertTrue(first_dir.is_relative_to(selected))
        self.assertTrue(second_dir.is_relative_to(selected))
        self.assertNotEqual(first_dir, second_dir)
        self.assertEqual(restored.outputs()["custom"], [])

    def test_picker_uses_stored_location_and_does_not_grant_on_cancel(self):
        chat = self.workspace.new_chat()
        self.workspace.configure(chat, {"kind": "folder", "item": "game", "path": str(self.root)})
        with patch("interfaces.webui.pick_folder", return_value=None) as picker:
            self.assertIsNone(self.workspace.choose_folder({"kind": "input", "item": "game", "chat": chat}))
        picker.assert_called_once_with("Папка игры", str(self.root))
        self.assertEqual(self.workspace.view(chat)["folders"]["game"], str(self.root))

    def test_workspace_reused_and_installation_cannot_be_a_write_root(self):
        game = self.root / "Game"
        game.mkdir()
        chat = self.workspace.new_chat()
        first = Run("first", chat, "test", [], {"game": str(game)})
        moved = self.root / "New output"
        moved.mkdir()
        second = Run("second", chat, "test", [], {"game": str(game)}, {"artifacts": str(moved)})
        self.assertEqual(self.workspace.prepare_workspace(first), self.workspace.prepare_workspace(second))
        forbidden = Run("other", chat, "test", [], {"game": str(game), "workspace": str(self.root)})
        with self.assertRaisesRegex(ValueError, "отдельно"):
            self.workspace.prepare_workspace(forbidden)

    def test_two_active_runs_cannot_share_a_working_folder(self):
        game = self.root / "Game"
        project = self.root / "Project"
        game.mkdir()
        project.mkdir()
        folders = {"game": str(game), "workspace": str(project)}
        first = Run("first", self.workspace.new_chat(), "test", [], folders)
        second = Run("second", self.workspace.new_chat(), "test", [], folders)
        self.workspace.active = {first.chat: first, second.chat: second}
        self.assertEqual(self.workspace.prepare_workspace(first), project)
        with self.assertRaisesRegex(ValueError, "уже используется"):
            self.workspace.prepare_workspace(second)

    def test_folder_shortcut_opens_only_registered_results(self):
        chat = self.workspace.new_chat()
        source = self.root / "Project"
        source.mkdir()
        self.workspace.chats[chat]["messages"].append(
            {"result_id": "known", "workspace_path": str(source)})
        with patch("interfaces.webui.os.startfile", create=True) as launch, patch("interfaces.webui.os.name", "nt"):
            self.workspace.open_folder(chat, "source", "known")
            launch.assert_called_once_with(str(source))
            with self.assertRaises(ValueError):
                self.workspace.open_folder(chat, "source", str(self.root))

    def test_post_requires_local_origin_and_session_token(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), None)
        host = f"127.0.0.1:{server.server_port}"
        server.RequestHandlerClass = handler_for(self.workspace, host, "test-token")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            connection = http.client.HTTPConnection(host, timeout=3)
            connection.request("POST", "/api/chats", "{}", {"Content-Type": "application/json"})
            response = connection.getresponse()
            self.assertEqual(response.status, 403)
            response.read()
            connection.request("POST", "/api/chats", "{}", {
                "Content-Type": "application/json", "Origin": f"http://{host}", "X-Session-Token": "test-token",
            })
            response = connection.getresponse()
            self.assertEqual(response.status, 201)
            self.assertIn("id", json.loads(response.read()))
            connection.close()
        finally:
            server.shutdown()
            server.server_close()

    def wait_for_request(self, chat, workspace=None):
        workspace = workspace or self.workspace
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            pending = workspace.view(chat)["pending"]
            if pending:
                return pending
            time.sleep(.01)
        self.fail("Permission request did not arrive")


if __name__ == "__main__":
    unittest.main()

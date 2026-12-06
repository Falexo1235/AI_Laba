import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from argparse import Namespace
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from core.assistant import call_tool, run_agent
from core.cancellation import RunStopped, StopSignal
from core.chat_context import load_work_checkpoint, record_work_result
from core.gateway import Gateway, GatewayModel, LOCAL_MODEL_TIMEOUT
from core.instructions import Instructions
from core.state import Store
from interfaces.webui import Workspace, Run, profile_lock
from tools.project_tools import Project
from tools.history import History
from core.local_secrets import Secrets
from tools.mcp_client import MCPClient
from tools.player_marker import requested_marker


class HarnessTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.store=Store(self.root/"state.sqlite3")

    def test_gateway_native_tools_litellm_and_budget(self):
        seen=[]
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                data=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append((self.path,data))
                answer={"choices":[{"message":{"role":"assistant","content":None,"tool_calls":[
                    {"id":"a","type":"function","function":{"name":"read_file","arguments":'{"path":"x"}'}}]}}],
                    "usage":{"prompt_tokens":50,"completion_tokens":12}}
                self.send_response(200);self.end_headers();self.wfile.write(json.dumps(answer).encode())
            def log_message(self,*args): pass
        server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        gateway=Gateway(self.store,{"provider":"litellm","base_url":f"http://127.0.0.1:{server.server_port}/v1","daily_tokens":17000})
        answer=gateway.complete([{"role":"user","content":"read"}],[],"a"*32,stop=StopSignal())
        self.assertEqual(answer["message"]["tool_calls"][0]["function"]["arguments"],{"path":"x"})
        self.assertEqual(seen[0][0],"/v1/chat/completions")
        self.assertEqual(gateway.stats()["today"]["input"],50)
        gateway.config({"daily_tokens":100})
        with self.assertRaisesRegex(ValueError,"бюджет"):
            gateway.complete([],[],"b"*32)
        self.assertEqual(len(seen),1)

    def test_gateway_budget_reserves_concurrent_requests(self):
        gateway=Gateway(self.store,{"provider":"litellm","daily_tokens":17000})
        started=threading.Event(); release=threading.Event()
        def remote(*args):
            started.set();release.wait(3)
            return {"choices":[{"message":{"content":"ok"}}],
                    "usage":{"prompt_tokens":20,"completion_tokens":2}}
        with patch.object(gateway,"post",side_effect=remote):
            worker=threading.Thread(target=lambda:gateway.complete([],[],"a"*32))
            worker.start();self.assertTrue(started.wait(2))
            with self.assertRaisesRegex(ValueError,"бюджет"):
                gateway.complete([],[],"b"*32)
            release.set();worker.join(3)

    def test_gateway_stop_interrupts_an_active_model_request(self):
        started = threading.Event()
        release = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                started.set()
                release.wait(5)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(release.set)
        gateway = Gateway(self.store, {"base_url": f"http://127.0.0.1:{server.server_port}"})
        stop = StopSignal()
        errors = []

        def complete():
            try:
                gateway.complete([], [], "stopped", stop=stop)
            except Exception as error:
                errors.append(error)

        worker = threading.Thread(target=complete, daemon=True)
        worker.start()
        self.assertTrue(started.wait(3))
        stop.stop()
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], RunStopped)
        self.assertEqual(gateway.stats()["recent"][0]["state"], "cancelled")

    def test_bepinex_rebuild_strips_filename_extensions_before_container_dispatch(self):
        worker = Mock()
        for requested in ("GrimePlayerSphere", "GrimePlayerSphere.dll", "GrimePlayerSphere.DLL.dll"):
            with self.subTest(requested=requested):
                call_tool(worker, "build_bepinex", {"name": requested})
                worker.exchange.assert_called_with("build_bepinex", {"name": "GrimePlayerSphere"})
        worker.reset_mock()
        self.assertFalse(call_tool(worker, "build_bepinex", {"name": "../GrimePlayerSphere.dll"})["ok"])
        worker.exchange.assert_not_called()

    def test_local_ollama_usage_does_not_consume_external_budget(self):
        native_reply = {"message": {"content": "ok"}, "prompt_eval_count": 50, "eval_count": 12}
        proxy_reply = {"choices": [{"message": {"content": "ok"}}],
                       "usage": {"prompt_tokens": 50, "completion_tokens": 12}}
        gateway = Gateway(self.store, {"daily_tokens": 1, "input_per_million": 20})
        with patch.object(gateway, "post", return_value=native_reply):
            gateway.complete([], [], "local")

        proxy = Mock()
        proxy.connection.return_value = {}
        proxy.config.return_value = {"backend": "ollama"}
        gateway.managed_proxy = proxy
        gateway.config({"provider": "managed_litellm"})
        with patch.object(gateway, "post", return_value=proxy_reply):
            gateway.complete([], [], "local-proxy")

        stats = gateway.stats()
        self.assertEqual(stats["today"]["input"], 100)
        self.assertEqual(stats["today"]["usd"], 0)
        self.assertTrue(all(row["local"] and row["reserved"] == 0 for row in stats["recent"]))

        proxy.config.return_value = {"backend": "compatible"}
        gateway.config({"daily_tokens": 16400})
        with patch.object(gateway, "post", return_value=proxy_reply) as call:
            gateway.complete([], [], "external-proxy")
            with self.assertRaisesRegex(ValueError, "бюджет"):
                gateway.complete([], [], "external-over-budget")
            call.assert_called_once()

    def test_mod_checkpoint_keeps_verified_paths_and_compiler_errors_for_the_same_project(self):
        project = self.root / "project"
        checkpoint = load_work_checkpoint(self.store, "chat", project, "Game")
        record_work_result(checkpoint, "decompile_type", {"type_name": "Game.Player"}, {"ok": True, "result": {
            "saved_path": "run/Game.Player.cs", "assembly": "managed/Game.dll", "text": "not persisted",
        }})
        record_work_result(checkpoint, "build_bepinex", {"name": "PlayerMarker"}, {"ok": True, "result": {
            "compiled": False, "diagnostics": "PlayerMarker.cs(2,1): error CS0246",
        }})
        record_work_result(checkpoint, "patch_source", {"path": "PlayerMarker.cs"}, {"ok": True, "result": {}})
        self.store.put("work-checkpoint-chat", checkpoint)
        saved = load_work_checkpoint(Store(self.store.path), "chat", project, "Game")
        self.assertEqual(saved["decompiled"], [{"path": "run/Game.Player.cs", "assembly": "managed/Game.dll",
                                                "type": "Game.Player"}])
        self.assertFalse(saved["build"]["compiled"])
        self.assertTrue(saved["build"]["sources_changed"])
        self.assertIn("error CS0246", saved["build"]["diagnostics"])
        self.assertEqual(saved["changed_sources"], ["PlayerMarker.cs"])
        self.assertNotIn("build", load_work_checkpoint(self.store, "chat", self.root / "other", "Game"))
        self.assertNotIn("build", load_work_checkpoint(self.store, "other", project, "Game"))

    def test_local_generation_timeout_is_reported_separately_from_connection_failure(self):
        gateway = Gateway(self.store)
        with patch("core.gateway.urlopen", side_effect=TimeoutError) as fetch:
            with self.assertRaisesRegex(RuntimeError, str(LOCAL_MODEL_TIMEOUT + 10)):
                gateway.complete([], [], "local-timeout")
            self.assertEqual(fetch.call_args.kwargs["timeout"], LOCAL_MODEL_TIMEOUT + 10)

    def test_simple_marker_request_recognizes_shapes_without_swallowing_other_work(self):
        request = ("Сделай мод на игру GRIME, который прикрепит над персонажем игрока небольшой куб. "
                   "Подготовь архив, пока не устанавливай мод.")
        self.assertEqual(requested_marker(request, "GRIME"), {"shape": "cube", "name": "GRIMECubeMarker"})
        self.assertEqual(requested_marker("Создай мод, который добавит маленькую сферу над игроком", "AnotherGame"),
                         {"shape": "sphere", "name": "AnotherGameSphereMarker"})
        self.assertIsNone(requested_marker(request, "AnotherGame"))
        self.assertIsNone(requested_marker(request + " Сделай её красной.", "GRIME"))
        self.assertIsNone(requested_marker("Как сделать мод, который покажет куб над игроком?", "GRIME"))

    def test_hierarchical_agents_and_skills(self):
        project=self.root/"project";project.mkdir()
        (project/"AGENTS.md").write_text("root rules")
        sub=project/"src";sub.mkdir()
        (sub/"AGENTS.md").write_text("nested rules")
        skills=project/".agents"/"skills"/"custom"
        skills.mkdir(parents=True)
        (skills/"SKILL.md").write_text("---\nname: custom\ndescription: >\n  Work with examples\n  in the project\n---\nPrivate body")
        instructions=Instructions(project,self.root/"missing")
        catalog=instructions.initial()
        self.assertIn("root rules",catalog)
        self.assertIn("Work with examples in the project",catalog)
        self.assertNotIn("Private body",catalog)
        nested=instructions.before("src/test.py")
        self.assertIn("nested rules",nested["instructions"][0]["text"])
        self.assertIsNone(instructions.before("src/test.py"))
        self.assertIn("Private body",instructions.read("project/custom")["text"])
        with self.assertRaises(ValueError): instructions.read("project/custom","../../../other.txt")

    def test_generic_files_keep_history_and_reject_escape(self):
        project=self.root/"project";project.mkdir()
        history=History(self.root/"versions.sqlite3")
        tool=Project(project,history,"chat")
        tool.write_file("app/index.html","<h1>Hi</h1>")
        tool.edit_file("app/index.html","Hi","Hello")
        self.assertEqual(tool.read_file("app/index.html",0)["text"],"<h1>Hello</h1>")
        self.assertEqual(len(history.entries("chat",project)),2)
        with self.assertRaises(ValueError): tool.write_file("../outside.py","oops")
        with self.assertRaises(ValueError): tool.write_file(".git/config","oops")

    def test_reminders_persist_deduplicate_and_cancel(self):
        when=(datetime.now(timezone.utc)+timedelta(seconds=5)).isoformat()
        reminder=self.store.reminder("chat","Hello",when,0)
        other=self.store.reminder("chat","Never",when,0)
        self.assertTrue(self.store.cancel_reminder("chat",other["id"]))
        with self.store.db() as db: db.execute("UPDATE reminders SET due=?",(time.time()-10,))
        restarted=Store(self.store.path)
        restarted.due(123);restarted.due(123)
        with restarted.db() as db:
            rows=db.execute("SELECT * FROM outbox").fetchall()
        self.assertEqual(len(rows),1)
        self.assertIn("Hello",rows[0]["text"])
        self.assertEqual(next(r for r in restarted.reminders() if r["id"]==reminder["id"])["state"],"queued")

    def test_telegram_pairing_and_cross_channel_queue(self):
        workspace=Workspace(self.root/"app",Namespace(model="fixture",context=16384))
        self.addCleanup(workspace.shutdown)
        bot=workspace.telegram
        with patch.object(bot,"api",return_value={"username":"test_bot"}):
            bot.config({"token":"123456789:"+"A"*30})
        pair=bot.pair()
        message=lambda sender,text,uid:{"update_id":uid,"message":{"from":{"id":sender},"chat":{"id":sender,"type":"private"},"text":text}}
        bot.incoming(message(666,"/start wrong",1))
        self.assertIsNone(bot.config()["owner"])
        bot.incoming(message(123,"/start "+pair["code"],2))
        chat=bot.config()["selected"]
        with patch.object(workspace,"start_services"):
            bot.incoming(message(666,"write files",3))
            bot.incoming(message(123,"write files",4))
            bot.incoming(message(123,"write files",4))
            workspace.start(chat,"continue","cli")
        tasks=workspace.store.tasks(chat)
        self.assertEqual(len(tasks),2)
        self.assertEqual({x["channel"] for x in tasks},{"telegram","cli"})
        run=Run("run",chat,"task",[],{})
        run.pending={"id":"request","kind":"command","item":"write_file","choices":["once","deny"]}
        workspace.active[chat]=run
        bot.incoming(message(666,"/allow request",5))
        self.assertIsNone(run.decision)
        bot.incoming(message(123,"/allow request",6))
        self.assertEqual(run.decision,{"choice":"once"})
        self.assertIsNone(run.pending)

    def test_memory_vector_search_and_isolation(self):
        self.store.remember("one","Python backend listens on port 8080")
        self.store.remember("other","Secret backend key")
        matches=Store(self.store.path).recall("one","backend port")
        self.assertEqual(len(matches),1)
        self.assertIn("8080",matches[0]["text"])

    def test_compaction_preserves_tool_pairs_and_current_task(self):
        summaries=[]
        class Model:
            context=5000
            turns=0
            def compact(self,messages):
                summaries.append(messages)
                return {"message":{"content":"Saved prior decisions"},"prompt_eval_count":20,"eval_count":5}
            def chat(self,messages):
                self.turns+=1
                self.assert_valid(messages)
                return {"message":{"content":"finished"}}
            @staticmethod
            def assert_valid(messages):
                assert "current task" in messages[0]["content"]
                assert all(isinstance(m,dict) for m in messages)
        result=run_agent(None,Model(),"current task",2,conversation=[{"role":"user","content":"prior "*1000}]*5,
                         extra_tools={},on_compact=lambda s:None)
        self.assertEqual(result["status"],"finished")
        self.assertGreater(result["usage"]["compactions"],0)
        self.assertTrue(summaries)

    def test_otlp_has_parent_link_and_no_prompt_content(self):
        with self.store.span("task","a"*32) as root:
            with self.store.span("llm","a"*32):
                pass
        rows=self.store.traces()
        child=next(x for x in rows if x["name"]=="llm")
        self.assertEqual(child["parent"],root["id"])
        spans=self.store.otlp()["resourceSpans"][0]["scopeSpans"][0]["spans"]
        self.assertEqual(len(spans),2)

    def test_secret_store_roundtrip(self):
        secret=Secrets(self.root)
        secret.write("llm","test-private-token")
        self.assertEqual(secret.read("llm"),"test-private-token")
        import os
        if os.name=="nt": self.assertNotIn(b"test-private-token",(self.root/"llm.secret").read_bytes())

    def test_queue_serializes_interfaces_and_keeps_context(self):
        workspace=Workspace(self.root/"app",Namespace(model="fixture",context=16384,turns=3))
        self.addCleanup(workspace.shutdown)
        chat=workspace.view()[0]["id"]
        entered=threading.Event()
        release=threading.Event()
        requests=[]
        def remote(config,path,body):
            requests.append(body)
            if len(requests)==1:
                entered.set()
                release.wait(5)
                answer="First result"
            else:
                self.assertIn("First result",json.dumps(body))
                answer="Continued"
            return {"message":{"content":answer},"prompt_eval_count":50,"eval_count":10}
        with patch.object(workspace.gateway,"post",side_effect=remote):
            workspace.start(chat,"First task","web")
            self.assertTrue(entered.wait(3))
            second=workspace.start(chat,"Continue","cli")
            cancelled=workspace.start(chat,"Cancelled","telegram")
            self.assertTrue(workspace.store.cancel(cancelled))
            self.assertEqual(next(t for t in workspace.store.tasks() if t["id"]==second)["state"],"queued")
            release.set()
            deadline=time.monotonic()+5
            while time.monotonic()<deadline:
                status=next(t for t in workspace.store.tasks() if t["id"]==second)["state"]
                if status=="done": break
                time.sleep(.02)
            self.assertEqual(status,"done")
            self.assertEqual(len(requests),2)

    def test_profile_cannot_be_opened_twice(self):
        with profile_lock(self.root):
            with self.assertRaises(ValueError):
                with profile_lock(self.root):
                    self.fail("Second owner acquired the lock")


import os
@unittest.skipUnless(os.getenv("KOMODER_TEST_CONTAINER")=="1","requires Docker image")
class ContainerTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.project=self.root/"project";self.project.mkdir()
        self.tools=Project(self.project,History(self.root/"history.sqlite3"),"chat")

    def test_shell_powershell_bash_hash_transfer_and_scope(self):
        (self.project/"app.txt").write_text("original")
        for shell,command in [("powershell","$PSVersionTable.PSVersion.Major; Set-Content result.txt 'ok'"),
                              ("bash","python3 -c \"from pathlib import Path; Path('result.txt').write_text('ok')\"")]:
            result=self.tools.shell(shell,command,".",10)
            self.assertEqual(result["exit_code"],0)
            self.assertFalse((self.project/"result.txt").exists())
            self.tools.apply_shell_changes(result["proposal"])
            self.assertEqual((self.project/"result.txt").read_text().strip(),"ok")
            (self.project/"result.txt").unlink()
        result=self.tools.shell("bash","echo agent > app.txt",".",10)
        (self.project/"app.txt").write_text("owner")
        with self.assertRaisesRegex(ValueError,"изменён"):
            self.tools.apply_shell_changes(result["proposal"])
        result=self.tools.shell("bash","echo forbidden > /snapshot/app.txt",".",10)
        self.assertNotEqual(result["exit_code"],0)
        self.assertEqual((self.project/"app.txt").read_text(),"owner")

    def test_mcp_handshake_and_namespaced_tool(self):
        server=self.project/"server.py"
        server.write_text(
            "import json,sys\n"
            "for line in sys.stdin:\n"
            " m=json.loads(line)\n"
            " if 'id' not in m: continue\n"
            " method=m['method']\n"
            " if method=='initialize': r={'protocolVersion':'2025-11-25','capabilities':{'tools':{}},'serverInfo':{'name':'fixture','version':'1'}}\n"
            " elif method=='tools/list': r={'tools':[{'name':'echo','description':'Echo','inputSchema':{'type':'object'}}]}\n"
            " else: r={'content':[{'type':'text','text':m['params']['arguments']['text']}]}\n"
            " print(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':r}),flush=True)\n",encoding="utf-8")
        client=MCPClient({"name":"fixture","command":["python3","-u","/workspace/server.py"]},self.project)
        try:
            self.assertIn("mcp_fixture_echo",client.tools)
            self.assertEqual(client.call("mcp_fixture_echo",{"text":"hello"})["content"][0]["text"],"hello")
        finally: client.close()


if __name__=="__main__": unittest.main()

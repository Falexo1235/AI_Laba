import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from argparse import Namespace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from core.gateway import Gateway
from core.local_secrets import Secrets
from core.managed_proxy import DEFAULT, IMAGE, LABEL, ManagedProxy, container_url, proxy_document, validate
from core.state import Store
from interfaces.webui import Workspace, handler_for


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_state(proxy, target, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snapshot = proxy.snapshot()
        if snapshot["state"] == target and (target == "running" or not snapshot["active"]):
            return snapshot
        if snapshot["state"] == "error" and target != "error":
            raise AssertionError(snapshot)
        time.sleep(.05)
    raise AssertionError(proxy.snapshot())


class ManagedProxyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = Store(self.root / "state.sqlite3")
        self.secrets = Secrets(self.root)
        self.proxy = ManagedProxy(self.store, self.secrets, self.root)
        self.addCleanup(self.proxy.close)

    def test_config_cannot_inject_commands_or_reuse_key_at_new_endpoint(self):
        for update in ({"model": "../x; echo"}, {"port": True}, {"autostart": "true"},
                       {"image": "other/image"}, {"api_base": "http://remote.test"},
                       {"api_base": "http://key@127.0.0.1:12"}, {"api_base": "http://127.0.0.1?key=x"}):
            with self.assertRaises((ValueError, TypeError)):
                self.proxy.configure(update)
        self.proxy.configure({"backend": "compatible", "api_base": "https://first.example/v1"}, "private")
        self.proxy.configure({"model": "other"})
        self.assertEqual(self.secrets.read("proxy_provider"), "private")
        self.proxy.configure({"api_base": "https://second.example/v1"})
        self.assertFalse(self.proxy.snapshot()["key_set"])
        self.assertNotIn("private", json.dumps(self.proxy.snapshot()))

    def test_generated_config_has_no_secret_and_routes_localhost_from_container(self):
        doc = proxy_document(DEFAULT)
        self.assertEqual(doc["model_list"][0]["litellm_params"]["api_base"], "http://host.docker.internal:11434")
        self.assertEqual(container_url("http://[::1]:11434"), "http://host.docker.internal:11434")
        self.assertIn("sha256:", IMAGE)
        cfg = DEFAULT | {"backend": "anthropic", "model": "claude-test", "api_base": ""}
        self.assertEqual(proxy_document(cfg)["model_list"][0]["litellm_params"]["api_key"], "os.environ/KOMODER_PROVIDER_KEY")

    def test_foreign_container_is_never_removed(self):
        response = subprocess.CompletedProcess([], 0, '"id" {"io.komoder.proxy-owner":"somebody-else"} true', "")
        with patch.object(self.proxy, "_docker", return_value=response) as docker:
            with self.assertRaisesRegex(ValueError, "другим"):
                self.proxy._remove_owned()
            self.assertEqual(docker.call_count, 1)

    def test_missing_docker_error_does_not_change_other_services(self):
        with patch("core.managed_proxy.subprocess.Popen", side_effect=FileNotFoundError):
            self.proxy.start()
            state = wait_state(self.proxy, "error")
        self.assertIn("Docker не найден", state["message"])
        self.assertFalse(state["active"])

    def test_cancel_during_image_download_and_cleanup(self):
        pulling = threading.Event()
        calls = []
        def docker(args, *a, **kwargs):
            calls.append(args)
            if args[0] == "info": return subprocess.CompletedProcess(args, 0, "linux", "")
            if args[0] == "inspect": return subprocess.CompletedProcess(args, 1, "", "No such container")
            if args[0] == "image": return subprocess.CompletedProcess(args, 1, "", "missing")
            if args[0] == "pull":
                pulling.set()
                self.proxy.cancel.wait(4)
                return subprocess.CompletedProcess(args, 0, "", "")
            raise AssertionError(args)
        with patch.object(self.proxy, "_docker", side_effect=docker):
            self.proxy.configure({"port": free_port()})
            self.proxy.start()
            self.assertTrue(pulling.wait(3))
            with self.assertRaisesRegex(ValueError, "Остановите"):
                self.proxy.configure({"model": "new"})
            self.proxy.stop()
            wait_state(self.proxy, "stopped")
        self.assertFalse(any(args[0] == "run" for args in calls))

    def test_gateway_uses_private_proxy_key_and_no_call_while_stopped(self):
        self.proxy.configure({"backend": "openai", "api_base": "", "model": "fixture"}, "provider-secret")
        self.secrets.write("proxy_master", "master-secret")
        gateway = Gateway(self.store, secrets_store=self.secrets, managed_proxy=self.proxy)
        gateway.config(self.proxy.connection(False))
        with patch("core.gateway.urlopen") as remote:
            with self.assertRaisesRegex(ValueError, "не готов"):
                gateway.complete([{"role": "user", "content": "Hi"}], [], "trace")
            remote.assert_not_called()
            self.proxy._set("running", "ready")
            remote.return_value.__enter__.return_value.read.return_value = json.dumps({
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2}}).encode()
            gateway.complete([{"role": "user", "content": "Hi"}], [], "trace")
            req = remote.call_args.args[0]
            self.assertEqual(req.get_header("Authorization"), "Bearer master-secret")
            self.assertNotIn("provider-secret", str(req.headers))

    def test_occupied_port_is_reported_without_starting_container(self):
        calls = []
        def docker(args, *a, **kwargs):
            calls.append(args)
            if args[0] == "info": return subprocess.CompletedProcess(args, 0, "linux", "")
            if args[0] == "inspect": return subprocess.CompletedProcess(args, 1, "", "No such container")
            raise AssertionError(args)
        with socket.socket() as listener, patch.object(self.proxy, "_docker", side_effect=docker):
            listener.bind(("127.0.0.1", 0)); listener.listen()
            self.proxy.configure({"port": listener.getsockname()[1]})
            self.proxy.start()
            state = wait_state(self.proxy, "error")
            self.assertIn("Порт LiteLLM занят", state["message"])
        self.assertFalse(any(args[0] == "run" for args in calls))

    def test_queue_waits_for_proxy_startup(self):
        workspace = Workspace(self.root / "queue", Namespace(model="fixture", context=16384, turns=2))
        self.addCleanup(workspace.shutdown)
        workspace.proxy_action({"action": "save"})
        response = {"choices": [{"message": {"role": "assistant", "content": "ready"}}],
                    "usage": {"prompt_tokens": 30, "completion_tokens": 2}}
        with patch.object(workspace.proxy, "start", side_effect=lambda: workspace.proxy._set("pulling", "loading")), \
             patch.object(workspace.gateway, "post", return_value=response):
            chat = workspace.view()[0]["id"]
            task = workspace.start(chat, "hello")
            time.sleep(.15)
            self.assertEqual(next(row for row in workspace.store.tasks() if row["id"] == task)["state"], "queued")
            workspace.proxy._set("running", "ready")
            with workspace.condition:
                workspace.condition.notify_all()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                state = next(row for row in workspace.store.tasks() if row["id"] == task)["state"]
                if state in {"done", "error"}: break
                time.sleep(.05)
            self.assertEqual(state, "done")

    def test_owner_api_requires_session_and_rejects_changes_during_task(self):
        workspace = Workspace(self.root / "ui", Namespace(model="fixture", context=16384))
        self.addCleanup(workspace.shutdown)
        server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        host = f"127.0.0.1:{server.server_port}"
        server.RequestHandlerClass = handler_for(workspace, host, "session")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        body = json.dumps({"action": "save", "config": {"port": 4055}}).encode()
        request = Request("http://" + host + "/api/proxy", body, {"Content-Type": "application/json"})
        with self.assertRaises(HTTPError) as denied:
            urlopen(request)
        self.assertEqual(denied.exception.code, 403)
        request.add_header("Origin", "http://" + host)
        request.add_header("X-Session-Token", "session")
        with urlopen(request) as response:
            self.assertEqual(json.load(response)["config"]["port"], 4055)
        self.assertEqual(workspace.gateway.config()["provider"], "managed_litellm")
        workspace.active["test"] = object()
        with self.assertRaisesRegex(ValueError, "после завершения"):
            workspace.proxy_action({"action": "stop"})
        workspace.active.clear()


@unittest.skipUnless(os.getenv("KOMODER_TEST_PROXY") == "1", "requires official LiteLLM Docker image")
class RealProxyTests(unittest.TestCase):
    def test_real_proxy_routing_auth_restart_and_cleanup(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            seen = []
            class Model(BaseHTTPRequestHandler):
                def do_POST(self):
                    data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    seen.append((self.path, self.headers.get("Authorization"), data))
                    payload = {"id": "fixture-response", "object": "chat.completion", "created": int(time.time()),
                               "model": "fixture", "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                                   "role": "assistant", "content": None, "tool_calls": [{"id": "call-fixture", "type": "function",
                                   "function": {"name": "read_file", "arguments": '{"path":"README.md"}'}}]}}],
                               "usage": {"prompt_tokens": 8, "completion_tokens": 5, "total_tokens": 13}}
                    if self.path == "/api/chat":
                        payload = {"model": "qwen3.5:4b", "created_at": "2026-12-04T00:00:00Z", "done": True,
                                   "done_reason": "stop", "prompt_eval_count": 11, "eval_count": 6,
                                   "message": {"role": "assistant", "content": "", "tool_calls": [
                                       {"function": {"name": "read_file", "arguments": {"path": "README.md"}}}]}}
                    encoded = json.dumps(payload).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(encoded)))
                    self.end_headers(); self.wfile.write(encoded)
                def log_message(self, *args): pass
            # Docker Desktop's host bridge can reach this temporary test fixture.
            server = ThreadingHTTPServer(("0.0.0.0", 0), Model)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            workspace = Workspace(root, Namespace(model="fixture", context=16384, turns=3))
            try:
                workspace.proxy_action({"action": "start", "key": "fixture-provider-key", "config": {
                    "backend": "compatible", "api_base": f"http://127.0.0.1:{server.server_port}/v1",
                    "model": "fixture", "port": free_port(), "autostart": True}})
                wait_state(workspace.proxy, "running", 200)
                self.assertFalse(seen, "Readiness checks must not invoke a model")
                url = workspace.proxy.snapshot()["url"] + "/models"
                with self.assertRaises(HTTPError) as denied:
                    urlopen(url)
                self.assertEqual(denied.exception.code, 401)
                tools = [{"type": "function", "function": {"name": "read_file", "description": "Read", "parameters": {
                    "type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}}]
                answer = workspace.gateway.complete([{"role": "user", "content": "read"}], tools, "real-proxy")
                self.assertEqual(answer["message"]["tool_calls"][0]["function"]["arguments"], {"path": "README.md"})
                self.assertEqual(seen[-1][1], "Bearer fixture-provider-key")
                self.assertEqual(seen[-1][2]["model"], "fixture")
                self.assertEqual(workspace.gateway.stats()["today"]["output"], 5)
                config = (root / "litellm" / "config.yaml").read_text()
                self.assertNotIn("fixture-provider-key", config)
                self.assertNotIn(workspace.secrets.read("proxy_master"), config)
                workspace.shutdown()
                wait_state(workspace.proxy, "stopped")
                # The same profile starts its managed route on the next launch.
                workspace = Workspace(root, Namespace(model="fixture", context=16384, turns=3))
                workspace.start_services()
                wait_state(workspace.proxy, "running", 200)
                self.assertEqual(len(seen), 1)
                workspace.proxy_action({"action": "stop"})
                wait_state(workspace.proxy, "stopped")
                self.assertIsNone(workspace.proxy._owned(cleanup=True))
                # Exercise the actual Ollama adapter, including native tools and context options.
                workspace.proxy_action({"action": "start", "config": {"backend": "ollama", "model": "qwen3.5:4b",
                    "api_base": f"http://127.0.0.1:{server.server_port}", "autostart": False}})
                wait_state(workspace.proxy, "running", 200)
                answer = workspace.gateway.complete([{"role": "user", "content": "read"}], tools, "real-ollama-route")
                self.assertEqual(answer["message"]["tool_calls"][0]["function"]["arguments"], {"path": "README.md"})
                request = next(item[2] for item in seen if item[0] == "/api/chat")
                self.assertEqual(request["options"]["num_ctx"], 16384)
                self.assertFalse(request["think"])
                self.assertEqual(request["tools"][0]["function"]["name"], "read_file")
                self.assertFalse(workspace.proxy.snapshot()["key_set"])
            finally:
                workspace.shutdown()
                server.shutdown(); server.server_close()


if __name__ == "__main__":
    unittest.main()

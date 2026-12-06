from argparse import Namespace
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from tools.history import ABSENT, FILE_LIMIT, History, TrackedSources, inspect
from interfaces.webui import Run, Workspace


class HistoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.ui = Workspace(self.root / "data", Namespace(model="test"))
        self.chat = self.ui.new_chat()
        self.ui.configure(self.chat, {"kind":"folder", "item":"workspace", "path":str(self.project)})
        self.history = self.ui.history
        self.src = TrackedSources(self.project, self.root, self.history, self.chat)
        self.file = self.project / "File.cs"

    def version(self):
        return self.ui.versions(self.chat)[0]["id"]

    def preview(self, item, **extra):
        return self.ui.history_action(self.chat, {"version":item, **extra}, False)

    def apply(self, item, view, mode, **extra):
        return self.ui.history_action(self.chat, {"version":item, "current":view["current"], "mode":mode, **extra}, True)

    def test_creation_restore_and_redo_durable(self):
        self.src.write_source("File.cs", "new")
        item = self.version()
        self.ui.history = History(self.history.path)
        view = self.preview(item)
        self.assertFalse(view["changed"])
        self.assertTrue(view["remove"])
        self.apply(item, view, "restore")
        self.assertFalse(self.file.exists())
        undo = self.version()
        self.apply(undo, self.preview(undo), "restore")
        self.assertEqual(self.file.read_bytes(), b"new")

    def test_force_can_itself_be_undone_and_stale_review_is_refused(self):
        self.file.write_bytes(b"old")
        self.src.patch_source("File.cs", "old", "agent")
        self.file.write_bytes(b"user")
        item = self.version()
        view = self.preview(item)
        self.assertTrue(view["changed"])
        with self.assertRaises(ValueError):
            self.apply(item, view, "restore")
        self.file.write_bytes(b"user again")
        with self.assertRaisesRegex(ValueError,"снова"):
            self.apply(item, view, "force")
        self.assertEqual(self.file.read_bytes(), b"user again")
        self.apply(item, self.preview(item), "force")
        self.assertEqual(self.file.read_bytes(), b"old")
        undo = self.version()
        self.apply(undo, self.preview(undo), "restore")
        self.assertEqual(self.file.read_bytes(), b"user again")

    def test_recover_interrupted_write_before_and_after_replace(self):
        self.file.write_bytes(b"before")
        prepared = self.root / "planned"
        prepared.write_bytes(b"after")
        for applied in (False, True):
            self.history.record(self.chat, self.project, "File.cs", "test", inspect(self.file), inspect(prepared))
            if applied:
                prepared.replace(self.file)
            restarted = History(self.history.path)
            entries = restarted.entries(self.chat,self.project)
            self.assertEqual(len(entries), int(applied))
            if applied:
                self.apply(entries[0]["id"], self.preview(entries[0]["id"]), "restore")
                self.assertEqual(self.file.read_bytes(), b"before")

    def test_merge_transfers_independent_edit_and_preserves_crlf(self):
        old = b"v1\r\none\r\ntwo\r\nthree\r\nend\r\n"
        self.file.write_bytes(old)
        self.src.patch_source("File.cs", "v1", "v2")
        self.file.write_bytes(self.file.read_bytes().replace(b"end", b"manual"))
        item = self.version()
        view = self.preview(item, compare=True)
        self.assertFalse(view["conflict"])
        self.apply(item, view, "merge", content=view["merged"])
        self.assertEqual(self.file.read_bytes(), old.replace(b"end", b"manual"))

    def test_conflicting_merge_needs_owner_edit(self):
        self.file.write_bytes(b"old\n")
        self.src.patch_source("File.cs", "old", "agent")
        self.file.write_bytes(b"owner\n")
        item = self.version()
        view = self.preview(item, compare=True)
        self.assertTrue(view["conflict"])
        with self.assertRaisesRegex(ValueError, "конфликт"):
            self.apply(item, view, "merge", content=view["merged"])
        self.assertEqual(self.file.read_bytes(), b"owner\n")
        self.apply(item, view, "merge", content="resolved\n")
        self.assertEqual(self.file.read_bytes(), b"resolved\n")

    def test_binary_and_oversize_limits(self):
        asset = self.root / "tex.png"
        dest = self.project / "ModAssets" / "tex.png"
        asset.write_bytes(b"z" * (FILE_LIMIT + 1))
        self.src.attach_asset("tex.png")
        item = self.version()
        self.assertTrue(self.ui.versions(self.chat)[0]["skipped"])
        dest.write_bytes(b"manual")
        self.assertIn("merge_note", self.preview(item, compare=True))
        dest.write_bytes(asset.read_bytes())
        asset.write_bytes(b"small")
        self.src.attach_asset("tex.png")
        entry = self.ui.versions(self.chat)[0]
        self.assertFalse(entry["available"])
        with self.history.connect() as db:
            self.assertEqual(db.execute("SELECT max(length(old_data)),max(length(new_data)) FROM versions").fetchone()[1], 5)
        with self.assertRaisesRegex(ValueError, "лимит"):
            self.preview(entry["id"])

    def test_quota_is_global_across_chats_and_caps_metadata(self):
        with patch("tools.history.STORE_LIMIT",10), patch("tools.history.ENTRY_LIMIT",2):
            self.src.write_source("File.cs","aaaa")
            self.src.write_source("File.cs","bbbb")
            other = TrackedSources(self.project, self.root, self.history,"other")
            other.write_source("Demo.cs","cccc")
            self.assertEqual(self.ui.versions(self.chat),[])
            other.write_source("D.cs","a")
            other.write_source("E.cs","a")
            self.assertEqual(len(self.history.entries("other", self.project)),2)

    def test_revoke_scope_other_chat_and_missing_file(self):
        self.file.write_bytes(b"old")
        self.src.write_source("File.cs","new")
        item = self.version()
        self.file.unlink()
        view = self.preview(item)
        self.assertTrue(view["changed"])
        self.assertEqual(view["current"], ABSENT)
        self.assertEqual(self.ui.versions(self.ui.new_chat()), [])
        self.ui.configure(self.chat, {"kind":"folder","item":"workspace","path":None})
        with self.assertRaises(ValueError):
            self.apply(item,view,"force")

    def test_agent_cannot_confirm_its_own_restore(self):
        self.src.write_source("File.cs","new")
        run = Run("id",self.chat,"task",[],{},workspace=self.project)
        self.ui.active[self.chat] = run
        replies = []
        item = self.version()
        with self.ui.condition:
            thread = threading.Thread(target=lambda: replies.append(self.ui.version_tool(run,"restore_version",{"version":item})))
            thread.start()
        import time
        for _ in range(150):
            if run.pending:
                break
            time.sleep(.01)
        request = run.pending["id"]
        try:
            with self.assertRaises(ValueError):
                self.ui.decide(self.chat, {"request":request, "choice":"restored"})
            with self.assertRaises(ValueError):
                self.preview(item)
            self.assertTrue(self.preview(item, request=request)["remove"])
            self.ui.decide(self.chat, {"request":request, "choice":"deny"})
        finally:
            self.ui.shutdown()
            thread.join(2)
        self.assertEqual(replies,[{"restored":False}])
        self.assertEqual(self.file.read_bytes(), b"new")


if __name__ == "__main__":
    unittest.main()

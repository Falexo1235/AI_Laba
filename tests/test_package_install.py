import hashlib
from argparse import Namespace
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

from tools import mod_install
from tools.file_research import MiB, binary_window, sample
from tools.history import ABSENT
from tools.project_tools import Project
from interfaces.webui import Workspace


class PackageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.game = self.root / "Game"
        (self.game / "Game_Data" / "Managed").mkdir(parents=True)
        core = self.game / "BepInEx" / "core"
        core.mkdir(parents=True)
        for name in ("BepInEx.dll", "0Harmony.dll"):
            (core / name).touch()
        self.workspace = Workspace(self.root / "profile", Namespace(model="fixture", context=16384))
        self.addCleanup(self.workspace.shutdown)
        self.chat = self.workspace.new_chat()
        self.workspace.configure(self.chat, {"kind": "folder", "item": "game", "path": str(self.game)})

    def artifact(self, entries, main):
        temporary = BytesIO()
        with ZipFile(temporary, "w") as archive:
            for name, value in entries.items():
                archive.writestr(name, value)
        build = {"game": str(self.game), "packaged": True, "sha256": hashlib.sha256(entries[main]).hexdigest(),
                 "install_path": main, "opened": {"format": "zip", "folder": str(self.root / "Downloads")}}
        target = self.workspace.artifacts / "build.zip"
        target.write_bytes(temporary.getvalue())
        self.workspace.chats[self.chat]["messages"].append({"artifact": target.name, "artifact_path": str(target), "install_build": build})
        return {"artifact": target.name}

    def test_multi_file_install_preserves_config_and_rolls_back_as_one_operation(self):
        main = "BepInEx/plugins/Fixture/Core.dll"
        resource = "BepInEx/plugins/Fixture/Textures.bundle"
        config = "BepInEx/plugins/Fixture/options.json"
        outside = "BepInEx/config/options.ini"
        download = self.artifact({main: b"new", resource: b"new texture", config: b"{}", outside: b"skip"}, main)
        (self.game / main).parent.mkdir(parents=True)
        (self.game / main).write_bytes(b"old")
        (self.game / config).write_bytes(b'{"local":true}')
        plan = self.workspace.install_action(self.chat, download | {"action": "preview"})
        self.assertEqual(plan["changes"], 2)
        self.assertEqual(plan["preserved"], [config])
        self.assertEqual(plan["skipped"], [outside])
        result = self.workspace.install_action(self.chat, download | {"action": "install", "token": plan["token"]})
        self.assertTrue(result["installed"])
        self.assertEqual((self.game / main).read_bytes(), b"new")
        self.assertEqual((self.game / resource).read_bytes(), b"new texture")
        self.assertEqual((self.game / config).read_bytes(), b'{"local":true}')
        self.assertFalse((self.game / outside).exists())
        groups = self.workspace.installed_versions(self.chat)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["count"], 2)
        rollback = {"action": "rollback-preview", "version": result["version"]}
        before = self.workspace.install_action(self.chat, rollback)
        (self.game / resource).write_bytes(b"owner edition")
        with self.assertRaisesRegex(ValueError, "изменился"):
            self.workspace.install_action(self.chat, rollback | {"action": "rollback", "mode": "restore",
                "currents": {str(entry["version"]): entry["current"] for entry in before["files"]}})
        self.assertEqual((self.game / main).read_bytes(), b"new")
        after = self.workspace.install_action(self.chat, rollback)
        self.assertTrue(after["changed"])
        self.workspace.install_action(self.chat, rollback | {"action": "rollback", "mode": "force",
            "currents": {str(entry["version"]): entry["current"] for entry in after["files"]}})
        self.assertEqual((self.game / main).read_bytes(), b"old")
        self.assertFalse((self.game / resource).exists())

    def test_flat_zip_does_not_install_outside_plugin_tree(self):
        main = "Demo/Fixture.dll"
        raw = BytesIO()
        with ZipFile(raw, "w") as archive:
            archive.writestr(main, b"binary")
            archive.writestr("Demo/textures/logo.png", b"image")
            archive.writestr("Other/other.dll", b"other")
        build = {"install_path": main, "sha256": hashlib.sha256(b"binary").hexdigest(), "packaged": True,
                 "opened": {"format": "zip"}}
        selected, files, skipped = mod_install.package_files(raw.getvalue(), build, external=True)
        self.assertEqual(selected, main)
        self.assertEqual(set(files), {main, "Demo/textures/logo.png"})
        self.assertEqual(skipped, ["Other/other.dll"])

    def test_external_history_uses_current_grants(self):
        external = self.root / "Elsewhere"
        external.mkdir()
        file = external / "options.txt"
        project = Project(external, self.workspace.history, self.chat)
        project.write(file, b"old", ABSENT)
        project.write_file("options.txt", "new")
        self.assertEqual(self.workspace.versions(self.chat), [])
        grant = {"kind": "grant", "path": str(external), "scope": "session"}
        self.workspace.configure(self.chat, grant | {"mode": "read"})
        version = self.workspace.versions(self.chat)[0]["id"]
        preview = self.workspace.history_action(self.chat, {"version": version}, False)
        self.assertEqual(preview["absolute_path"], str(file))
        restore = {"version": version, "mode": "restore", "current": preview["current"]}
        with self.assertRaisesRegex(ValueError, "право записи"):
            self.workspace.history_action(self.chat, restore, True)
        self.workspace.configure(self.chat, grant | {"mode": "write"})
        self.workspace.history_action(self.chat, restore, True)
        self.assertEqual(file.read_bytes(), b"old")

    def test_large_asset_search_crosses_blocks_and_resumes(self):
        path = self.root / "level.assets"
        locations = (7 * MiB - 2, 32 * MiB - 3, 35 * MiB + 2)
        patterns = [b"BEACON_West", "BEACON_West".encode("utf-16-le"), b"BEACON_West"]
        with path.open("wb") as stream:
            for position, content in zip(locations, patterns):
                stream.seek(position)
                stream.write(content)
        first = binary_window(self.root, path.name, "beacon_west", 0)
        self.assertEqual([entry["offset"] for entry in first["matches"]], list(locations[:2]))
        self.assertEqual(first["next_offset"], 32 * MiB)
        second = binary_window(self.root, path.name, "BEACON_West", first["next_offset"])
        self.assertEqual(second["matches"][0]["offset"], locations[-1])
        self.assertIsNone(second["next_offset"])
        self.assertEqual(sample(self.root, path.name, locations[1], len(patterns[1])), patterns[1])


if __name__ == "__main__":
    unittest.main()

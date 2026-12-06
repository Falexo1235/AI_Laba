"""Opt-in integration tests with the real offline Git container and a disposable repository."""
from pathlib import Path
import os
import subprocess
import tempfile
import unittest

from tools.git_tools import invoke, select_paths


class PathTests(unittest.TestCase):
    def test_explicit_files_only(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for path in ["../outside", "src", ".git/config", ":(glob)*", "x:y", "x\\y", "con.txt"]:
                (root / "src").mkdir(exist_ok=True)
                with self.subTest(path=path), self.assertRaises(ValueError):
                    select_paths(root,[path],required=True)


@unittest.skipUnless(os.getenv("MODASSISTANT_TEST_GIT") == "1", "requires local Docker image and Git")
class RealGitTests(unittest.TestCase):
    def run_git(self, *args):
        return subprocess.check_output(["git","-C",str(self.root),*args]).decode().strip()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        invoke(self.root, "init")

    def commit(self, paths, message):
        preview = invoke(self.root,"preview",paths,message)
        return invoke(self.root,"commit",paths,message,preview["token"])["commit"]

    def test_first_commit_staged_isolation_stale_approval_and_deletion(self):
        target = self.root / "Demo.cs"
        other = self.root / "Other.cs"
        target.write_bytes(b"first\n")
        other.write_bytes(b"owner\n")
        self.run_git("add","--","Other.cs")
        self.assertIn("Other.cs",invoke(self.root,"status")["status"])
        oid = self.commit(["Demo.cs"],"First")
        self.assertEqual(self.run_git("rev-parse","HEAD"),oid)
        self.assertEqual(self.run_git("ls-tree","--name-only","HEAD"),"Demo.cs")
        self.assertEqual(self.run_git("diff","--cached","--name-only"),"Other.cs")
        target.write_bytes(b"second\n")
        self.assertIn("+second",invoke(self.root,"diff",["Demo.cs"])["working"])
        preview = invoke(self.root,"preview",["Demo.cs"],"Second")
        target.write_bytes(b"third\n")
        with self.assertRaisesRegex(ValueError,"после просмотра"):
            invoke(self.root,"commit",["Demo.cs"],"Second",preview["token"])
        self.assertEqual(self.run_git("rev-parse","HEAD"),oid)
        self.assertEqual(self.run_git("diff","--cached","--name-only"),"Other.cs")
        with self.assertRaisesRegex(ValueError,"staged"):
            invoke(self.root,"preview",["Other.cs"],"Rejected")
        target.unlink()
        self.commit(["Demo.cs"],"Remove demo")
        self.assertEqual(self.run_git("ls-tree","--name-only","HEAD"),"")
        self.assertEqual(self.run_git("diff","--cached","--name-only"),"Other.cs")
        self.assertFalse((self.root/".git"/"index.lock").exists())


if __name__ == "__main__":
    unittest.main()

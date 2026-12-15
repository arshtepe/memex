"""tools/backup.py and tools/install_backup.py: naming, retention and .env handling. The live round trip (snapshot,
delete the collection, restore, compare) was run by hand on 2026-10-13 against a throwaway collection."""
import importlib.util
import os
import tempfile
import time
import unittest
from unittest import mock

TOOLS = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "tools")


def load(name):
    spec = importlib.util.spec_from_file_location(name + "_under_test", os.path.join(TOOLS, name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Names(unittest.TestCase):
    def test_host_names_with_dashes_parse(self):
        b = load("backup")
        m = b.NAME.match("memex-lessons-20261013-210000-WORKPC-7E6E.snapshot.gz")
        self.assertEqual((m.group("collection"), m.group("host")), ("lessons", "WORKPC-7E6E"))


class Prune(unittest.TestCase):
    def test_old_backups_go_but_the_newest_of_each_collection_stays(self):
        b = load("backup")
        with tempfile.TemporaryDirectory() as d:
            now = time.time()
            def make(name, days_old):
                p = os.path.join(d, name)
                open(p, "w").close()
                os.utime(p, (now - days_old * 86400,) * 2)
                return p
            old = make("memex-lessons-20260901-030000-mac.snapshot.gz", 40)
            recent = make("memex-lessons-20261012-030000-mac.snapshot.gz", 1)
            only = make("memex-other-20260901-030000-mac.snapshot.gz", 40)   # the only backup of its collection
            gone = b.prune(d, 14, now)
            self.assertEqual(gone, [old])
            self.assertTrue(os.path.exists(recent) and os.path.exists(only))


class Env(unittest.TestCase):
    def test_set_env_keeps_other_lines(self):
        ib = load("install_backup")
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, ".env"), "w") as fh:
                fh.write("QDRANT_API_KEY=secret\nLESSONS_BACKUP=off\n")
            with mock.patch.object(ib, "ROOT", d):
                ib.set_env({"LESSONS_BACKUP": "on", "LESSONS_BACKUP_DIR": "~/b"})
            self.assertEqual(open(os.path.join(d, ".env")).read(),
                             "QDRANT_API_KEY=secret\nLESSONS_BACKUP=on\nLESSONS_BACKUP_DIR=~/b\n")


    def test_set_env_refuses_line_breaks_and_writes_owner_only(self):
        ib = load("install_backup")
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(ib, "ROOT", d):
                for bad in ({"LESSONS_BACKUP_DIR": "~/b\nQDRANT_API_KEY=x"}, {"LESSONS_BACKUP_DIR": "~/b\r"}):
                    with self.assertRaises(ValueError):
                        ib.set_env(bad)
                self.assertFalse(os.path.exists(os.path.join(d, ".env")), "nothing written for a refused value")
                ib.set_env({"LESSONS_BACKUP": "on"})
            if os.name != "nt":
                self.assertEqual(os.stat(os.path.join(d, ".env")).st_mode & 0o777, 0o600)


class BackUp(unittest.TestCase):
    def test_names_are_quoted_and_the_file_is_owner_only_while_written(self):
        import contextlib
        import io
        import json
        b = load("backup")
        paths, modes = [], []

        def request(method, path, body=None, headers=None, timeout=600):
            paths.append((method, path))
            if method == "POST":
                return contextlib.closing(io.BytesIO(json.dumps({"result": {"name": "snap/../x?y"}}).encode()))
            if method == "GET":
                parts = [f for f in os.listdir(d) if f.endswith(".part")]
                modes.extend(os.stat(os.path.join(d, f)).st_mode & 0o777 for f in parts)
                return contextlib.closing(io.BytesIO(b"data"))
            return io.BytesIO(b"")
        with tempfile.TemporaryDirectory() as d, mock.patch.object(b, "request", request):
            out = b.back_up("a b", d)
            self.assertTrue(os.path.exists(out))
            if os.name != "nt":
                self.assertEqual(modes, [0o600])
                self.assertEqual(os.stat(out).st_mode & 0o777, 0o600)
        self.assertEqual(paths, [("POST", "/collections/a%20b/snapshots?wait=true"),
                                 ("GET", "/collections/a%20b/snapshots/snap%2F..%2Fx%3Fy"),
                                 ("DELETE", "/collections/a%20b/snapshots/snap%2F..%2Fx%3Fy")])

    def test_the_backup_folder_is_owner_only(self):
        b = load("backup")
        with tempfile.TemporaryDirectory() as d:
            folder = os.path.join(d, "backups")
            os.makedirs(folder, mode=0o755)
            os.chmod(folder, 0o755)
            with mock.patch.object(b, "backup_dir", lambda: folder), mock.patch.object(b, "collections", lambda: []), \
                    mock.patch.object(b, "log", lambda m: None):
                b.run()
            if os.name != "nt":
                self.assertEqual(os.stat(folder).st_mode & 0o777, 0o700)


if __name__ == "__main__":
    unittest.main()

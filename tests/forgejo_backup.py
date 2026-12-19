"""The Forgejo backup: the receiver's forced command, its retention, the freshness check and its
alerts, the restore test's checks, and (where age, zstd and sqlite3 are installed) the whole
backup, push, check and restore path against fixtures."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import datetime as dt
import hashlib
import importlib.util
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from tauceti_queue import forgejo_backup as check  # noqa: E402


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


receive = load("forgejo_backup_receive", REPO / "services/forgejo-backup/receive.py")
restore = load("forgejo_backup_restore_test", REPO / "services/forgejo-backup/restore_test.py")

B64 = "A" * 43


def age_bytes(payload=b"\x00" * 64, stanzas=None):
    stanzas = stanzas if stanzas is not None else [f"-> X25519 {B64}\n{'B' * 43}\n"]
    return b"age-encryption.org/v1\n" + "".join(stanzas).encode() + f"--- {B64}\n".encode() + payload


def name_at(when):
    return f"forgejo-{when.strftime('%Y%m%dT%H%M%SZ')}.tar.zst.age"


def store(root, name, data, digest=None, size=None):
    return receive.store(
        io.BytesIO(data), name, len(data) if size is None else size, digest or hashlib.sha256(data).hexdigest(), root
    )


class AgeHeader(unittest.TestCase):
    CASES = {
        "ok": age_bytes(),
        "two stanzas": age_bytes(stanzas=[f"-> X25519 {B64}\n{'B' * 64}\n\n", f"-> scrypt salt 18\n{'C' * 10}\n"]),
        "no magic": b"hello\n" + age_bytes()[22:],
        "no x25519": age_bytes(stanzas=[f"-> scrypt salt 18\n{'C' * 10}\n"]),
        "bad mac": age_bytes().replace(f"--- {B64}".encode(), b"--- short"),
        "no payload": age_bytes(payload=b"x"),
        "truncated": age_bytes()[:40],
        "bad body": age_bytes(stanzas=[f"-> X25519 {B64}\n!!!\n"]),
        "bad stanza": age_bytes(stanzas=[f"-> X25519 short\n{'B' * 43}\n"]),
    }

    def test_rules(self):
        for label, data in self.CASES.items():
            with self.subTest(label):
                problem = receive.check_age_header(data, len(data))
                self.assertEqual(problem is None, label in ("ok", "two stanzas"), problem)

    def test_receiver_and_check_agree(self):
        for label, data in self.CASES.items():
            with self.subTest(label):
                self.assertEqual(receive.check_age_header(data, len(data)), check.check_age_header(data, len(data)))

    @unittest.skipUnless(shutil.which("age") and shutil.which("age-keygen"), "age is not installed")
    def test_real_age_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp, "key")
            subprocess.run(["age-keygen", "-o", key], check=True, capture_output=True)
            public = subprocess.run(
                ["age-keygen", "-y", key], check=True, capture_output=True, text=True
            ).stdout.strip()
            data = subprocess.run(["age", "-r", public], input=b"x" * 1000, check=True, capture_output=True).stdout
            self.assertIsNone(receive.check_age_header(data, len(data)))


class Receive(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.now = dt.datetime(2026, 12, 18, 16, 40, tzinfo=dt.UTC)

    def test_parse(self):
        digest = "0" * 64
        now = self.now.timestamp()
        self.assertEqual(receive.parse(f"store {name_at(self.now)} 10 {digest}", now), (name_at(self.now), 10, digest))
        for command in (
            "",
            "ls",
            f"store ../x 10 {digest}",
            f"store forgejo-x.tar.zst.age 10 {digest}",
            f"store {name_at(self.now)} 0 {digest}",
            f"store {name_at(self.now)} -1 {digest}",
            f"store {name_at(self.now)} 10 xyz",
            f"store {name_at(self.now)} 10 {digest} extra",
            f"store {name_at(self.now + dt.timedelta(hours=1))} 10 {digest}",
            f"store {name_at(self.now - dt.timedelta(days=2))} 10 {digest}",
            f"store forgejo-29991231T000000Z.tar.zst.age 10 {digest}",
        ):
            with self.subTest(command), self.assertRaises(ValueError):
                receive.parse(command, now)

    def test_store_and_retry(self):
        data = age_bytes()
        name = name_at(self.now)
        result = store(self.root, name, data)
        self.assertEqual((result["stored"], result["existing"]), (name, False))
        self.assertEqual((self.root / "archive" / name).read_bytes(), data)
        self.assertEqual((self.root / "archive" / name).stat().st_mode & 0o777, 0o600)
        self.assertTrue(store(self.root, name, data)["existing"])
        self.assertEqual([p.name for p in (self.root / "archive").iterdir()], [name])
        with self.assertRaisesRegex(ValueError, "other content"):
            store(self.root, name, age_bytes(payload=b"\x01" * 64))

    def test_refusals_leave_nothing(self):
        data = age_bytes()
        name = name_at(self.now)
        for label, kwargs, pattern in (
            ("short", {"size": len(data) + 5}, "announced"),
            ("long", {"size": len(data) - 5}, "more than"),
            ("digest", {"digest": "0" * 64}, "SHA-256"),
        ):
            with self.subTest(label), self.assertRaisesRegex(ValueError, pattern):
                store(self.root, name, data, **kwargs)
        with self.assertRaisesRegex(ValueError, "not an age"):
            store(self.root, name, b"plain text, not encrypted" * 10)
        self.assertEqual(list((self.root / "archive").iterdir()), [])

    def test_retention(self):
        start = dt.datetime(2026, 6, 1, 16, 40, tzinfo=dt.UTC)
        stamps = [start + dt.timedelta(days=d, hours=h) for d in range(120) for h in (0, 3)]
        names = [name_at(t) for t in stamps]
        keep = receive.keep_set(names)
        # The newest of each of the 14 most recent days ...
        days = sorted({t.date() for t in stamps})[-14:]
        daily = {name_at(max(t for t in stamps if t.date() == d)) for d in days}
        # ... and of each of the 8 most recent ISO weeks.
        weeks = sorted({t.isocalendar()[:2] for t in stamps})[-8:]
        weekly = {name_at(max(t for t in stamps if t.isocalendar()[:2] == w)) for w in weeks}
        self.assertEqual(keep, daily | weekly)
        self.assertIn(name_at(stamps[-1]), keep)
        # Pruning happens on store, and never removes what it just stored.
        archive = self.root / "archive"
        archive.mkdir()
        for name in names[:-1]:
            (archive / name).write_bytes(age_bytes())
        store(self.root, names[-1], age_bytes())
        self.assertEqual({p.name for p in archive.iterdir()}, keep)


class Check(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        (self.root / "archive").mkdir()
        self.now = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.UTC).timestamp()
        self.sent = []
        self.fail_delivery = False

    def add(self, hours_ago, size=4 * 1024 * 1024):
        when = dt.datetime.fromtimestamp(self.now - hours_ago * 3600, dt.UTC)
        data = age_bytes(payload=b"\x00" * size)
        (self.root / "archive" / name_at(when)).write_bytes(data)

    def restore_result(self, ok=True, days_ago=1, error=None):
        tested = dt.datetime.fromtimestamp(self.now - days_ago * 86400, dt.UTC).isoformat()
        (self.root / "restore-test.json").write_text(json.dumps({"tested_at": tested, "ok": ok, "error": error}))

    def notifier(self):
        test = self

        class Notifier:
            def send(self, marker, content, *, reconcile):
                if test.fail_delivery:
                    raise OSError("zulip down")
                test.sent.append((marker, content))
                return "zulip 1"

        return Notifier()

    def run_check(self, *extra, hours_later=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = check.main(
                ["check", "--root", str(self.root), *extra],
                clock=lambda: self.now + hours_later * 3600,
                notifier_factory=self.notifier,
            )
        return code, out.getvalue()

    def status(self):
        return json.loads((self.root / "status.json").read_text())

    def test_healthy(self):
        self.add(30)
        self.add(6)
        self.restore_result()
        self.assertEqual(self.run_check()[0], 0)
        status = self.status()
        self.assertTrue(status["ok"])
        self.assertEqual(status["copies"], 2)
        self.assertAlmostEqual(status["newest"]["age_hours"], 6, places=2)
        self.assertEqual(self.sent, [])

    def test_stale_alerts_once_then_reminds_then_recovers(self):
        self.add(40)
        self.restore_result()
        self.assertEqual(self.run_check()[0], 1)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("40.0 h old (limit 36 h)", self.sent[0][1])
        self.assertIn(self.sent[0][0], self.sent[0][1])
        self.run_check(hours_later=1)
        self.assertEqual(len(self.sent), 1)
        self.run_check(hours_later=25)
        self.assertEqual(len(self.sent), 2)
        self.assertIn("still needs attention", self.sent[1][1])
        self.assertNotEqual(self.sent[0][0], self.sent[1][0])
        self.add(-25)  # a new backup arrives
        self.assertEqual(self.run_check(hours_later=26)[0], 0)
        self.assertEqual(len(self.sent), 3)
        self.assertIn("recovered", self.sent[2][1])
        self.run_check(hours_later=27)
        self.assertEqual(len(self.sent), 3)

    def test_new_problem_kind_alerts_again(self):
        self.add(40)
        self.restore_result()
        self.run_check()
        self.restore_result(ok=False, error="integrity_check: page 7 `bad` @someone")
        self.run_check(hours_later=1)
        self.assertEqual(len(self.sent), 2)
        self.assertIn("restore test", self.sent[1][1])
        self.assertNotIn("@someone", self.sent[1][1])

    def test_small_and_header(self):
        self.add(30, size=10 * 1024 * 1024)
        self.add(2, size=3 * 1024 * 1024)
        self.restore_result()
        self.run_check()
        kinds = {p["kind"] for p in self.status()["problems"]}
        self.assertEqual(kinds, {"small"})
        newest = self.status()["newest"]["name"]
        (self.root / "archive" / newest).write_bytes(b"garbage" * 1000000)
        self.run_check()
        self.assertIn("header", {p["kind"] for p in self.status()["problems"]})

    def test_future_dated(self):
        self.add(-48)
        self.restore_result()
        self.run_check()
        self.assertEqual({p["kind"] for p in self.status()["problems"]}, {"future"})

    def test_problem_returning_alerts_again(self):
        self.add(40)
        self.restore_result(ok=False, error="x")
        self.run_check()
        self.restore_result()
        self.run_check(hours_later=1)
        self.restore_result(ok=False, error="y")
        self.run_check(hours_later=2)
        self.assertEqual(len(self.sent), 2)

    def test_unconfigured_notifier_keeps_alerts(self):
        self.add(40)
        self.restore_result()
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            check.main(["check", "--root", str(self.root)], clock=lambda: self.now, notifier_factory=lambda: None)
        self.assertIn("not delivered", err.getvalue())
        self.assertEqual(len(json.loads((self.root / "check-state.json").read_text())["outbox"]), 1)
        self.run_check(hours_later=1)
        self.assertEqual(len(self.sent), 1)

    def test_restore_missing_and_stale(self):
        self.add(2)
        self.run_check()
        self.assertEqual({p["kind"] for p in self.status()["problems"]}, {"restore-missing"})
        self.restore_result(days_ago=9)
        self.run_check()
        self.assertEqual({p["kind"] for p in self.status()["problems"]}, {"restore-stale"})

    def test_no_backup(self):
        self.restore_result()
        self.assertEqual(self.run_check()[0], 1)
        self.assertEqual({p["kind"] for p in self.status()["problems"]}, {"missing"})

    def test_failed_delivery_is_retried(self):
        self.add(40)
        self.restore_result()
        self.fail_delivery = True
        self.run_check()
        self.assertEqual(self.sent, [])
        self.assertEqual(len(json.loads((self.root / "check-state.json").read_text())["outbox"]), 1)
        self.fail_delivery = False
        self.run_check(hours_later=1)
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn("outbox", json.loads((self.root / "check-state.json").read_text()))

    def test_dry_run_with_lowered_threshold(self):
        self.add(6)
        self.restore_result()
        code, out = self.run_check("--max-age-hours", "1", "--dry-run")
        self.assertEqual(code, 1)
        self.assertIn("[dry run] **Forgejo database backup needs attention**", out)
        self.assertIn("limit 1 h", out)
        self.assertEqual(self.sent, [])
        self.assertFalse((self.root / "status.json").exists())
        self.assertFalse((self.root / "check-state.json").exists())


def make_tree(root, counts=(4, 17, 14), manifest=None):
    """A restored backup's layout: forgejo.db with the counted tables, MANIFEST and the secrets."""
    (root / "etc/forgejo").mkdir(parents=True)
    (root / "var/lib/forgejo/custom/templates").mkdir(parents=True)
    for name in restore.SECRETS:
        (root / "etc/forgejo" / name).write_text("value\n")
    db = sqlite3.connect(root / "forgejo.db")
    for table, count in zip(restore.TABLES, counts, strict=True):
        db.execute(f"CREATE TABLE `{table}` (id INTEGER PRIMARY KEY)")
        db.executemany(f"INSERT INTO `{table}` VALUES (?)", [(i,) for i in range(count)])
    db.commit()
    db.close()
    lines = manifest or [f"count_{t}={c}" for t, c in zip(restore.TABLES, counts, strict=True)]
    (root / "MANIFEST").write_text("created=20261218T164000Z\n" + "\n".join(lines) + "\n")


class RestoreTest(unittest.TestCase):
    def test_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_tree(root)
            result = restore.verify(root)
            self.assertEqual(result["counts"], {"repository": 4, "pull_request": 17, "user": 14})

    def test_verify_failures(self):
        for label, change, pattern in (
            (
                "manifest",
                lambda r: (r / "MANIFEST").write_text("count_repository=4\ncount_pull_request=17\ncount_user=15\n"),
                "MANIFEST says 15",
            ),
            ("secret", lambda r: (r / "etc/forgejo/secret_key").write_text(""), "secret_key"),
            ("no manifest", lambda r: (r / "MANIFEST").unlink(), "no MANIFEST"),
            ("manifest field", lambda r: (r / "MANIFEST").write_text("created=x\n"), "no count_"),
            (
                "symlink",
                lambda r: (
                    (r / "etc/forgejo/app.ini").unlink(),
                    (r / "etc/forgejo/app.ini").symlink_to("/etc/hostname"),
                ),
                "app.ini",
            ),
            ("database", lambda r: (r / "forgejo.db").write_bytes(b"not a database" * 100), "sqlite|integrity"),
        ):
            with self.subTest(label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                make_tree(root)
                change(root)
                with self.assertRaisesRegex(restore.Failed, pattern):
                    restore.verify(root)

    def test_empty_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_tree(Path(tmp), counts=(4, 0, 14))
            with self.assertRaisesRegex(restore.Failed, "pull_request is empty"):
                restore.verify(Path(tmp))


@unittest.skipUnless(
    all(shutil.which(t) for t in ("age", "age-keygen", "zstd", "sqlite3", "tar")),
    "age, zstd or sqlite3 is not installed",
)
class EndToEnd(unittest.TestCase):
    """forgejo-backup.sh against a fixture database, pushing through a fake ssh into receive.py; then
    the freshness check and restore_test.py (also through the fake ssh) on the result."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        source = self.tmp / "source"
        make_tree(source)
        (source / "MANIFEST").unlink()
        self.db = source / "forgejo.db"
        sqlite3.connect(self.db).execute("PRAGMA journal_mode=WAL").close()
        self.config = self.tmp / "config"
        self.config.mkdir()
        self.key = self.tmp / "age-key.txt"
        subprocess.run(["age-keygen", "-o", self.key], check=True, capture_output=True)
        public = subprocess.run(["age-keygen", "-y", self.key], check=True, capture_output=True, text=True).stdout
        (self.config / "age-recipients.txt").write_text("# fixture\n" + public)
        self.receiver = self.tmp / "receiver"
        bindir = self.tmp / "bin"
        bindir.mkdir()
        # The fake ssh runs the remote command locally: through receive.py for the push key, or in
        # a shell rooted at the receiver's home for restore_test.py's listing, fetch and report.
        (bindir / "ssh").write_text(
            "#!/usr/bin/env bash\n"
            'command="${@: -1}"\n'
            'if [[ "$command" == store* ]]; then\n'
            f'  SSH_ORIGINAL_COMMAND="$command" TAUCETI_FORGEJO_BACKUP_ROOT={self.receiver} '
            f"exec {sys.executable} -I {REPO}/services/forgejo-backup/receive.py\n"
            "fi\n"
            f'cd {self.tmp} && exec bash -c "${{command//.local\\/share\\/tauceti-forgejo-backup/receiver}}"\n'
        )
        (bindir / "ssh").chmod(0o755)
        self.env = {
            **os.environ,
            "PATH": f"{bindir}:{os.environ['PATH']}",
            "TMPDIR": str(self.tmp),
            "TAUCETI_FORGEJO_BACKUP_DB": str(self.db),
            "TAUCETI_FORGEJO_BACKUP_CONFIG": str(self.config),
            "TAUCETI_FORGEJO_BACKUP_DEST": "kim@receiver",
            "TAUCETI_FORGEJO_BACKUP_SOURCE_ROOT": str(source),
            "TAUCETI_FORGEJO_BACKUP_PATHS": "etc/forgejo var/lib/forgejo/custom",
            "TAUCETI_FORGEJO_BACKUP_PUSH_RETRY_SECONDS": "0",
        }

    def backup(self):
        return subprocess.run(
            ["bash", str(REPO / "services/forgejo-backup/forgejo-backup.sh")],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=300,
        )

    def test_backup_check_and_restore(self):
        result = self.backup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("integrity ok", result.stderr)
        [archive] = list((self.receiver / "archive").iterdir())
        self.assertIsNone(receive.check_age_header(archive.read_bytes()[:65536], archive.stat().st_size))
        self.assertEqual([p.name for p in self.tmp.glob("tauceti-forgejo-backup.*")], [])

        argv = ["--host", "receiver", "--identity", str(self.key), "--scratch", str(self.tmp / "scratch")]
        old_path = os.environ["PATH"]
        os.environ["PATH"] = self.env["PATH"]
        try:
            with redirect_stdout(io.StringIO()):
                self.assertEqual(restore.main(argv), 0)
        finally:
            os.environ["PATH"] = old_path
        report = json.loads((self.receiver / "restore-test.json").read_text())
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["counts"], {"repository": 4, "pull_request": 17, "user": 14})
        self.assertEqual(list((self.tmp / "scratch").iterdir()), [])

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = check.main(
                ["check", "--root", str(self.receiver), "--min-bytes", "1"], notifier_factory=lambda: None
            )
        self.assertEqual(code, 0, (self.receiver / "status.json").read_text())

    def test_corrupt_database_is_not_shipped(self):
        with self.db.open("r+b") as stream:
            stream.seek(4096)  # the first table's b-tree page header
            stream.write(b"\xff" * 12)
        result = self.backup()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.receiver / "archive").exists() and any((self.receiver / "archive").iterdir()))


if __name__ == "__main__":
    unittest.main()

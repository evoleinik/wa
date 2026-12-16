#!/usr/bin/env python3
"""Tests for bin/wa against a fixture copy of the WhatsApp for Mac schema.

Run: python3 tests/test_wa.py   (stdlib only, Python 3.9+)
"""
import base64
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import contextlib
import unittest
import unittest.mock

WA = os.environ.get("WA_BIN", os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                           "..", "bin", "wa"))
EPOCH = 978307200


def load_wa():
    loader = importlib.machinery.SourceFileLoader("wa_mod", WA)
    spec = importlib.util.spec_from_loader("wa_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def ago(seconds):
    return time.time() - seconds - EPOCH


IMG = "Media/6611111111@s.whatsapp.net/a/b/receipt.jpg"
THUMB = "Media/6611111111@s.whatsapp.net/a/b/receipt.thumb"
JPEG = b"\xff\xd8\xff\xe0full-image-bytes"
PREVIEW = b"\xff\xd8\xff\xe0preview-bytes"


def write_media(folder):
    for rel, data in ((IMG, JPEG), (THUMB, PREVIEW)):
        target = os.path.join(folder, "Message", rel)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as f:
            f.write(data)


# Columns only wa send to a group reads, checked when it does.
GROUP_COLUMNS = {"ZWAGROUPMEMBER": ["ZCHATSESSION", "ZISACTIVE"]}


def build_db(path, drop=None):
    """Fixture DB with the columns wa reads. drop='TABLE.COL' leaves one out."""
    wa = load_wa()
    db = sqlite3.connect(path)
    tables = {t: c + GROUP_COLUMNS.get(t, []) for t, c in wa.REQUIRED.items()}
    for table, cols in tables.items():
        cols = [c for c in cols if "%s.%s" % (table, c) != drop]
        db.execute("CREATE TABLE %s (%s)" % (table, ", ".join(
            c + (" INTEGER PRIMARY KEY" if c == "Z_PK" else "") for c in cols)))
    have = lambda t: [c for c in tables[t] if "%s.%s" % (t, c) != drop]

    def ins(table, **row):
        row = {k: v for k, v in row.items() if k in have(table)}
        db.execute("INSERT INTO %s (%s) VALUES (%s)" % (
            table, ",".join(row), ",".join("?" * len(row))), list(row.values()))

    pinned = ago(-7000 * 31557600)  # WhatsApp pins by dating the chat ~7000 years ahead
    sessions = [  # pk, name, jid, type, last-date, unread, last-message pk
        (1, "Alice Smith", "6611111111@s.whatsapp.net", 0, ago(3600), 2, 3),
        (2, "Team Lunch", "120363000001@g.us", 1, ago(80 * 60), 0, 6),
        (3, "Status", "status@broadcast", 3, ago(60), 0, 7),
        (4, "Alice Wong", "6622222222@s.whatsapp.net", 0, ago(5 * 86400), 0, 8),
        (5, "Bob's Shop", "6633333333@s.whatsapp.net", 0, pinned, 0, 9),
        (6, "Secret", "6699999999@s.whatsapp.net", 0, ago(30), 0, 10),
    ]
    for pk, name, jid, stype, last, unread, lm in sessions:
        ins("ZWACHATSESSION", Z_PK=pk, ZPARTNERNAME=name, ZCONTACTJID=jid, ZSESSIONTYPE=stype,
            ZLASTMESSAGEDATE=last, ZUNREADCOUNT=unread, ZLASTMESSAGE=lm, ZARCHIVED=0,
            ZHIDDEN=1 if name == "Secret" else 0, ZREMOVED=0)
    ins("ZWAGROUPMEMBER", Z_PK=1, ZMEMBERJID="6644@s.whatsapp.net", ZCONTACTNAME="Carol",
        ZCHATSESSION=2, ZISACTIVE=1)
    ins("ZWAGROUPMEMBER", Z_PK=2, ZMEMBERJID="6655@s.whatsapp.net", ZCHATSESSION=2, ZISACTIVE=1)
    ins("ZWAGROUPMEMBER", Z_PK=3, ZMEMBERJID="6666@s.whatsapp.net", ZCHATSESSION=2, ZISACTIVE=0)
    ins("ZWAPROFILEPUSHNAME", ZJID="6655@s.whatsapp.net", ZPUSHNAME="Dave P")
    ins("ZWAMEDIAITEM", Z_PK=1, ZTITLE="receipt photo", ZMEDIALOCALPATH=IMG,
        ZXMPPTHUMBPATH=THUMB)
    messages = [  # pk, session, me, type, date, text, group member, media
        (1, 1, 0, 0, ago(3 * 86400), "Привет, встреча завтра?", None, None),
        (2, 1, 1, 0, ago(2 * 86400), "Yes, 10am", None, None),
        (3, 1, 0, 1, ago(3600), None, None, 1),
        (4, 2, 0, 0, ago(2 * 3600), "Lunch at Somtam?", 1, None),
        (5, 2, 0, 0, ago(90 * 60), "ok", 2, None),
        (6, 2, 0, 6, ago(80 * 60), '{"event": "joined"}', None, None),
        (7, 3, 0, 0, ago(60), "status text should stay hidden", None, None),
        (8, 4, 0, 8, ago(5 * 86400), "invoice.pdf", None, None),
        (9, 5, 0, 0, ago(10 * 60), "order shipped", None, None),
        (10, 6, 0, 0, ago(30), "hidden chat text", None, None),
    ]
    for pk, sess, me, typ, date, text, gm, media in messages:
        ins("ZWAMESSAGE", Z_PK=pk, ZCHATSESSION=sess, ZISFROMME=me, ZMESSAGETYPE=typ,
            ZMESSAGEDATE=date, ZTEXT=text, ZGROUPMEMBER=gm, ZMEDIAITEM=media)
    db.commit()
    db.close()


class WaTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = os.path.join(cls.tmp.name, "ChatStorage.sqlite")
        build_db(cls.db)
        write_media(cls.tmp.name)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def run_wa(self, *args, db=None, env_extra=None):
        env = dict(os.environ, WA_DB=db or self.db, WA_NOLOG="1")
        env.update(env_extra or {})
        for k in [k for k, v in env.items() if v is None]:
            del env[k]
        cmd = [sys.executable, WA] + list(args)
        return subprocess.run(cmd, env=env, capture_output=True, text=True,
                              cwd=self.tmp.name, timeout=30)

    def json_of(self, *args):
        p = self.run_wa(*args, "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def test_chats_order_pin_unread_and_skips(self):
        chats = self.json_of("chats")
        names = [c["name"] for c in chats]
        self.assertEqual(names, ["Bob's Shop", "Alice Smith", "Team Lunch", "Alice Wong"])
        bob = chats[0]
        self.assertTrue(bob["pinned"])
        self.assertTrue(bob["last"].startswith(time.strftime("%Y")), bob["last"])
        self.assertEqual(chats[1]["unread"], 2)
        self.assertEqual(chats[1]["preview"], "[image] receipt photo")
        self.assertEqual(chats[2]["preview"], "[system]")
        self.assertEqual([c["name"] for c in self.json_of("chats", "--unread")], ["Alice Smith"])

    def test_read_exact_name_chronological_with_caption(self):
        msgs = self.json_of("read", "alice smith")
        self.assertEqual([m["from"] for m in msgs], ["Alice Smith", "me", "Alice Smith"])
        self.assertEqual(msgs[2]["type"], "image")
        self.assertEqual(msgs[2]["text"], "receipt photo")

    def test_group_senders_and_system_events(self):
        msgs = self.json_of("read", "team")
        self.assertEqual([m["from"] for m in msgs], ["Carol", "Dave P"])
        with_all = self.json_of("read", "team", "--all")
        self.assertEqual(with_all[-1]["type"], "system")

    def test_ambiguous_chat_prints_runnable_commands(self):
        p = self.run_wa("read", "alice")
        self.assertEqual(p.returncode, 2)
        cmds = [l.split("#")[0].strip() for l in p.stderr.splitlines() if l.startswith("  wa read")]
        self.assertEqual(len(cmds), 2, p.stderr)
        argv = shlex.split(cmds[0])
        self.assertEqual(argv[:2], ["wa", "read"])
        rerun = self.run_wa(*argv[1:])
        self.assertEqual(rerun.returncode, 0, rerun.stderr)
        self.assertTrue(rerun.stdout.strip())

    def test_name_with_quote_and_unknown_chat(self):
        self.assertEqual(self.json_of("read", "bob's")[0]["text"], "order shipped")
        p = self.run_wa("read", "nobody-here")
        self.assertEqual(p.returncode, 2)
        self.assertIn("Try: wa chats -n 100", p.stderr)

    def test_search_any_case_any_script_all_words(self):
        hits = self.json_of("search", "ПРИВЕТ")
        self.assertEqual([h["chat"] for h in hits], ["Alice Smith"])
        self.assertEqual(len(self.json_of("search", "yes", "10AM")), 1)
        self.assertEqual(self.json_of("search", "yes", "lunch"), [])
        self.assertEqual(self.json_of("search", "receipt")[0]["type"], "image")

    def test_status_and_hidden_chats_never_appear(self):
        for args in (["search", "status"], ["search", "hidden"], ["read", "Secret"]):
            p = self.run_wa(*args)
            self.assertNotIn("hidden", p.stdout)
            self.assertNotIn("status text", p.stdout)
        p = self.run_wa("search", "status")
        self.assertEqual(p.returncode, 0)
        self.assertEqual(p.stdout, "")
        self.assertIn("Searched all messages", p.stderr)
        self.assertIn("Try:", p.stderr)

    def test_recent_since_window(self):
        msgs = self.json_of("recent", "--since", "1d")
        self.assertEqual([m["text"] for m in msgs],
                         ["Lunch at Somtam?", "ok", "receipt photo", "order shipped"])
        p = self.run_wa("recent", "--since", "tomorrow")
        self.assertEqual(p.returncode, 2)

    def test_flags_before_and_after_subcommand(self):
        self.assertEqual(self.json_of("status")["messages"], 10)
        p = self.run_wa("--json", "status")
        self.assertEqual(json.loads(p.stdout)["chats"], 4)

    def test_schema_drift_reds_every_command(self):
        bad = os.path.join(self.tmp.name, "drift.sqlite")
        build_db(bad, drop="ZWAMESSAGE.ZTEXT")
        for args in (["status"], ["chats"], ["search", "x"]):
            p = self.run_wa(*args, db=bad)
            self.assertEqual(p.returncode, 1, args)
            self.assertIn("ZWAMESSAGE.ZTEXT", p.stderr)

    def test_reads_wal_database_after_whatsapp_quits(self):
        # WhatsApp keeps the DB in WAL mode. When it quits, the -shm index is removed,
        # and a plain read-only open then fails with "unable to open database file".
        closed = os.path.join(self.tmp.name, "closed.sqlite")
        build_db(closed)
        con = sqlite3.connect(closed)
        con.execute("PRAGMA journal_mode=WAL")
        con.close()
        self.assertFalse(os.path.exists(closed + "-shm"))
        p = self.run_wa("status", "--json", db=closed)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["messages"], 10)
        self.assertFalse(os.path.exists(closed + "-shm"), "wa must not create files")

    def test_missing_database_exits_3(self):
        p = self.run_wa("status", db=os.path.join(self.tmp.name, "nope", "ChatStorage.sqlite"))
        self.assertEqual(p.returncode, 3)
        p = self.run_wa("status", db=os.path.join(self.tmp.name, "ChatStorage-missing.sqlite"))
        self.assertEqual(p.returncode, 3)

    @unittest.skipIf(sys.platform == "darwin", "on a Mac wa reads locally by design")
    def test_off_mac_without_host_says_how_to_connect(self):
        p = self.run_wa("chats", env_extra={"WA_DB": None, "WA_HOST": None, "WA_LOCAL": None})
        self.assertEqual(p.returncode, 3, p.stderr)
        self.assertIn("WA_HOST", p.stderr)

    def test_version(self):
        p = self.run_wa("--version")
        self.assertEqual(p.returncode, 0)
        self.assertRegex(p.stdout, r"^wa \d{4}\.\d{1,2}\.\d{1,2}(\.\d+)?$")

    def test_never_writes(self):
        before = hashlib.sha256(open(self.db, "rb").read()).hexdigest()
        for args in (["chats"], ["read", "team", "--all"], ["search", "ok"], ["recent"], ["status"]):
            self.run_wa(*args)
        self.assertEqual(hashlib.sha256(open(self.db, "rb").read()).hexdigest(), before)
        db = load_wa().connect(self.db)
        with self.assertRaises(sqlite3.Error):
            db.execute("DELETE FROM ZWAMESSAGE")

    def test_remote_command_survives_shell_quoting(self):
        wa = load_wa()
        args = ["search", "it's a \"test\" $(rm -rf ~)", "--chat", "Bob's Shop"]
        cmd = wa.remote_command(args, "my-mac")
        self.assertEqual(cmd[0], "ssh")
        self.assertIn("BatchMode=yes", cmd)
        self.assertEqual(cmd[-3:-1], ["--", "my-mac"])  # a host like -oProxyCommand=x stays a host
        remote = shlex.split(cmd[-1])
        self.assertEqual(remote[:5],
                         ["/usr/bin/env", "WA_LOCAL=1", "WA_NOLOG=1", "/usr/bin/python3", "-"])
        self.assertEqual(remote[5:], args)

    def extra_db(self, name, *sql):
        path = os.path.join(self.tmp.name, name + ".sqlite")
        build_db(path)
        con = sqlite3.connect(path)
        for stmt in sql:
            con.execute(stmt)
        con.commit()
        con.close()
        return path

    def test_bad_date_and_bad_count_are_usage_errors(self):
        self.assertEqual(self.run_wa("read", "team", "--since", "2026-02-30").returncode, 2)
        self.assertEqual(self.run_wa("chats", "-n", "0").returncode, 2)
        self.assertEqual(self.run_wa("chats", "-n", "-1").returncode, 2)

    def test_broken_utf8_message_does_not_stop_listing(self):
        db = self.extra_db("utf8", "INSERT INTO ZWAMESSAGE (Z_PK, ZCHATSESSION, ZISFROMME, "
                           "ZMESSAGETYPE, ZMESSAGEDATE, ZTEXT) VALUES (11, 2, 0, 0, %f, "
                           "CAST(x'6f6bff' AS TEXT))" % ago(60))
        p = self.run_wa("read", "team", "--json", db=db)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)[-1]["text"], "ok\ufffd")

    def test_control_characters_never_reach_the_terminal(self):
        db = self.extra_db("ansi", "UPDATE ZWAMESSAGE SET ZTEXT = 'red' || char(27) || "
                           "'[2J' || char(7) WHERE Z_PK = 5",
                           "UPDATE ZWACHATSESSION SET ZPARTNERNAME = 'Team' || char(27) || "
                           "'[31m Lunch' WHERE Z_PK = 2")
        for args in (["read", "team"], ["chats"], ["search", "red"], ["recent"]):
            p = self.run_wa(*args, db=db)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertNotIn("\x1b", p.stdout, args)
            self.assertNotIn("\x07", p.stdout, args)

    def test_chat_lookup_by_name_with_at_sign_and_by_phone(self):
        db = self.extra_db("at", "UPDATE ZWACHATSESSION SET ZPARTNERNAME = 'Ops @ Acme' "
                           "WHERE Z_PK = 2")
        self.assertEqual(self.run_wa("read", "ops @ acme", db=db).returncode, 0)
        self.assertEqual(self.json_of("read", "+66 1111 1111")[0]["chat"], "Alice Smith")
        p = self.run_wa("read", "120363000001")  # a group id is not a phone number
        self.assertEqual(p.returncode, 2)

    def test_pinned_chat_without_last_message_shows_no_far_future_date(self):
        db = self.extra_db("pin", "UPDATE ZWACHATSESSION SET ZLASTMESSAGE = NULL WHERE Z_PK = 5")
        chats = json.loads(self.run_wa("chats", "--json", db=db).stdout)
        bob = [c for c in chats if c["name"] == "Bob's Shop"][0]
        self.assertTrue(bob["pinned"])
        self.assertIsNone(bob["last"])
        self.assertEqual(chats[-1]["name"], "Bob's Shop")
        self.assertNotIn("90", self.run_wa("chats", db=db).stdout.splitlines()[-1][:2])

    def test_live_wal_database_is_read_without_touching_data_files(self):
        live = self.extra_db("live")
        writer = sqlite3.connect(live)  # stands in for WhatsApp holding the database open
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("UPDATE ZWAMESSAGE SET ZTEXT = 'ok now' WHERE Z_PK = 5")
        writer.commit()
        try:
            self.assertTrue(os.path.exists(live + "-shm"))
            digest = lambda f: hashlib.sha256(open(f, "rb").read()).hexdigest()
            before = (sorted(os.listdir(self.tmp.name)), digest(live), digest(live + "-wal"))
            p = self.run_wa("read", "team", "--json", db=live)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(json.loads(p.stdout)[-1]["text"], "ok now")  # sees the WAL
            for args in (["chats"], ["search", "ok"], ["recent"], ["status"]):
                self.run_wa(*args, db=live)
            after = (sorted(os.listdir(self.tmp.name)), digest(live), digest(live + "-wal"))
            self.assertEqual(after, before)
        finally:
            writer.close()

    def test_media_messages_carry_an_id_and_file_state(self):
        msgs = self.json_of("read", "alice smith")
        self.assertEqual([m["id"] for m in msgs], [1, 2, 3])
        self.assertEqual([m["media"] for m in msgs], [None, None, "full"])
        self.assertIn("[image #3] receipt photo", self.run_wa("read", "alice smith").stdout)

    def test_media_saves_full_file_and_prints_path(self):
        out = os.path.join(self.tmp.name, "out")
        os.makedirs(out)
        p = self.run_wa("media", "3", "-o", out)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.strip(), os.path.join(out, "3.jpg"))
        self.assertEqual(open(os.path.join(out, "3.jpg"), "rb").read(), JPEG)
        info = json.loads(self.run_wa("media", "3", "-o", out + "/x.jpg", "--json").stdout)
        self.assertEqual((info["media"], info["type"], info["bytes"]), ("full", "image", len(JPEG)))

    def test_media_default_folder_is_the_cache(self):
        home = os.path.join(self.tmp.name, "home")
        p = self.run_wa("media", "3", env_extra={"HOME": home})
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.strip(), os.path.join(home, ".cache/wa/media/3.jpg"))

    def test_media_falls_back_to_preview(self):
        db = self.extra_db("preview", "UPDATE ZWAMEDIAITEM SET ZMEDIALOCALPATH = NULL")
        out = os.path.join(self.tmp.name, "prev")
        os.makedirs(out)
        p = self.run_wa("media", "3", "-o", out, db=db)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(p.stdout.strip().endswith("3.preview.jpg"))
        self.assertEqual(open(p.stdout.strip(), "rb").read(), PREVIEW)
        self.assertIn("preview", p.stderr)

    def test_media_errors(self):
        self.assertEqual(self.run_wa("media", "999").returncode, 2)   # no such message
        self.assertEqual(self.run_wa("media", "2").returncode, 2)     # a text message
        hidden = self.extra_db("hiddenmedia", "UPDATE ZWAMESSAGE SET ZMEDIAITEM = 1, "
                               "ZMESSAGETYPE = 1 WHERE Z_PK = 10")
        p = self.run_wa("media", "10", db=hidden)  # an image in a hidden chat stays hidden
        self.assertEqual(p.returncode, 2)
        self.assertIn("no message with id 10", p.stderr)
        gone = self.extra_db("gone", "UPDATE ZWAMEDIAITEM SET ZMEDIALOCALPATH = 'Media/x.jpg', "
                             "ZXMPPTHUMBPATH = 'Media/x.thumb'")
        p = self.run_wa("media", "3", db=gone)
        self.assertEqual(p.returncode, 3)
        self.assertIn("download", p.stderr)

    def test_media_never_leaves_the_media_folder(self):
        # A path in the database must not reach files outside Message/, such as the database.
        for rel in ("../ChatStorage.sqlite", "/etc/hosts", "Media/../../ChatStorage.sqlite"):
            db = self.extra_db("escape", "UPDATE ZWAMEDIAITEM SET ZMEDIALOCALPATH = '%s', "
                               "ZXMPPTHUMBPATH = NULL" % rel)
            out = os.path.join(self.tmp.name, "esc")
            p = self.run_wa("media", "3", "-o", out + "/f", db=db)
            self.assertEqual(p.returncode, 3, rel)
            self.assertFalse(os.path.exists(out + "/f"), rel)
            os.remove(db)

    def test_media_does_not_change_whatsapp_folder(self):
        snapshot = lambda: sorted(os.path.join(d, f) for d, _, fs in
                                  os.walk(os.path.join(self.tmp.name, "Message")) for f in fs)
        before = snapshot()
        self.run_wa("media", "3", "-o", os.path.join(self.tmp.name, "copy.jpg"))
        self.assertEqual(snapshot(), before)

    def test_over_ssh_read_and_media_work_end_to_end(self):
        # A stand-in ssh runs the remote command here, so the real quoting, the
        # script-over-stdin path and the media transfer are all exercised.
        bindir = os.path.join(self.tmp.name, "fakebin")
        os.makedirs(bindir, exist_ok=True)
        fake = os.path.join(bindir, "ssh")
        with open(fake, "w") as f:
            f.write('#!/bin/sh\nwhile [ "$1" != "--" ]; do shift; done\nshift 2\n'
                    'export WA_DB="$FAKE_WA_DB"\nexec sh -c "$1"\n')
        os.chmod(fake, 0o755)
        env = {"WA_DB": None, "WA_LOCAL": None, "WA_HOST": "my-mac", "FAKE_WA_DB": self.db,
               "PATH": bindir + os.pathsep + os.environ["PATH"],
               "HOME": os.path.join(self.tmp.name, "home2")}
        p = self.run_wa("read", "Bob's Shop", "--json", env_extra=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)[0]["text"], "order shipped")
        out = os.path.join(self.tmp.name, "remote.jpg")
        p = self.run_wa("media", "3", "-o", out, env_extra=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(open(out, "rb").read(), JPEG)
        self.assertEqual(self.run_wa("media", "999", env_extra=env).returncode, 2)

    def test_remote_command_with_launcher_sends_no_script(self):
        wa = load_wa()
        args = ["search", "it's a \"test\" $(rm -rf ~)", "--json"]
        cmd = wa.remote_command(args, "my-mac", launcher="/usr/local/libexec/wa/wa-launch")
        self.assertEqual(cmd[-3:-1], ["--", "my-mac"])
        self.assertEqual(shlex.split(cmd[-1]), ["/usr/local/libexec/wa/wa-launch"] + args)

    def test_over_ssh_with_launcher_runs_it_and_sends_no_script(self):
        # The stand-in ssh records what it got on stdin, then runs the remote command.
        # The stand-in launcher runs wa locally against the fixture.
        bindir = os.path.join(self.tmp.name, "fakebin-launcher")
        os.makedirs(bindir, exist_ok=True)
        stdin_log = os.path.join(self.tmp.name, "ssh-stdin")
        fake = os.path.join(bindir, "ssh")
        with open(fake, "w") as f:
            f.write('#!/bin/sh\nwhile [ "$1" != "--" ]; do shift; done\nshift 2\n'
                    'cat > "$FAKE_STDIN_LOG"\nexec sh -c "$1" </dev/null\n')
        launcher = os.path.join(bindir, "wa launch")  # a space proves the path is quoted
        with open(launcher, "w") as f:
            f.write('#!/bin/sh\nexec env -u WA_HOST WA_LOCAL=1 WA_DB="$FAKE_WA_DB" '
                    '"%s" "%s" "$@"\n' % (sys.executable, os.path.abspath(WA)))
        os.chmod(fake, 0o755)
        os.chmod(launcher, 0o755)
        env = {"WA_DB": None, "WA_LOCAL": None, "WA_HOST": "my-mac", "WA_LAUNCHER": launcher,
               "FAKE_WA_DB": self.db, "FAKE_STDIN_LOG": stdin_log,
               "PATH": bindir + os.pathsep + os.environ["PATH"],
               "HOME": os.path.join(self.tmp.name, "home3")}
        p = self.run_wa("read", "Bob's Shop", "--json", env_extra=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)[0]["text"], "order shipped")
        self.assertEqual(os.path.getsize(stdin_log), 0)
        out = os.path.join(self.tmp.name, "launched.jpg")
        p = self.run_wa("media", "3", "-o", out, env_extra=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(open(out, "rb").read(), JPEG)
        env["WA_LAUNCHER"] = os.path.join(bindir, "missing-launcher")
        p = self.run_wa("status", env_extra=env)
        self.assertEqual(p.returncode, 3)
        self.assertIn("missing-launcher --version", p.stderr)

    def test_launched_wa_refuses_every_file_write(self):
        env = {"WA_LAUNCHED": "1", "HOME": os.path.join(self.tmp.name, "home4")}
        out = os.path.join(self.tmp.name, "never.jpg")
        for args in (["media", "3"], ["media", "3", "-o", out], ["usage"]):
            p = self.run_wa(*args, env_extra=env)
            self.assertEqual(p.returncode, 2, args)
            self.assertIn("only reads", p.stderr)
        self.assertFalse(os.path.exists(out))
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "home4")))
        p = self.run_wa("media", "3", "--b64", "--json", env_extra=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(base64.b64decode(json.loads(p.stdout)["data"]), JPEG)

    def test_access_denied_hint_names_the_launcher(self):
        locked = os.path.join(self.tmp.name, "locked")
        os.makedirs(locked, exist_ok=True)
        os.chmod(locked, 0)
        try:
            if os.access(locked, os.R_OK):
                self.skipTest("running as root, so the folder is still readable")
            db = os.path.join(locked, "ChatStorage.sqlite")
            p = self.run_wa("status", db=db, env_extra={"WA_LAUNCHER": "/opt/x/wa-launch"})
            self.assertEqual(p.returncode, 3)
            self.assertIn("Full Disk Access: add /opt/x/wa-launch", p.stderr)
            p = self.run_wa("status", db=db, env_extra={"WA_LAUNCHER": None})
            self.assertIn("set WA_LAUNCHER", p.stderr)
        finally:
            os.chmod(locked, 0o755)

    def test_unexpected_error_is_exit_4_not_schema_drift(self):
        wa = load_wa()
        boom = lambda db, a: 1 / 0
        with unittest.mock.patch.dict(os.environ, {"WA_DB": self.db, "WA_NOLOG": "1"}), \
                unittest.mock.patch.dict(wa.COMMANDS, {"status": boom}), \
                unittest.mock.patch("sys.stderr"):
            self.assertEqual(wa.main(["status"]), 4)


class SendTest(unittest.TestCase):
    """wa send: preview, recipient rules, the one-at-a-time gap, read-back and exit 5.

    The Accessibility step is replaced by a stand-in that writes the outgoing row, so the
    real read-back query runs against the fixture.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "ChatStorage.sqlite")
        build_db(self.db)
        self.home = os.path.join(self.tmp.name, "home")
        self.env = {"WA_DB": self.db, "WA_NOLOG": "1", "HOME": self.home}

    def tearDown(self):
        self.tmp.cleanup()

    def run_wa(self, *args, env_extra=None):
        env = dict(os.environ, **self.env)
        env.update(env_extra or {})
        for k in [k for k, v in env.items() if v is None]:
            del env[k]
        return subprocess.run([sys.executable, WA] + list(args), env=env, capture_output=True,
                              text=True, cwd=self.tmp.name, timeout=30)

    def in_process(self, argv, wrote=None, gap_stamp=False, works="return", empties=True,
                   lag=0, linked=None):
        """Run wa.main with WhatsApp's window replaced by a stand-in, on a fake clock.

        works names the action that sends: "button", "return", "front" or None.
        wrote=(session pk, text) is the row WhatsApp writes when it sends. empties=False
        keeps the text in the composer even after a send. lag is how many seconds WhatsApp
        takes to write that row and let go of the text. linked=(session pk, text) is a row
        another of the user's devices writes while the chat opens. time.sleep moves the
        clock, so a wait costs no real time. Returns calls: each action taken.
        """
        wa = load_wa()
        clock = [0.0]  # set to now once the stamp is written, which macOS dates finely
        calls, state = [], {"held": True, "front": False, "due": None}

        def insert(pk, session, text):
            db = sqlite3.connect(self.db)
            db.execute("INSERT INTO ZWAMESSAGE (Z_PK, ZCHATSESSION, ZISFROMME, ZMESSAGETYPE, "
                       "ZMESSAGEDATE, ZTEXT) VALUES (?, ?, 1, 0, ?, ?)",
                       [pk, session, ago(0), text])
            db.commit()
            db.close()

        def sleep(seconds):
            clock[0] += seconds
            if state["due"] is not None and clock[0] >= state["due"]:
                state["due"] = None
                state["held"] = not empties
                if wrote:
                    insert(100, *wrote)

        def sends():
            state["due"] = clock[0] + lag
            sleep(0)

        class FakeAX:
            def press(self, el):
                calls.append("button")
                if works == "button":
                    sends()
                return True

            def focus(self, el):
                return True

            def return_key(self, pid):
                calls.append("front" if state["front"] else "return")
                if works == calls[-1]:
                    sends()

        def fake_open(target, text):
            calls.append("open " + (target["phone"] or target["jid"]))
            if linked:
                insert(50, *linked)
            return FakeAX(), 1, "composer", "button"

        def fake_find(ax, pid, text):
            return ("composer" if state["held"] else None), "button", [], None

        def fake_fill(ax, el, pid, text):
            calls.append("fill %r" % text)
            state["held"] = bool(text)

        real_run = subprocess.run

        def fake_run(cmd, *args, **kw):
            if cmd[:2] == ["/usr/bin/open", "-b"]:
                state["front"] = True
                return subprocess.CompletedProcess(cmd, 0)
            return real_run(cmd, *args, **kw)
        if gap_stamp:
            os.makedirs(os.path.join(self.home, ".wa"), exist_ok=True)
            open(os.path.join(self.home, ".wa", "last-send"), "w").close()
        out, err = unittest.mock.MagicMock(), unittest.mock.MagicMock()
        clock[0] = time.time()
        with unittest.mock.patch.dict(os.environ, self.env), \
                unittest.mock.patch.object(wa, "open_chat", fake_open), \
                unittest.mock.patch.object(wa, "find_composer", fake_find), \
                unittest.mock.patch.object(wa, "fill", fake_fill), \
                unittest.mock.patch.object(wa, "send_button",
                                           lambda ax, pid: "button" if state["held"] else None), \
                unittest.mock.patch.object(wa.subprocess, "run", fake_run), \
                unittest.mock.patch.object(wa.time, "sleep", sleep), \
                unittest.mock.patch.object(wa.time, "time", lambda: clock[0]), \
                unittest.mock.patch("sys.stdout", out), unittest.mock.patch("sys.stderr", err):
            try:
                code = wa.main(argv)
            except SystemExit as e:  # argparse refuses the arguments
                code = e.code
        printed = "".join(c.args[0] for c in out.write.call_args_list)
        errors = "".join(c.args[0] for c in err.write.call_args_list)
        return code, printed, errors, calls

    def test_preview_sends_nothing_and_prints_the_send_command(self):
        p = self.run_wa("send", "+66 1111 1111", "--text", "it's $(rm -rf ~)\nline two")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("To:   +6611111111 (Alice Smith)", p.stdout)
        self.assertIn("      line two", p.stdout)
        cmd = p.stderr.split("Not sent. To send it: ", 1)[1].strip()
        self.assertEqual(shlex.split(cmd), ["wa", "send", "+66 1111 1111", "--text",
                                            "it's $(rm -rf ~)\nline two", "--yes"])
        self.assertFalse(os.path.exists(os.path.join(self.home, ".wa", "last-send")))

    def test_preview_json_for_a_new_number_and_a_text_file(self):
        msg = os.path.join(self.tmp.name, "msg.txt")
        with open(msg, "w", encoding="utf-8") as f:
            f.write("Selamat siang, Pak.\nKami mencari importir.\n")
        p = self.run_wa("send", "+1 202-555-0100", "--text-file", msg, "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        got = json.loads(p.stdout)
        self.assertEqual(got, {"phone": "+12025550100", "jid": "12025550100@s.whatsapp.net",
                               "name": None, "new_chat": True, "group": False, "sent": False,
                               "chars": 42,
                               "text": "Selamat siang, Pak.\nKami mencari importir."})

    def test_recipient_rules(self):
        for to, code, said in (("0202 555 0100", 2, "country code"),
                               ("+1234", 2, "country code"),
                               ("Team", 2, "exact name"),
                               ("status@broadcast", 2, "no chat matches"),
                               ("Alice", 2, "chats match"),
                               ("nobody here", 2, "no chat matches")):
            p = self.run_wa("send", to, "--text", "hi")
            self.assertEqual(p.returncode, code, to)
            self.assertIn(said, p.stderr, to)
        p = self.run_wa("send", "Alice Wong", "--text", "hi", "--json")
        self.assertEqual(json.loads(p.stdout)["phone"], "+6622222222")
        p = self.run_wa("send", "+6611111111", "--text", " \n ")
        self.assertEqual(p.returncode, 2)
        self.assertIn("empty", p.stderr)

    def test_group_preview_names_the_group_and_says_how_to_send(self):
        for to in ("120363000001@g.us", "team lunch"):
            p = self.run_wa("send", to, "--text", "hi all")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("To:   Team Lunch (group, 2 members, 120363000001@g.us)", p.stdout)
            self.assertNotIn("does not send", p.stdout)
            cmd = p.stderr.split("Not sent. To send it: ", 1)[1].strip()
            # by JID, so a rename between preview and send cannot move it to another chat
            self.assertEqual(shlex.split(cmd), ["wa", "send", "120363000001@g.us", "--text",
                                                "hi all", "--yes"])
        p = self.run_wa("send", "--text", "hi", "--", "Team Lunch")
        cmd = p.stderr.split("Not sent. To send it: ", 1)[1].strip()
        self.assertEqual(shlex.split(cmd), ["wa", "send", "--text", "hi", "--yes", "--",
                                            "120363000001@g.us"])
        self.assertFalse(os.path.exists(os.path.join(self.home, ".wa", "last-send")))
        got = json.loads(self.run_wa("send", "Team Lunch", "--text", "x", "--json").stdout)
        self.assertEqual((got["group"], got["members"], got["phone"]), (True, 2, None))

    def test_group_whose_name_is_not_unique_is_refused(self):
        db = sqlite3.connect(self.db)
        db.execute("INSERT INTO ZWACHATSESSION (Z_PK, ZPARTNERNAME, ZCONTACTJID, ZSESSIONTYPE, "
                   "ZHIDDEN, ZREMOVED) VALUES (9, 'TEAM LUNCH', '120363000009@g.us', 1, 0, 0)")
        db.commit()
        db.close()
        p = self.run_wa("send", "120363000001@g.us", "--text", "hi")
        self.assertEqual(p.returncode, 2)
        self.assertIn("2 chats or people are named", p.stderr)
        self.tearDown()
        self.setUp()
        db = sqlite3.connect(self.db)
        db.execute("INSERT INTO ZWAPROFILEPUSHNAME (ZJID, ZPUSHNAME) VALUES ('6677@s.whatsapp.net', "
                   "'Team Lunch')")
        db.commit()
        db.close()
        p = self.run_wa("send", "120363000001@g.us", "--text", "hi")
        self.assertEqual(p.returncode, 2, p.stderr)
        self.tearDown()
        self.setUp()
        db = sqlite3.connect(self.db)  # the chat list shows both rows the same way
        db.execute("INSERT INTO ZWACHATSESSION (Z_PK, ZPARTNERNAME, ZCONTACTJID, ZSESSIONTYPE, "
                   "ZHIDDEN, ZREMOVED) VALUES (9, 'Team  lunch', '120363000009@g.us', 1, 0, 0)")
        db.commit()
        db.close()
        p = self.run_wa("send", "120363000001@g.us", "--text", "hi")
        self.assertEqual(p.returncode, 2, p.stderr)
        db = sqlite3.connect(self.db)  # WhatsApp lets a group have no name
        db.execute("INSERT INTO ZWACHATSESSION (Z_PK, ZPARTNERNAME, ZCONTACTJID, ZSESSIONTYPE, "
                   "ZHIDDEN, ZREMOVED) VALUES (10, NULL, '120363000010@g.us', 1, 0, 0)")
        db.commit()
        db.close()
        p = self.run_wa("send", "120363000010@g.us", "--text", "hi")
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("has no name", p.stderr)
        self.assertIn("Try: name the group", p.stderr)

    def test_group_without_member_columns_is_exit_1(self):
        build_db(self.db + "2", drop="ZWAGROUPMEMBER.ZISACTIVE")
        p = self.run_wa("send", "Team Lunch", "--text", "hi", env_extra={"WA_DB": self.db + "2"})
        self.assertEqual(p.returncode, 1)
        self.assertIn("ZISACTIVE", p.stderr)

    def group_window(self, wa, pages=(("Team Lunch",),), page=0, draft="", takes_text=True,
                     back_lost=False, opens=None, switch_after_fill=False, garble=False,
                     lands_in=2, open_now=None, sends=True):
        """WhatsApp 27.1's window as wa sees it through Accessibility, for a group send.

        The chat list shows one page of rows at a time, labelled as WhatsApp does: direction
        marks, and ", N unread messages" on unread rows. The navigation bar's header button
        carries the open chat's name too, so a match outside the list would press the wrong
        thing. Delete makes WhatsApp take the composer's text into its own state, unless
        takes_text is False. With back_lost, every key is lost until WhatsApp is brought to
        the front, as on a real Mac some days. opens names the chat a row press really opens. switch_after_fill opens
        another chat once the text is in. garble makes Delete eat a real character too.
        Return sends what WhatsApp holds, as a row in chat session lands_in, unless sends is
        False. open_now names the chat already open: its header says so, and its row is
        plain text, as WhatsApp shows the open chat.
        Returns (fake AX, calls, composer).
        """
        calls, state, test = [], {"model": draft, "page": page, "front": False}, self

        def el(role, ident=None, desc=None, kids=(), **more):
            node = dict(more, AXRole=role, AXIdentifier=ident, AXDescription=desc,
                        AXChildren=list(kids))
            for k in node["AXChildren"]:
                k["AXParent"] = node
            return node
        rows = [[el("AXStaticText" if r == open_now else "AXButton", desc="\u200e" + r,
                    AXValue="last message") for r in pg] for pg in pages]
        chat_list = el("AXGroup", "ChatListView_TableView")
        header = el("AXButton", "NavigationBar_HeaderViewButton", desc=open_now or "Alice Smith")
        composer = el("AXTextArea", "ChatBar_ComposerTextView", AXValue=draft or None)
        button = el("AXButton")
        win = el("AXWindow", kids=[
            chat_list,
            el("AXGroup", "WDSNavigationBar", kids=[el("AXButton", desc="Team Lunch"), header]),
            el("AXGroup", kids=[composer, button])])

        def sync():
            chat_list["AXChildren"] = rows[state["page"]] if rows else []
            send = bool(state["model"])
            button.update(AXIdentifier="ChatBar_SendButton" if send else "ChatBar_VoiceMessageButton",
                          AXDescription="Send" if send else "\u200eVoice message",
                          AXHelp=None if send else "Double tap and hold to record, release to send.")
        sync()

        class FakeAX:
            walk, label = wa.AX.walk, wa.AX.label

            def trusted(self):
                return True

            def app(self, pid):
                return {"AXWindows": [win], "AXFocusedUIElement": composer}

            def get(self, node, attr):
                return node.get(attr)

            def press(self, node):
                listed = [r for pg in rows for r in pg]
                calls.append("press " + ("row" if node in listed else "other"))
                if node in listed:
                    header["AXDescription"] = opens or wa.UNREAD.sub(
                        "", node["AXDescription"].strip("\u200e"))
                return True

            def act(self, node, action):
                calls.append(action)
                step = 1 if action == "AXScrollDownByPage" else -1
                state["page"] = min(max(state["page"] + step, 0), len(rows) - 1)
                sync()
                return True

            def focus(self, node):
                return True

            def to_front(self):
                calls.append("front")
                state["front"] = True

            def set_value(self, node, text):
                calls.append("set %r" % text)
                node["AXValue"] = text
                return True

            def key(self, pid, code, command=False):
                calls.append("key %d" % code)
                if code == 51 and (state["front"] or not back_lost) and composer["AXValue"]:
                    composer["AXValue"] = composer["AXValue"][:-2 if garble else -1]
                    if takes_text:
                        state["model"] = composer["AXValue"]
                        sync()
                    if switch_after_fill and state["model"]:
                        header["AXDescription"] = "Alice Smith"

            def return_key(self, pid):
                calls.append("return")
                if sends and state["model"]:
                    db = sqlite3.connect(test.db)
                    db.execute("INSERT INTO ZWAMESSAGE (Z_PK, ZCHATSESSION, ZISFROMME, "
                               "ZMESSAGETYPE, ZMESSAGEDATE, ZTEXT) VALUES (100, ?, 1, 0, ?, ?)",
                               [lands_in, ago(0), state["model"]])
                    db.commit()
                    db.close()
                    composer["AXValue"], state["model"] = None, ""
                    sync()
        return FakeAX(), calls, composer

    def on_mac(self, wa, ax):
        """wa on a Mac whose WhatsApp window is ax, with no waiting."""
        real_run = subprocess.run

        def fake_run(cmd, *args, **kw):
            if cmd[0] == "/usr/bin/open":
                if cmd[1:] == ["-b", "net.whatsapp.WhatsApp"] and hasattr(ax, "to_front"):
                    ax.to_front()
                return subprocess.CompletedProcess(cmd, 0)
            return real_run(cmd, *args, **kw)
        wa.UI_WAIT, wa.SETTLE_WAIT, wa.READBACK_WAIT = 1, 0.2, 0.3
        stack = contextlib.ExitStack()
        for patch in (unittest.mock.patch.object(wa, "AX", lambda: ax),
                      unittest.mock.patch.object(wa, "whatsapp_pid", lambda: 1),
                      unittest.mock.patch.object(wa, "screen_locked", lambda: False),
                      unittest.mock.patch.object(wa.sys, "platform", "darwin"),
                      unittest.mock.patch.object(wa.subprocess, "run", fake_run),
                      unittest.mock.patch.object(wa.time, "sleep", lambda s: None),
                      unittest.mock.patch.dict(os.environ, self.env)):
            stack.enter_context(patch)
        return stack

    def open_group(self, wa, ax, text="hi all"):
        target = wa.send_target(wa.connect(self.db), "Team Lunch")
        with self.on_mac(wa, ax):
            return wa.open_chat(target, text)

    def group_main(self, wa, ax, argv):
        """wa.main on that Mac. Returns (exit code, stdout, stderr)."""
        out, err = unittest.mock.MagicMock(), unittest.mock.MagicMock()
        with self.on_mac(wa, ax), unittest.mock.patch("sys.stdout", out), \
                unittest.mock.patch("sys.stderr", err):
            code = wa.main(argv)
        return (code, "".join(c.args[0] for c in out.write.call_args_list),
                "".join(c.args[0] for c in err.write.call_args_list))

    def test_group_send_confirms_in_the_group_only(self):
        wa = load_wa()
        ax, calls, _ = self.group_window(wa)
        code, out, err = self.group_main(wa, ax, ["send", "Team Lunch", "--text", "hi all",
                                                  "--yes", "--json"])
        self.assertEqual(code, 0, err)
        self.assertEqual(calls, ["press row", "set 'hi all '", "key 51", "return"])
        got = json.loads(out)
        self.assertEqual((got["confirmed"], got["jid"], got["id"]), (True, "120363000001@g.us", 100))
        self.assertTrue(os.path.exists(os.path.join(self.home, ".wa", "last-send")))
        self.tearDown()
        self.setUp()
        db = sqlite3.connect(self.db)  # a person's @lid chat passes for a person, never a group
        db.execute("INSERT INTO ZWACHATSESSION (Z_PK, ZPARTNERNAME, ZCONTACTJID, ZSESSIONTYPE, "
                   "ZHIDDEN, ZREMOVED) VALUES (9, 'Someone', '1234@lid', 0, 0, 0)")
        db.commit()
        db.close()
        ax, calls, _ = self.group_window(wa, lands_in=9)
        code, _, err = self.group_main(wa, ax, ["send", "Team Lunch", "--text", "hi", "--yes"])
        self.assertEqual(code, 5, err)
        self.assertIn("wa read 120363000001@g.us", err)

    def test_group_check_fills_the_box_and_presses_nothing(self):
        wa = load_wa()
        ax, calls, composer = self.group_window(wa)
        code, out, err = self.group_main(wa, ax, ["send", "Team Lunch", "--text", "hi", "--check"])
        self.assertEqual(code, 0, err)
        self.assertIn("Ready: the message waits in the chat with Team Lunch", out)
        self.assertNotIn("return", calls)
        self.assertEqual(composer["AXValue"], "hi")
        self.assertFalse(os.path.exists(os.path.join(self.home, ".wa", "last-send")))

    def test_group_opens_from_the_chat_list_and_takes_the_text(self):
        wa = load_wa()
        ax, calls, _ = self.group_window(wa)
        _, pid, composer, button = self.open_group(wa, ax, "hi all")
        self.assertEqual(calls, ["press row", "set 'hi all '", "key 51"])
        self.assertEqual((composer["AXValue"], button["AXDescription"]), ("hi all", "Send"))

    def test_group_row_is_found_unread_and_off_screen(self):
        wa = load_wa()
        pages = (("Alice Smith", "Bob's Shop"), ("Carol",), ("Team Lunch, 3 unread messages",))
        ax, calls, _ = self.group_window(wa, pages=pages, page=1)
        self.open_group(wa, ax)
        self.assertEqual(calls[:5], ["AXScrollUpByPage", "AXScrollUpByPage",
                                     "AXScrollDownByPage", "AXScrollDownByPage", "press row"])

    def test_an_open_group_is_used_without_its_row(self):
        wa = load_wa()
        pages = (("Alice Smith",), ("Team Lunch",))
        ax, calls, composer = self.group_window(wa, pages=pages, open_now="Team Lunch")
        self.open_group(wa, ax, "hi all")
        self.assertEqual(calls, ["set 'hi all '", "key 51"])
        self.assertEqual(composer["AXValue"], "hi all")
        ax, calls, _ = self.group_window(wa, pages=pages, open_now="Team Lunch", draft="half")
        with self.assertRaises(wa.Fail) as e:
            self.open_group(wa, ax)
        self.assertEqual(e.exception.code, 3)
        self.assertEqual(calls, [])

    def test_a_lost_delete_is_pressed_again_then_with_whatsapp_in_front(self):
        wa = load_wa()
        ax, calls, composer = self.group_window(wa, back_lost=True)
        self.open_group(wa, ax, "hi all")
        self.assertEqual(calls, ["press row", "set 'hi all '", "key 51", "key 51", "front",
                                 "key 51"])
        self.assertEqual(composer["AXValue"], "hi all")

    def test_group_send_stops_before_typing_when_the_chat_is_not_right(self):
        wa = load_wa()
        for kw, code, said in (({"pages": (("Team Lunch 2",),)}, 3, "chat list does not show"),
                               ({"pages": ((),)}, 3, "chat list does not show"),
                               ({"draft": "half-written"}, 3, "already holds text"),
                               ({"opens": "Team Lunch 2"}, 1, "did not open")):
            ax, calls, _ = self.group_window(wa, **kw)
            with self.assertRaises(wa.Fail) as e:
                self.open_group(wa, ax)
            self.assertEqual(e.exception.code, code, kw)
            self.assertIn(said, e.exception.msg, kw)
            self.assertFalse([c for c in calls if c.startswith(("set", "key"))], kw)

    def test_group_send_stops_when_whatsapp_ignores_or_garbles_the_text(self):
        wa = load_wa()
        for kw in ({"takes_text": False}, {"garble": True}):
            ax, calls, composer = self.group_window(wa, **kw)
            code, _, err = self.group_main(wa, ax, ["send", "Team Lunch", "--text", "hi all",
                                                    "--yes"])
            self.assertEqual(code, 1, kw)
            self.assertIn("Nothing was sent", err, kw)
            self.assertNotIn("return", calls, kw)
            self.assertFalse(composer["AXValue"], kw)  # the box is left empty
            self.assertIsNone(wa.send_button(ax, 1), kw)  # for WhatsApp too
            self.assertFalse(os.path.exists(os.path.join(self.home, ".wa", "last-send")), kw)

    def test_group_send_leaves_another_chat_alone(self):
        wa = load_wa()
        ax, calls, composer = self.group_window(wa, switch_after_fill=True)
        code, _, err = self.group_main(wa, ax, ["send", "Team Lunch", "--text", "hi", "--yes"])
        self.assertEqual(code, 1, err)
        self.assertIn("Another chat opened", err)
        self.assertEqual(calls, ["press row", "set 'hi '", "key 51"])  # no cleanup, no Return

    def test_send_confirms_by_reading_the_message_back(self):
        code, out, err, calls = self.in_process(
            ["send", "Alice Smith", "--text", "Hello  there\n", "--yes", "--json"],
            wrote=(1, "Hello  there"))
        self.assertEqual(code, 0, err)
        got = json.loads(out)
        self.assertEqual((got["sent"], got["confirmed"], got["id"]), (True, True, 100))
        self.assertEqual(calls, ["open +6611111111", "return"])
        self.assertEqual(got["via"], "the Return key")
        self.assertTrue(os.path.exists(os.path.join(self.home, ".wa", "last-send")))

    def test_falls_back_to_return_key_only_while_the_text_waits(self):
        for works, want in (("button", ["return", "button"]),
                            ("front", ["return", "button", "front"])):
            self.tearDown()
            self.setUp()
            code, out, err, calls = self.in_process(
                ["send", "+6611111111", "--text", "hi", "--yes", "--json"],
                wrote=(1, "hi"), works=works)
            self.assertEqual(code, 0, err)
            self.assertEqual(calls[1:], want)

    def test_nothing_works_is_exit_1_and_the_box_is_emptied(self):
        code, _, err, calls = self.in_process(["send", "+6611111111", "--text", "hi", "--yes"],
                                              works=None)
        self.assertEqual(code, 1)
        self.assertEqual(calls[1:], ["return", "button", "front", "fill ''"])
        self.assertIn("Nothing was sent", err)
        self.assertIn("wa emptied the message box", err)
        self.assertFalse(os.path.exists(os.path.join(self.home, ".wa", "last-send")))

    def test_text_never_waits_in_a_group_box_after_every_press_fails(self):
        wa = load_wa()
        ax, calls, composer = self.group_window(wa, sends=False)
        code, _, err = self.group_main(wa, ax, ["send", "Team Lunch", "--text", "hi all", "--yes"])
        self.assertEqual(code, 1, err)
        self.assertIn("wa emptied the message box", err)
        self.assertEqual(calls[-2:], ["set ' '", "key 51"])
        self.assertFalse(composer["AXValue"])
        self.assertIsNone(wa.send_button(ax, 1))  # WhatsApp let go of the text too

    def test_a_row_while_the_box_keeps_the_text_is_exit_5_with_one_press(self):
        code, _, err, calls = self.in_process(["send", "+6611111111", "--text", "hi", "--yes"],
                                              wrote=(1, "hi"), empties=False)
        self.assertEqual(code, 5, err)
        self.assertEqual(calls[1:], ["return", "fill ''"])
        self.assertIn("still holds the text", err)
        self.assertTrue(os.path.exists(os.path.join(self.home, ".wa", "last-send")))

    def test_a_slow_send_is_never_pressed_twice(self):
        # WhatsApp takes 5 s to write the row and let go of the text, longer than one look.
        code, out, err, calls = self.in_process(
            ["send", "+6611111111", "--text", "hi", "--yes", "--json"], wrote=(1, "hi"), lag=5)
        self.assertEqual(code, 0, err)
        self.assertEqual(calls[1:], ["return"])
        self.assertEqual(json.loads(out)["id"], 100)

    def test_a_message_from_another_device_is_not_taken_for_wa_send(self):
        # The user sends the same text from their phone while wa opens the chat, and
        # WhatsApp for Mac sends nothing.
        code, _, err, calls = self.in_process(["send", "+6611111111", "--text", "hi", "--yes"],
                                              works=None, linked=(1, "hi"))
        self.assertEqual(code, 1, err)
        self.assertEqual(calls[1:], ["return", "button", "front", "fill ''"])
        self.assertIn("Nothing was sent", err)

    def test_read_back_and_composer_need_the_exact_text(self):
        code, _, err, _ = self.in_process(["send", "+6611111111", "--text", "hi\nall", "--yes"],
                                          wrote=(1, "hi all"))
        self.assertEqual(code, 5, err)
        self.assertIn("not in the database", err)
        wa = load_wa()

        class Box:
            def __init__(self, value):
                self.el = {"AXRole": "AXTextArea", "AXValue": value}

            def app(self, pid):
                return {"AXFocusedUIElement": self.el, "AXWindows": []}

            def get(self, el, attr):
                return el.get(attr)
        self.assertIsNone(wa.find_composer(Box("hi all"), 1, "hi\nall")[0])
        self.assertIsNone(wa.find_composer(Box("hi  all"), 1, "hi all")[0])
        box = Box("hi\r\nall ")
        self.assertIs(wa.find_composer(box, 1, " hi\nall")[0], box.el)

    def test_yes_must_be_spelled_out(self):
        for flag in ("--y", "--ye"):
            code, _, _, calls = self.in_process(["send", "+6611111111", "--text", "hi", flag])
            self.assertEqual((code, calls), (2, []), flag)

    def test_a_send_already_running_blocks_a_second_one(self):
        import fcntl
        os.makedirs(os.path.join(self.home, ".wa"))
        with open(os.path.join(self.home, ".wa", "last-send.lock"), "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            code, _, err, calls = self.in_process(["send", "+6611111111", "--text", "hi", "--yes"])
            self.assertEqual((code, calls), (2, []))
            self.assertIn("another wa send", err)
        code, _, err, _ = self.in_process(["send", "+6611111111", "--text", "hi", "--yes"],
                                          wrote=(1, "hi"))
        self.assertEqual(code, 0, err)
        with open(os.path.join(self.home, ".wa", "last-send.lock"), "a") as after:
            fcntl.flock(after, fcntl.LOCK_EX | fcntl.LOCK_NB)  # wa let go of the lock

    def test_check_opens_the_chat_and_presses_nothing(self):
        wa = load_wa()
        with unittest.mock.patch.object(wa, "check_chat",
                                        lambda t, text, out: (dict(out, checked=True), str)), \
                unittest.mock.patch.object(wa, "press_send", lambda *x: self.fail("pressed")), \
                unittest.mock.patch.dict(os.environ, self.env), \
                unittest.mock.patch("sys.stdout") as out, unittest.mock.patch("sys.stderr"):
            code = wa.main(["send", "+6611111111", "--text", "hi", "--check", "--json"])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out.write.call_args_list[0].args[0])["checked"])

    def test_check_and_yes_do_not_mix(self):
        p = self.run_wa("send", "+6611111111", "--text", "hi", "--yes", "--check")
        self.assertEqual(p.returncode, 2)

    def test_send_not_in_database_is_exit_5_and_still_counts(self):
        # The composer let go of the text, but no row came: one press only, then exit 5.
        code, _, err, calls = self.in_process(["send", "+6611111111", "--text", "hi", "--yes"])
        self.assertEqual(code, 5)
        self.assertEqual(calls[1:], ["return"])
        self.assertIn("not in the database", err)
        self.assertIn("wa read +6611111111", err)
        self.assertTrue(os.path.exists(os.path.join(self.home, ".wa", "last-send")))

    def test_send_that_lands_in_another_chat_is_exit_5(self):
        code, _, err, _ = self.in_process(["send", "+6611111111", "--text", "hi", "--yes"],
                                          wrote=(4, "hi"))
        self.assertEqual(code, 5)
        self.assertIn("Alice Wong", err)

    def test_a_second_send_within_the_gap_is_refused(self):
        code, _, err, calls = self.in_process(["send", "+6611111111", "--text", "hi", "--yes"],
                                              gap_stamp=True)
        self.assertEqual((code, calls), (2, []))
        self.assertIn("one message at a time", err)

    def test_send_off_mac_without_host_or_access_sends_nothing(self):
        if sys.platform == "darwin":
            self.skipTest("off-Mac path")
        p = self.run_wa("send", "+6611111111", "--text", "hi", "--yes")
        self.assertEqual(p.returncode, 3)
        self.assertIn("needs WhatsApp for Mac", p.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.home, ".wa", "last-send")))

    def test_over_ssh_send_reads_the_text_file_here_and_forwards_it(self):
        bindir = os.path.join(self.tmp.name, "fakebin")
        os.makedirs(bindir)
        argv_log = os.path.join(self.tmp.name, "remote-argv")
        fake = os.path.join(bindir, "ssh")
        with open(fake, "w") as f:
            f.write('#!/bin/sh\nwhile [ "$1" != "--" ]; do shift; done\nshift 2\n'
                    'printf %%s "$1" > "%s"\nexport WA_DB="$FAKE_WA_DB"\nexec sh -c "$1"\n'
                    % argv_log)
        os.chmod(fake, 0o755)
        msg = os.path.join(self.tmp.name, "only-here.txt")
        with open(msg, "w") as f:
            f.write("-starts with a dash")
        env = {"WA_DB": None, "WA_LOCAL": None, "WA_HOST": "my-mac", "FAKE_WA_DB": self.db,
               "PATH": bindir + os.pathsep + os.environ["PATH"]}
        p = self.run_wa("send", "--text-file", msg, "+6611111111", env_extra=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("Text: -starts with a dash", p.stdout)
        self.assertEqual(p.stderr.count("Not sent."), 1)
        remote = shlex.split(open(argv_log).read())
        self.assertNotIn(msg, " ".join(remote))
        self.assertEqual(remote[-4:], ["send", "--text=-starts with a dash", "--", "+6611111111"])

    def test_launched_send_refuses_text_file(self):
        secret = os.path.join(self.tmp.name, "secret.txt")
        with open(secret, "w") as f:
            f.write("private")
        p = self.run_wa("send", "+6611111111", "--text-file", secret,
                        env_extra={"WA_LAUNCHED": "1", "WA_LOCAL": "1"})
        self.assertEqual(p.returncode, 2)
        self.assertNotIn("private", p.stdout + p.stderr)

    def test_composer_and_send_button_matching(self):
        wa = load_wa()
        for label in ("Send", "send message", "AXSend Send"):
            self.assertTrue(wa.SEND_WORDS.search(label), label)
        for label in ("Send voice message", "Send sticker", "Sender info", "Attach",
                      "Voice message ChatBar_VoiceMessageButton Double tap and hold to "
                      "record, release to send or slide left to cancel."):
            self.assertFalse(wa.SEND_WORDS.search(label), label)
        self.assertEqual(wa.norm(" a\n b  c "), "a b c")


LAUNCHER_SRC = os.path.join(os.path.dirname(os.path.abspath(WA)), "..", "launcher",
                            "wa-launch.c")
CLT_PYTHON = "/Library/Developer/CommandLineTools/usr/bin/python3"


def clt_python_paths():
    """The real Python binary and stdlib folder install.sh pins."""
    out = subprocess.check_output([CLT_PYTHON, "-I", "-S", "-c", "import os, sys, sysconfig; "
                                   "print(os.path.realpath(sys.executable)); "
                                   "print(sysconfig.get_paths()['stdlib'])"], text=True)
    return out.split()


@unittest.skipUnless(sys.platform == "darwin" and shutil.which("cc")
                     and os.path.exists(CLT_PYTHON), "macOS with Command Line Tools only")
class LauncherTest(unittest.TestCase):
    """wa-launch, compiled for real. The green path needs passwordless sudo (CI has it)."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.python, cls.pylib = clt_python_paths()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def build(self, script, python=None, pylib=None):
        python, pylib = python or self.python, pylib or self.pylib
        out = os.path.join(self.tmp.name, "wa-launch-%d" % abs(hash((script, python, pylib))))
        subprocess.run(["cc", "-O2", "-Wall", "-Wextra", "-Werror",
                        '-DWA_SCRIPT="%s"' % script, '-DWA_PYTHON="%s"' % python,
                        '-DWA_PYLIB="%s"' % pylib, "-o", out, LAUNCHER_SRC], check=True)
        return out

    def run_launcher(self, exe, *args, env=None):
        return subprocess.run([exe] + list(args), capture_output=True, text=True, timeout=30,
                              env=env if env is not None else dict(os.environ))

    def assert_refuses(self, exe, path):
        p = self.run_launcher(exe, "--version")
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("refusing to run", p.stderr)
        self.assertIn(path, p.stderr)

    def test_refuses_a_script_you_could_edit(self):
        script = os.path.join(self.tmp.name, "wa")
        shutil.copy(WA, script)
        self.assert_refuses(self.build(script), os.path.realpath(self.tmp.name).split("/")[-1])

    def test_refuses_a_python_you_could_edit(self):
        python = os.path.join(self.tmp.name, "python3")
        shutil.copy(self.python, python)
        self.assert_refuses(self.build("/usr/local/libexec/wa/wa", python=python), python)

    def test_refuses_a_python_library_you_could_edit(self):
        pylib = os.path.join(self.tmp.name, "lib")
        os.makedirs(os.path.join(pylib, "lib-dynload"), exist_ok=True)
        self.assert_refuses(self.build("/usr/local/libexec/wa/wa", pylib=pylib), pylib)

    def test_runs_root_owned_wa_with_a_cleared_environment(self):
        if subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode != 0:
            self.skipTest("needs passwordless sudo to make a root-owned folder")
        folder = "/usr/local/libexec/wa-test-%d" % os.getpid()
        subprocess.run(["sudo", "install", "-d", "-o", "root", "-g", "wheel", "-m", "755",
                        "/usr/local/libexec", folder], check=True)
        try:
            subprocess.run(["sudo", "install", "-o", "root", "-g", "wheel", "-m", "644", WA,
                            folder + "/wa"], check=True)
            exe = self.build(folder + "/wa")
            p = self.run_launcher(exe, "--version")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertRegex(p.stdout, r"^wa \d{4}\.")
            # A fixture database in WA_DB must not reach wa: the launcher clears the
            # environment, so wa looks in this user's own WhatsApp folder instead.
            fixture = os.path.join(self.tmp.name, "ChatStorage.sqlite")
            build_db(fixture)
            env = dict(os.environ, WA_DB=fixture, WA_HOST="", PYTHONPATH="/nowhere")
            p = self.run_launcher(exe, "status", "--json", env=env)
            self.assertNotEqual(p.returncode, 0, p.stdout)
            self.assertNotIn(fixture, p.stdout + p.stderr)
            # The granted process never writes a file.
            for args in (["media", "1"], ["usage"]):
                p = self.run_launcher(exe, *args)
                self.assertEqual(p.returncode, 2, args)
                self.assertIn("only reads", p.stderr)
            # Root-owned is not enough: a folder your group can write is refused too.
            subprocess.run(["sudo", "chmod", "775", folder], check=True)
            p = self.run_launcher(exe, "--version")
            self.assertEqual(p.returncode, 3, p.stdout)
            self.assertIn("refusing to run", p.stderr)
        finally:
            subprocess.run(["sudo", "rm", "-rf", folder], check=True)


class MadeUpNumbersTest(unittest.TestCase):
    """The repo is public, so every phone number in it must be obviously made up."""

    # +1 NPA 555-01xx numbers are reserved for fiction; 66 and one repeated digit are fixtures.
    MADE_UP = re.compile(r"1?\d{3}55501\d\d|66(\d)\1*")
    NUMBER = re.compile(r"(?<![\w+])[+0]\d[\d ().-]{6,}\d|\d+(?=@s\.whatsapp\.net)")

    def test_no_real_looking_numbers(self):
        root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        paths = [os.path.join(root, "README.md")]
        for top in ("bin", "docs", "launcher", "skills", "tests", ".claude-plugin"):
            for folder, _, files in os.walk(os.path.join(root, top)):
                paths += [os.path.join(folder, name) for name in files]
        found = []
        for path in paths:
            with open(path, "rb") as f:
                data = f.read()
            if b"\0" in data:  # a compiled file
                continue
            for m in self.NUMBER.finditer(data.decode("utf-8", "replace")):
                if not self.MADE_UP.fullmatch(re.sub(r"\D", "", m.group()).lstrip("0")):
                    found.append("%s: %s" % (os.path.relpath(path, root), m.group()))
        self.assertEqual(found, [], "use a made-up number like +1 202 555 0100")


if __name__ == "__main__":
    unittest.main(verbosity=1)

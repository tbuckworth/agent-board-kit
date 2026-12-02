"""The Mail tab's mailbox: the message store, transmit keeping each mail before sending it, the sent columns, the
References of an answer, Alex's flags and the rules on them, the mailbox commands, replies written in the tab (with the
files he attaches) and the daemon routing them as his mail, the files put where the agent can open them, the backfill
and the backup. Gmail is the boundary (fakes.fake_gmail), and SSH to the Mac (subprocess.run, answered by the Mac's own
agent-mail rpc run here); the store, routing and composing are real."""
import argparse
import base64
import contextlib
import email
import email.policy
import gzip
import io
import json
import os
import shlex
import sqlite3
import stat
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import isolate_state  # noqa: E402,F401  (temporary state dirs; before agentmail)
from test_remote import Base, CFG, CFG_FILE, MAC_FILE, SID  # noqa: E402
from test_groups import A, OWNER as OWNER_ACTOR, Base as GroupBase  # noqa: E402
import fakes  # noqa: E402
import pictures  # noqa: E402
import homes  # noqa: E402
from scripts import load_script  # noqa: E402
from agentmail import (alerts, backup, cli, config, deliver, groupmail, mailbox, mailroom, mailview,  # noqa: E402
                       messages, outbound, recovery, registry, remote, replyfiles, review, routing, rpc, store)
from agentmail.store import Store  # noqa: E402

OWNER = CFG["allowlist"][0]
HOST = CFG["host_id"]
KEY = "k" * 20
INFO = dict(ok=True, cost=0, turns=1, duration_s=1, error="", result="done")
DAY = 86400
PNG = pictures.png(1600, 900)
MAC_SID = "87654321-4321-4321-8321-cba987654321"


def b64(data):
    return base64.b64encode(data).decode()


def no_agent_env():
    """The environment with none of an agent session's markers, as the board runs agent-mail."""
    return mock.patch.dict(os.environ, {k: v for k, v in os.environ.items() if k not in cli.AGENT_ENV}, clear=True)


class MessageStore(unittest.TestCase):
    def setUp(self):
        homes.patch(self, config, "MESSAGES_DIR", homes.temp_dir(self) / "messages")

    def test_a_message_is_kept_once_under_its_sha256_owner_only_and_read_back(self):
        raw = b"Subject: hi\r\n\r\nbody\r\n"
        sha = messages.keep(raw)
        path = config.MESSAGES_DIR / sha[:2] / (sha + ".eml")
        self.assertEqual(path.read_bytes(), raw)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        for folder in (path.parent, config.MESSAGES_DIR):
            self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        before = path.stat().st_mtime_ns
        self.assertEqual(messages.keep(raw), sha)
        self.assertEqual(path.stat().st_mtime_ns, before)
        self.assertEqual(messages.load(sha), raw)
        self.assertEqual([p.name for p in path.parent.iterdir()], [path.name])   # no temp file left

    def test_a_damaged_message_or_a_bad_name_is_refused(self):
        sha = messages.keep(b"one")
        messages.path_in(config.MESSAGES_DIR, sha).write_bytes(b"two")
        with self.assertRaisesRegex(ValueError, "damaged"):
            messages.load(sha)
        for bad in ("../../etc/passwd", "AB" * 32, ""):
            with self.assertRaisesRegex(ValueError, "not a message sha256"):
                messages.load(bad)


class Mailbox(Base):
    """A desktop mailroom with one live session, mailtab, whose mail goes through transmit to a fake Gmail that puts
    each new mail in a thread of its own (tN) with Gmail id gN and Message-ID <gN@mail.gmail.com>."""

    def setUp(self):
        super().setUp()
        homes.patch(self, config, "MESSAGES_DIR", homes.temp_dir(self) / "messages")
        homes.patch(self, mailbox, "gmail", self.fake)
        self.raws = []
        self.fake.get_metadata.side_effect = lambda svc, gid, names: {
            "payload": {"headers": [{"name": "Message-ID", "value": "<%s@mail.gmail.com>" % gid}]}}
        self.sess = self.st.session_for("claude", SID, "mailtab", origin_host=HOST)
        self.remote_call = remote.call

        # SSH is a network boundary. Tests without a peer fixture have no current remote names; SenderNames
        # restores the real transport and supplies its own SSH peer when exercising name resolution remotely.
        def without_peer(cfg, host, payload, timeout=None):
            return [] if payload.get("op") == "session-names" else self.remote_call(cfg, host, payload, timeout)

        homes.patch(self, remote, "call", without_peer)

    def send(self, svc, raw, thread_id=None):
        self.raws.append(raw)
        self.sent.append((email.message_from_bytes(raw, policy=email.policy.default), thread_id))
        n = len(self.sent)
        return {"id": "g%d" % n, "threadId": thread_id or "t%d" % n}

    def agent_mail(self, subject="Run A results", text="The run finished.", to=OWNER, cc=None, sess="mailtab",
                   inb=None, files=(), at=None):
        """A mail from session sess ("mailtab", another sessions row, or None: unrouted) through transmit, in reply to
        inbound row inb if given, its sent time set to at if given. Returns its sent row."""
        row = self.sess if sess == "mailtab" else sess
        subject = routing.tag_subject(subject, row["tag"]) if row else subject
        outbound.transmit(self.ctx, row, to, cc, subject, outbound.Mail(text, None, [], list(files)), inb)
        sent_id = self.st.max_sent_id()
        if at is not None:
            self.st.con.execute("update sent set sent_at=? where id=?", (at, sent_id))
        return self.st.con.execute("select * from sent where id=?", (sent_id,)).fetchone()

    def his_mail(self, thread, text="Thanks.", at=None, gid="in1"):
        """An email of Alex's in thread, as the daemon records one it delivered. Returns its inbound row."""
        i = self.st.record_inbound(gmail_id=gid, thread_id=thread, message_id="<%s@mail.gmail.com>" % gid,
                                   from_addr=OWNER, from_name="Alex", subject="Re: Run A results", received_at=at,
                                   action="delivered", body=text)
        return self.st.inbound(i)

    def listed(self, box="all", query=None, now=2e9):
        return {t["id"]: t for t in mailbox.list_threads(self.st, CFG, box, query, 100, now)["threads"]}

    def mark(self, threads, op, upto=None, until=None, now=2e9):
        return mailbox.mark(self.st, CFG, threads, op, upto, until, now)["threads"]

    def answer(self, thread, text="Looks good.", key=KEY, files=()):
        with no_agent_env():
            return mailbox.answer(self.st, CFG, thread, key, text, list(files))

    def main(self, argv, stdin="", env=None):
        """(exit code, stdout, stderr) of agent-mail argv with stdin redirected from a file holding stdin, outside an
        agent session unless env sets one's markers."""
        path = homes.temp_dir(self) / "stdin"
        path.write_text(stdin)
        with no_agent_env(), mock.patch.dict(os.environ, env or {}), open(path) as fh, \
                mock.patch("sys.stdin", fh), contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            try:
                code = self.am.main(argv)
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()


class SenderNames(Mailbox):
    def setUp(self):
        super().setUp()
        homes.patch(self, remote, "call", self.remote_call)

    def transcript(self, *rows):
        path = self.homes.default / "projects" / "project" / (rows[0]["sessionId"] + ".jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
        return path

    def assert_sender(self, sent, label):
        thread = sent["thread_id"]
        self.assertEqual(self.listed()[thread]["agents"], [label])
        self.assertIn(thread, self.listed(query=label))
        shown = mailbox.show(self.st, CFG, thread, 2e9)
        self.assertEqual(shown["messages"][0]["from"], label)
        self.assertIn(label, shown["document"])

    def test_native_rename_updates_old_mail_without_another_send_or_content_change(self):
        for cli_name in ("claude", "codex"):
            with self.subTest(cli=cli_name):
                sess = self.st.session_for(cli_name, SID, "original", origin_host=HOST)
                sent = self.agent_mail(sess=sess)
                raw = messages.load(sent["eml"])
                if cli_name == "claude":
                    self.homes.claude(SID, name="renamed")
                else:
                    self.homes.codex(SID, name="renamed", live=False)
                self.assert_sender(sent, "renamed (%s)" % cli_name)
                self.assertEqual(dict(self.st.sent_row(sent["id"])), dict(sent))
                self.assertEqual(messages.load(sent["eml"]), raw)
                self.assertIn(b"original", raw)
                matched, _ = routing.match(self.st, {"in-reply-to": sent["message_id"]}, None, CFG["account"])
                self.assertEqual((matched["origin_host"], matched["cli"], matched["session_id"], matched["tag"]),
                                 (HOST, cli_name, SID, sess["tag"]))

    def test_reused_names_other_clis_and_other_hosts_keep_their_own_attribution(self):
        old = self.agent_mail()
        self.homes.claude(SID, name="new name")
        self.homes.claude(MAC_SID, name="mailtab")  # the old name now belongs to someone else
        replacement = self.agent_mail(sess=self.st.session_for("claude", MAC_SID, "replacement", origin_host=HOST))
        same_id = self.agent_mail(sess=self.st.session_for("codex", SID, "codex name", origin_host=HOST))
        other_host = self.agent_mail(sess=self.st.session_for("claude", SID, "remote name", origin_host="elsewhere"))
        self.assert_sender(old, "new name (claude)")
        self.assert_sender(replacement, "mailtab (claude)")
        self.assert_sender(same_id, "codex name (codex)")
        self.assert_sender(other_host, "remote name (claude@elsewhere)")

    def test_missing_names_group_and_system_senders_remain_readable(self):
        named = self.agent_mail()
        unnamed = self.agent_mail(sess=self.st.session_for("codex", SID, origin_host=HOST))
        self.homes.codex(SID, title="An automatic title is not a rename", live=False)
        group = self.agent_mail(sess=self.st.session_for(routing.GROUP_CLI, SID, "Mail group", origin_host=HOST))
        orchestrator = self.agent_mail(sess=self.st.session_for("orchestrator", SID, "runner", origin_host=HOST))
        unrouted = self.agent_mail(sess=None)
        self.assert_sender(named, "mailtab (claude)")
        self.assert_sender(unnamed, SID[:8] + " (codex)")
        self.assert_sender(group, "group Mail group")
        self.assert_sender(orchestrator, "orchestrator")
        self.assert_sender(unrouted, "mailroom")

    def test_exited_claude_uses_persisted_native_rename_then_keeps_last_observed_name(self):
        sent = self.agent_mail()
        transcript = self.transcript(
            {"type": "custom-title", "sessionId": SID, "customTitle": "first name"},
            {"type": "agent-name", "sessionId": SID, "agentName": "last name"},
            {"type": "user", "sessionId": SID, "message": {"content": "x" * 100000}},
        )
        self.assert_sender(sent, "last name (claude)")
        transcript.unlink()
        # Native metadata can be pruned after an exit. The mailbox keeps the name it already observed.
        self.assert_sender(sent, "last name (claude)")

    def test_codex_rename_index_covers_archived_threads_outside_the_recent_session_list(self):
        sent = self.agent_mail(sess=self.st.session_for("codex", SID, "old name", origin_host=HOST))
        self.homes.codex(SID, name="archived name", live=False)
        with sqlite3.connect(self.homes.codex_home / "state_5.sqlite") as con:
            con.execute("update threads set archived=1 where id=?", (SID,))
        self.assert_sender(sent, "archived name (codex)")

    def test_mail_from_before_the_message_store_uses_current_labels_too(self):
        self.st.record_sent(self.sess["tag"], "legacy", "legacy-thread", "<legacy@test>", OWNER,
                            routing.tag_subject("Legacy", self.sess["tag"]), cc_addr=None, body=None,
                            eml=None, attachments=None)
        self.homes.claude(SID, name="current name")
        self.assert_sender(self.st.sent_row(self.st.max_sent_id()), "current name (claude)")

    def test_many_messages_read_native_metadata_once_per_cli(self):
        for _ in range(8):
            self.agent_mail()
        self.homes.claude(SID, name="renamed")
        with mock.patch.object(registry, "claude_sessions", wraps=registry.claude_sessions) as read:
            listed = self.listed()
        self.assertTrue(all(t["agents"] == ["renamed (claude)"] for t in listed.values()))
        read.assert_called_once()

    def test_remote_native_names_are_batched_by_host_and_remembered_when_it_is_offline(self):
        local = self.agent_mail()
        self.homes.claude(SID, name="desktop name")
        mac_claude = self.st.session_for("claude", SID, "old mac name", origin_host="mac")
        mac_codex = self.st.session_for("codex", SID, "old codex name", origin_host="mac")
        remote_mails = [self.agent_mail(sess=s) for s in (mac_claude, mac_codex, mac_claude)]
        with self.homes.active():
            peer = homes.Homes(self, cfg=MAC_FILE)
            peer.claude(SID, name="Mac Claude")
            peer.codex(SID, name="Mac Codex", live=False)
            (peer.default / "sessions" / "damaged.json").write_text("{")
        requests = []

        # SSH is the network boundary. Execute the peer's real RPC and native metadata readers in its own homes.
        def ssh(_cmd, **kwargs):
            requests.append(json.loads(kwargs["input"]))
            with peer.active(), contextlib.redirect_stderr(io.StringIO()) as peer_err:
                response = rpc.serve(outbound.Context(dict(config.DEFAULTS, **MAC_FILE)), kwargs["input"])
            return mock.Mock(returncode=0, stdout=response, stderr=peer_err.getvalue())

        with mock.patch.object(remote.subprocess, "run", side_effect=ssh), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            listed = self.listed()
            self.assertEqual(len(requests), 1)
            self.assertEqual(requests[0]["op"], "session-names")
            self.assertEqual(len(requests[0]["sessions"]), 2)
            self.assertEqual(listed[local["thread_id"]]["agents"], ["desktop name (claude)"])
            for sent, label in zip(remote_mails, ("Mac Claude (claude@mac)", "Mac Codex (codex@mac)",
                                                 "Mac Claude (claude@mac)")):
                self.assert_sender(sent, label)
        self.assertIn("damaged.json", err.getvalue())
        self.assertIn("skipped", err.getvalue())
        with mock.patch.object(time, "time", return_value=time.time() + 6), \
                mock.patch.object(remote.subprocess, "run", side_effect=subprocess.TimeoutExpired("ssh", 1)), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assert_sender(remote_mails[0], "Mac Claude (claude@mac)")
        self.assertIn("retaining last known names", err.getvalue())
        self.assertEqual(self.st.session_by_tag(mac_codex["tag"])["origin_host"], "mac")

    def test_old_peer_reports_unavailable_names_without_using_local_names(self):
        sent = self.agent_mail(sess=self.st.session_for("claude", SID, "last remote name", origin_host="mac"))
        self.homes.claude(SID, name="local collision")
        response = json.dumps({"protocol": remote.PROTOCOL, "ok": False, "error": "unsupported RPC operation"})
        with mock.patch.object(remote.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=response, stderr="")), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assert_sender(sent, "last remote name (claude@mac)")
        self.assertIn("unsupported RPC operation", err.getvalue())

    def test_peer_reader_failures_and_invalid_protocol_are_not_treated_as_offline(self):
        self.agent_mail(sess=self.st.session_for("codex", SID, "old name", origin_host="mac"))
        responses = (json.dumps({"protocol": remote.PROTOCOL, "ok": False, "error": "native metadata unreadable"}),
                     "not a JSON response")
        for response in responses:
            with self.subTest(response=response), mock.patch.object(
                    remote.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=response, stderr="")):
                with self.assertRaises(remote.RemoteError):
                    self.listed()

    def test_dead_claude_entry_does_not_hide_a_later_persisted_rename(self):
        sent = self.agent_mail()
        self.homes.claude(SID, name="stale entry", live=False)
        self.transcript({"type": "custom-title", "sessionId": SID, "customTitle": "final name"})
        self.assert_sender(sent, "final name (claude)")

    def test_only_an_unfinished_final_rename_record_is_skipped(self):
        sent = self.agent_mail()
        transcript = self.transcript({"type": "custom-title", "sessionId": SID, "customTitle": "known name"})
        with transcript.open("a") as fh:
            fh.write('{"type":"custom-title",')
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assert_sender(sent, "known name (claude)")
        self.assertIn("incomplete rename record", err.getvalue())
        with transcript.open("a") as fh:
            fh.write("\n")  # a completed corrupt record is a metadata error
        with self.assertRaisesRegex(ValueError, "rename record"):
            self.listed()

    def test_ambiguous_native_identity_is_an_error(self):
        self.agent_mail()
        self.homes.claude(SID, name="one live entry")
        self.homes.claude(SID, name="another live entry")
        with self.assertRaisesRegex(ValueError, "ambiguous.*" + SID):
            self.listed()

    def test_sender_names_preserve_identity_order_when_renames_leave_agents_unchanged(self):
        identities = (SID, MAC_SID, "00000000-0000-4000-8000-000000000001")
        names = ("alpha", "beta", "alpha")
        sessions = [self.st.session_for("claude", sid, name, origin_host=HOST)
                    for sid, name in zip(identities, names)]
        entries = [self.homes.claude(sid, name=name) for sid, name in zip(identities, names)]
        first = self.agent_mail(sess=sessions[0], at=10)
        thread = first["thread_id"]
        reply = self.his_mail(thread, at=15)
        for at, session in enumerate((sessions[1], sessions[2], sessions[0]), 20):
            self.agent_mail(sess=session, inb=reply, at=at)
        before = self.listed()[thread]
        self.assertEqual(before["agents"], ["alpha (claude)", "beta (claude)"])
        self.assertEqual(before["sender_names"], ["alpha (claude)", "beta (claude)", "alpha (claude)"])
        # Only the third author's native name changes: no new message and both distinct display labels remain.
        entry = json.loads(entries[2].read_text())
        entries[2].write_text(json.dumps(dict(entry, name="beta")))
        after = self.listed()[thread]
        self.assertEqual(after["sender_names"], ["alpha (claude)", "beta (claude)", "beta (claude)"])
        for key in ("last", "count", "agents", "newest"):
            self.assertEqual(after[key], before[key])
        shown = mailbox.show(self.st, CFG, thread, 2e9)
        self.assertEqual(shown["thread"]["sender_names"], after["sender_names"])
        self.assertEqual([m["from"] for m in shown["messages"] if not m["mine"]],
                         ["alpha (claude)", "beta (claude)", "beta (claude)", "alpha (claude)"])

    def test_sender_names_keep_system_and_group_identities_and_exclude_owner_messages(self):
        first = self.agent_mail(sess=None, at=10)
        thread = first["thread_id"]
        reply = self.his_mail(thread, at=15)
        for sid in (SID, MAC_SID):
            group = self.st.session_for(routing.GROUP_CLI, sid, "same title", origin_host=HOST)
            self.agent_mail(sess=group, inb=reply, at=20)
        self.agent_mail(sess=None, inb=reply, at=30)
        expected = ["mailroom", "group same title", "group same title"]
        self.assertEqual(self.listed()[thread]["sender_names"], expected)
        self.assertEqual(mailbox.show(self.st, CFG, thread, 2e9)["thread"]["sender_names"], expected)
        owner_only = self.his_mail("owner-only", at=40, gid="owner-only")
        self.assertEqual(self.listed()[owner_only["thread_id"]]["sender_names"], [])

    def test_counts_only_reads_never_resolve_names(self):
        self.agent_mail()
        self.agent_mail(sess=self.st.session_for("codex", SID, "remote", origin_host="mac"))
        for op in ("summary", "unread_kept"):
            with self.subTest(op=op), mock.patch.object(
                    registry, "session_names", side_effect=AssertionError("counts do not need native metadata")), \
                    mock.patch.object(remote, "call", side_effect=AssertionError("counts do not need SSH")):
                result = mailbox.summary(self.st, CFG, 2e9) if op == "summary" else \
                    mailbox.unread_kept(self.st, CFG, 0, 2e9)
                self.assertEqual(result, {"inbox": 2, "unread": 2, "read": []} if op == "summary" else (0, None))

    def test_exited_names_discover_transcripts_once_for_all_identities(self):
        for sid in (SID, MAC_SID, "00000000-0000-4000-8000-000000000001"):
            self.agent_mail(sess=self.st.session_for("claude", sid, "old", origin_host=HOST))
            self.transcript({"type": "custom-title", "sessionId": sid, "customTitle": "exited name"})
        with mock.patch.object(registry, "claude_homes", wraps=registry.claude_homes) as homes_read:
            listed = self.listed()
        self.assertTrue(all(t["agents"] == ["exited name (claude)"] for t in listed.values()))
        self.assertLessEqual(homes_read.call_count, 2)  # Registry and transcript discovery, independent of authors.

    def test_offline_peer_backoff_is_shared_by_separate_store_connections(self):
        sent = self.agent_mail(sess=self.st.session_for("codex", SID, "remote", origin_host="mac"))
        db = self.st.con.execute("pragma database_list").fetchone()[2]
        # SSH is a network boundary. Simulate its timeout; cache state and the next command's connection are real.
        with mock.patch.object(remote.subprocess, "run", side_effect=subprocess.TimeoutExpired("ssh", 1)) as ssh, \
                mock.patch.object(time, "time", return_value=1000) as now, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.listed()
            other = Store(db)
            try:
                mailbox.show(other, CFG, sent["thread_id"], 2e9)
            finally:
                other.con.close()
            self.assertEqual(ssh.call_count, 1)
            self.assertEqual(ssh.call_args.kwargs["timeout"], 1)
            now.return_value = 1031
            self.listed()
            self.assertEqual(ssh.call_count, 2)
        self.assertIn("retaining last known names", err.getvalue())

    def test_successful_peer_cache_expires_and_new_identities_invalidate_it(self):
        sent = self.agent_mail(sess=self.st.session_for("codex", SID, "old", origin_host="mac"))
        current_name = "new"

        # Only SSH is substituted. Name refresh, its persistent lease and thread rendering are real.
        def ssh_answer(_cmd, **_kwargs):
            return mock.Mock(returncode=0, stderr="", stdout=json.dumps({
                "protocol": remote.PROTOCOL, "ok": True,
                "result": [{"cli": "codex", "id": SID, "name": current_name}]}))

        with mock.patch.object(remote.subprocess, "run", side_effect=ssh_answer) as ssh, \
                mock.patch.object(time, "time", return_value=1000) as now:
            self.assert_sender(sent, "new (codex@mac)")
            self.assertEqual(ssh.call_count, 1)
            current_name = "newer"
            self.assert_sender(sent, "new (codex@mac)")
            now.return_value = 1006
            self.assert_sender(sent, "newer (codex@mac)")
            self.assertEqual(ssh.call_count, 2)
            self.agent_mail(sess=self.st.session_for("codex", MAC_SID, "another", origin_host="mac"))
            self.listed()
            self.assertEqual(ssh.call_count, 3)

    def test_a_prefetch_during_another_process_refresh_does_not_start_more_ssh(self):
        sent = self.agent_mail(sess=self.st.session_for("codex", SID, "old", origin_host="mac"))
        db = self.st.con.execute("pragma database_list").fetchone()[2]
        prefetched = []

        # Only SSH is substituted. Reenter through a separate DB connection while the first peer call is in flight.
        def ssh_answer(_cmd, **_kwargs):
            if not prefetched:
                prefetched.append(True)
                other = Store(db)
                try:
                    prefetched.append(mailbox.show(other, CFG, sent["thread_id"], 2e9))
                finally:
                    other.con.close()
            return mock.Mock(returncode=0, stderr="", stdout=json.dumps({
                "protocol": remote.PROTOCOL, "ok": True,
                "result": [{"cli": "codex", "id": SID, "name": "renamed"}]}))

        with mock.patch.object(remote.subprocess, "run", side_effect=ssh_answer) as ssh:
            self.assert_sender(sent, "renamed (codex@mac)")
        self.assertEqual(ssh.call_count, 1)
        self.assertEqual(prefetched[1]["thread"]["sender_names"], ["old (codex@mac)"])

    def test_expired_refresh_owner_cannot_finish_a_newer_claim(self):
        db = self.st.con.execute("pragma database_list").fetchone()[2]
        token = self.st.claim_refresh("fixture", "identities", 1000, 5)
        other = Store(db)
        try:
            self.assertIsNone(other.claim_refresh("fixture", "identities", 1000, 5))
            newer = other.claim_refresh("fixture", "identities", 1006, 5)
            self.st.finish_name_refresh("fixture", token, 9999, names={})
            self.assertEqual(json.loads(other.get_meta("fixture"))["next"], 1011)
            other.finish_name_refresh("fixture", newer, 1010, names={})
            self.assertIsNotNone(self.st.claim_refresh("fixture", "identities", 1010, 5))
        finally:
            other.con.close()

    def test_expired_remote_result_does_not_overwrite_a_newer_observation(self):
        sent = self.agent_mail(sess=self.st.session_for("codex", SID, "old", origin_host="mac"))
        db = self.st.con.execute("pragma database_list").fetchone()[2]
        in_flight = []

        # SSH is the boundary. Pause the first observation while a newer process takes over its expired lease.
        def ssh_answer(_cmd, **_kwargs):
            name = "newer"
            if not in_flight:
                in_flight.append(True)
                now.return_value = 1006
                other = Store(db)
                try:
                    mailbox.show(other, CFG, sent["thread_id"], 2e9)
                finally:
                    other.con.close()
                name = "stale"
            return mock.Mock(returncode=0, stderr="", stdout=json.dumps({
                "protocol": remote.PROTOCOL, "ok": True,
                "result": [{"cli": "codex", "id": SID, "name": name}]}))

        with mock.patch.object(time, "time", return_value=1000) as now, \
                mock.patch.object(remote.subprocess, "run", side_effect=ssh_answer) as ssh:
            self.listed()
            self.assertEqual(self.st.session_by_tag(sent["tag"])["session_name"], "newer")
            self.assert_sender(sent, "newer (codex@mac)")
        self.assertEqual(ssh.call_count, 2)

    def test_remote_reader_errors_are_never_hidden_by_the_refresh_cache(self):
        self.agent_mail(sess=self.st.session_for("codex", SID, "old", origin_host="mac"))
        result = mock.Mock(returncode=0, stderr="", stdout=json.dumps({
            "protocol": remote.PROTOCOL, "ok": False, "error": "native metadata unreadable"}))
        with mock.patch.object(remote.subprocess, "run", return_value=result) as ssh:
            for _ in range(2):
                with self.assertRaisesRegex(remote.RemoteOperationError, "native metadata unreadable"):
                    self.listed()
            self.assertEqual(ssh.call_count, 2)

    def test_remote_name_refresh_settings_reject_invalid_limits(self):
        for key, value in (("remote_names_seconds", -1), ("remote_names_retry_seconds", True),
                           ("remote_names_timeout", 0), ("remote_names_timeout", float("inf"))):
            with self.subTest(key=key, value=value), self.assertRaisesRegex(ValueError, key):
                outbound.mailbox_settings(dict(CFG, mailbox={key: value}))

    def test_repeated_recipient_headers_are_parsed_once_per_read(self):
        for _ in range(4):
            self.agent_mail()
        with mock.patch.object(mailbox, "getaddresses", wraps=mailbox.getaddresses) as parsed:
            self.assertEqual(len(self.listed()), 4)
        self.assertLessEqual(parsed.call_count, 1)


class ResearcherSwitch(Mailbox):
    def setUp(self):
        super().setUp()
        # The test runner itself may descend from Codex. The simulated Board command does not.
        homes.patch(self, cli, "agent_ancestor", lambda pid, stop=None: None)
        self.homes.claude(SID, name="mailtab")
        self.claude_payload = homes.researcher_install(self.homes.default, "claude", "0.7.0")
        homes.researcher_install(self.homes.codex_home, "codex", "0.7.1+codex.20261124")

    def toggle(self, sent, state):
        code, out, err = self.main(["mailbox", "researcher", "--expect-tag", sent["tag"], "--",
                                    sent["thread_id"], state])
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def test_idempotent_agent_switch_survives_reopen_and_reaches_the_exact_live_conversation(self):
        first, second = self.agent_mail("First"), self.agent_mail("Second")
        other = self.agent_mail("Other", sess=self.st.session_for(
            "codex", "00000000-0000-4000-8000-000000000001", "other", origin_host=HOST))
        off = {"on": False, "agent": "mailtab (claude)", "tag": first["tag"], "delivery": None, "delivery_detail": None}
        on = dict(off, on=True, delivery="pending")
        self.assertEqual(self.listed()[first["thread_id"]]["researcher"], off)
        self.assertEqual(self.toggle(first, "on"), {"ok": True, "thread": self.listed()[first["thread_id"]]})
        self.assertEqual(self.toggle(second, "on")["thread"]["researcher"], on)
        self.assertEqual(self.listed()[other["thread_id"]]["researcher"],
                         dict(off, agent="other (codex)", tag=other["tag"]))
        path = self.st.con.execute("pragma database_list").fetchone()[2]
        self.st.con.close()
        self.st = Store(path)
        self.assertEqual(mailbox.show(self.st, CFG, second["thread_id"], 2e9)["thread"]["researcher"], on)
        self.fake.service.reset_mock()

        # agent-send is the external boundary. The daemon, delivery command and persistent store are real.
        with mock.patch.object(deliver.subprocess, "run", return_value=mock.Mock(
                returncode=0, stdout="sent to the exact session", stderr="")) as send, \
                mock.patch.object(self.room.time, "sleep"):
            self.room.between_polls(self.fake, self.st, CFG, 2, False)
            send.assert_called_once()
            cmd = send.call_args.args[0]
            self.assertEqual(cmd[-1], SID)
            self.assertIn("--exact-id", cmd)
            self.assertEqual(cmd[cmd.index("--offline") + 1], "fail")
            activation = send.call_args.kwargs["input"]
            self.assertIn("`researcher:researcher`", activation)
            self.assertIn("`commands/researcher.md`", activation)
            self.assertIn(str(self.claude_payload), activation)
            self.assertIn("--payload", activation)
            self.assertIn("revision 1", activation)
            self.assertIn("approve-human RUN REVISION", activation)
            self.assertIn("verify RUN", activation)
            self.assertIn("evidence RUN", activation)
            self.assertIn("presentation RUN", activation)
            self.assertIn("in_reply_to", activation)
            self.assertEqual(self.listed()[second["thread_id"]]["researcher"], dict(on, delivery="accepted"))
            self.assertEqual(self.toggle(second, "off")["thread"]["researcher"], dict(off, delivery="pending"))
            self.assertEqual(self.toggle(first, "off")["thread"]["researcher"], dict(off, delivery="pending"))
            self.room.between_polls(self.fake, self.st, CFG, 2, False)
            self.assertEqual(send.call_count, 2)
            self.assertIn("revision 2", send.call_args.kwargs["input"])
            self.assertIn("pending approval", send.call_args.kwargs["input"])
            self.assertIn("Switching off cannot approve", send.call_args.kwargs["input"])

        self.assertEqual(self.st.researcher_mode(self.sess["tag"])["status"], "accepted")
        self.fake.service.assert_not_called()

    def test_expected_tag_refuses_a_thread_whose_routed_owner_changed(self):
        sent = self.agent_mail()
        thread = sent["thread_id"]
        displayed = self.listed()[thread]["researcher"]["tag"]
        self.assertEqual(displayed, self.sess["tag"])
        other = self.st.session_for("codex", "00000000-0000-4000-8000-000000000001", "replacement", origin_host=HOST)
        # Replace the saved sender between listing and action, with one valid owner in each snapshot.
        self.st.con.execute("update sent set tag=? where id=?", (other["tag"], sent["id"]))
        self.assertEqual(self.listed()[thread]["researcher"]["tag"], other["tag"])
        code, out, err = self.main(["mailbox", "researcher", "--expect-tag", displayed, "--", thread, "on"])
        self.assertEqual((code, out), (1, ""))
        self.assertIn("Researcher owner changed", err)
        self.assertFalse(self.st.researcher_modes())

        confirmed = self.toggle(dict(sent, tag=other["tag"]), "on")
        self.assertEqual(confirmed["thread"]["researcher"]["tag"], other["tag"])
        self.assertIsNone(self.st.researcher_mode(displayed))
        self.st.record_sent(displayed, "later", thread, "<later@test>", OWNER, "Later",
                            cc_addr=None, body=None, eml=None, attachments=None)
        self.assertIsNone(self.listed()[thread]["researcher"])
        code, out, err = self.main(["mailbox", "researcher", "--expect-tag", other["tag"], "--", thread, "off"])
        self.assertEqual((code, out), (1, ""))
        self.assertIn("Researcher owner changed", err)
        self.assertTrue(self.st.researcher_mode(other["tag"])["enabled"])

    def test_legacy_toggle_without_expected_tag_cannot_change_the_preference(self):
        sent = self.agent_mail()
        args = ["mailbox", "researcher", "--", sent["thread_id"]]
        code, out, err = self.main(args + ["on"])
        self.assertEqual((code, out), (2, ""))
        self.assertIn("--expect-tag", err)
        self.assertIsNone(self.st.researcher_mode(sent["tag"]))

        self.toggle(sent, "on")
        code, out, err = self.main(args + ["off"])
        self.assertEqual((code, out), (2, ""))
        self.assertIn("--expect-tag", err)
        self.assertTrue(self.st.researcher_mode(sent["tag"])["enabled"])

    def test_refuses_unrouted_or_ambiguous_threads_without_changing_either_agent(self):
        unrouted = self.agent_mail("Unrouted", sess=None)
        mixed = self.agent_mail("Mixed")
        other = self.st.session_for("codex", "00000000-0000-4000-8000-000000000001", "other", origin_host=HOST)
        self.st.record_sent(other["tag"], "other", mixed["thread_id"], "<other@test>", OWNER, "Mixed",
                            cc_addr=None, body=None, eml=None, attachments=None)
        group = self.agent_mail("Group", sess=self.st.session_for(
            routing.GROUP_CLI, "group-id", "Group", origin_host=HOST))
        notice = self.agent_mail("[mailroom] Special route")
        orchestrator = self.agent_mail("Orchestrator", sess=self.st.session_for(
            "orchestrator", "orchestrator", "orchestrator", origin_host=HOST))
        for sent in (unrouted, mixed, group, notice, orchestrator):
            with self.subTest(thread=sent["thread_id"]):
                self.assertIsNone(self.listed()[sent["thread_id"]]["researcher"])
                code, out, err = self.main(["mailbox", "researcher", "--expect-tag", self.sess["tag"], "--",
                                            sent["thread_id"], "on"])
                self.assertEqual(code, 1)
                self.assertIn("Researcher owner changed", err)
                self.assertEqual(out, "")
        self.assertFalse(self.st.researcher_modes())

    def test_stale_on_is_skipped_and_off_is_retried_when_the_agent_is_unavailable(self):
        sent = self.agent_mail()
        self.toggle(sent, "on")
        self.toggle(sent, "off")
        with mock.patch.object(deliver.subprocess, "run") as send, mock.patch.object(self.room.time, "sleep"), \
                mock.patch.object(self.room.time, "time", return_value=2e9) as now:
            send.side_effect = [mock.Mock(returncode=2, stdout="", stderr="agent not live"),
                                mock.Mock(returncode=1, stdout="", stderr="temporary transport error"),
                                mock.Mock(returncode=deliver.HELD, stdout="held in Codex queue", stderr="")]
            self.room.between_polls(self.fake, self.st, CFG, 2, False)
            send.assert_called_once()
            first = self.st.researcher_mode(self.sess["tag"])
            self.assertEqual(first["status"], "unavailable")
            self.assertEqual(self.listed()[sent["thread_id"]]["researcher"]["delivery"], "unavailable")
            self.assertIn("agent not live", first["detail"])
            self.assertIn("revision 2", send.call_args.kwargs["input"])
            now.return_value = first["retry_at"]
            self.room.between_polls(self.fake, self.st, CFG, 2, False)
            self.assertEqual(self.listed()[sent["thread_id"]]["researcher"]["delivery"], "error")
            now.return_value = self.st.researcher_mode(self.sess["tag"])["retry_at"]
            self.room.between_polls(self.fake, self.st, CFG, 2, False)
            self.assertEqual(send.call_count, 3)
            self.assertEqual(len({call.kwargs["input"] for call in send.call_args_list}), 1)
            self.assertEqual(self.st.researcher_mode(self.sess["tag"])["status"], "queued")
            self.assertEqual(self.listed()[sent["thread_id"]]["researcher"]["delivery"], "queued")

    def test_a_delivery_finishing_after_off_cannot_settle_the_new_revision(self):
        sent = self.agent_mail()
        self.toggle(sent, "on")

        def accepts_old_control(_cmd, **kwargs):
            self.assertIn("revision 1", kwargs["input"])
            self.toggle(sent, "off")
            return mock.Mock(returncode=0, stdout="accepted old control", stderr="")

        # The transport can accept an older notice while the Board saves its replacement.
        with mock.patch.object(deliver.subprocess, "run", side_effect=accepts_old_control), \
                mock.patch.object(self.room.time, "sleep"):
            self.room.between_polls(self.fake, self.st, CFG, 1, False)
        mode = self.st.researcher_mode(self.sess["tag"])
        self.assertEqual((mode["enabled"], mode["revision"], mode["status"]), (0, 2, "pending"))
        self.assertIsNone(mode["detail"])

    def test_future_owner_mail_carries_the_current_agent_preference_with_its_reply_action(self):
        sent = self.agent_mail()
        self.toggle(sent, "on")
        # Delivery to the existing conversation is external, as above. Mail-tab routing and its mailbox are real.
        with mock.patch.object(deliver.subprocess, "run", return_value=mock.Mock(
                returncode=0, stdout="sent", stderr="")) as send:
            self.answer(sent["thread_id"], "Please study this.")
            self.room.route_tab_replies(self.fake, self.st, CFG, self.st.local_replies_waiting(), False)
            self.assertIn("agent-mail reply 1", send.call_args.kwargs["input"])
            self.assertIn("agent-mail researcher-state -- " + self.sess["tag"], send.call_args.kwargs["input"])
            self.assertIn("Please study this.", send.call_args.kwargs["input"])
            self.toggle(sent, "off")
            self.answer(sent["thread_id"], "Approve v2", key=KEY + "new")
            self.room.route_tab_replies(self.fake, self.st, CFG, self.st.local_replies_waiting(), False)
            self.assertIn("revision 2", send.call_args.kwargs["input"])
            self.assertIn("agent-mail reply 2", send.call_args.kwargs["input"])
            self.assertIn("Approve v2", send.call_args.kwargs["input"])
        self.assertEqual([r["action"] for r in self.st.list_inbound()], ["delivered", "delivered"])

    def test_state_lookup_and_delivery_follow_a_rehomed_agent(self):
        sent = self.agent_mail()
        self.toggle(sent, "on")
        moved = "00000000-0000-4000-8000-000000000001"
        self.assertEqual(self.st.rehome("claude", SID, "codex", moved, origin_host=HOST), 1)
        self.assertEqual(self.toggle(sent, "on")["thread"]["researcher"]["tag"], self.sess["tag"])
        code, out, err = self.main(["researcher-state", "--", self.sess["tag"]])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"on": True, "revision": 2, "applied": False})
        # This only substitutes the external agent-send executable. The routing lookup still follows the old tag.
        with mock.patch.object(deliver.subprocess, "run", return_value=mock.Mock(
                returncode=0, stdout="sent", stderr="")) as send, mock.patch.object(self.room.time, "sleep"):
            self.room.between_polls(self.fake, self.st, CFG, 1, False)
        self.assertEqual(send.call_args.args[0][-1], moved)
        self.assertIn("$researcher:researcher", send.call_args.kwargs["input"])

    def test_only_the_exact_conversation_can_acknowledge_a_current_revision(self):
        sent = self.agent_mail()
        tag = self.sess["tag"]
        self.toggle(sent, "on")
        # The daemon reads the installed fixture. Only agent-send is substituted.
        with mock.patch.object(deliver.subprocess, "run",
                               return_value=mock.Mock(returncode=0, stdout="sent", stderr="")):
            self.room.researchermode.tick(self.st, CFG, time.time())
        fingerprint = json.loads(self.st.researcher_mode(tag)["payload"])["fingerprint"]
        args = ["researcher-state", "--applied", "1", "--payload", fingerprint, "--", tag]
        code, _, err = self.main(args, env={"CLAUDE_CODE_SESSION_ID": "not-the-owner"})
        self.assertEqual(code, 1)
        self.assertIn("only the routed conversation", err)
        code, out, err = self.main(args, env={"CLAUDE_CODE_SESSION_ID": SID})
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"on": True, "revision": 1, "applied": True})
        self.assertEqual(self.listed()[sent["thread_id"]]["researcher"]["delivery"], "applied")
        first = self.st.researcher_mode(tag)["applied_at"]
        self.assertEqual(self.main(args, env={"CLAUDE_CODE_SESSION_ID": SID})[0], 0)
        self.assertEqual(first, self.st.researcher_mode(tag)["applied_at"])
        self.toggle(sent, "off")
        code, _, err = self.main(args, env={"CLAUDE_CODE_SESSION_ID": SID})
        self.assertEqual(code, 1)
        self.assertIn("revision is no longer current", err)
        self.assertIsNone(self.st.researcher_mode(tag)["applied_at"])
        self.assertEqual(self.listed()[sent["thread_id"]]["researcher"]["delivery"], "pending")

    def test_agent_cannot_toggle_as_owner(self):
        sent = self.agent_mail()
        code, _, err = self.main(["mailbox", "researcher", "--expect-tag", sent["tag"], "--", sent["thread_id"], "on"],
                                 env={"CODEX_THREAD_ID": SID})
        self.assertEqual(code, 2)
        self.assertIn("refusing mailbox researcher", err)
        self.assertIsNone(self.st.researcher_mode(self.sess["tag"]))

    def test_an_on_acknowledgement_requires_a_verified_payload(self):
        sent = self.agent_mail()
        self.toggle(sent, "on")
        args = ["researcher-state", "--applied", "1", "--", self.sess["tag"]]
        code, _, err = self.main(args, env={"CLAUDE_CODE_SESSION_ID": SID})
        self.assertEqual(code, 1)
        self.assertIn("verified Researcher payload", err)
        self.assertIsNone(self.st.researcher_mode(self.sess["tag"])["applied_at"])

    def test_unavailable_installed_version_is_reported_without_sending_an_on_notice(self):
        old = homes.researcher_install(self.homes.default, "claude", "0.4.0")
        (old / "scripts/methods_review.py").unlink()
        sent = self.agent_mail()
        self.toggle(sent, "on")
        # This is the external agent-send boundary. An incompatible plugin must never reach it.
        with mock.patch.object(deliver.subprocess, "run") as send:
            self.room.researchermode.tick(self.st, CFG, time.time())
        send.assert_not_called()
        item = self.listed()[sent["thread_id"]]["researcher"]
        self.assertEqual(item["delivery"], "unavailable")
        self.assertIn("installed version 0.4.0", item["delivery_detail"])
        self.assertIn("Install or refresh the Researcher plugin", item["delivery_detail"])
        mode = self.st.researcher_mode(self.sess["tag"])
        self.assertIsNone(mode["payload"])

        incomplete = homes.researcher_install(self.homes.default, "claude", "0.7.1")
        (incomplete / "scripts/methods_review.py").unlink()
        with mock.patch.object(deliver.subprocess, "run") as send:
            self.room.researchermode.tick(self.st, CFG, mode["retry_at"])
        send.assert_not_called()
        item = self.listed()[sent["thread_id"]]["researcher"]
        self.assertEqual(item["delivery"], "unavailable")
        self.assertIn("missing or empty installed file scripts/methods_review.py", item["delivery_detail"])

    def test_incompatible_python_holds_activation_and_requests_one_routed_blocker_report(self):
        python = homes.temp_dir(self) / "python3"
        python.write_text("#!/bin/sh\nexit 1\n")
        python.chmod(0o700)
        cfg = dict(CFG, researcher_python=[str(python)])
        sent = self.agent_mail()
        self.toggle(sent, "on")
        # The failing interpreter really runs. Substitute agent-send, which would wake a live conversation.
        with mock.patch.object(deliver.subprocess, "run",
                               return_value=mock.Mock(returncode=0, stdout="sent", stderr="")) as send:
            self.room.researchermode.tick(self.st, cfg, time.time())
            mode = self.st.researcher_mode(self.sess["tag"])
            self.assertEqual(mode["status"], "unavailable")
            self.assertIsNone(mode["payload"])
            cmd = send.call_args.args[0]
            self.assertEqual(cmd[cmd.index("--offline") + 1], "fail")
            notice = send.call_args.kwargs["input"]
            self.assertIn("methods_review.py --help", notice)
            self.assertIn("routed Agent Mail", notice)
            self.assertNotIn("--applied", notice)
            self.room.researchermode.tick(self.st, cfg, mode["retry_at"])
            send.assert_called_once()

    def test_acknowledgement_rechecks_the_interpreter_even_when_the_payload_files_are_unchanged(self):
        python = homes.temp_dir(self) / "python3"
        python.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + ' "$@"\n')
        python.chmod(0o700)
        settings = dict(CFG_FILE, researcher_python=[str(python)])
        homes.config_file(self, settings)
        sent = self.agent_mail()
        tag = self.sess["tag"]
        self.toggle(sent, "on")
        # Agent-send is the external boundary. Both preflights run the installed helper through the interpreter.
        with mock.patch.object(deliver.subprocess, "run",
                               return_value=mock.Mock(returncode=0, stdout="sent", stderr="")):
            self.room.researchermode.tick(self.st, dict(CFG, **settings), time.time())
        payload = json.loads(self.st.researcher_mode(tag)["payload"])
        self.assertEqual(payload["python"], str(python))
        python.write_text("#!/bin/sh\nexit 1\n")
        args = ["researcher-state", "--applied", "1", "--payload", payload["fingerprint"], "--", tag]
        code, _, err = self.main(args, env={"CLAUDE_CODE_SESSION_ID": SID})
        self.assertEqual(code, 1)
        self.assertIn("methods_review.py --help", err)
        self.assertEqual(self.listed()[sent["thread_id"]]["researcher"]["delivery"], "unavailable")
        self.assertIsNone(self.st.researcher_mode(tag)["applied_at"])

    def test_a_plugin_replaced_after_delivery_cannot_be_acknowledged_using_the_old_fingerprint(self):
        sent = self.agent_mail()
        tag = self.sess["tag"]
        self.toggle(sent, "on")
        def refresh_after_receiving(_cmd, **_kwargs):
            fingerprint = json.loads(self.st.researcher_mode(tag)["payload"])["fingerprint"]
            homes.researcher_install(self.homes.default, "claude", "0.7.1")
            args = ["researcher-state", "--applied", "1", "--payload", fingerprint, "--", tag]
            code, _, err = self.main(args, env={"CLAUDE_CODE_SESSION_ID": SID})
            self.assertEqual(code, 1)
            self.assertIn("installed files changed", err)
            return mock.Mock(returncode=0, stdout="sent", stderr="")

        # Agent-send can confirm transport after the conversation's verification already refused the payload.
        with mock.patch.object(deliver.subprocess, "run", side_effect=refresh_after_receiving):
            self.room.researchermode.tick(self.st, CFG, time.time())
        self.assertEqual(self.listed()[sent["thread_id"]]["researcher"]["delivery"], "unavailable")

    def test_researcher_on_preserves_the_fast_reminder_and_review_skip(self):
        sent = self.agent_mail()
        self.toggle(sent, "on")
        self.st.start_fast(sent["thread_id"], self.sess["tag"], time.time(), 5)
        self.answer(sent["thread_id"], "What is the question?")
        # Both agent delivery and the reviewer model are external. Inbound routing and outbound review are real.
        with mock.patch.object(deliver.subprocess, "run",
                               return_value=mock.Mock(returncode=0, stdout="sent", stderr="")) as send:
            self.room.route_tab_replies(self.fake, self.st, CFG, self.st.local_replies_waiting(), False)
        self.assertIn("Agent Mail Researcher on", send.call_args.kwargs["input"])
        self.assertIn("Fast mode", send.call_args.kwargs["input"])
        with mock.patch.object(review, "ask_model", side_effect=AssertionError("Fast skips the reviewer model")) as model:
            code, out, err = self.main(["reply", "1"], "Which control should I use?", {"CLAUDE_CODE_SESSION_ID": SID})
            self.assertEqual(code, 0, err)
            self.assertIn("fast mode: not reviewed", out)
            model.assert_not_called()
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.st.latest_review(self.sess["tag"], "owner")["kind"], "fast")

    def test_regular_request_with_review_disabled_can_be_matched_to_its_direct_reply(self):
        homes.config_file(self, dict(CFG_FILE, review={"enabled": False}))
        with mock.patch.object(review, "ask_model", side_effect=AssertionError("the review is disabled")) as model:
            code, out, err = self.main(["send", "--to", "owner", "--subject", "Decide run-1 revision a1"],
                                       "Approve, revise or stop.",
                                       {"CLAUDE_CODE_SESSION_ID": SID})
        self.assertEqual(code, 0, err)
        model.assert_not_called()
        self.assertIsNone(self.st.latest_review(self.sess["tag"], "owner"))
        self.assertIn(" | thread t1 | ", out)
        code, out, err = self.main(["researcher-request", "--", self.sess["tag"], "t1"])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"thread_id": "t1", "message_id": "<g1@mail.gmail.com>"})
        self.answer("t1", "Approve")
        row, = self.st.local_replies_waiting()
        self.assertEqual(row["in_reply_to"], "<g1@mail.gmail.com>")
        code, out, err = self.main(["show", str(row["id"])])
        self.assertEqual(code, 0, err)
        self.assertIn("in_reply_to    <g1@mail.gmail.com>", out)

    def test_an_empty_mail_is_never_sent_reviewed_or_not(self):
        """A mail with nothing to read (no text, no image, no attachment) is refused before the review, so neither the
        send after a held mail, which goes whatever the review says, nor one with --no-review, nor an unrouted one goes
        out blank (an agent's probe, `send --subject x --body-file /dev/null`, would reach the owner as an empty card).
        Text, an attachment alone, or HTML alone (whose text the plain part is made from) still goes."""
        homes.config_file(self, dict(CFG_FILE, review={"enabled": False}))
        empty = homes.temp_dir(self) / "empty.txt"
        empty.write_text("")
        for argv, stdin in ((["send", "--to", "owner", "--subject", "x", "--body-file", str(empty)], ""),
                            (["send", "--to", "owner", "--subject", "x"], " \n\t\n"),
                            (["send", "--to", "owner", "--subject", "x", "--no-review", "a probe"], ""),
                            (["send", "--unrouted", "--to", "owner", "--subject", "x", "--body-file", str(empty)], "")):
            with self.subTest(argv=argv, stdin=stdin):
                code, out, err = self.main(argv, stdin, {"CLAUDE_CODE_SESSION_ID": SID})
                self.assertEqual((code, out), (1, ""))
                self.assertIn("nothing to send: the mail is empty", err)
        sent = self.agent_mail()
        self.his_mail(sent["thread_id"])
        inbound = self.st.con.execute("select max(id) from inbound").fetchone()[0]
        code, out, err = self.main(["reply", str(inbound), "--body-file", str(empty)], "", {"CLAUDE_CODE_SESSION_ID": SID})
        self.assertEqual((code, out), (1, ""))
        self.assertIn("nothing to send: the mail is empty", err)
        self.assertEqual(len(self.sent), 1)                     # only the one agent_mail sent
        csv, html = homes.temp_dir(self) / "runs.csv", homes.temp_dir(self) / "only.html"
        csv.write_text("run,loss\nr1,1.9\n")
        html.write_text("<p>The run finished.</p>")
        for argv in (["send", "--to", "owner", "--subject", "runs", "--body-file", str(empty), "--attach", str(csv)],
                     ["send", "--to", "owner", "--subject", "done", "--html", str(html)]):
            with self.subTest(argv=argv):
                code, _, err = self.main(argv, "", {"CLAUDE_CODE_SESSION_ID": SID})
                self.assertEqual(code, 0, err)
        self.assertEqual(len(self.sent), 3)                     # the attachment alone and the HTML alone went

    def test_mail_tab_only_request_gives_the_same_parent_evidence_without_gmail(self):
        homes.config_file(self, dict(CFG_FILE, mailbox={"owner_delivery": "local"}, review={"enabled": False}))
        code, _, err = self.main(["send", "--to", "owner", "--subject", "Decide run-1 revision a1"],
                                 "Approve, revise or stop.", {"CLAUDE_CODE_SESSION_ID": SID})
        self.assertEqual(code, 0, err)
        request, = self.st.list_sent()
        self.assertIsNone(request["gmail_id"])
        code, out, err = self.main(["researcher-request", "--", self.sess["tag"], request["thread_id"]])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["message_id"], request["message_id"])
        self.answer(request["thread_id"], "Stop")
        reply, = self.st.local_replies_waiting()
        self.assertEqual(reply["in_reply_to"], request["message_id"])
        self.fake.service.assert_not_called()

    def test_request_lookup_rejects_a_thread_with_several_outgoing_messages(self):
        request = self.agent_mail("Decide run-1 revision a1")
        self.agent_mail("Follow-up", inb=self.his_mail(request["thread_id"]))
        code, out, err = self.main(["researcher-request", "--", self.sess["tag"], request["thread_id"]])
        self.assertEqual((code, out), (1, ""))
        self.assertIn("expected one agent mail", err)

    def test_gmail_records_a_direct_parent_separately_from_references_used_for_routing(self):
        request = self.agent_mail("Decide run-1 revision a1")
        cases = [
            ([("In-Reply-To", request["message_id"])], request["message_id"]),
            ([("References", request["message_id"])], None),
            ([("In-Reply-To", request["message_id"] + " <other@test>")], None),
            ([("In-Reply-To", "<other@test>"), ("In-Reply-To", request["message_id"])], None),
        ]
        # Mock agent-send and Gmail, keeping both ingress and stored routing evidence real.
        with mock.patch.object(deliver.subprocess, "run",
                               return_value=mock.Mock(returncode=0, stdout="sent", stderr="")):
            for n, (headers, expected) in enumerate(cases):
                with self.subTest(headers=headers):
                    self.message(self.sess, headers=headers, text="Approve")
                    self.fake.get_full.return_value["threadId"] = request["thread_id"]
                    gid = "in-%d" % n
                    self.room.process(self.fake, self.st, CFG, gid, False)
                    row = self.st.inbound_by_gmail_id(gid)
                    self.assertEqual((row["matched_tag"], row["action"]), (self.sess["tag"], "delivered"))
                    self.assertEqual(row["in_reply_to"], expected)


class Transmit(Mailbox):
    def test_store_requeues_an_earlier_on_binding_without_a_runtime_check(self):
        path = homes.temp_dir(self) / "old.sqlite"
        with sqlite3.connect(path) as con:
            con.execute("create table researcher_modes(tag text primary key, enabled integer, revision integer, "
                        "status text, detail text, retry_at real, applied_at real, payload text)")
            con.execute("insert into researcher_modes values(?, 1, 7, 'accepted', null, null, 1, ?)",
                        ("tag123", json.dumps({"root": "/old/workflow", "version": "0.7.0", "fingerprint": "old"})))
        migrated = Store(path)
        self.addCleanup(migrated.con.close)
        mode = migrated.researcher_mode("tag123")
        self.assertEqual((mode["enabled"], mode["revision"], mode["status"]), (1, 8, "pending"))
        self.assertIsNone(mode["payload"])
        self.assertIsNone(mode["applied_at"])

    def test_each_mail_is_kept_before_it_is_sent_and_its_row_says_what_it_was(self):
        attach = homes.temp_dir(self) / "results.csv"
        attach.write_text("a,b\n1,2\n")
        sent = self.agent_mail(cc="sam@example.com", files=outbound.load_files([str(attach)]))
        self.assertEqual(messages.load(sent["eml"]), self.raws[0])   # exactly the bytes Gmail was given
        self.assertEqual((sent["to_addr"], sent["cc_addr"], sent["body"], sent["attachments"]),
                         (OWNER, "sam@example.com", "The run finished.", 1))
        body = homes.temp_dir(self) / "body.txt"
        body.write_text("Daily report.")
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.dict(os.environ, SSH_CONNECTION=""):
            self.am.do_send(self.ctx, argparse.Namespace(to="owner", cc=None, subject="report", unrouted=True,
                                                         body_file=str(body), html=None, image=None, attach=None,
                                                         alert=None))
        unrouted = self.st.con.execute("select * from sent order by id desc limit 1").fetchone()
        self.assertEqual((unrouted["tag"], messages.load(unrouted["eml"])), ("", self.raws[1]))

    def test_a_mail_that_cannot_be_kept_is_not_sent(self):
        blocker = homes.temp_dir(self) / "a-file"
        blocker.write_text("")
        homes.patch(self, config, "MESSAGES_DIR", blocker / "messages")   # no folder can be made under a file
        with self.assertRaises(OSError):
            self.agent_mail()
        self.fake.send_raw.assert_not_called()
        self.assertEqual(self.st.max_sent_id(), 0)

    def test_a_migration_error_other_than_a_column_already_there_is_raised(self):
        homes.patch(self, store, "ADDED_COLUMNS", store.ADDED_COLUMNS + (("no_such_table", "x", "text"),))
        with self.assertRaisesRegex(sqlite3.OperationalError, "no such table"):
            Store(homes.temp_dir(self) / "s.sqlite")

    def test_an_older_store_gains_the_columns_and_keeps_its_rows(self):
        path = homes.temp_dir(self) / "old.sqlite"
        con = sqlite3.connect(str(path))
        con.execute("create table sent(id integer primary key, tag text not null, gmail_id text, thread_id text, "
                    "message_id text, to_addr text, subject text, sent_at integer not null, "
                    "in_reply_to_inbound integer)")
        con.execute("insert into sent(tag, gmail_id, sent_at) values('t', 'old', 1)")
        con.commit()
        con.close()
        st = Store(path)
        self.addCleanup(st.con.close)
        row = st.con.execute("select * from sent").fetchone()
        self.assertEqual((row["gmail_id"], row["cc_addr"], row["body"], row["eml"], row["attachments"], row["widgets"]),
                         ("old", None, None, None, None, None))


class References(Mailbox):
    def test_an_answer_names_the_thread_s_mail_and_ends_with_the_one_it_answers(self):
        first = self.agent_mail()
        self.agent_mail(inb=self.his_mail(first["thread_id"]))
        msg, thread = self.sent[-1]
        self.assertEqual(thread, first["thread_id"])
        self.assertEqual(msg["In-Reply-To"], "<in1@mail.gmail.com>")
        self.assertEqual(msg["References"].split(), ["<g1@mail.gmail.com>", "<in1@mail.gmail.com>"])

    def test_an_agents_answer_to_a_tab_reply_names_the_agent_mail_gmail_knows(self):
        first = self.agent_mail()
        inb = self.st.inbound(int(self.answer(first["thread_id"])["key"][1:]))
        outbound.reply_mail(self.ctx, self.sess, inb, outbound.Mail("Done.", None, [], []), "test", None, None)
        msg, thread = self.sent[-1]
        self.assertEqual(thread, first["thread_id"])
        self.assertEqual(msg["In-Reply-To"], routing.local_message_id(KEY))
        self.assertEqual(msg["References"].split(), ["<g1@mail.gmail.com>", routing.local_message_id(KEY)])
        self.assertEqual(msg["Subject"], "Re: " + first["subject"])

    def test_an_answer_under_a_new_subject_to_a_tab_reply_has_no_gmail_link(self):
        first = self.agent_mail()
        inb = self.st.inbound(int(self.answer(first["thread_id"])["key"][1:]))
        outbound.reply_mail(self.ctx, self.sess, inb, outbound.Mail("Done.", None, [], []), "test", "New", None)
        text = self.sent[-1][0].get_body(("plain",)).get_content()
        self.assertTrue(text.endswith('Continues the thread "Run A results".\n'), text)


class Flags(Mailbox):
    """Alex's flags by Gmail's rules (mailbox.state), through mark and list."""

    def test_new_agent_mail_is_unread_in_the_inbox_until_read_up_to_it(self):
        t = self.agent_mail(at=100)["thread_id"]
        self.assertEqual((self.listed()[t]["box"], self.listed()[t]["unread"]), ("inbox", True))
        newest = self.listed()[t]["newest"]
        self.assertEqual(self.mark([t], "read", upto=newest)[0]["unread"], False)
        self.agent_mail(inb=self.his_mail(t, at=150), at=200)
        self.assertTrue(self.listed()[t]["unread"])           # a newer agent mail
        self.mark([t], "read", upto=newest)                    # a stale read never moves the mark back
        self.assertTrue(self.listed()[t]["unread"])

    def test_marked_unread_after_reading_until_read_again(self):
        t = self.agent_mail()["thread_id"]
        self.mark([t], "read", upto=1, now=1000)
        self.assertTrue(self.mark([t], "unread", now=1001)[0]["unread"])
        self.assertFalse(self.mark([t], "read", upto=1, now=1002)[0]["unread"])

    def test_archived_until_a_newer_agent_mail_and_his_own_mail_moves_nothing(self):
        t = self.agent_mail(at=100)["thread_id"]
        self.mark([t], "read", upto=1)
        self.assertEqual(self.mark([t], "archive", upto=1)[0]["box"], "archived")
        inb = self.his_mail(t, at=150)
        self.assertEqual((self.listed()[t]["box"], self.listed()[t]["unread"]), ("archived", False))
        self.assertEqual(self.listed()[t]["count"], 2)
        self.agent_mail(inb=inb, at=200)
        self.assertEqual((self.listed()[t]["box"], self.listed()[t]["unread"]), ("inbox", True))

    def test_snoozed_until_its_time_then_back_unread_and_on_top(self):
        t = self.agent_mail(at=100)["thread_id"]
        other = self.agent_mail(subject="Other", at=500)["thread_id"]
        self.mark([t], "read", upto=1, now=1000)
        snoozed = self.mark([t], "snooze", upto=1, until=5000, now=1000)[0]
        self.assertEqual((snoozed["box"], snoozed["snooze_until"], snoozed["unread"]), ("snoozed", 5000, False))
        self.assertEqual(list(self.listed(box="inbox", now=4000)), [other])
        woke = self.listed(now=6000)[t]
        self.assertEqual((woke["box"], woke["unread"], woke["last"], woke["snooze_until"]), ("inbox", True, 5000, None))
        self.assertEqual(list(self.listed(box="inbox", now=6000)), [t, other])
        self.assertFalse(self.mark([t], "read", upto=1, now=7000)[0]["unread"])

    def test_a_newer_agent_mail_ends_a_snooze_for_good(self):
        t = self.agent_mail(at=100)["thread_id"]
        self.mark([t], "snooze", upto=1, until=5000, now=1000)
        self.agent_mail(inb=self.his_mail(t, at=150), at=2000)
        self.assertEqual(self.listed(now=3000)[t]["box"], "inbox")
        self.mark([t], "read", upto=2, now=3000)
        later = self.listed(now=6000)[t]
        self.assertEqual((later["unread"], later["last"]), (False, 2000))   # the snooze's time passing changes nothing

    def test_inbox_ends_an_archive_or_a_snooze_and_each_ends_the_other(self):
        t = self.agent_mail()["thread_id"]
        self.mark([t], "archive", upto=1)
        self.assertEqual(self.mark([t], "inbox")[0]["box"], "inbox")
        self.mark([t], "snooze", upto=1, until=5e9)
        self.assertEqual(self.mark([t], "archive", upto=1)[0]["box"], "archived")
        self.mark([t], "snooze", upto=1, until=5e9)
        self.assertEqual(self.listed()[t]["box"], "snoozed")
        self.assertEqual(self.mark([t], "inbox")[0]["box"], "inbox")

    def test_one_upto_marks_several_threads_and_the_counts_follow(self):
        a = self.agent_mail(subject="A")["thread_id"]
        b = self.agent_mail(subject="B")["thread_id"]
        c = self.agent_mail(subject="C")["thread_id"]
        self.mark([a, b], "read", upto=self.st.max_sent_id(), now=1000)
        self.mark([c], "snooze", upto=3, until=5e9, now=1000)
        self.assertEqual(mailbox.list_threads(self.st, CFG, "inbox", None, 100, 2000)["counts"],
                         {"inbox": 2, "unread": 0, "snoozed": 1})
        self.mark([a], "unread", now=1001)
        self.assertEqual(mailbox.summary(self.st, CFG, 2000)["unread"], 1)

    def test_summary_lists_the_agent_mail_to_alex_the_tab_counts_as_read(self):
        now = 2e9
        read = self.agent_mail(subject="A", at=now - DAY)
        unread = self.agent_mail(subject="B", at=now - DAY)
        old = self.agent_mail(subject="C", at=now - 9 * DAY)
        elsewhere = self.agent_mail(subject="D", to="sam@example.com", at=now - DAY)
        self.his_mail(elsewhere["thread_id"])   # his mail puts Sam's thread in the mailbox, but not as mail to him
        self.mark([read["thread_id"], old["thread_id"], elsewhere["thread_id"]], "read", upto=self.st.max_sent_id(),
                  now=now - 10)
        self.assertEqual(mailbox.summary(self.st, CFG, now), {"unread": 1, "inbox": 4, "read": [read["message_id"]]})
        self.mark([read["thread_id"]], "unread", now=now - 5)
        self.assertEqual(mailbox.summary(self.st, CFG, now)["read"], [])
        self.assertTrue(unread["message_id"])

    def test_marks_are_refused_when_they_would_mean_something_else(self):
        t = self.agent_mail()["thread_id"]
        cases = [(["nope"], "read", 1, None, "not in the mailbox"), ([t], "read", None, None, "--upto goes with"),
                 ([t], "unread", 1, None, "--upto goes with"), ([t], "snooze", 1, None, "--until goes with"),
                 ([t], "archive", 1, 3e9, "--until goes with"), ([t], "snooze", 1, 10, "in the past"),
                 ([t], "read", 99, None, "not the id of agent mail"), ([t], "nap", None, None, "--op is one of")]
        for threads, op, upto, until, said in cases:
            with self.subTest(said=said, op=op), self.assertRaisesRegex(outbound.MailError, said):
                mailbox.mark(self.st, CFG, threads, op, upto, until, 2e9)
        for var in cli.AGENT_ENV:
            code, out, err = self.main(["mailbox", "mark", t, "--op", "read", "--upto", "1"], env={var: "x"})
            self.assertEqual((code, out), (2, ""), var)
            self.assertIn("refusing mailbox mark inside an agent session", err)
        self.assertEqual(self.st.mailbox_flags(), {})


class Listing(Mailbox):
    def test_a_thread_s_list_object(self):
        long = "The run finished;   accuracy\n\nwas " + "very " * 60 + "good."
        t = self.agent_mail(text="first", at=100)["thread_id"]
        inb = self.his_mail(t, text="More?", at=150)
        orch = self.st.session_for("orchestrator", "orchestrator", "orchestrator", origin_host=HOST)
        attach = homes.temp_dir(self) / "r.csv"
        attach.write_text("x")
        self.agent_mail(sess=orch, inb=inb, text="routed", at=160, files=outbound.load_files([str(attach)]))
        self.agent_mail(sess=None, inb=inb, text=long, at=170)
        got = self.listed()[t]
        self.assertEqual(got, {
            "id": t, "subject": "Run A results", "agents": ["mailtab (claude)", "orchestrator", "mailroom"],
            "sender_names": ["mailtab (claude)", "orchestrator", "mailroom"],
            "snippet": " ".join(long.split())[:mailbox.SNIPPET_CHARS - 1].rstrip() + "…", "last": 170, "count": 4,
            "unread": True, "box": "inbox", "snooze_until": None, "newest": 3, "attachments": True, "fast": None,
            "researcher": None})

    def test_a_snippet_is_the_words_the_reader_sees_not_the_markdown(self):
        text = "**Merged into main:** [PR #70](https://github.com/o/r/pull/70)\n\n- `agent-mail` fixed\n- one more"
        t = self.agent_mail(text="first", at=100)["thread_id"]
        self.agent_mail(inb=self.his_mail(t, at=150), text=text, at=200)
        said = "Merged into main: PR #70 - agent-mail fixed - one more"
        self.assertEqual(self.listed()[t]["snippet"], said)
        self.mark([t], "read", upto=2)
        self.agent_mail(inb=self.his_mail(t, at=250, gid="in2"), text="last", at=300)
        page = mailbox.show(self.st, CFG, t, 2e9)["document"]
        self.assertIn('<span class="snip">%s</span>' % said, page)       # its closed line on the page

    def test_a_long_mail_s_snippet_comes_from_its_first_paragraphs(self):
        text = "**Done.** See [the PR](https://github.com/o/r/pull/9).\n\n" + "\n\n".join(
            "Paragraph %d: %s" % (i, "detail " * 30) for i in range(40))
        self.assertGreater(len(text), 4 * mailbox.SNIPPET_SOURCE_CHARS)
        got = mailbox.snippet(text)
        self.assertTrue(got.startswith("Done. See the PR. Paragraph 0: detail detail"), got)
        self.assertTrue(got.endswith("…") and len(got) <= mailbox.SNIPPET_CHARS, got)

    def test_only_threads_alex_is_in_and_only_his_and_agents_mail(self):
        mine = self.agent_mail(subject="Mine", cc=OWNER, to="sam@example.com")["thread_id"]
        theirs = self.agent_mail(subject="Theirs", to="sam@example.com")["thread_id"]
        self.st.record_inbound(gmail_id="j", thread_id=mine, from_addr="sam@example.com", subject="Re: Mine",
                               action="held", body="hello")
        self.assertEqual(list(self.listed()), [mine])
        self.assertEqual(self.listed()[mine]["count"], 1)
        self.assertNotIn(theirs, self.listed())

    def test_newest_first_within_the_limit_and_the_box(self):
        a = self.agent_mail(subject="A", at=100)["thread_id"]
        b = self.agent_mail(subject="B", at=300)["thread_id"]
        c = self.agent_mail(subject="C", at=200)["thread_id"]
        self.mark([c], "archive", upto=3)
        ids = lambda box, limit: [t["id"] for t in mailbox.list_threads(self.st, CFG, box, None, limit, 2e9)["threads"]]
        self.assertEqual(ids("all", 100), [b, c, a])
        self.assertEqual(ids("inbox", 1), [b])
        self.assertEqual(ids("archived", 100), [c])
        for box, limit in (("spam", 10), ("all", 0), ("all", 501)):
            with self.assertRaises(outbound.MailError):
                mailbox.list_threads(self.st, CFG, box, None, limit, 2e9)

    def test_search_wants_every_word_somewhere_in_the_thread_ignoring_case(self):
        a = self.agent_mail(subject="Run A results", text="Accuracy rose to 91%.")["thread_id"]
        b = self.agent_mail(subject="Disk space", text="The volume is full.")["thread_id"]
        self.his_mail(b, text="Delete the CHECKPOINTS", gid="in2")
        self.mark([b], "archive", upto=2)
        self.assertEqual(list(self.listed(query="accuracy run")), [a])
        self.assertEqual(list(self.listed(query="mailtab checkpoints")), [b])
        self.assertEqual(list(self.listed(box="inbox", query="checkpoints")), [])
        self.assertEqual(list(self.listed(query="accuracy volume")), [])

    def test_agent_mail_prints_one_json_object(self):
        t = self.agent_mail()["thread_id"]
        code, out, err = self.main(["mailbox", "list", "--box", "all"])
        self.assertEqual((code, err), (0, ""))
        self.assertEqual([x["id"] for x in json.loads(out)["threads"]], [t])
        code, out, err = self.main(["mailbox", "summary"])
        self.assertEqual(json.loads(out)["unread"], 1)
        code, out, err = self.main(["mailbox", "list", "--limit", "0"])
        self.assertEqual((code, out), (1, ""))
        self.assertIn("--limit is 1 to 500", err)


class StartUp(unittest.TestCase):
    def test_agent_mail_loads_google_s_client_only_to_talk_to_gmail(self):
        """The Mail tab runs `agent-mail mailbox show` for each thread it shows, so loading the command must not load
        Google's client, which is slow to load and which only gmail.service() needs. A fresh interpreter, as the tab's
        request has."""
        probe = ("import json, sys; import isolate_state; from scripts import load_script; load_script('agent-mail'); "
                 "print(json.dumps(sorted(m for m in sys.modules if m.split('.')[0] in ('google', 'googleapiclient'))))")
        done = subprocess.run([sys.executable, "-c", probe], cwd=str(ROOT / "tests"), capture_output=True, text=True,
                              timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), [])


class Answer(Mailbox):
    def test_a_reply_is_recorded_once_for_the_daemon_to_route(self):
        first = self.agent_mail()
        code, out, err = self.main(["mailbox", "answer", first["thread_id"], "--key", KEY], stdin="  Looks good.\n")
        self.assertEqual((code, err), (0, ""))
        got = json.loads(out)
        row = self.st.inbound(int(got["key"][1:]))
        self.assertEqual(got, {"ok": True, "key": "i%d" % row["id"], "status": "sending"})
        self.assertEqual(
            {k: row[k] for k in ("gmail_id", "thread_id", "message_id", "from_addr", "from_name", "subject", "body",
                                 "matched_tag", "match_rule", "action")},
            {"gmail_id": "mailbox:" + KEY, "thread_id": first["thread_id"],
             "message_id": "<mailbox.%s@agent-mailroom.local>" % KEY, "from_addr": OWNER, "from_name": "Alex",
             "subject": "Re: " + first["subject"], "body": "Looks good.", "matched_tag": self.sess["tag"],
             "match_rule": "in-reply-to", "action": "local"})
        again = self.main(["mailbox", "answer", first["thread_id"], "--key", KEY], stdin="Looks good.\n")
        self.assertEqual(json.loads(again[1]), got)
        self.assertEqual(self.st.con.execute("select count(*) from inbound").fetchone()[0], 1)

    def test_answers_that_are_refused(self):
        """A reply the owner can edit to pass is refused with ANSWER_REFUSED, which the board reads as "the draft can be
        edited and sent again"; every other refusal keeps its own code. Nothing is recorded."""
        first = self.agent_mail()
        his_only = self.his_mail("t-his")["thread_id"]
        self.answer(first["thread_id"], key="u" * 16)
        refused = mailbox.ANSWER_REFUSED
        cases = [(first["thread_id"], " \n", KEY, "the reply is empty", refused),
                 (first["thread_id"], "x" * 20001, KEY, "the most is 20000", refused),
                 (first["thread_id"], "x", "short", "--key is 16 to 64", 1),
                 ("nope", "x", KEY, "not in the mailbox", 4),
                 (his_only, "x", KEY, "holds no agent mail", 1),
                 (his_only, "x", "u" * 16, "answered thread %s, not" % first["thread_id"], 1)]
        for thread, text, key, said, exit_code in cases:
            with self.subTest(said=said):
                code, out, err = self.main(["mailbox", "answer", thread, "--key", key], stdin=text)
                self.assertEqual((code, out), (exit_code, ""))
                self.assertIn(said, err)
        for var in cli.AGENT_ENV:
            code, out, err = self.main(["mailbox", "answer", first["thread_id"], "--key", KEY], "hi", env={var: "1"})
            self.assertEqual((code, out), (2, ""), var)
            self.assertIn("refusing mailbox answer inside an agent session", err)
        with no_agent_env(), open(os.devnull) as nothing, mock.patch("sys.stdin", nothing), \
                contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as stop:
            self.am.main(["mailbox", "answer", first["thread_id"], "--key", KEY])    # nothing piped in
        self.assertEqual(stop.exception.code, 1)
        self.assertIn("no reply: pipe its text in", err.getvalue())
        self.assertIsNone(self.st.inbound_by_gmail_id("mailbox:" + KEY))

    def test_a_config_with_no_owner_address_is_an_error_not_a_refusal(self):
        """No edit of the draft fixes a setup error, so it exits 1, not ANSWER_REFUSED; and it is named before the
        thread is looked for, since with no owner address no thread is in the mailbox."""
        first = self.agent_mail()
        with self.assertRaisesRegex(outbound.MailError, "config has no owner address") as stop:
            mailbox.answer(self.st, dict(CFG, alert_to=None, allowlist=[]), first["thread_id"], KEY, "Ship it.", [])
        self.assertEqual(stop.exception.exit_code, 1)
        self.assertIsNone(self.st.inbound_by_gmail_id("mailbox:" + KEY))


class AnswerFiles(Mailbox):
    """Files Alex attaches to a reply in the tab: `mailbox answer --json`, kept whole in the message store, shown
    with the thread, and served by part."""

    def answered(self, thread, payload, key=KEY):
        """(exit code, its JSON answer or None, stderr) of `mailbox answer --json` with payload piped in."""
        code, out, err = self.main(["mailbox", "answer", thread, "--key", key, "--json"], stdin=json.dumps(payload))
        return code, json.loads(out) if out else None, err

    def test_a_reply_with_files_is_kept_whole_and_shown_and_served_with_them(self):
        first = self.agent_mail()
        t = first["thread_id"]
        files = [{"name": "../figs/plot.png", "data": b64(PNG)}, {"name": "notes.txt", "data": b64(b"a,b\n")},
                 {"name": "PLOT.png", "data": b64(PNG[:100])}]
        code, got, err = self.answered(t, {"text": "  See the plot.\n", "files": files})
        self.assertEqual((code, err), (0, ""))
        row = self.st.inbound(int(got["key"][1:]))
        self.assertEqual((row["body"], row["action"], row["matched_tag"]), ("See the plot.", "local", self.sess["tag"]))
        kept = mailview.parse(messages.load(row["eml"]))
        self.assertEqual(kept.text.strip(), "See the plot.")
        self.assertEqual(kept.headers["Message-ID"], routing.local_message_id(KEY))
        self.assertEqual(kept.headers["In-Reply-To"], first["message_id"])
        self.assertEqual([(p.name, p.type, p.data) for p in kept.parts],
                         [("plot.png", "image/png", PNG), ("notes.txt", "text/plain", b"a,b\n"),
                          ("PLOT (2).png", "image/png", PNG[:100])])
        self.assertEqual(self.answered(t, {"text": "See the plot.", "files": files})[1], got)   # a retry: no second
        self.assertEqual(self.st.con.execute("select count(*) from inbound").fetchone()[0], 1)

        shown = mailbox.show(self.st, CFG, t, 2e9)
        mine = shown["messages"][1]
        self.assertEqual(mine["attachments"], [{"index": 1, "name": "plot.png", "type": "image/png", "size": len(PNG)},
                                               {"index": 2, "name": "notes.txt", "type": "text/plain", "size": 4},
                                               {"index": 3, "name": "PLOT (2).png", "type": "image/png", "size": 100}])
        self.assertIn('<a class="att" href="mailbox-part:%s/1">plot.png</a>' % got["key"], shown["document"])
        self.assertIn("See the plot.", shown["document"])
        self.assertTrue(shown["thread"]["attachments"])          # the agent's own mail has none
        code, out, err = self.main(["mailbox", "part", got["key"], "3"])
        self.assertEqual(json.loads(out), {"name": "PLOT (2).png", "type": "image/png", "data": b64(PNG[:100])})

    def test_files_alone_need_no_text_and_a_reply_without_files_keeps_no_message(self):
        t = self.agent_mail()["thread_id"]
        code, got, _ = self.answered(t, {"text": "", "files": [{"name": "plot.png", "data": b64(PNG)}]})
        self.assertEqual(code, 0)
        row = self.st.inbound(int(got["key"][1:]))
        self.assertEqual((row["body"], [p.name for p in replyfiles.of_row(row)]), ("", ["plot.png"]))
        code, got, _ = self.answered(t, {"text": "Just words."}, key="w" * 16)
        self.assertIsNone(self.st.inbound(int(got["key"][1:]))["eml"])
        code, out, _ = self.main(["mailbox", "answer", t, "--key", "p" * 16], stdin='{"text": "plain"}')
        self.assertEqual(self.st.inbound(int(json.loads(out)["key"][1:]))["body"], '{"text": "plain"}')   # no --json

    def test_reply_files_that_are_refused(self):
        t = self.agent_mail()["thread_id"]
        homes.patch(self, mailbox, "MAX_ANSWER_FILE_BYTES", 10)
        one = {"name": "a.png", "data": b64(b"12345")}
        refused = mailbox.ANSWER_REFUSED                                   # the owner can edit these to pass
        cases = [([], "is not {\"text\"", 1), ({"files": [one]}, "is not {\"text\"", 1),
                 ({"text": "x", "files": one}, "is not {\"text\"", 1),
                 ({"text": "x", "files": [{"name": "a"}]}, "is not", 1),
                 ({"text": "x", "files": [{"name": "a.png", "data": "not base64!"}]},
                  "file 'a.png': its data is not base64", 1),
                 ({"text": "x", "files": [one] * 21}, "the reply has 21 files; the most is 20", refused),
                 ({"text": "x", "files": [one, one, one]}, "the reply's files are 15 B; the most is 10 B", refused),
                 ({"text": " ", "files": []}, "the reply is empty", refused)]
        for payload, said, exit_code in cases:
            with self.subTest(said=said):
                code, got, err = self.answered(t, payload)
                self.assertEqual((code, got), (exit_code, None))
                self.assertIn(said, err)
        code, _, err = self.main(["mailbox", "answer", t, "--key", KEY, "--json"], stdin="{not json")
        self.assertEqual(code, 1)
        self.assertIn("the reply is not JSON", err)
        self.assertEqual(self.st.con.execute("select count(*) from inbound").fetchone()[0], 0)
        self.assertEqual({p.stem for p in config.MESSAGES_DIR.glob("*/*.eml")},
                         {r["eml"] for r in self.st.con.execute("select eml from sent")})   # only the agent's mail kept


class Widgets(Mailbox):
    """```choices and ```plot blocks on the way out (agent-mail send and a proxied request) and in show."""

    CHOICES = {"question": "Which do you want?", "options": [{"label": "Wait"}, {"label": "Ship it", "recommended": True}]}
    PLOT = {"title": "Accuracy", "kind": "line", "x": {}, "y": {}, "series": [{"name": "a", "x": [0, 1], "y": [0, 1]}],
            "image": "acc"}

    def body(self, text):
        path = homes.temp_dir(self) / "body.txt"
        path.write_text(text)
        return str(path)

    def send_mail(self, text, html=None, images=()):
        """agent-mail send --unrouted with this body (and --html, --image NAME=PATH): its sent row."""
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.dict(os.environ, SSH_CONNECTION=""):
            self.am.do_send(self.ctx, argparse.Namespace(to="owner", cc=None, subject="pick", unrouted=True,
                                                         body_file=self.body(text), html=html, image=list(images),
                                                         attach=None, alert=None))
        return self.st.con.execute("select * from sent order by id desc limit 1").fetchone()

    def blocks(self):
        return "Pick one.\n\n```choices\n%s\n```\n\n```plot\n%s\n```\n" % (json.dumps(self.CHOICES),
                                                                             json.dumps(self.PLOT))

    def test_gmail_gets_the_fallbacks_the_row_keeps_the_widgets_and_show_marks_their_places(self):
        png = homes.temp_dir(self) / "acc.png"
        png.write_bytes(PNG)
        row = self.send_mail(self.blocks(), images=["acc=%s" % png])
        msg, _ = self.sent[-1]
        text = msg.get_body(("plain",)).get_content()
        page = msg.get_body(("html",)).get_content()
        self.assertIn("1. Wait\n2. Ship it (recommended)\n", text)
        self.assertNotIn("```", text)
        self.assertIn('<div data-agentmail-widget="0">', page)
        self.assertEqual(page.count("cid:acc"), 1)                                # in the plot's place, once
        self.assertEqual(json.loads(row["widgets"]), [{"kind": "choices", "spec": self.CHOICES},
                                                      {"kind": "plot", "spec": self.PLOT}])
        self.assertEqual(messages.load(row["eml"]), self.raws[-1])                # kept as Gmail got it
        self.assertIn("1. Wait", row["body"])
        shown = mailbox.show(self.st, CFG, row["thread_id"], 2e9)
        (m,) = shown["messages"]
        key = "s%d" % row["id"]
        self.assertEqual(m["widgets"], [{"id": key + "-0", "kind": "choices", "spec": self.CHOICES},
                                        {"id": key + "-1", "kind": "plot", "spec": self.PLOT}])
        doc = shown["document"]
        self.assertIn('<div class="widget" data-widget="%s-0">' % key, doc)
        place = doc[doc.index('data-widget="%s-1"' % key):]
        self.assertTrue(place[:400].count("data:image/png;base64,"), place[:400])   # the image inside its place
        self.assertNotIn("data-agentmail-widget", doc)

    def test_a_broken_block_stops_the_mail_before_anything_is_sent_or_kept(self):
        bad = self.blocks().replace('"Ship it"', '"' + "x" * 121 + '"')
        with self.assertRaisesRegex(outbound.MailError, r"widget block 1 \(choices\): options\[1\]\.label: at most 120"):
            self.send_mail(bad)
        with self.assertRaisesRegex(outbound.MailError, "cannot also have --html"):
            html = homes.temp_dir(self) / "mine.html"
            html.write_text("<p>mine</p>")
            self.send_mail("```choices\n%s\n```" % json.dumps(self.CHOICES), html=str(html))
        self.fake.send_raw.assert_not_called()
        self.assertEqual((self.st.max_sent_id(), self.sent), (0, []))
        self.assertFalse(config.MESSAGES_DIR.exists() and any(config.MESSAGES_DIR.iterdir()))

    def test_a_proxied_mail_is_prepared_or_checked_on_the_desktop(self):
        typed = {"text": "```choices\n%s\n```" % json.dumps(self.CHOICES), "html": None, "images": [], "files": []}
        got = rpc._proxied_mail(typed)                                      # from an agent-mail that did not prepare
        self.assertEqual(got.widgets, ({"kind": "choices", "spec": self.CHOICES},))
        self.assertIn('data-agentmail-widget="0"', got.html)
        again = rpc._proxied_mail(got.as_json())                             # from one that did
        self.assertEqual(again, got)
        tampered = dict(got.as_json(), widgets=[{"kind": "choices", "spec": dict(self.CHOICES, options=[])}])
        with self.assertRaisesRegex(outbound.MailError, "options: must be a list"):
            rpc._proxied_mail(tampered)

    def test_marks_in_an_agent_s_own_html_place_no_widget(self):
        html = homes.temp_dir(self) / "own.html"
        html.write_text('<div data-agentmail-widget="0" data-widget="s1-0">mine</div>')
        row = self.send_mail("text", html=str(html))
        self.assertIsNone(row["widgets"])
        shown = mailbox.show(self.st, CFG, row["thread_id"], 2e9)
        self.assertEqual(shown["messages"][0]["widgets"], [])
        self.assertNotIn("data-widget", shown["document"])
        self.assertNotIn("data-agentmail-widget", shown["document"])


class Show(Mailbox):
    PNG = pictures.png(1200, 700)

    def test_a_thread_s_messages_and_its_page_open_at_the_unread_and_the_last(self):
        old = self.agent_mail(subject="Run A results", text="Before the store.", at=100)
        self.st.con.execute("update sent set eml=null, attachments=null where id=?", (old["id"],))
        self.mark([old["thread_id"]], "read", upto=old["id"], now=150)
        reply = self.answer(old["thread_id"], "Plot it, please.")
        self.st.con.execute("update inbound set received_at=200")
        mail = outbound.Mail("Here it is.", None, [("acc", self.PNG)], [("results.csv", b"a,b\n1,2\n")])
        outbound.transmit(self.ctx, self.sess, OWNER, "sam@example.com", "Re: " + old["subject"], mail,
                          self.st.inbound(int(reply["key"][1:])))
        self.st.con.execute("update sent set sent_at=300 where id=2")
        code, out, err = self.main(["mailbox", "show", old["thread_id"]])
        self.assertEqual((code, err), (0, ""))
        got = json.loads(out)
        self.assertEqual(got["thread"], self.listed()[old["thread_id"]])
        first, mine, last = got["messages"]
        self.assertEqual(first, {"key": "s1", "from": "mailtab (claude)", "mine": False, "to": OWNER, "cc": "",
                                 "ts": 100, "subject": old["subject"], "unread": False, "stored": False,
                                 "attachments": [], "status": None, "widgets": []})   # mail from before widgets
        self.assertEqual(mine, {"key": reply["key"], "from": "Alex", "mine": True, "ts": 200, "unread": False,
                                "stored": True, "attachments": [], "status": "sending"})
        self.assertEqual((last["unread"], last["stored"], last["cc"]), (True, True, "sam@example.com"))
        (attachment,) = last["attachments"]
        self.assertEqual((attachment["name"], attachment["type"], attachment["size"]), ("results.csv", "text/csv", 8))
        page = got["document"]
        self.assertIn('<h1 class="subject">%s</h1>\n<p class="about">3 mails · %s</p>'
                      % (got["thread"]["subject"], ", ".join(got["thread"]["agents"])), page)
        self.assertIn('<details id="s1" class="msg">', page)                        # read, and not the last
        self.assertIn('<details id="s2" class="msg" open>', page)
        self.assertIn(gmail_link("all/g1"), page)                                   # sent before the store
        self.assertIn("Before the store.", page)
        self.assertIn("mailbox-part:s2/%d" % attachment["index"], page)
        self.assertIn("data:image/png;base64,", page)                               # the inline plot, from its part
        self.assertEqual(self.st.mailbox_flags()[old["thread_id"]]["seen_id"], 1)   # showing marks nothing read
        self.st.update_inbound(int(reply["key"][1:]), action="held", detail="delivery failed (1): refused")
        self.assertEqual(mailbox.show(self.st, CFG, old["thread_id"], 2e9)["messages"][1]["status"],
                         "held: delivery failed (1): refused")
        code, out, err = self.main(["mailbox", "part", "s2", str(attachment["index"])])
        self.assertEqual(json.loads(out), {"name": "results.csv", "type": "text/csv",
                                           "data": base64.b64encode(b"a,b\n1,2\n").decode()})

    def test_a_bare_address_in_a_plain_text_mail_is_a_link_on_its_page(self):
        body = homes.temp_dir(self) / "body.txt"
        body.write_text("The page: https://claude.ai/artifact/abc-123?x=1&y=2.\n")
        code, out, err = self.main(["send", "--unrouted", "--to", "owner", "--subject", "Artifact", "--body-file",
                                    str(body)], env={"SSH_CONNECTION": ""})
        self.assertEqual((code, err), (0, ""))
        thread = self.st.con.execute("select thread_id from sent order by id desc limit 1").fetchone()["thread_id"]
        code, out, err = self.main(["mailbox", "show", thread])
        self.assertEqual((code, err), (0, ""))
        url = "https://claude.ai/artifact/abc-123?x=1&amp;y=2"
        self.assertIn('<p>The page: <a href="%s" style="color: #0969da;" rel="noreferrer noopener">%s</a>.</p>'
                      % (url, url), json.loads(out)["document"])

    def test_what_show_and_part_refuse(self):
        sent = self.agent_mail()
        self.st.con.execute("update sent set eml=null where id=?", (sent["id"],))
        stored = self.agent_mail(subject="Stored")
        for argv, said in ((["show", "nope"], "not in the mailbox"),
                           (["part", "s%d" % sent["id"], "1"], "is no stored message"),
                           (["part", "i1", "1"], "is no stored message"),
                           (["part", "x1", "1"], "is no stored message"),
                           (["part", "s%d" % stored["id"], "9"], "has no part 9")):
            code, out, err = self.main(["mailbox"] + argv)
            self.assertEqual((code, out), (4, ""), argv)
            self.assertIn(said, err)


def gmail_link(view):
    """The link to view in the agents account's Gmail, as the page writes it."""
    return outbound.gmail.web_url(CFG["account"], view).replace("&", "&amp;")


class TabReplies(Mailbox):
    """The daemon routes a reply written in the tab with the code that routes Alex's email. The boundaries the tests
    stand in for: deliver.deliver_session is agent-send into a live session (or SSH to the Mac's); orchestrate.run_event
    is the orchestrator's claude CLI run; recovery.recover searches transcripts here and on the Mac over SSH, and
    must not run at all in these tests."""

    def poll(self, cfg=CFG):
        self.fake.history_since.return_value = ([], "after")
        self.st.set_meta("history_id", "before")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.room.poll(self.fake, self.st, cfg, False)
        return out.getvalue()

    def emailed(self, thread, subject, text, gid):
        """Alex's email in thread, as Gmail gives it, put through the daemon."""
        hdrs = [("From", "Alex <%s>" % OWNER), ("Subject", subject), ("Message-ID", "<%s@mail.gmail.com>" % gid),
                ("In-Reply-To", "<g1@mail.gmail.com>"),
                ("Authentication-Results", fakes.auth_header(OWNER.rsplit("@", 1)[1]))]   # DKIM of the owner's domain
        self.fake.get_full.return_value = fakes.gmail_message(hdrs, [fakes.text_part(text)], gid=gid,
                                                              thread_id=thread)
        with contextlib.redirect_stdout(io.StringIO()):
            self.room.process(self.fake, self.st, CFG, gid, False)
        return self.st.inbound_by_gmail_id(gid)

    def test_a_tab_reply_reaches_the_session_as_his_email_does_with_no_labels(self):
        first = self.agent_mail()
        with mock.patch.object(deliver, "deliver_session", return_value=(0, "sent")) as send:
            by_mail = self.emailed(first["thread_id"], "Re: " + first["subject"], "Ship it.", "in1")
            self.fake.modify.reset_mock()
            self.fake.ensure_label.reset_mock()
            by_tab = self.st.inbound(int(self.answer(first["thread_id"], "Ship it.")["key"][1:]))
            log = self.poll()
        (mail_text,), (tab_text,) = [c.args[1:2] for c in send.call_args_list]
        self.assertEqual(tab_text, mail_text.replace("agent-mail reply %d" % by_mail["id"],
                                                     "agent-mail reply %d" % by_tab["id"]))
        self.assertTrue(tab_text.startswith('[email from Alex <%s> re "Re: %s"' % (OWNER, first["subject"])))
        self.assertEqual(self.st.inbound(by_tab["id"])["action"], "delivered")
        self.fake.modify.assert_not_called()
        self.fake.ensure_label.assert_not_called()
        self.assertIn("tab    #%d from %s" % (by_tab["id"], OWNER), log)
        self.assertIn("deliver #%d (owner)" % by_tab["id"], log)

    def test_a_tab_reply_to_a_gone_session_goes_to_the_orchestrator_with_the_thread(self):
        first = self.agent_mail(text="The results you asked for.")
        self.fake.thread_messages.return_value = [({"from": CFG["account"]}, "The results you asked for.", 1, "g1")]
        row = self.st.inbound(int(self.answer(first["thread_id"], "Rerun it.")["key"][1:]))
        with mock.patch.object(deliver, "deliver_session", return_value=(4, "no such session")), \
                mock.patch.object(self.room.orchestrate, "run_event", return_value=INFO) as run, \
                mock.patch.object(recovery, "recover") as recover:
            self.poll()
        recover.assert_not_called()
        text = run.call_args.args[0]
        self.assertTrue(text.startswith('[email from Alex <%s> (Alex) re "Re: %s" · the agent that owned this thread '
                                        '(mailtab, claude session 12345678 on desktop) has closed or exited'
                                        % (OWNER, first["subject"])), text)
        self.assertIn("agent (ours)]\nThe results you asked for.", text)
        self.assertTrue(text.endswith("--- latest message ---\nRerun it."), text)
        self.assertEqual(self.st.inbound(row["id"])["action"], "delivered")
        self.fake.modify.assert_not_called()

    def test_a_tab_reply_to_unrouted_mail_goes_to_the_orchestrator_as_his_email_would(self):
        first = self.agent_mail(subject="[cloud-watchdog] Daily", sess=None)
        self.fake.thread_messages.return_value = [({"from": CFG["account"]}, "report", 1, "g1")]
        row = self.st.inbound(int(self.answer(first["thread_id"], "Close it.")["key"][1:]))
        self.assertEqual((row["matched_tag"], row["match_rule"]), (None, None))
        with mock.patch.object(self.room.orchestrate, "run_event", return_value=INFO) as run, \
                mock.patch.object(recovery, "recover") as recover:
            self.poll()
        recover.assert_not_called()
        run.assert_called_once()
        self.assertEqual(self.st.inbound(row["id"])["action"], "delivered")
        self.assertEqual(len(self.sent), 1)   # no notice to Alex

    def test_a_tab_reply_that_fails_is_held_once_without_labels_and_waits_for_a_person(self):
        first = self.agent_mail()
        row = self.st.inbound(int(self.answer(first["thread_id"])["key"][1:]))
        with mock.patch.object(deliver, "deliver_session", side_effect=RuntimeError("agent-send broke")):
            log = self.poll()
        held = self.st.inbound(row["id"])
        self.assertEqual((held["action"], held["detail"]), ("held", "error: RuntimeError: agent-send broke"))
        self.assertIn("error  mailbox:%s (#%d held)" % (KEY, row["id"]), log)
        self.fake.modify.assert_not_called()
        alert = self.sent[-1][0].get_body(("plain",)).get_content()
        self.assertIn("Nothing has been lost: the email is saved in the mailroom.", alert)
        with mock.patch.object(deliver, "deliver_session") as send:
            self.poll()
        send.assert_not_called()
        with mock.patch.object(deliver, "deliver_session", return_value=(0, "sent")), \
                contextlib.redirect_stdout(io.StringIO()):
            self.am.do_release(self.ctx, argparse.Namespace(inbound_id=row["id"], target="origin", cli=None))
        self.assertEqual(self.st.inbound(row["id"])["action"], "delivered")
        self.fake.modify.assert_not_called()

    def between_polls(self, seconds):
        """(the log, the seconds slept, and the seconds slept before each delivery) of the daemon's wait of `seconds`
        before its next poll, deliver.deliver_session standing in for agent-send."""
        slept, delivered = [], []

        def sent(*args, **kwargs):
            delivered.append(len(slept))
            return 0, "sent"
        with mock.patch.object(self.room.time, "sleep", side_effect=slept.append), \
                mock.patch.object(deliver, "deliver_session", side_effect=sent), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.room.between_polls(self.fake, self.st, CFG, seconds, False)
        return out.getvalue(), len(slept), delivered

    def local_mail(self):
        """An agent mail to the owner kept for the Mail tab alone (config mailbox.owner_delivery "local"): its thread is
        one Gmail holds no mail of. Returns its sent row."""
        self.ctx = outbound.Context(dict(CFG, mailbox={"owner_delivery": "local"}))
        return self.agent_mail()

    def test_a_tab_reply_is_routed_within_a_second_without_asking_gmail(self):
        first = self.local_mail()
        self.assertEqual(self.between_polls(30)[1:], (30, []))   # nothing waits
        row = self.st.inbound(int(self.answer(first["thread_id"], "Ship it.")["key"][1:]))
        log, slept, delivered = self.between_polls(30)
        self.assertEqual((slept, delivered), (30, [1]))
        self.assertEqual(self.st.inbound(row["id"])["action"], "delivered")
        self.assertIn("tab    #%d from %s" % (row["id"], OWNER), log)
        self.fake.history_since.assert_not_called()
        self.fake.thread_messages.assert_not_called()

    def test_while_gmail_fails_a_tab_reply_is_routed_all_the_same(self):
        first = self.local_mail()
        row = self.st.inbound(int(self.answer(first["thread_id"])["key"][1:]))
        self.fake.history_since.side_effect = OSError("Gmail cannot be reached")
        self.st.set_meta("history_id", "before")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertRaises(OSError, self.room.poll, self.fake, self.st, CFG, False)   # the poll before fails
        self.assertEqual(self.between_polls(5)[2], [1])
        self.assertEqual(self.st.inbound(row["id"])["action"], "delivered")

    def test_a_reply_in_a_thread_gmail_holds_waits_for_the_poll(self):
        """Its route to the orchestrator, for a session gone, would read the thread from Gmail."""
        first = self.agent_mail()   # sent through Gmail (owner_delivery "gmail"), so Gmail holds the thread
        row = self.st.inbound(int(self.answer(first["thread_id"])["key"][1:]))
        self.assertEqual(self.between_polls(30)[2], [])
        self.assertEqual(self.st.inbound(row["id"])["action"], "local")
        with mock.patch.object(deliver, "deliver_session", return_value=(0, "sent")):
            self.poll()
        self.assertEqual(self.st.inbound(row["id"])["action"], "delivered")

    def failing_once(self, what, then):
        """between_polls(2) with the store's method `what` raising "database is locked" once, then giving then: (the
        log, the seconds slept, the seconds slept before each delivery)."""
        with mock.patch.object(self.st, what, side_effect=[sqlite3.OperationalError("database is locked"), then]):
            return self.between_polls(2)

    def test_a_store_that_cannot_be_read_is_logged_and_read_again_a_second_later(self):
        said = "tab replies not routed between polls: OperationalError: database is locked; tried again in a second"
        first = self.local_mail()
        row = self.st.inbound(int(self.answer(first["thread_id"])["key"][1:]))
        log, slept, delivered = self.failing_once("local_replies_waiting", self.st.local_replies_waiting())
        self.assertEqual((slept, delivered), (2, [2]))
        self.assertIn(said, log)
        self.assertEqual(self.st.inbound(row["id"])["action"], "delivered")
        row = self.st.inbound(int(self.answer(first["thread_id"], key="q" * 20)["key"][1:]))   # a second reply
        log, slept, delivered = self.failing_once("thread_in_gmail", False)
        self.assertEqual((slept, delivered), (2, [2]))
        self.assertIn(said, log)
        self.assertEqual(self.st.inbound(row["id"])["action"], "delivered")

    def test_a_stopping_daemon_leaves_tab_replies_waiting(self):
        first = self.agent_mail()
        row = self.st.inbound(int(self.answer(first["thread_id"])["key"][1:]))
        self.room.STOP = True
        self.addCleanup(setattr, self.room, "STOP", False)
        with mock.patch.object(deliver, "deliver_session") as send:
            self.poll()
        send.assert_not_called()
        self.assertEqual(self.st.inbound(row["id"])["action"], "local")


class TabReplyFiles(TabReplies):
    """The files of a tab reply go to the machine of whoever is handed the reply, before its text, and the text says
    where they are. SSH to the Mac is the boundary: subprocess.run stands in for it, and the Mac's own agent-mail rpc,
    run here with the Mac's config and files folder, answers it; agent-send on each machine is a stand-in that records
    what reached a session."""

    def setUp(self):
        super().setUp()
        self.here = homes.temp_dir(self) / "files"
        homes.patch(self, replyfiles, "FILES_DIR", self.here)
        self.mac_files = homes.temp_dir(self) / "mac-files"
        self.mac_config = homes.temp_dir(self) / "config.json"
        self.mac_config.write_text(json.dumps(MAC_FILE))
        self.asked = []          # the ops the Mac was asked for, in order
        self.on_mac = []         # the texts agent-send handed a session on the Mac
        self.mac = self.st.session_for("claude", MAC_SID, "macagent", origin_host="mac")

    def ssh(self, cmd, input, **_kw):
        """The Mac answering one request with its own agent-mail rpc."""
        self.asked.append(json.loads(input)["op"])
        with mock.patch.object(config, "CONFIG_PATH", self.mac_config), \
                mock.patch.object(replyfiles, "FILES_DIR", self.mac_files), \
                mock.patch.object(deliver, "deliver", side_effect=lambda cli, sid, text, **kw: (
                    self.on_mac.append(text), (0, "queued"))[1]), \
                mock.patch("sys.stdin", io.StringIO(input)), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(self.am.main(["rpc"]), 0)
        return mock.Mock(returncode=0, stdout=out.getvalue(), stderr="")

    def reply_with_files(self, sess="mailtab"):
        first = self.agent_mail(sess=sess)
        got = self.answer(first["thread_id"], "See the plot.", files=[("plot.png", PNG), ("notes.txt", b"a,b\n")])
        return self.st.inbound(int(got["key"][1:]))

    def said(self, folder, row):
        """The lines a reply's files add to its text when they are in folder."""
        d = folder / ("i%d" % row["id"])
        return ("See the plot.\n\nAlex attached 2 files, saved on this machine; open them with your file or image "
                "tools:\n- %s (image/png, %s)\n- %s (text/plain, 4 B)" % (d / "plot.png", mailview.size(len(PNG)),
                                                                        d / "notes.txt"))

    def test_on_this_machine_the_files_are_beside_the_session_and_named_in_its_text(self):
        row = self.reply_with_files()
        with mock.patch.object(deliver, "deliver_session", return_value=(0, "sent")) as send:
            log = self.poll()
        text = send.call_args.args[1]
        self.assertTrue(text.endswith("\n" + self.said(self.here, row)), text)
        d = self.here / ("i%d" % row["id"])
        self.assertEqual(((d / "plot.png").read_bytes(), (d / "notes.txt").read_bytes()), (PNG, b"a,b\n"))
        self.assertEqual(stat.S_IMODE((d / "plot.png").stat().st_mode), 0o600)
        self.assertIn("files  #%d: 2 put on desktop for claude@desktop mailtab" % row["id"], log)
        self.assertEqual(self.st.inbound(row["id"])["action"], "delivered")

    def test_on_the_mac_the_files_are_put_there_before_the_text_that_names_them(self):
        row = self.reply_with_files(sess=self.mac)
        with mock.patch.object(subprocess, "run", side_effect=self.ssh):
            log = self.poll()
        self.assertEqual(self.asked, ["files", "deliver"])
        (text,) = self.on_mac
        self.assertTrue(text.endswith("\n" + self.said(self.mac_files, row)), text)
        self.assertEqual((self.mac_files / ("i%d" % row["id"]) / "plot.png").read_bytes(), PNG)
        self.assertFalse((self.here / ("i%d" % row["id"])).exists())
        self.assertIn("files  #%d: 2 put on mac" % row["id"], log)
        self.assertEqual(self.st.inbound(row["id"])["action"], "queued")

    def test_files_the_mac_does_not_take_hold_the_reply_until_it_is_released(self):
        row = self.reply_with_files(sess=self.mac)
        older_mac = json.dumps({"protocol": 1, "ok": False, "error": "unsupported RPC operation"})
        with mock.patch.object(subprocess, "run", return_value=mock.Mock(returncode=0, stdout=older_mac,
                                                                         stderr="")) as run, \
                mock.patch.object(recovery, "recover"):
            self.poll()
        self.assertEqual(run.call_count, 1)                          # no text without its files
        held = self.st.inbound(row["id"])
        self.assertEqual((held["action"], held["detail"]),
                         ("held", "delivery failed (1): the files were not put on mac: mac: unsupported RPC "
                                  "operation"))
        release = argparse.Namespace(inbound_id=row["id"], target="origin", cli=None)
        with mock.patch.object(subprocess, "run", return_value=mock.Mock(returncode=0, stdout=older_mac, stderr="")), \
                contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            self.am.do_release(self.ctx, release)
        self.assertIn("delivery failed: the files were not put on mac: mac: unsupported RPC operation",
                      err.getvalue())
        self.assertEqual(self.st.inbound(row["id"])["action"], "held")
        with mock.patch.object(subprocess, "run", side_effect=self.ssh), contextlib.redirect_stdout(io.StringIO()):
            self.am.do_release(self.ctx, release)
        self.assertEqual(self.asked, ["files", "deliver"])
        self.assertTrue(self.on_mac[0].endswith("\n" + self.said(self.mac_files, row)))
        self.assertEqual(self.st.inbound(row["id"])["action"], "queued")

    def test_the_orchestrator_gets_the_files_here_and_so_does_a_rerun(self):
        row = self.reply_with_files(sess=None)
        self.fake.thread_messages.return_value = [({"from": CFG["account"]}, "report", 1, "g1")]
        with mock.patch.object(self.room.orchestrate, "run_event", return_value=INFO) as run, \
                mock.patch.object(recovery, "recover"):
            log = self.poll()
            self.assertTrue(run.call_args.args[0].endswith("\n" + self.said(self.here, row)))
            self.assertIn("files  #%d: 2 put here for the orchestrator" % row["id"], log)
            with contextlib.redirect_stdout(io.StringIO()):
                self.am.do_rerun(self.ctx, argparse.Namespace(inbound_id=row["id"]))
            self.assertTrue(run.call_args.args[0].endswith("\n" + self.said(self.here, row)))

    def test_only_the_central_mailroom_may_put_files_and_only_safe_ones(self):
        def rpc(cfg_file, **req):
            path = homes.temp_dir(self) / "config.json"
            path.write_text(json.dumps(cfg_file))
            wire = json.dumps(dict({"protocol": 1, "op": "files", "key": "i7",
                                    "files": [{"name": "a.png", "data": b64(PNG)}]}, **req))
            with mock.patch.object(config, "CONFIG_PATH", path), mock.patch("sys.stdin", io.StringIO(wire)), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.am.main(["rpc"])
            return json.loads(out.getvalue()).get("error")
        to_mac = dict(source_host="desktop", destination_host="mac")
        self.assertEqual(rpc(CFG_FILE, source_host="mac", destination_host="desktop"),
                         "only the configured central mailroom may write a reply's files")
        self.assertIn("is not a reply's key", rpc(MAC_FILE, key="../i7", **to_mac))
        self.assertIn("must be safe and distinct", rpc(MAC_FILE, files=[{"name": "../a.png", "data": b64(PNG)}],
                                                       **to_mac))
        self.assertIn("must be safe and distinct", rpc(MAC_FILE, files=[{"name": "a.png", "data": b64(PNG)}] * 2,
                                                       **to_mac))
        self.assertEqual(list(self.here.glob("**/*")), [])


class Sync(Mailbox):
    """The tab and Alex's Gmail brought into step: done in either is done in both."""

    def sync(self, inbox, unread, now=2e9):
        return mailbox.sync(self.st, CFG, {"inbox": inbox, "unread": unread}, now)

    def test_what_is_done_in_either_is_done_in_both(self):
        a = self.agent_mail(subject="A")   # in both inboxes, unread in both: left as it is
        b = self.agent_mail(subject="B")   # read in Gmail: read in the tab
        c = self.agent_mail(subject="C")   # read in the tab, unread in Gmail: Gmail marks it read
        d = self.agent_mail(subject="D")   # archived and read in the tab, in Gmail's inbox and unread: Gmail both
        e = self.agent_mail(subject="E")   # archived in Gmail but unread: archived in the tab, still unread
        f = self.agent_mail(subject="F")   # snoozed in the tab: left as it is, here and in Gmail
        mine = self.his_mail("t-his")["thread_id"]
        self.mark([c["thread_id"], d["thread_id"]], "read", upto=d["id"], now=1000)
        self.mark([d["thread_id"]], "archive", upto=d["id"], now=1000)
        self.mark([f["thread_id"]], "snooze", upto=f["id"], until=3e9, now=1000)
        before = self.st.mailbox_flags()
        c_given = " <%s> " % c["message_id"].upper()           # compared without <> and case, returned as given
        got = self.sync([a["message_id"], b["message_id"], c["message_id"], d["message_id"], f["message_id"]],
                        [a["message_id"], c_given, d["message_id"], e["message_id"], f["message_id"]])
        self.assertEqual(got, {"ok": True, "archived": 2, "read": 1,                          # e, his; b
                               "gmail": {"archive": [d["message_id"]], "read": sorted([c_given, d["message_id"]])}})
        listed = self.listed()
        self.assertEqual({k: (listed[t["thread_id"]]["box"], listed[t["thread_id"]]["unread"])
                          for k, t in (("a", a), ("b", b), ("c", c), ("d", d), ("e", e), ("f", f))},
                         {"a": ("inbox", True), "b": ("inbox", False), "c": ("inbox", False),
                          "d": ("archived", False), "e": ("archived", True), "f": ("snoozed", True)})
        self.assertEqual((listed[mine]["box"], listed[mine]["unread"]), ("archived", False))
        self.assertNotIn(a["thread_id"], self.st.mailbox_flags())         # already in step: nothing written
        self.assertEqual(self.st.mailbox_flags()[f["thread_id"]], before[f["thread_id"]])
        # once Gmail has made those changes, the two are in step
        self.assertEqual(self.sync([a["message_id"], b["message_id"], c["message_id"], f["message_id"]],
                                   [a["message_id"], e["message_id"], f["message_id"]]),
                         {"ok": True, "archived": 0, "read": 0, "gmail": {"archive": [], "read": []}})

    def test_nothing_comes_back_to_the_inbox_or_goes_unread(self):
        t = self.agent_mail()
        self.mark([t["thread_id"]], "read", upto=t["id"], now=1000)
        self.mark([t["thread_id"]], "archive", upto=t["id"], now=1000)
        self.assertEqual(self.sync([t["message_id"]], [t["message_id"]]),
                         {"ok": True, "archived": 0, "read": 0,
                          "gmail": {"archive": [t["message_id"]], "read": [t["message_id"]]}})
        self.assertEqual((self.listed()[t["thread_id"]]["box"], self.listed()[t["thread_id"]]["unread"]),
                         ("archived", False))

    def test_sync_from_the_command_line_and_what_it_refuses(self):
        t = self.agent_mail()
        code, out, err = self.main(["mailbox", "sync"], stdin=json.dumps({"inbox": [], "unread": []}))
        self.assertEqual((code, json.loads(out)),
                         (0, {"ok": True, "archived": 1, "read": 1, "gmail": {"archive": [], "read": []}}))
        self.assertEqual(err, "mailbox sync: 1 threads archived and 1 read in the tab; Gmail to archive 0 mails and "
                              "mark 0 read\n")
        for stdin, said in (("[]", "sync wants"), ('{"inbox": ["x"]}', "sync wants"),
                            ('{"inbox": [1], "unread": []}', "sync wants"), ("{", "is not JSON")):
            code, out, err = self.main(["mailbox", "sync"], stdin=stdin)
            self.assertEqual((code, out), (1, ""), stdin)
            self.assertIn(said, err)
        code, out, err = self.main(["mailbox", "sync"], stdin='{"inbox": [], "unread": []}', env={"CLAUDECODE": "1"})
        self.assertEqual((code, out), (2, ""))
        self.assertIn("refusing mailbox sync inside an agent session", err)
        self.assertEqual(self.listed()[t["thread_id"]]["box"], "archived")


class GroupTabReply(GroupBase):
    """A reply written in the tab to a group's mail becomes Alex's post there, as his emailed reply does."""

    def setUp(self):
        super().setUp()
        self.st = Store(homes.temp_dir(self) / "mailroom.sqlite")
        self.addCleanup(self.st.con.close)
        self.room = load_script("agent-mailroom")
        self.sent = fakes.sending_gmail(self, outbound, self.room, mailroom, alerts)
        homes.patch(self, outbound, "Store", lambda: self.st)
        homes.patch(self, config, "MESSAGES_DIR", homes.temp_dir(self) / "messages")

    def test_a_tab_reply_to_a_group_s_mail_is_his_post(self):
        gid = self.group(A, "Release", "bob")
        groupmail.announce(self.room.gmail, self.st, self.cfg)
        self.delivered.clear()
        with no_agent_env():
            reply = mailbox.answer(self.st, self.cfg, "t1", KEY, "Ship it.", [])
        self.room.gmail.history_since.return_value = ([], "after")
        self.st.set_meta("history_id", "before")
        with contextlib.redirect_stdout(io.StringIO()):
            self.room.poll(self.room.gmail, self.st, self.cfg, False)
        post, = json.loads(self.run_(OWNER_ACTOR, "posts", group=gid, json=True))
        self.assertEqual((post["id"], post["from_agent"], post["text"]),
                         (groupmail.post_id(routing.local_gmail_id(KEY)), None, "Ship it."))
        self.assertEqual(sorted(self.names_delivered()), ["alice", "bob"])
        self.assertEqual(self.st.inbound(int(reply["key"][1:]))["action"], "delivered")
        self.room.gmail.modify.assert_not_called()

    def test_a_group_takes_no_files(self):
        self.group(A, "Release", "bob")
        groupmail.announce(self.room.gmail, self.st, self.cfg)
        said = "goes to group 'Release', which takes text only"
        with no_agent_env(), self.assertRaisesRegex(outbound.MailError, said) as refused:
            mailbox.answer(self.st, self.cfg, "t1", KEY, "Ship it.", [("plot.png", PNG)])
        self.assertEqual(refused.exception.exit_code, mailbox.ANSWER_REFUSED)
        self.assertIsNone(self.st.inbound_by_gmail_id(routing.local_gmail_id(KEY)))


class ReplyFileNames(unittest.TestCase):
    """A reply's file names, written on the Mac's file system as well as the desktop's, and what tells the agent."""

    def test_names_are_one_path_component_without_controls_or_leading_dots(self):
        long = "x" * 300
        self.assertEqual([replyfiles.safe_name(n) for n in ("../../etc/passwd", "C:\\a\\b.txt", ".bashrc", " . ",
                                                            "a\nb\x00c.png", long + ".png", long + "." + "e" * 20)],
                         ["passwd", "b.txt", "bashrc", replyfiles.DEFAULT_NAME, "abc.png",
                          "x" * (replyfiles.MAX_NAME_CHARS - 4) + ".png", (long + "." + "e" * 20)[:120]])

    def test_names_alike_but_for_case_are_numbered(self):
        self.assertEqual(replyfiles.unique(["a.png", "A.png", "a.png", "b", "a (2).png"]),
                         ["a.png", "A (2).png", "a (3).png", "b", "a (2) (2).png"])
        long = "y" * 200 + ".png"
        first, second = replyfiles.unique([long, long])
        self.assertEqual((len(second) <= replyfiles.MAX_NAME_CHARS, second.endswith(" (2).png"), first == second),
                         (True, True, False))

    def test_a_request_has_room_for_a_reply_s_files_and_an_agent_s_attachments(self):
        biggest = max(mailbox.MAX_ANSWER_FILE_BYTES, outbound.MAX_IMAGES_BYTES)
        self.assertGreaterEqual(remote.MAX_REQUEST, len(base64.b64encode(b"\0" * biggest)) + (1 << 20))


class Backup(Mailbox):
    def targets(self, *names):
        base = homes.temp_dir(self)
        return [str(base / n) for n in names]

    def test_backup_copies_what_a_target_lacks_and_never_deletes(self):
        self.agent_mail()
        target, = self.targets("bk")
        ok, line = backup.run(self.st, [target], 2e9)
        self.assertTrue(ok, line)
        root = Path(target)
        self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
        sha = self.st.con.execute("select eml from sent").fetchone()[0]
        self.assertEqual(messages.read_checked(messages.path_in(root / "messages", sha), sha), self.raws[0])
        day = "mailroom-%s.sqlite.gz" % time.strftime("%Y-%m-%d", time.localtime(2e9))
        self.assertEqual(line, "backup ok: %s: 1 new message, latest.sqlite, %s" % (target, day))
        copy = sqlite3.connect(str(root / "latest.sqlite"))
        self.assertEqual(copy.execute("select eml from sent").fetchone()[0], sha)
        copy.close()
        self.assertTrue(gzip.decompress((root / "daily" / day).read_bytes()).startswith(b"SQLite format 3"))
        self.assertEqual(float(self.st.get_meta(backup.META % target)), 2e9)
        (root / "messages" / "keep-me").write_text("x")
        (root / "daily" / "mailroom-2000-01-01.sqlite.gz").write_text("x")
        self.agent_mail(subject="second")
        ok, line = backup.run(self.st, [target], 2e9 + 60)
        self.assertEqual(line, "backup ok: %s: 1 new message, latest.sqlite" % target)
        self.assertTrue((root / "messages" / "keep-me").exists())
        self.assertEqual(sorted(p.name for p in (root / "daily").iterdir()),
                         ["mailroom-2000-01-01.sqlite.gz", day])

    def test_a_target_that_fails_is_reported_and_the_others_are_copied(self):
        self.agent_mail()
        good, = self.targets("bk")
        unmounted = str(homes.temp_dir(self) / "not-mounted" / "bk")
        homes.config_file(self, dict(CFG_FILE, backup={"targets": [unmounted, good]}))
        code, out, err = self.main(["backup"])
        self.assertEqual(code, 1)
        self.assertIn("backup FAILED: %s: FAILED: OSError: " % unmounted, out)
        self.assertIn("is its disk mounted?", out)
        self.assertIn("%s: 1 new message, latest.sqlite" % good, out)
        self.assertFalse(Path(unmounted).parent.exists())   # never a folder above a target

    def test_backup_refuses_without_targets(self):
        code, out, err = self.main(["backup"])
        self.assertEqual((code, out), (1, ""))
        self.assertIn("config backup.targets is empty", err)


class Backfill(Mailbox):
    def test_backfill_keeps_each_old_mail_once_and_goes_on_past_a_failure(self):
        old = [self.agent_mail(subject=s, cc=OWNER if s == "B" else None) for s in ("A", "B", "C")]
        self.st.con.execute("update sent set eml=null, body=null, cc_addr=null, attachments=null")
        raws = {"g%d" % (i + 1): raw for i, raw in enumerate(self.raws)}
        del raws["g2"]

        def get_raw(svc, gid):
            if gid not in raws:
                raise OSError("404 not found")
            return raws[gid]
        self.fake.get_raw.side_effect = get_raw
        out = []
        self.assertEqual(mailbox.backfill(self.st, "svc", None, out.append), 1)
        rows = {r["gmail_id"]: r for r in self.st.con.execute("select * from sent")}
        for gid in ("g1", "g3"):
            self.assertEqual(messages.load(rows[gid]["eml"]), raws[gid])
            self.assertEqual((rows[gid]["body"], rows[gid]["attachments"]), ("The run finished.\n", 0))   # its text part
        self.assertIsNone(rows["g2"]["eml"])
        self.assertIn("s%d FAILED: OSError: 404 not found" % old[1]["id"], out)
        raws["g2"] = self.raws[1]
        out.clear()
        self.assertEqual(mailbox.backfill(self.st, "svc", None, out.append), 0)
        self.assertEqual(self.st.con.execute("select cc_addr from sent where gmail_id='g2'").fetchone()[0], OWNER)
        self.assertEqual(self.fake.get_raw.call_count, 4)   # the kept ones are not fetched again
        self.assertEqual(out[-1], "backfill: 1 kept, 0 failed")


if __name__ == "__main__":
    unittest.main()

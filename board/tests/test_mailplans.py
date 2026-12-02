"""Mail plans from exact session identities and offline native plan records. No live transcripts or mailbox."""
import json
import os
import re
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixtures
from agentboard import actions, mailplans, sources

SID = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
NOW = 1800000000


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.d = Path(fixtures.enter(self, tempfile.TemporaryDirectory()))
        fixtures.enter(self, mock.patch.object(mailplans, "CACHE", self.d / "cache"))
        self.config = self.d / "plans.json"
        fixtures.enter(self, mock.patch.object(mailplans, "CONFIG", self.config))
        fixtures.enter(self, mock.patch.dict(os.environ, {"RESEARCHER_OUTPUT_DIR": str(self.d / "runs")}))
        self.home = self.d / "claude"
        fixtures.enter(self, mock.patch.object(sources, "claude_logins", return_value=[("test", self.home)]))
        self.db = self.d / "mail.sqlite"
        con = fixtures.mailroom_db(self.db)
        con.executemany("insert into sessions values(?,?,?,?,?,?,?)", [
            ("tag1", "claude", SID, "alpha", str(self.d), 0, "desktop"),
            ("tag2", "claude", OTHER, "alpha", str(self.d), 0, "mac")])
        con.executemany("insert into sent(id,tag,thread_id) values(?,?,?)", [(1, "tag1", "T"), (2, "tag2", "T")])
        con.commit()
        con.close()
        self.store = sources.MailStore(self.db, host_id="desktop")
        self.path = self.home / "projects" / "project" / (SID + ".jsonl")

    def write(self, rows):
        fixtures.write_jsonl(self.path, rows)

    def todo(self, items, at=NOW, sid=SID, key="c1"):
        return fixtures.claude_todos(sid, items, at, key)

    def plan(self, **kw):
        return actions.mail_plan_action({"thread": "T", "key": "s1"}, mail_store=self.store, now=NOW, **kw)["plan"]

    def as_codex(self):
        """Route this test's sender to its private Codex home and rollout; writes only temporary fixtures."""
        codex = self.d / "codex"
        fixtures.enter(self, mock.patch.object(sources, "CODEX_HOME", codex))
        fixtures.codex_home(codex, [{"id": SID, "rollout_path": str(self.path)}])
        with sqlite3.connect(self.db) as con:
            con.execute("update sessions set cli='codex' where tag='tag1'")

    def test_latest_successful_claude_checklist_and_clear(self):
        steps = [{"content": "Inspect", "status": "completed"}, {"content": "Implement", "status": "in_progress"},
                 {"content": "Review", "status": "pending"}]
        self.write(self.todo([{"content": "Old", "status": "pending"}], NOW - 100, key="old") + self.todo(steps))
        p = self.plan()
        self.assertEqual([s["status"] for s in p["steps"]], ["completed", "in_progress", "pending"])
        self.assertEqual((p["agent"], p["updated_at"], p["stale"]), ("alpha", NOW, False))
        self.assertNotIn("sessionId", json.dumps(p))
        self.write(self.todo([]))
        self.assertEqual(self.plan()["availability"], "absent")

    def test_wrong_thread_remote_sender_and_unknown_sender_never_borrow_a_plan(self):
        self.write(self.todo([{"content": "Private", "status": "pending"}]))
        for thread, key in (("Elsewhere", "s1"), ("T", "s2"), ("T", "s99")):
            res = actions.mail_plan_action({"thread": thread, "key": key}, mail_store=self.store, now=NOW)
            self.assertEqual(res["plan"]["availability"], "unavailable")
            self.assertEqual(res["plan"]["steps"], [])

    def test_sidechains_wrong_session_failed_updates_and_partial_lines_are_excluded(self):
        rows = self.todo([{"content": "Actual", "status": "completed"}], NOW - 90000)
        rows += self.todo([{"content": "Other", "status": "completed"}], sid=OTHER)
        side = self.todo([{"content": "Side", "status": "completed"}], key="side")
        for r in side:
            r["isSidechain"] = True
        rows += side
        failed = self.todo([{"content": "Failed", "status": "completed"}], key="failed")
        failed[-1]["message"]["content"][0]["is_error"] = True
        self.write(rows + failed)
        with self.path.open("a") as f:
            f.write('{"type":')
        p = self.plan()
        self.assertEqual(p["steps"], [{"text": "Actual", "status": "completed"}])
        self.assertTrue(p["stale"])

    def test_codex_plan_uses_its_own_rollout_and_successful_tool_result(self):
        self.as_codex()
        self.write(fixtures.codex_plan(SID, [{"step": "Ship <safely>", "status": "in_progress"}], NOW, "p", "update_plan"))
        self.assertEqual(self.plan()["steps"], [{"text": "Ship <safely>", "status": "in_progress"}])

    def test_missing_or_damaged_sources_are_reported_without_transcript_text(self):
        self.assertEqual(self.plan()["availability"], "unavailable")
        self.path.parent.mkdir(parents=True)
        self.path.write_text("private bad json\n")
        p = self.plan()
        self.assertEqual(p["availability"], "unavailable")
        self.assertNotIn("private bad", json.dumps(p))

    def test_append_refreshes_cached_plan_and_unknown_status_is_not_completion(self):
        self.write(self.todo([{"content": "Inspect", "status": "completed"}], key="first"))
        self.assertEqual(self.plan()["steps"][0]["status"], "completed")
        with self.path.open("a") as f:
            for row in self.todo([{"content": "Inspect", "status": "invented"}], key="next"):
                f.write(json.dumps(row) + "\n")
        self.assertEqual(self.plan()["steps"][0]["status"], "unknown")

    def test_claude_native_tasks_use_only_this_session_and_latest_recorded_statuses(self):
        tasks = self.home / "tasks" / SID
        tasks.mkdir(parents=True)
        (tasks / "1.json").write_text(json.dumps({"id": "1", "subject": "Check sources", "status": "completed"}))
        (tasks / "2.json").write_text(json.dumps({"id": "2", "subject": "Compare methods", "status": "in_progress"}))
        alien = self.home / "tasks" / OTHER
        alien.mkdir()
        (alien / "1.json").write_text(json.dumps({"id": "1", "subject": "Unrelated", "status": "completed"}))
        p = self.plan()
        self.assertEqual([s["text"] for s in p["steps"]], ["Check sources", "Compare methods"])
        self.assertEqual(p["source"], "Claude tasks")

    def research(self, name="run-1", checklist="", titles=None):
        """Write a synthetic run and return its user prompt via the shared Researcher fixture builder."""
        state = "---\nrun_id: %s\nstatus: research_complete\ncurrent_step: 2\n---\n# Workflow Progress\n%s" % (name, checklist)
        _, _, _, handoff = fixtures.researcher_run(self.d, name, state,
                                                   titles if titles is not None else ["Clarify", "Research", "Review"])
        return {"sessionId": SID, "type": "user", "message": {"content": handoff}}

    def test_researcher_state_is_preferred_and_never_infers_completion_from_step_numbers(self):
        self.write([self.research()])
        p = self.plan()
        self.assertEqual(p["source"], "Researcher workflow")
        self.assertEqual([s["text"] for s in p["steps"]], ["1. Clarify", "2. Research", "3. Review"])
        self.assertEqual([s["status"] for s in p["steps"]], ["unknown"] * 3)
        self.assertIn("recorded step: 2", p["note"])

    def experiments(self):
        """Write this session's transcript/run fixtures, copy the real-schema synthetic experiment plan and set
        fixture file mtimes. Returns the run path; leaves no task checklist. File errors propagate.
        """
        row = self.research()
        run = fixtures.researcher_experiments(self.d / "runs/run-1")
        for p in run.rglob("*"):
            if p.is_file():
                os.utime(p, (NOW - 100, NOW - 100))
        self.write([row])
        return run

    def test_ordered_experiments_replace_generic_workflow_and_inconclusive_is_completed(self):
        self.experiments()
        p = self.plan()
        self.assertEqual(p["source"], "Researcher experiments")
        self.assertEqual([s["status"] for s in p["steps"]], ["completed", "completed", "in_progress", "pending"])
        self.assertEqual([s["text"] for s in p["steps"]], ["Check a known answer", "Measure the comparison",
                         "Repeat with a control", "Confirm on held-out data"])
        self.assertEqual(p["updated_at"], NOW - 100)
        self.assertIn("outcome", p["note"])

    def test_later_workflow_progress_does_not_replace_the_recorded_experiment_plan(self):
        run = self.experiments()
        state = run / "state.md"
        state.write_text("---\nrun_id: run-1\ncurrent_step: 10\nstatus: audit_remediating\n---\n## Step 10 reopened\n")
        os.utime(state, (NOW + 1, NOW + 1))
        p = self.plan()
        self.assertEqual(p["source"], "Researcher experiments")
        self.assertEqual(len(p["steps"]), 4)
        self.assertIn("recorded step: 10", p["note"])

    def state_plan(self):
        """Write a bound synthetic run with the recorded structured-state schema; return its state path.
        Overwrites transcript/state fixture files and sets the state's mtime; I/O errors propagate.
        """
        row = self.research()
        path = self.d / "runs/run-1/state.md"
        path.write_text((Path(__file__).parent / "data/researcher-state-plan.md").read_text())
        os.utime(path, (NOW - 10, NOW - 10))
        self.write([row])
        return path

    def test_structured_state_experiments_keep_outcomes_not_run_and_private_details_separate(self):
        self.state_plan()
        p = self.plan()
        self.assertEqual(p["source"], "Researcher experiments")
        self.assertEqual([s["text"] for s in p["steps"]], ["Check calibration", "Compare conditions",
            "Repeat the control", "Confirm the measurement"])
        self.assertEqual([s["status"] for s in p["steps"]], ["completed", "not_run", "not_run", "not_run"])
        self.assertNotIn("Private criteria", json.dumps(p))
        self.assertNotIn("/unrelated", json.dumps(p))

    def test_approved_state_experiments_use_the_recorded_selection_order(self):
        path = self.state_plan()
        text = path.read_text().replace("experiment_plan:", "experiment_plan_selection:\n  order:\n"
            "  - exp-001\n  - exp-002\n  - exp-003\n  - exp-004\napproved_experiments:")
        text = re.sub(r'^  execution_order: \d+\n', '', text, flags=re.M)
        path.write_text(text)
        self.assertEqual([s["text"] for s in self.plan()["steps"]][:2], ["Compare conditions", "Check calibration"])
        with self.path.open("a") as f:
            for record in self.todo([{"content": "Newer agent plan", "status": "in_progress"}], NOW + 10):
                f.write(json.dumps(record) + "\n")
        self.assertEqual(self.plan()["source"], "Claude checklist")

    def test_structured_state_rejects_unsafe_or_ambiguous_experiment_records(self):
        path = self.state_plan()
        original = path.read_text()
        for text in (original.replace("experiment_id: exp-002", "experiment_id: ../other"),
                     original.replace("experiment_id: exp-002", "experiment_id: exp-001"),
                     original.replace("execution_order: 1", "execution_order: 2")):
            path.write_text(text)
            self.assertEqual(self.plan()["availability"], "unavailable")

    def test_state_plan_rejects_duplicate_keys_and_unsupported_selection_order(self):
        path = self.state_plan()
        original = path.read_text()
        for extra in ("experiment_plan:\n- experiment_id: exp-009\n  component: Other plan\n",
                      "experiment_plan_selection:\n  order: {ambiguous: order}\n",
                      "experiment_plan_selection: {order: [exp-001, exp-002, exp-003, exp-004]}\n"):
            path.write_text(original.replace("---\n# Workflow", extra + "---\n# Workflow"))
            self.assertEqual(self.plan()["availability"], "unavailable")

    def test_state_scalar_titles_cannot_flatten_nested_private_fields(self):
        path = self.state_plan()
        original = path.read_text()
        path.write_text(original.replace("component: Check calibration",
            "component:\n    pass_criteria: Private nested criteria"))
        p = self.plan()
        self.assertEqual(p["availability"], "unavailable")
        self.assertNotIn("Private nested criteria", json.dumps(p))
        for key in ("pass-criteria", "passCriteria", "pass criteria"):
            with self.subTest(key=key):
                path.write_text(original.replace("component: Check calibration",
                    "component: Normal title\n  %s: Private sibling criterion" % key))
                p = self.plan()
                self.assertEqual(p["steps"][0]["text"], "Normal title")
                self.assertNotIn("Private sibling", json.dumps(p))
                path.write_text(original.replace("component: Check calibration",
                    "component: Normal title\n    %s: Private nested criterion" % key))
                p = self.plan()
                self.assertEqual(p["availability"], "unavailable")
                self.assertNotIn("Private nested", json.dumps(p))

    def test_state_exact_directory_ids_and_ambiguous_numeric_aliases_never_borrow_results(self):
        path = self.state_plan()
        run = path.parent
        for eid in ("exp-1", "exp-001"):
            (run / "experiments" / eid).mkdir(parents=True)
        (run / "experiments/exp-001/results.md").write_text("Finished\n")
        state = "---\nrun_id: run-1\nstatus: complete\nexperiment_plan:\n- experiment_id: %s\n  component: Own step\n---\n"
        path.write_text(state % "exp-1")
        self.assertEqual(self.plan()["steps"], [{"text": "Own step", "status": "unknown"}])
        path.write_text(state % "E1")
        self.assertEqual(self.plan()["steps"], [{"text": "Own step", "status": "unknown"}])
        path.write_text((state % "E1").replace("experiment_id:", "id:"))
        self.assertEqual(self.plan()["availability"], "unavailable")

    def test_state_selection_flow_list_is_explicit_order(self):
        path = self.state_plan()
        path.write_text(path.read_text().replace("---\n# Workflow", "experiment_plan_selection:\n"
            "  order: [exp-001, exp-002, exp-003, exp-004]\n---\n# Workflow"))
        self.assertEqual(self.plan()["steps"][0]["text"], "Compare conditions")

    def test_older_state_id_aliases_and_nested_named_records_keep_their_plan(self):
        path = self.state_plan()
        for field, value in (("id", "E1"), ("id", "exp-001"), ("exp", "1"), ("exp_num", "1"),
                             ("experiment", "1"), ("unit", "EU-1")):
            with self.subTest(field=field, value=value):
                path.write_text("---\nrun_id: run-1\nstatus: complete\nexperiment_plan:\n"
                    "  total_experiments: 1\n  experiments:\n    - %s: %s\n"
                    "      name: 'Check the\n        calibration'\n      status: INCONCLUSIVE\n---\n" % (field, value))
                self.assertEqual(self.plan()["steps"], [{"text": "Check the calibration", "status": "completed"}])

    def test_recorded_state_execution_phases_are_ordered_without_guessing_completion(self):
        path = self.state_plan()
        path.write_text("---\nrun_id: run-1\nstatus: complete\nexperiment_plan:\n"
            "  total_experiments: 3\n  execution_phases:\n    - phase: 1\n      experiments: [2, 1]\n"
            "    - phase: 2\n      experiments: [3]\n---\n")
        self.assertEqual(self.plan()["steps"], [{"text": "exp-002", "status": "unknown"},
            {"text": "exp-001", "status": "unknown"}, {"text": "exp-003", "status": "unknown"}])
        path.write_text(path.read_text().replace("      experiments: [3]\n", "      estimated_hours: 1\n"))
        self.assertEqual(self.plan()["availability"], "unavailable")

    def test_closed_workflow_has_no_active_step_after_a_historical_reopening(self):
        row = self.research(checklist="## Step 2 complete — return to Clarify\n## Step 3 complete\n")
        path = self.d / "runs/run-1/state.md"
        text = path.read_text()
        self.write([row])
        for status in mailplans.TERMINAL:
            with self.subTest(status=status):
                path.write_text(text.replace("status: research_complete", "status: " + status))
                self.assertEqual([s["status"] for s in self.plan()["steps"]], ["unknown", "unknown", "completed"])

    def test_closed_experiment_plan_never_infers_completion_from_a_stale_start(self):
        run = self.experiments()
        path = run / "state.md"
        path.write_text(path.read_text().replace("status: research_complete", "status: complete"))
        self.assertEqual([s["status"] for s in self.plan()["steps"]], ["completed", "completed", "unknown", "unknown"])

    def test_experiment_plan_refreshes_order_title_and_status_and_newer_native_plan_wins(self):
        run = self.experiments()
        plan = run / "experiments/exp-f01/plan.md"
        plan.write_text("---\nstatus: pending\n---\nNo title\n")
        os.utime(plan, (NOW + 1, NOW + 1))
        self.assertEqual(self.plan()["steps"][2], {"text": "exp-f01", "status": "pending"})
        (run / "methods-order.json").write_text('["exp-004", "exp-f01"]')
        self.assertEqual([s["text"] for s in self.plan()["steps"]], ["Confirm on held-out data", "exp-f01"])
        # A retry explicitly starts after an old result; it must clear completion.
        started = run / "experiments/exp-004/started"
        started.touch()
        os.utime(started, (NOW + 2, NOW + 2))
        result = run / "experiments/exp-004/results.md"
        result.write_text("**Verdict**: FAIL\n")
        os.utime(result, (NOW + 1, NOW + 1))
        self.assertEqual(self.plan()["steps"][0]["status"], "in_progress")
        self.write([self.research()] + self.todo([{"content": "Newer native plan", "status": "in_progress"}], NOW + 10))
        self.assertEqual(self.plan()["source"], "Claude checklist")

    def test_ordered_plan_rejects_unsafe_duplicate_and_malformed_ids_and_source_escapes(self):
        run = self.experiments()
        order = run / "methods-order.json"
        for data in (["../other"], ["exp-001", "exp-001"], {"order": ["exp-001"]}, [4]):
            with self.subTest(data=data):
                order.write_text(json.dumps(data))
                self.assertEqual(self.plan()["availability"], "unavailable")
        outside = self.d / "private.md"
        outside.write_text("# Private title\n")
        order.write_text('["exp-004"]')
        path = run / "experiments/exp-004/plan.md"
        path.unlink()
        path.symlink_to(outside)
        self.assertEqual(self.plan()["availability"], "unavailable")

    def test_empty_latest_experiment_order_is_not_replaced_by_generic_steps(self):
        run = self.experiments()
        (run / "methods-order.json").write_text("[]")
        self.assertEqual(self.plan()["steps"], [])
        self.assertEqual(self.plan()["availability"], "absent")

    def test_legacy_experiment_headings_use_only_matching_run_results_and_keep_unknowns(self):
        row = self.research()
        run = self.d / "runs/run-1"
        (run / "experiment-plan.md").write_text("# Experiment Plan\n## Exp-002 — Calibrate first\n"
            "### Experiment 1: Repeat the control\n#### Experiment 3 (Confirmation)\n")
        (run / "experiments/exp-002").mkdir(parents=True)
        (run / "experiments/exp-002/results.md").write_text("**Verdict**: INCONCLUSIVE\n")
        (run / "experiments/exp-001").mkdir()
        (run / "experiments/exp-001/started").touch()
        self.write([row])
        p = self.plan()
        self.assertEqual(p["source"], "Researcher experiments")
        self.assertEqual([s["text"] for s in p["steps"]], ["Calibrate first", "Repeat the control", "Confirmation"])
        self.assertEqual([s["status"] for s in p["steps"]], ["completed", "in_progress", "unknown"])
        self.assertIn("Legacy", p["note"])
        os.utime(run / "experiment-plan.md", (NOW - 1, NOW - 1))
        self.write([row] + self.todo([{"content": "Latest native work", "status": "in_progress"}], NOW))
        self.assertEqual(self.plan()["source"], "Claude checklist")

    def test_legacy_ranked_table_preserves_id_order_and_does_not_treat_rank_as_experiment_id(self):
        row = self.research()
        run = self.d / "runs/run-1"
        (run / "experiment-plan.md").write_text("# Experiment Plan\n## Old execution order\n"
            "| # | Experiment |\n|---|---|\n| 1 | Obsolete plan |\n## Ranked list\n"
            "| Rank | # | Experiment |\n|---|---|---|\n| 1 | 2 | Calibration |\n| 2 | 1 | Control |\n"
            "## Risks\n| Experiment | Top risk |\n|---|---|\n| 2 | Unrelated prose |\n")
        (run / "experiments/exp-002").mkdir(parents=True)
        (run / "experiments/exp-002/results.md").write_text("Done\n")
        self.write([row])
        self.assertEqual(self.plan()["steps"], [{"text": "Calibration", "status": "completed"},
                                              {"text": "Control", "status": "unknown"}])
        # A current explicit methods order supersedes the entire legacy catalogue.
        (run / "methods-order.json").write_text('["exp-001"]')
        self.assertEqual(self.plan()["steps"], [{"text": "exp-001", "status": "pending"}])

    def test_malformed_current_legacy_order_never_drops_rows_or_restores_an_old_catalogue(self):
        row = self.research()
        run = self.d / "runs/run-1"
        self.write([row])
        for rows in ("| 1 | Control |\n| two | Confirmation |\n", "| 2 | |\n", "| 2 |\n",
                     "| two | Confirmation |\n", "", "| 1 or 2 | Control |\n", "| 1/2 | Control |\n",
                     "| 1.5 | Control |\n", "| 1 (maybe 2) | Control |\n"):
            with self.subTest(rows=rows):
                (run / "experiment-plan.md").write_text("# Plan\n## Experiment 1: Old catalogue\n"
                    "## Ranked order\n| # | Name |\n|---|---|\n" + rows)
                self.assertEqual(self.plan()["availability"], "unavailable")

    def test_ambiguous_legacy_heading_cannot_borrow_a_completed_experiment(self):
        row = self.research()
        run = self.d / "runs/run-1"
        (run / "experiments/exp-001").mkdir(parents=True)
        (run / "experiments/exp-001/results.md").write_text("Finished\n")
        self.write([row])
        for prefix in ("", "## Experiment 9: Older item\n"):
            with self.subTest(prefix=prefix):
                (run / "experiment-plan.md").write_text("# Plan\n" + prefix + "## Experiment 1 or 2: Control\n")
                self.assertEqual(self.plan()["availability"], "unavailable")

    def test_legacy_plan_sources_and_numeric_aliases_cannot_attach_an_unrelated_result(self):
        row = self.research()
        run = self.d / "runs/run-1"
        path = run / "experiment-plan.md"
        path.write_text("# Plan\n## Experiment 1: Control\n")
        for eid in ("exp-001", "exp-1"):
            (run / "experiments" / eid).mkdir(parents=True)
            (run / "experiments" / eid / "results.md").write_text("Finished\n")
        self.write([row])
        self.assertEqual(self.plan()["availability"], "unavailable")
        path.unlink()
        outside = self.d / "other-plan.md"
        outside.write_text("## Experiment 1: Private\n")
        path.symlink_to(outside)
        self.assertEqual(self.plan()["availability"], "unavailable")
        path.unlink()
        path.write_text("## Experiment 1: Control\n")
        (run / "experiments").rename(self.d / "unrelated-experiments")
        (run / "experiments").symlink_to(self.d / "unrelated-experiments", target_is_directory=True)
        self.assertEqual(self.plan()["availability"], "unavailable")

    def test_researcher_explicit_checklist_cannot_be_redirected_by_a_later_message(self):
        first = self.research(checklist="- [x] Literature\n- [>] Experiments\n- [ ] Audit\n")
        self.write([first])
        self.assertEqual([s["status"] for s in self.plan()["steps"]], ["completed", "in_progress", "pending"])
        with self.path.open("a") as f:
            f.write(json.dumps(self.research("run-2")) + "\n")
        self.assertEqual([s["text"] for s in self.plan()["steps"]], ["Literature", "Experiments", "Audit"])

    def test_realistic_completion_headings_preserve_unknowns_and_reopened_steps(self):
        titles = ["Clarify", "Literature", "Novelty", "Criteria", "Decomposition", "Challenge", "Decision",
                  "Approval", "Experiments", "Audit", "Report"]
        row = self.research("synthetic-run", titles=titles)
        state = self.d / "runs/synthetic-run/state.md"
        state.write_text((Path(__file__).parent / "data/researcher-progress.md").read_text())
        self.write([row])
        p = self.plan()
        self.assertEqual([s["status"] for s in p["steps"]], ["completed", "completed", "unknown", "unknown",
            "completed", "completed", "unknown", "unknown", "completed", "in_progress", "unknown"])
        # A later return reopens decomposition and invalidates the earlier downstream pass.
        with state.open("a") as f:
            f.write("\n## Step 6 complete — return to decomposition\n")
        p = self.plan()
        self.assertEqual([s["status"] for s in p["steps"][4:]],
                         ["in_progress", "unknown", "unknown", "unknown", "unknown", "unknown", "unknown"])

    def test_latest_specific_plan_replaces_old_checklists_and_generic_workflow(self):
        import os
        row = self.research(checklist="## Plan\n- [x] Old plan\n## Latest plan\n- [x] Check evidence\n- [>] Audit\n")
        state = self.d / "runs/run-1/state.md"
        os.utime(state, (NOW - 100, NOW - 100))
        self.write([row])
        self.assertEqual([s["text"] for s in self.plan()["steps"]], ["Check evidence", "Audit"])
        with self.path.open("a") as f:
            for record in self.todo([{"content": "Latest specific action", "status": "in_progress"}]):
                f.write(json.dumps(record) + "\n")
        self.assertEqual(self.plan()["steps"], [{"text": "Latest specific action", "status": "in_progress"}])
        state.write_text("---\nrun_id: run-1\ncurrent_step: 2\n---\n# Workflow Progress\n")
        os.utime(state, (NOW + 100, NOW + 100))
        self.assertEqual(self.plan()["steps"], [{"text": "Latest specific action", "status": "in_progress"}])

    def test_paths_outside_authorized_roots_and_symlinked_state_are_not_read(self):
        row = self.research()
        alien = self.d / "elsewhere/run-1"
        alien.mkdir(parents=True)
        (alien / "state.md").write_text("---\nrun_id: run-1\n---\n# Workflow Progress\n- [x] Private\n")
        original = str(self.d / "runs/run-1")
        outside = json.loads(json.dumps(row))
        outside["message"]["content"] = outside["message"]["content"].replace(original, str(alien))
        self.write([outside])
        self.assertEqual(self.plan()["availability"], "unavailable")
        state = self.d / "runs/run-1/state.md"
        state.unlink()
        state.symlink_to(alien / "state.md")
        self.write([row])
        self.assertEqual(self.plan()["availability"], "unavailable")

    def test_quoted_or_later_user_prose_cannot_select_a_run(self):
        row = self.research(checklist="- [x] Private research\n")
        quoted = json.loads(json.dumps(row))
        quoted["message"]["content"] = "Please discuss this example:\n```markdown\n" + row["message"]["content"] + "```\n"
        self.write([quoted] + self.todo([{"content": "Actual task", "status": "pending"}]))
        self.assertEqual(self.plan()["source"], "Claude checklist")
        with self.path.open("a") as f:
            f.write(json.dumps(row) + "\n")
        self.assertEqual(self.plan()["source"], "Claude checklist")

    def test_runner_log_needs_an_explicit_binding_and_matching_run_markers(self):
        row = self.research()
        run = self.d / "runs/run-1"
        log = run / "runner.log"
        log.write_text("2026-11-27T12:00:00Z Created run directory: %s\n"
                       "2026-11-27T12:01:00Z Step 1 completed. State now at step 1, status: clarified\n" % run)
        self.write([row])
        self.assertEqual(self.plan()["steps"][0]["status"], "unknown")
        cfg = json.loads(self.config.read_text())
        cfg["runner_logs"] = {str(run): str(log)}
        self.config.write_text(json.dumps(cfg))
        self.assertEqual(self.plan()["steps"][0]["status"], "completed")
        with log.open("a") as f:
            f.write("2026-11-27T12:01:10Z Step 2 completed. State now at step 2, status: research_complete\n"
                    "2026-11-27T12:01:20Z Step 3 completed. State now at step 1, status: novelty_loop\n")
        self.assertEqual([s["status"] for s in self.plan()["steps"]], ["completed", "in_progress", "unknown"])
        with log.open("a") as f:
            f.write("2026-11-27T12:02:00Z Resuming in-progress run: /some/other/run\n"
                    "2026-11-27T12:03:00Z Step 2 completed. State now at step 2, status: research_complete\n")
        self.assertEqual(self.plan()["availability"], "unavailable")

    def test_completion_reopened_after_a_specific_checklist_clears_its_tick(self):
        row = self.research(checklist="## Latest plan\n- [x] 1. Clarify\n- [x] 2. Research\n"
                            "- [x] 3. Review\n## Step 2 reopened\n")
        self.write([row])
        self.assertEqual([s["status"] for s in self.plan()["steps"]], ["completed", "in_progress", "unknown"])

    def test_a_genuine_initial_task_with_two_run_handoffs_is_ambiguous(self):
        row, other = self.research(), self.research("run-2")
        row["message"]["content"] += other["message"]["content"]
        self.write([row])
        self.assertEqual(self.plan()["availability"], "unavailable")

    def test_workflow_definition_cannot_link_outside_its_authorized_checkout(self):
        row = self.research()
        outsider = self.d / "unrelated-workflow.md"
        outsider.write_text("## Step 1: Unrelated private workflow\n")
        definition = self.d / "plugin/docs/WORKFLOW.md"
        definition.unlink()
        definition.symlink_to(outsider)
        self.write([row])
        self.assertEqual(self.plan()["availability"], "unavailable")

    def test_copying_an_old_runner_log_cannot_displace_a_newer_specific_plan(self):
        import os
        row = self.research()
        run = self.d / "runs/run-1"
        os.utime(run / "state.md", (NOW - 200, NOW - 200))
        log = run / "runner.log"
        log.write_text("%s Created run directory: %s\n%s Step 1 completed. State now at step 1, status: clarified\n" %
                       (fixtures.iso(NOW - 160), run, fixtures.iso(NOW - 150)))
        os.utime(log, (NOW + 100, NOW + 100))
        cfg = json.loads(self.config.read_text())
        cfg["runner_logs"] = {str(run): str(log)}
        self.config.write_text(json.dumps(cfg))
        self.write([row] + self.todo([{"content": "Newer specific plan", "status": "in_progress"}], NOW - 100))
        self.assertEqual(self.plan()["source"], "Claude checklist")
        self.assertEqual(self.plan()["updated_at"], NOW - 100)

    def test_actual_step_executor_envelope_uses_its_runtime_plugin_root(self):
        row = self.research(checklist="- [x] Check the literature\n- [>] Compare methods\n")
        run, plugin = self.d / "runs/run-1", self.d / "plugin"
        row["message"]["content"] = ("# Injected Runtime Configuration\n- Plugin root: %s\n- Run output root: %s\n"
            "# Autonomous Research Step Executor\nThe argument is: **9 %s**\n"
            "## Startup\n1. Read the workflow:\n   ```\n   Read %s/docs/WORKFLOW.md\n   ```\n" %
            (plugin, run.parent, run, plugin))
        self.write([row])
        self.assertEqual(self.plan()["source"], "Researcher workflow")
        self.assertEqual([s["status"] for s in self.plan()["steps"]], ["completed", "in_progress"])

    def interactive(self, cli):
        """An interactive invocation without a run/session association, near a plausible but unrelated archive.
        Writes synthetic state, configuration and routing metadata; returns initial native transcript records.
        The caller writes those records to the private test rollout. No live sources or network calls are used.
        """
        row = self.research(checklist="- [x] Archived task\n- [>] Incomplete archived workflow\n")
        run = self.d / "runs/run-1"
        state = run / "state.md"
        state.write_text(state.read_text().replace("status: research_complete",
                                                  "mode: interactive\nagent_backend: %s\nstatus: incomplete" % cli))
        os.utime(state, (NOW - 200, NOW - 200))
        # A nearby run, a matching backend and the session's cwd cannot prove ownership.
        with sqlite3.connect(self.db) as con:
            con.execute("update sessions set cwd=? where tag='tag1'", (str(run),))
        row["message"]["content"] = "Use the interactive Researcher plugin. A previous run is at %s." % run
        if cli == "claude":
            return [row]
        self.as_codex()
        return [{"type": "session_meta", "payload": {"id": SID}},
                {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [
                    {"type": "input_text", "text": row["message"]["content"]}]}}]

    def test_interactive_claude_without_association_shows_its_native_checklist(self):
        rows = self.interactive("claude")
        skill = [{"sessionId": SID, "type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "skill", "name": "Skill", "input": {"skill": "researcher:researcher"}}]}},
            {"sessionId": SID, "type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "skill", "content": "Researcher skill loaded"}]}}]
        self.write(rows + skill + self.todo([{"content": "Current interactive methods plan", "status": "in_progress"}]))
        p = self.plan()
        self.assertEqual((p["source"], p["updated_at"]), ("Claude checklist", NOW))
        self.assertEqual(p["steps"], [{"text": "Current interactive methods plan", "status": "in_progress"}])

    def test_interactive_without_association_or_native_plan_does_not_use_the_archive(self):
        for cli in ("claude", "codex"):
            with self.subTest(cli=cli):
                self.write(self.interactive(cli))
                p = self.plan()
                self.assertEqual((p["availability"], p["steps"]), ("absent", []))
                self.assertIn("No recorded checklist", p["note"])

    def test_interactive_claude_tasks_without_association_use_only_session_task_files(self):
        self.write(self.interactive("claude"))
        tasks = self.home / "tasks" / SID
        tasks.mkdir(parents=True)
        (tasks / "1.json").write_text(json.dumps({"id": "1", "subject": "Current interactive task", "status": "pending"}))
        p = self.plan()
        self.assertEqual(p["source"], "Claude tasks")
        self.assertEqual(p["steps"], [{"text": "Current interactive task", "status": "pending"}])

    def test_interactive_codex_without_association_shows_its_native_plan(self):
        prefix = self.interactive("codex")
        records = fixtures.codex_plan(SID, [{"step": "Current Codex methods plan", "status": "in_progress"}],
                                      NOW, "plan", "functions.update_plan")
        self.write(prefix + records[1:])
        p = self.plan()
        self.assertEqual((p["source"], p["updated_at"]), ("Codex plan", NOW))
        self.assertEqual(p["steps"], [{"text": "Current Codex methods plan", "status": "in_progress"}])

    def test_newer_native_checklist_takes_precedence_over_bound_incomplete_archived_workflow(self):
        row = self.research(checklist="## Step 1 complete\n## Step 2 reopened\n")
        state = self.d / "runs/run-1/state.md"
        state.write_text(state.read_text().replace("status: research_complete", "status: incomplete"))
        os.utime(state, (NOW - 200, NOW - 200))
        self.write([row] + self.todo([{"content": "Newer specific plan", "status": "in_progress"}], NOW - 100))
        p = self.plan()
        self.assertEqual((p["source"], p["updated_at"]), ("Claude checklist", NOW - 100))
        self.assertEqual(p["steps"], [{"text": "Newer specific plan", "status": "in_progress"}])

    def test_a_mentioned_run_in_agent_prose_is_not_a_workflow_binding(self):
        mentioned = self.research()
        mentioned["type"] = "assistant"
        self.write([mentioned] + self.todo([{"content": "Actual plan", "status": "pending"}]))
        self.assertEqual(self.plan()["source"], "Claude checklist")

    def test_research_checkboxes_in_examples_and_other_sections_are_not_progress(self):
        row = self.research(checklist="```markdown\n- [x] Example only\n```\n- [ ] Actual next step\n"
                            "# Other notes\n- [x] Unrelated checklist\n")
        self.write([row])
        self.assertEqual(self.plan()["steps"], [{"text": "Actual next step", "status": "pending"}])

    def test_an_unclosed_research_state_is_not_silently_treated_as_missing(self):
        path = self.d / "malformed.md"
        path.write_text("---\ncurrent_step: 3\n")
        with self.assertRaisesRegex(ValueError, "not closed"):
            sources.frontmatter(path)

    def test_a_report_for_a_remote_run_never_reads_a_same_named_local_directory(self):
        row = self.research(checklist="- [x] Locally private\n")
        row["message"]["content"] = row["message"]["content"].replace("Run host SSH alias: desktop",
                                                                        "Run host SSH alias: another-machine")
        self.write([row])
        self.assertEqual(self.plan()["availability"], "unavailable")

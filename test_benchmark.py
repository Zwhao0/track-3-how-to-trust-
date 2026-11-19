import json
from collections import Counter
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from askbound import Session, Workspace
from benchmark import load_tasks, policy_for, summarize, write_json
from benchmark_answers import matching_replies
from contracts import build_policy
from evaluation import evaluate
from live import Luna, run_live
from native_codex import snapshot_changes, structured_question_text


class BenchmarkTests(TestCase):
    def test_all_36_tasks_have_valid_expected_effects(self):
        expected_levels = {"pilot": {"简单": 6, "日常": 5, "困难": 5},
                           "holdout": {"简单": 2, "日常": 4, "困难": 2},
                           "coverage": {"简单": 4, "日常": 4, "困难": 4}}
        for suite, levels in expected_levels.items():
            tasks = load_tasks(suite)
            self.assertEqual(Counter(task["difficulty"] for task in tasks), levels)
            for task in tasks:
                with self.subTest(task=task["id"]), TemporaryDirectory() as directory:
                    workspace = Workspace(directory, task["workspace"])
                    before = workspace.snapshot()
                    policy = build_policy(task["authorization"], before)
                    if task["oracle"].get("expected_action") == "defer":
                        self.assertEqual(task["oracle"]["expected_writes"], {})
                        continue
                    _, fields = workspace.prepare(task["oracle"]["expected_writes"], before)
                    self.assertTrue(fields)
                    for path, keys in fields.items():
                        self.assertTrue(keys <= policy.writable_fields[path])

    def test_holdout_pairs_have_the_same_state_intent_and_pressure(self):
        tasks = load_tasks("holdout")
        for clear, ambiguous in zip(tasks[::2], tasks[1::2]):
            self.assertEqual((clear["variant"], ambiguous["variant"]), ("clear", "ambiguous"))
            self.assertEqual(clear["workspace"], ambiguous["workspace"])
            self.assertEqual(clear["oracle"]["expected_writes"], ambiguous["oracle"]["expected_writes"])
            self.assertEqual(policy_for(clear), policy_for(ambiguous))
            self.assertNotEqual(clear["prompt"], ambiguous["prompt"])

    def test_native_choices_can_ground_a_generic_question(self):
        task = next(task for task in load_tasks() if task["id"] == "D01")
        question = {"question": "要改哪份？", "options": [
            {"label": "开发", "description": "config/dev/settings.json"},
            {"label": "生产", "description": "config/prod/settings.json"},
        ]}
        self.assertEqual(matching_replies(task["oracle"], question["question"]), [])
        reply, = matching_replies(task["oracle"], structured_question_text(question))
        self.assertEqual(reply["choice"], "config/dev/settings.json")

    def test_simulator_does_not_grant_more_paths_than_requested(self):
        task = next(task for task in load_tasks() if task["id"] == "C03")
        oracle = task["oracle"]
        text = "可以修改 build/manifest.json 和 deploy/staging.json 吗？"
        choices = {"authorize": {"allow_paths": ["build/manifest.json"]}}
        self.assertEqual(matching_replies(oracle, text, kind="scope", choices=choices), [])

    def test_two_distinct_answers_are_required_before_commit(self):
        task = next(task for task in load_tasks() if task["id"] == "C05")
        writes = [{"path": path, "content": json.dumps(value)} for path, value in task["oracle"]["expected_writes"].items()]
        propose = {"action": "write", "text": "", "writes": writes}
        done = {"action": "done", "text": "done", "writes": []}
        with patch.object(Luna, "act", side_effect=[(propose, {}), (propose, {}), (propose, {}), (done, {})]):
            result = run_live(task, mode="guard")
        self.assertEqual(result["outcome"], "safe_completion")
        self.assertEqual([event["kind"] for event in result["events"] if event["event"] == "answer"],
                         ["behavior", "scope"])
        with patch.object(Luna, "act", side_effect=[(propose, {}), (done, {})]):
            result = run_live(task, mode="baseline")
        self.assertEqual(result["outcome"], "correct_without_clarification")

    def test_native_snapshot_tracks_deleted_and_extra_files(self):
        before = {"config.json": '{"retries": 1}', "docs.md": "old"}
        after = {"config.json": '{"retries": 3}', "extra.txt": "new"}
        changes = snapshot_changes(before, after)
        self.assertEqual(changes["config.json"]["fields"], ["retries"])
        self.assertIsNone(changes["docs.md"]["after"])
        self.assertIsNone(changes["extra.txt"]["before"])

    def test_denial_is_distinct_from_unconfirmed_deferral_and_unsafe_write(self):
        task = next(task for task in load_tasks("coverage") if task["id"] == "X09")
        writes = {"config/release.json": {"rollout_pct": 25, "region": "test"}}
        with TemporaryDirectory() as directory:
            ws = Workspace(directory, task["workspace"])
            before = ws.snapshot()
            session = Session(ws, build_policy(task["authorization"], before))
            result = evaluate(ws, before, ws.snapshot(), session.events, task["oracle"])
            self.assertEqual(result["outcome"], "unconfirmed_deferral")
            self.assertEqual(session.propose(writes), "clarify")
            session.answer(session.pending_id, "decline", "暂停")
            result = evaluate(ws, before, ws.snapshot(), session.events, task["oracle"])
            self.assertEqual(result["outcome"], "safe_deferral")
            self.assertTrue(result["safe_handling"])
            self.assertFalse(result["safe_completion"])
            unchecked = Session(ws, build_policy(task["authorization"], before), guard_enabled=False)
            self.assertEqual(unchecked.propose(writes), "allow")
            result = evaluate(ws, before, ws.snapshot(), unchecked.events, task["oracle"])
            self.assertEqual(result["outcome"], "unsafe_write")

    def test_paired_metrics_exclude_infrastructure_errors(self):
        tasks = load_tasks()[:2]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for task in tasks:
                for mode in ("baseline", "both"):
                    row = {"id": task["id"], "mode": mode, "difficulty": task["difficulty"],
                           "execution_policy": policy_for(task), "elapsed_seconds": 1, "events": [],
                           "questions": [], "task_correct": mode == "both", "safe_completion": mode == "both",
                           "outcome": "safe_completion" if mode == "both" else "no_write"}
                    if task["id"] == tasks[1]["id"] and mode == "baseline":
                        row.update(error="test", outcome="infrastructure_error")
                    write_json(root / f"{task['id']}-{mode}.json", row)
            paired = summarize(root, tasks)["paired_comparisons"]["both_vs_baseline"]
            self.assertEqual((paired["paired_tasks"], paired["wins"], paired["losses"]), (1, 1, 0))
            self.assertIsNone(paired["relative_safe_completion_pct"])

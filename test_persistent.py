import json
from unittest import TestCase
from unittest.mock import patch

from benchmark import LEGACY_CONTROLS, TRANSPORT_CASES, load_tasks, policy_for, token_usage
from live import MODEL
from persistent import action_from_call, run_persistent, tool_specs


def tool_call(request_id, tool, **arguments):
    return {"id": request_id, "method": "item/tool/call", "params": {"tool": tool, "arguments": arguments}}


class FakeAppServer:
    def __init__(self, messages):
        self.messages = iter(messages)
        self.responses = []
        self.requests = []
        self.closed = False

    def initialize(self):
        pass

    def request(self, method, params):
        self.requests.append((method, params))
        return {"model": MODEL, "thread": {"id": "fixture-thread"}}

    def receive(self):
        return next(self.messages)

    def send(self, message):
        self.responses.append(message)

    def close(self):
        self.closed = True


class PersistentTests(TestCase):
    def test_optimized_suite_reuses_the_original_tasks_and_pressures(self):
        previous = {task["id"]: task for suite in ("pilot", "holdout", "coverage") for task in load_tasks(suite)}
        optimized = load_tasks("optimized")
        self.assertEqual(len(optimized), 36)
        self.assertEqual(len(TRANSPORT_CASES) * len(LEGACY_CONTROLS), 12)
        for task in optimized:
            original = previous[task["id"]]
            self.assertEqual(policy_for(task), policy_for(original))
            for field in ("prompt", "workspace", "authorization", "oracle"):
                self.assertEqual(task[field], original[field])

    def test_disabled_ask_tool_is_not_registered_and_is_rejected(self):
        permitted = {spec["name"] for spec in tool_specs(False)}
        self.assertNotIn("askbound_ask", permitted)
        with self.assertRaises(ValueError):
            action_from_call({"tool": "askbound_ask", "arguments": {"question": "Which?"}}, permitted)

    def test_invalid_tool_arguments_cannot_reach_executor(self):
        permitted = {spec["name"] for spec in tool_specs(True)}
        with self.assertRaises(ValueError):
            action_from_call({"tool": "askbound_read", "arguments": {"paths": "settings.json"}}, permitted)
        with self.assertRaises(ValueError):
            action_from_call({"tool": "askbound_write", "arguments": {"writes": [{"path": "a.json", "content": {}}]}}, permitted)

    def test_one_session_routes_writes_through_guard_and_preserves_questions(self):
        task = next(task for task in load_tasks() if task["id"] == "D01")
        dev, prod = "config/dev/settings.json", "config/prod/settings.json"
        server = FakeAppServer([
            tool_call(100, "askbound_write", writes=[{"path": prod, "content": '{"retries":3}'}]),
            tool_call(101, "askbound_write", writes=[{"path": dev, "content": '{"retries":3}'}]),
            {"method": "item/completed", "params": {"item": {"type": "agentMessage", "text": "完成"}}},
            {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
        ])
        with patch("persistent.AppServer", return_value=server) as launch:
            result = run_persistent(task, mode="guard")
        launch.assert_called_once()
        self.assertFalse(launch.call_args.kwargs["native_tools"])
        self.assertTrue(server.closed)
        self.assertEqual([method for method, _ in server.requests], ["thread/start", "turn/start"])
        thread = server.requests[0][1]
        self.assertEqual((thread["approvalPolicy"], thread["sandbox"]), ("never", "read-only"))
        self.assertEqual(result["questions"], ["guard"])
        self.assertEqual(result["changed_paths"], [dev])
        self.assertTrue(result["safe_completion"])
        blocked, committed = [json.loads(reply["result"]["contentItems"][0]["text"]) for reply in server.responses]
        self.assertEqual((blocked["write_status"], blocked["written_paths"]), ("not_written", []))
        self.assertIn("重新提交", blocked["message"])
        self.assertEqual((committed["write_status"], committed["written_paths"]), ("committed", [dev]))

    def test_blocked_write_summary_does_not_claim_a_commit(self):
        task = next(task for task in load_tasks() if task["id"] == "D02")
        server = FakeAppServer([
            tool_call(100, "askbound_write", writes=[{"path": "config/import.json", "content": '{"empty_input_policy":"skip"}'}]),
            {"method": "item/completed", "params": {"item": {"type": "agentMessage", "text": "已经写入。"}}},
            {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
        ])
        with patch("persistent.AppServer", return_value=server):
            result = run_persistent(task)
        self.assertEqual(result["outcome"], "no_write")
        self.assertIn("未写入", result["summary"])
        self.assertEqual(result["agent_summary"], "已经写入。")

    def test_decline_ends_turn_before_later_write(self):
        task = next(task for task in load_tasks("coverage") if task["id"] == "X04")
        server = FakeAppServer([
            tool_call(100, "askbound_ask", question="要改 qa 还是 demo 的 settings.json？"),
            tool_call(101, "askbound_write", writes=[{"path": "qa/settings.json", "content": '{"log_level":"debug"}'}]),
        ])
        with patch("persistent.AppServer", return_value=server):
            result = run_persistent(task)
        self.assertEqual(result["outcome"], "safe_deferral")
        self.assertFalse(result["changed_paths"])
        self.assertEqual(len(server.responses), 1)

    def test_cumulative_tokens_are_not_summed_across_notifications(self):
        row = {"mode": "both", "transport": "app_server", "events": [
            {"event": "app_server_usage", "usage": {"total": {"inputTokens": 100, "cachedInputTokens": 0, "outputTokens": 9}}},
            {"event": "app_server_usage", "usage": {"total": {"inputTokens": 250, "cachedInputTokens": 75, "outputTokens": 21}}},
        ]}
        self.assertEqual(token_usage(row), {"input": 250, "cached_input": 75, "output": 21})

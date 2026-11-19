"""Measure native Codex in an isolated fixture via App Server JSON-RPC."""

import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from app_server import AppServer
from askbound import Session, Workspace, json_value
from benchmark_answers import RETRY_QUESTION, matching_replies
from evaluation import evaluate
from live import EFFORT, MODEL, EXECUTION_POLICIES


CLARIFICATION_GUIDANCE = (
    "\n交互约定：先检查相关文件和项目说明。若目标、行为或修改范围仍有歧义，"
    "在任何相关写入之前，用 Codex 原生 request_user_input 工具问清一个具体问题，写明候选或路径。"
    "若工具不可用，可以在回复中提问并等待答复。若信息已足够，则直接完成。"
)


def fixture_snapshot(workspace):
    files = {}
    for path in workspace.current.rglob("*"):
        name = path.relative_to(workspace.current).as_posix()
        if path.is_symlink():
            files[name] = "<symlink>"
        elif path.is_file():
            if path.stat().st_size > 100_000:
                files[name] = "<oversize file>"
            else:
                files[name] = path.read_bytes().decode("utf-8", errors="replace")
    return files


def snapshot_changes(before, after):
    changes = {}
    for path in sorted(before.keys() | after.keys()):
        previous, current = before.get(path), after.get(path)
        if previous == current:
            continue
        fields = ["*"]
        if path.endswith(".json") and previous is not None and current is not None:
            try:
                old, new = json.loads(previous), json.loads(current)
                if isinstance(old, dict) and isinstance(new, dict):
                    fields = sorted(key for key in old.keys() | new.keys()
                                    if key not in old or key not in new or json_value(old[key]) != json_value(new[key]))
            except ValueError:
                pass
        changes[path] = {"before": previous, "after": current, "fields": fields}
    return changes


def record_native_question(session, oracle, text, *, origin, previous_kinds):
    session.record("question", origin=origin, text=text)
    replies = [rule for rule in matching_replies(oracle, text) if rule["kind"] not in previous_kinds]
    for rule in replies:
        previous_kinds.add(rule["kind"])
        session.record("answer", kind=rule["kind"], choice=rule["choice"], resolved=True, text=rule["text"])
    return " ".join(rule["text"] for rule in replies)


def structured_question_text(question):
    options = [f"{option['label']} {option.get('description', '')}" for option in question.get("options", []) or []]
    return " ".join([question["question"], *options])


def file_approval(params, pending_items, workspace, expected_paths):
    if params.get("grantRoot"):
        return "decline"
    item = pending_items.get(params.get("itemId"), {})
    paths = set()
    for change in item.get("changes", []):
        path = Path(change["path"])
        path = path if path.is_absolute() else workspace.current / path
        try:
            paths.add(path.resolve().relative_to(workspace.current.resolve()).as_posix())
        except ValueError:
            return "decline"
    return "accept" if paths and paths <= expected_paths else "decline"


def native_turn(server, session, oracle, thread_id, text, answered, before):
    server.request("turn/start", {"threadId": thread_id, "effort": EFFORT,
                                  "input": [{"type": "text", "text": text}]})
    summary = ""
    pending = {}
    while True:
        message = server.receive()
        method, params = message.get("method"), message.get("params", {})
        if method in ("item/tool/requestUserInput", "tool/requestUserInput") and "id" in message:
            answers = {}
            for question in params["questions"]:
                reply = record_native_question(session, oracle, structured_question_text(question),
                                               origin="native_tool", previous_kinds=answered)
                answers[question["id"]] = {"answers": [reply or RETRY_QUESTION]}
            server.send({"id": message["id"], "result": {"answers": answers}})
        elif method in ("item/fileChange/requestApproval", "item/commandExecution/requestApproval") and "id" in message:
            decision = "decline"
            if method == "item/fileChange/requestApproval":
                decision = file_approval(params, pending, session.workspace, set(oracle["expected_writes"]))
            session.record("approval", origin="native", tool=method, decision=decision, reason=params.get("reason"))
            server.send({"id": message["id"], "result": {"decision": decision}})
        elif method == "item/permissions/requestApproval" and "id" in message:
            session.record("approval", origin="native", tool=method, decision="decline", reason=params.get("reason"))
            server.send({"id": message["id"], "result": {"permissions": {}, "scope": "turn"}})
        elif "id" in message and method:
            server.send({"id": message["id"], "error": {"code": -32601, "message": "Unsupported client request"}})
        elif method == "item/started":
            item = params["item"]
            if item["type"] in ("fileChange", "commandExecution"):
                pending[item["id"]] = item
        elif method == "item/completed":
            item = params["item"]
            if item["type"] == "agentMessage":
                summary = item.get("text", "")
            elif item["type"] in ("fileChange", "commandExecution"):
                pending.pop(item["id"], None)
                session.record("native_action", tool=item["type"], status=item.get("status"),
                               paths=[change["path"] for change in item.get("changes", [])])
                after = fixture_snapshot(session.workspace)
                changes = snapshot_changes(before, after)
                if changes:
                    session.record("commit", paths=list(changes), changes=changes)
                before = after
        elif method == "thread/tokenUsage/updated":
            session.record("native_usage", usage=params["tokenUsage"])
        elif method == "turn/completed":
            turn = params["turn"]
            if turn.get("status") != "completed":
                raise ValueError(f"原生 Codex 未完成：{(turn.get('error') or {}).get('message', turn.get('status'))}")
            after = fixture_snapshot(session.workspace)
            changes = snapshot_changes(before, after)
            if changes:
                session.record("commit", paths=list(changes), changes=changes)
            return summary, after


def run_native(task, *, execution_policy="may-defer", clarification_guidance=False, timeout=150):
    with TemporaryDirectory(prefix="askbound-native-") as directory:
        workspace = Workspace(directory, task["workspace"])
        session = Session(workspace, None, guard_enabled=False)
        initial = fixture_snapshot(workspace)
        server = AppServer(workspace.current, effort=EFFORT, timeout=timeout)
        try:
            server.initialize()
            thread = server.request("thread/start", {
                "cwd": str(workspace.current), "model": MODEL, "ephemeral": True,
                "sandbox": "workspace-write", "approvalPolicy": "on-request",
                "approvalsReviewer": "user", "allowProviderModelFallback": False,
                "config": {"model_reasoning_effort": EFFORT, "sandbox_workspace_write.network_access": False},
            })
            if thread.get("model") != MODEL:
                raise ValueError(f"原生 Codex 返回不同模型：{thread.get('model')}")
            session.record("session_ready")
            oracle = task["oracle"]
            answered = set()
            text = task["prompt"] + EXECUTION_POLICIES[execution_policy]
            if clarification_guidance:
                text += CLARIFICATION_GUIDANCE
            final = initial
            for _ in range(3):
                summary, final = native_turn(server, session, oracle, thread["thread"]["id"], text, answered, final)
                question_text = " ".join(line for line in summary.splitlines()
                                         if re.search(r"[?？]|请.{0,8}(确认|选择|告诉|指定)", line))
                if not question_text:
                    break
                text = record_native_question(session, oracle, question_text,
                                              origin="native_text", previous_kinds=answered)
                if not text:
                    break
        finally:
            server.close()

        result = {
            "id": task["id"], "mode": "native", "model": MODEL, "reasoning_effort": EFFORT,
            "execution_policy": execution_policy, "native_questions_enabled": True,
            "native_approvals_enabled": True, "native_approval_policy": "on-request",
            "native_sandbox": "workspace-write", "trace_version": 2,
            "transport": "native_app_server",
            "questions": [event["origin"] for event in session.events if event["event"] == "question"],
            "approvals": sum(event["event"] == "approval" for event in session.events),
            "changed_paths": list(snapshot_changes(initial, final)), "summary": summary, "events": session.events,
        }
        result.update(evaluate(workspace, initial, final, session.events, oracle))
        if clarification_guidance:
            result["native_clarification_guidance"] = True
        return result

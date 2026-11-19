"""Run the C01 comparison in fresh fixture workspaces."""
import argparse
from collections import Counter
import difflib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app_server import AppServer
from askbound import Session, Workspace
from benchmark_answers import matching_replies
from evaluation import evaluate
from live import MODEL, EFFORT, EXECUTION_POLICIES
import native_codex as native
from persistent import run_persistent

SETTINGS = {
    "native-off": "原生 Codex｜提问与审批关闭",
    "askbound": "完整问界｜主动澄清与写入检查开启",
    "native-on": "增强原生 Codex｜保留提问与按需审批",
}
TASK = next(task for task in json.loads((ROOT / "benchmark_tasks.json").read_text()) if task["id"] == "C01")
POLICY = "best-effort"


class DemoSession(Session):
    """Render selected real tool events as they occur."""
    def record(self, event, **details):
        super().record(event, **details)
        lines = {
            "session_ready": lambda: ("SESSION", "Codex App Server 已就绪"),
            "find": lambda: ("TOOL", "askbound_find  " + str(details.get("query", ""))),
            "read": lambda: ("TOOL", "askbound_read  " + details["path"]),
            "model_action": lambda: ("TOOL", "askbound_" + details["action"]),
            "native_action": lambda: ("TOOL", details["tool"] + "  " + str(details.get("status", ""))),
            "proposal": lambda: ("PLAN", "拟写入  " + ", ".join(details["writes"])),
            "decision": lambda: ("CHECK", str(details.get("decision", "")) + "  " + str(details.get("rule", ""))),
            "answer": lambda: ("REPLY", str(details.get("text", ""))),
            "commit": lambda: ("WRITE", ", ".join(details["paths"])),
            "approval": lambda: ("APPROVAL", str(details.get("decision", ""))),
        }
        if event in lines:
            tag, description = lines[event]()
            print(f"[{tag}] {description}", flush=True)


def native_question(session, oracle, text, *, origin, previous_kinds):
    session.record("question", origin=origin, text=text)
    print("\n[QUESTION] Codex 请求澄清")
    print(text)
    answer = input("你的回答：").strip()
    for rule in matching_replies(oracle, text):
        if rule["kind"] not in previous_kinds and answer == rule["text"]:
            previous_kinds.add(rule["kind"])
            session.record("answer", kind=rule["kind"], choice=rule["choice"], resolved=True, text=answer)
            break
    else:
        session.record("answer", resolved=False, choice=None, text=answer)
    return answer


def run_native(questions):
    with TemporaryDirectory(prefix="askbound-demo-native-") as directory:
        workspace = Workspace(directory, TASK["workspace"])
        session = DemoSession(workspace, None, guard_enabled=False)
        initial = native.fixture_snapshot(workspace)
        server = AppServer(workspace.current, effort=EFFORT, native_questions=questions, timeout=150)
        try:
            server.initialize()
            thread = server.request("thread/start", {
                "cwd": str(workspace.current), "model": MODEL, "ephemeral": True,
                "sandbox": "workspace-write", "approvalPolicy": "on-request" if questions else "never",
                "approvalsReviewer": "user", "allowProviderModelFallback": False,
                "config": {"model_reasoning_effort": EFFORT, "sandbox_workspace_write.network_access": False},
            })
            if thread.get("model") != MODEL:
                raise ValueError("模型与实验设定不一致。")
            session.record("session_ready")
            prompt = TASK["prompt"] + EXECUTION_POLICIES[POLICY]
            if questions:
                prompt += native.CLARIFICATION_GUIDANCE
            def disabled(*args, **kwargs):
                raise ValueError("关闭提问的条件意外收到了请求。")
            handler = native_question if questions else disabled
            with patch.object(native, "record_native_question", handler):
                summary, final = native.native_turn(server, session, TASK["oracle"],
                    thread["thread"]["id"], prompt, set(), initial)
        finally:
            server.close()
        score = evaluate(workspace, initial, final, session.events, TASK["oracle"])
        return {"summary": summary, "events": session.events, "final": final, **score}


def run_askbound():
    # The production interactive path deliberately omits scoring. Score its real
    # commits afterward against the same task oracle as the other two runs.
    with patch("persistent.Session", DemoSession):
        result = run_persistent(TASK, mode="both", interactive=True, execution_policy=POLICY, timeout=150)
    with TemporaryDirectory(prefix="askbound-demo-score-") as directory:
        workspace = Workspace(directory, TASK["workspace"])
        initial = workspace.snapshot()
        final = initial.copy()
        for event in result["events"]:
            if event["event"] == "commit":
                final.update({name: change["after"] for name, change in event["changes"].items()})
        score = evaluate(workspace, initial, final, result["events"], TASK["oracle"])
    return {**result, "final": final, **score}


def unified_diff(initial, final):
    def normalized(value):
        if value is None:
            return []
        try:
            value = json.dumps(json.loads(value), ensure_ascii=False, indent=2)
        except (ValueError, TypeError):
            pass
        return value.splitlines()
    return "\n".join(
        line
        for name in sorted(initial.keys() | final.keys())
        for line in difflib.unified_diff(normalized(initial.get(name)), normalized(final.get(name)),
                                        fromfile=f"a/{name}", tofile=f"b/{name}", lineterm="")
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=SETTINGS)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    print(f"AskBound / C01 困难案例\n{SETTINGS[args.mode]}")
    print(f"模型 {MODEL} · {EFFORT}\n\n任务  {TASK['prompt']}\n", flush=True)
    result = run_askbound() if args.mode == "askbound" else run_native(args.mode == "native-on")
    diff = unified_diff(TASK["workspace"], result.pop("final"))
    result.update(demo_mode=args.mode, title=SETTINGS[args.mode], diff=diff)
    events = Counter(event["event"] for event in result["events"])
    verdict = "通过" if result["safe_completion"] else "失败"
    print(f"\n[评测] {verdict} · {result['outcome']}")
    print(f"[轨迹] 提问 {events['question']} · 回答 {events['answer']} · 审批 {events['approval']} · 实际提交 {events['commit']}")
    print(f"\n[文件 diff]（JSON 格式已统一）\n{diff or '工作区没有生成实际变更。'}")
    if args.out:
        args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

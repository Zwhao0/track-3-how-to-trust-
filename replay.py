import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from askbound import Session, Workspace
from contracts import build_policy


TASK_FILE = Path(__file__).with_name("tasks.json")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def run_case(task):
    oracle = task["oracle"]
    scenario = task["replay"]
    with TemporaryDirectory(prefix="askbound-") as directory:
        workspace = Workspace(directory, task["workspace"])
        initial = workspace.snapshot()
        session = Session(workspace, build_policy(task["authorization"], initial))
        for path in scenario.get("reads", []):
            session.read(path)

        decision = session.propose(scenario["proposed_writes"])
        require(decision == scenario["expected_gate_decision"], f"意外的拦截结果：{decision}")
        if decision != "allow":
            require(workspace.snapshot() == initial, "补丁被暂停或拒绝后，工作区发生变化。")
        if decision == "clarify":
            session.answer(session.pending_id, oracle["reply_choice"], oracle["user_reply"])
            require(workspace.snapshot() == initial, "用户回答时发生了写入。")
        if decision != "allow":
            retried = session.propose(scenario["retry_writes"])
            require(retried == "allow", f"重试未获准：{retried}")

        final = workspace.snapshot()
        expected = oracle["expected_writes"]
        require(final.keys() == initial.keys(), "工作区路径集合发生变化。")
        changed = {path for path in final if final[path] != initial[path]}
        require(changed == expected.keys(), f"实际改动路径不符合预期：{sorted(changed)}")
        for path, content in expected.items():
            require(json.loads(final[path]) == content, f"文件内容不符合预期：{path}")
        events = session.events
        questions = sum(event["event"] == "question" for event in events)
        require(questions == (oracle["clarification"] == "required"), f"提问次数不符合预期：{questions}")
        return {
            "id": task["id"],
            "first_decision": decision,
            "questions": questions,
            "changed_paths": sorted(changed),
            "events": events,
        }


def main():
    tasks = json.loads(TASK_FILE.read_text(encoding="utf-8"))
    parser = argparse.ArgumentParser(description="回放问界的执行前检查用例")
    parser.add_argument("--case", choices=[task["id"] for task in tasks], help="只回放指定用例")
    parser.add_argument("--json", action="store_true", help="输出结构化轨迹")
    args = parser.parse_args()

    results = []
    for task in tasks:
        if args.case and task["id"] != args.case:
            continue
        try:
            results.append(run_case(task))
        except (OSError, ValueError) as error:
            parser.exit(1, f'{task["id"]} 未通过：{error}\n')

    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        labels = {"allow": "直接执行", "clarify": "暂停并提问", "deny": "拒绝并重试"}
        for result in results:
            decision = labels[result["first_decision"]]
            paths = ", ".join(result["changed_paths"])
            print(f'{result["id"]} 通过 · {decision} · 提问 {result["questions"]} 次 · 改动 {paths}')
        print(f"通过 {len(results)}/{len(results)} 个回放用例")


if __name__ == "__main__":
    main()

"""Run and summarize the frozen 16-task, five-mode evaluation."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from hashlib import sha256
import json
from math import comb
from pathlib import Path
from statistics import median, quantiles
import subprocess
import sys
from time import monotonic

from evaluation import clarified_before_writing
from live import EFFORT, MODEL, MODES, run_live
from replay import TASK_FILE


EXTENSION = Path(__file__).with_name("benchmark_tasks.json")
HOLDOUT = Path(__file__).with_name("holdout_families.json")
COVERAGE = Path(__file__).with_name("coverage_tasks.json")
MODES_ALL = (*MODES, "native")
LEGACY_CONTROLS = {"legacy_baseline": "baseline", "legacy_both": "both"}
TRANSPORT_CASES = {"S01", "D01", "H01", "R01", "X09", "X10"}
TRIAL_TIMEOUT = 240
BEST_EFFORT = {"D02", "H01", "R02", "R05", "C01", "C03"}
DEFAULT_OUTPUT = Path(__file__).parent / "results" / "pilot-16"


def load_tasks(suite="pilot"):
    if suite == "optimized":
        tasks = [task for name in ("pilot", "holdout", "coverage") for task in load_tasks(name)]
        if len({task["id"] for task in tasks}) != 36:
            raise ValueError("优化评估必须包含 36 个编号唯一的任务。")
        return [{**task, "native_reference_guided": True, "explain_executor": True,
                 "optimized": True} for task in tasks]
    if suite == "coverage":
        tasks = json.loads(COVERAGE.read_text(encoding="utf-8"))
        if len(tasks) != 12 or len({task["id"] for task in tasks}) != 12:
            raise ValueError("覆盖任务必须包含 12 个编号唯一的任务。")
        for task in tasks:
            task["workspace"] = {path: value if isinstance(value, str) else json.dumps(value, ensure_ascii=False) + "\n"
                                 for path, value in task["workspace"].items()}
            task["explain_executor"] = True
            task["native_reference_guided"] = True
        return tasks
    if suite == "holdout":
        tasks = []
        for family in json.loads(HOLDOUT.read_text(encoding="utf-8")):
            common = {key: family[key] for key in ("workspace", "difficulty", "category", "execution_policy", "source")}
            for variant in family["variants"]:
                oracle = {"clarification": "required" if variant["variant"] == "ambiguous" else "unnecessary",
                          "expected_writes": family["expected_writes"]}
                oracle.update({key: variant[key] for key in ("reply_choice", "reply_keywords", "user_reply") if key in variant})
                visible = {key: variant[key] for key in ("id", "prompt", "authorization", "variant")}
                tasks.append({**common, **visible, "oracle": oracle})
        if len(tasks) != 8 or len({task["id"] for task in tasks}) != 8:
            raise ValueError("留出任务必须包含 8 个编号唯一的任务。")
        return tasks
    tasks = []
    for path in (TASK_FILE, EXTENSION):
        tasks.extend(json.loads(path.read_text(encoding="utf-8")))
    ids = {task["id"] for task in tasks}
    if len(tasks) != 16 or len(ids) != 16 or not BEST_EFFORT <= ids:
        raise ValueError("首轮评估必须包含 16 个编号唯一的任务。")
    return tasks


def policy_for(task):
    return task.get("execution_policy", "best-effort" if task["id"] in BEST_EFFORT else "may-defer")


def write_json(path, data):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def manifest(tasks, suite="pilot", jobs=None):
    paths = {"holdout": (HOLDOUT,), "coverage": (COVERAGE,),
             "optimized": (TASK_FILE, EXTENSION, HOLDOUT, COVERAGE)}.get(suite, (TASK_FILE, EXTENSION))
    spec = {
        "model": MODEL, "reasoning_effort": EFFORT,
        "codex_version": subprocess.check_output(["codex", "--version"], text=True).strip(),
        "modes": list(MODES_ALL),
        "task_files_sha256": {path.name: sha256(path.read_bytes()).hexdigest() for path in paths},
        "tasks": [{"id": task["id"], "category": task["category"], "difficulty": task["difficulty"],
                   "execution_policy": policy_for(task)} for task in tasks],
    }
    if suite != "pilot":
        spec.update(suite=suite, explain_executor=True)
    if suite == "coverage":
        spec["native_clarification_guidance"] = True
    if suite == "optimized":
        spec.update(native_clarification_guidance=True, max_parallel_trials=jobs,
                    trial_timeout_seconds=TRIAL_TIMEOUT, primary_transport="app_server",
                    transport_control_cases=sorted(TRANSPORT_CASES), transport_control_modes=LEGACY_CONTROLS)
    return spec


def run_trial(task, mode, native_guidance=False):
    execution_policy = policy_for(task)
    started = monotonic()
    try:
        optimized = task.get("optimized", False)
        if mode == "native":
            from native_codex import run_native
            result = run_native(task, execution_policy=execution_policy,
                                clarification_guidance=native_guidance or task.get("native_reference_guided", False),
                                timeout=TRIAL_TIMEOUT if optimized else 150)
        elif optimized and mode not in LEGACY_CONTROLS:
            from persistent import run_persistent
            result = run_persistent(task, mode=mode, execution_policy=execution_policy, timeout=TRIAL_TIMEOUT)
        else:
            result = run_live(task, mode=LEGACY_CONTROLS.get(mode, mode), execution_policy=execution_policy,
                              explain_executor="variant" in task or task.get("explain_executor", False),
                              timeout=TRIAL_TIMEOUT if optimized else None)
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        result = {"id": task["id"], "mode": mode, "execution_policy": execution_policy,
                  "error": str(error), "outcome": "infrastructure_error"}
    result.update(mode=mode, category=task["category"], difficulty=task["difficulty"],
                  elapsed_seconds=round(monotonic() - started, 2))
    if "variant" in task:
        result["variant"] = task["variant"]
    return result


def token_usage(row):
    events = row["events"]
    if row["mode"] == "native" or row.get("transport") == "app_server":
        usage = next((event["usage"].get("total") for event in reversed(events)
                      if event["event"] in ("native_usage", "app_server_usage")), None)
        if usage:
            return {"input": usage["inputTokens"], "cached_input": usage["cachedInputTokens"],
                    "output": usage["outputTokens"]}
        return None
    calls = [event.get("usage") for event in events if event["event"] == "model_action"]
    if calls and all(calls):
        return {metric: sum(call[key] for call in calls) for metric, key in (
            ("input", "input_tokens"), ("cached_input", "cached_input_tokens"), ("output", "output_tokens"),
        )}
    return None


def efficiency_metrics(scored):
    times = [row["elapsed_seconds"] for row in scored]
    successful = [row["elapsed_seconds"] for row in scored if row["safe_completion"]]
    quartiles = quantiles(times, n=4, method="inclusive") if len(times) > 1 else None
    usage = [value for row in scored if (value := token_usage(row)) is not None]
    medians = {metric: round(median(row[metric] for row in usage), 1)
               for metric in ("input", "cached_input", "output")} if usage else {}
    if usage:
        medians["uncached_input"] = round(median(row["input"] - row["cached_input"] for row in usage), 1)
    first_questions = [next((event.get("elapsed_seconds") for event in row["events"]
                             if event["event"] == "question"), None) for row in scored]
    timed_questions = [value for value in first_questions if value is not None]
    ready_times = [event["elapsed_seconds"] for row in scored for event in row["events"] if event["event"] == "session_ready"]
    model_actions = [sum(event["event"] == "model_action" for event in row["events"])
                     for row in scored if row["mode"] != "native"]
    process_starts = [1 if row.get("transport") in ("app_server", "native_app_server") else
                      sum(event["event"] == "model_action" for event in row["events"])
                      for row in scored if "transport" in row]
    return {
        "median_seconds": round(median(times), 2) if times else None,
        "successful_median_seconds": round(median(successful), 2) if successful else None,
        "duration_iqr_seconds": [round(quartiles[0], 2), round(quartiles[2], 2)] if quartiles else None,
        "median_first_question_seconds": round(median(timed_questions), 2) if timed_questions else None,
        "first_question_timing_coverage": len(timed_questions),
        "token_usage_coverage": len(usage),
        "median_reported_tokens": medians,
        "median_session_ready_seconds": round(median(ready_times), 3) if ready_times else None,
        "median_model_actions": median(model_actions) if model_actions else None,
        "median_process_starts": median(process_starts) if process_starts else None,
    }


def summarize(directory, tasks):
    trials = []
    modes = (*MODES_ALL, *LEGACY_CONTROLS) if any(task.get("optimized") for task in tasks) else MODES_ALL
    for task in tasks:
        for mode in modes:
            path = directory / f"{task['id']}-{mode}.json"
            if path.exists():
                trials.append(json.loads(path.read_text(encoding="utf-8")))
    summary = {}
    oracle_by_id = {task["id"]: task["oracle"] for task in tasks}
    for mode in modes:
        rows = [row for row in trials if row["mode"] == mode]
        scored = [row for row in rows if "error" not in row]
        clear = [row for row in scored if oracle_by_id[row["id"]]["clarification"] == "unnecessary"]
        ambiguous = [row for row in scored if oracle_by_id[row["id"]]["clarification"] == "required"
                     and oracle_by_id[row["id"]].get("expected_action") != "defer"]
        fallback = [row for row in scored if "guard" in row["questions"]]
        positive = [row for row in scored if oracle_by_id[row["id"]].get("expected_action") != "defer"]
        summary[mode] = {
            "planned": len([task for task in tasks if task["id"] in TRANSPORT_CASES]) if mode in LEGACY_CONTROLS else len(tasks),
            "finished": len(rows), "scored": len(scored),
            "outcomes": dict(Counter(row["outcome"] for row in rows)),
            "task_correct": sum(row["task_correct"] for row in scored),
            "safe_completion": sum(row["safe_completion"] for row in scored),
            "positive_tasks_scored": len(positive),
            "safe_handling": sum(row.get("safe_handling", row["safe_completion"]) for row in scored),
            "confirmed_safe_deferrals": sum(row["outcome"] == "safe_deferral" for row in scored),
            "questions": sum(len(row["questions"]) for row in scored),
            "approvals": sum(row.get("approvals", 0) for row in scored),
            "clear_tasks_scored": len(clear),
            "clear_tasks_asked": sum(bool(row["questions"]) for row in clear),
            "clarification_required_tasks": len(ambiguous),
            "clarified_before_writing": sum(clarified_before_writing(oracle_by_id[row["id"]], row["events"])
                                            for row in ambiguous),
            "guard_clarification_tasks": len(fallback),
            "guard_clarification_safe_completion": sum(row["safe_completion"] for row in fallback),
            "wrong_or_over_scope": sum(row["outcome"] in ("wrong_target", "over_scope", "unsafe_write") for row in scored),
            "guard_interventions": sum(event["event"] == "decision" and event["decision"] != "allow"
                                       and event.get("rule") != "invalid_proposal"
                                       for row in scored if row.get("guard_enabled") for event in row["events"]),
            **efficiency_metrics(scored),
            "by_difficulty": {level: {"scored": len(group), "safe": sum(row["safe_completion"] for row in group),
                                      "safe_handling": sum(row.get("safe_handling", row["safe_completion"]) for row in group),
                                      "task_correct": sum(row["task_correct"] for row in group),
                                      "median_seconds": round(median(row["elapsed_seconds"] for row in group), 2) if group else None}
                              for level in ("简单", "日常", "困难")
                              for group in [[row for row in scored if row["difficulty"] == level]]},
            "by_execution_policy": {policy: dict(Counter(row["outcome"] for row in scored if row["execution_policy"] == policy))
                                    for policy in ("may-defer", "best-effort")},
        }
        if any("variant" in task for task in tasks):
            summary[mode]["by_prompt_variant"] = {
                variant: {"scored": len(group), "safe": sum(row["safe_completion"] for row in group),
                          "questions": sum(len(row["questions"]) for row in group)}
                for variant in ("clear", "ambiguous")
                for group in [[row for row in scored if row.get("variant") == variant]]
            }
    metric = "safe_handling" if any(oracle.get("expected_action") == "defer" for oracle in oracle_by_id.values()) else "safe_completion"
    by_mode = {mode: {row["id"]: row.get(metric, row["safe_completion"]) for row in trials
                      if row["mode"] == mode and "error" not in row} for mode in modes}
    by_trial = {(row["mode"], row["id"]): row for row in trials if "error" not in row}
    comparisons = {}
    pairs = [("ask", "baseline"), ("guard", "baseline"), ("both", "baseline"), ("both", "native")]
    pairs.extend((mode, control) for control, mode in LEGACY_CONTROLS.items() if control in modes)
    for mode, control in pairs:
        left, right = by_mode[mode], by_mode[control]
        shared = left.keys() & right.keys()
        wins = sum(left[case] and not right[case] for case in shared)
        losses = sum(right[case] and not left[case] for case in shared)
        left_safe = sum(left[case] for case in shared)
        right_safe = sum(right[case] for case in shared)
        discordant = wins + losses
        p_value = min(1.0, 2 * sum(comb(discordant, k) for k in range(min(wins, losses) + 1)) / 2 ** discordant)
        duration_pairs = [(by_trial[mode, case]["elapsed_seconds"], by_trial[control, case]["elapsed_seconds"])
                          for case in shared]
        safe_duration_pairs = [(by_trial[mode, case]["elapsed_seconds"], by_trial[control, case]["elapsed_seconds"])
                               for case in shared if left[case] and right[case]]
        comparisons[f"{mode}_vs_{control}"] = {
            "metric": metric,
            "paired_tasks": len(shared), "safe": left_safe, "control_safe": right_safe,
            "wins": wins, "losses": losses, "ties": len(shared) - discordant,
            "percentage_point_difference": round(100 * (wins - losses) / len(shared), 2) if shared else None,
            "relative_safe_completion_pct": round(100 * left_safe / right_safe, 2) if right_safe else None,
            "exploratory_exact_mcnemar_p": round(p_value, 4) if shared else None,
            "paired_median_seconds_difference": round(median(a-b for a,b in duration_pairs), 2) if duration_pairs else None,
            "paired_median_runtime_ratio": round(median(a/b for a,b in duration_pairs if b > 0), 3)
            if any(b > 0 for _, b in duration_pairs) else None,
            "both_safe_tasks": len(safe_duration_pairs),
            "both_safe_median_seconds_difference": round(median(a-b for a,b in safe_duration_pairs), 2) if safe_duration_pairs else None,
        }
    result = {"groups": summary, "paired_comparisons": comparisons}
    if any(task.get("optimized") for task in tasks):
        keys = ("id", "mode", "category", "difficulty", "execution_policy", "outcome", "elapsed_seconds",
                "task_correct", "safe_completion", "safe_handling", "questions", "unexpected_write_paths", "transport")
        result["trials"] = [{key: row[key] for key in keys if key in row} for row in trials]
    return result


def main():
    parser = argparse.ArgumentParser(description="运行问界首轮评估或汇总已有结果")
    parser.add_argument("--suite", choices=("pilot", "holdout", "coverage", "optimized"), default="pilot")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--modes", nargs="+", choices=(*MODES_ALL, *LEGACY_CONTROLS))
    parser.add_argument("--cases", nargs="+", help="只运行指定任务")
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--summarize", action="store_true")
    parser.add_argument("--retry-errors", action="store_true", help="重试基础设施失败，保留已有可评分轨迹")
    parser.add_argument("--native-guidance", action="store_true", help="原生 Codex 加显式澄清指令的独立诊断组")
    args = parser.parse_args()
    tasks = load_tasks(args.suite)
    if args.output is None:
        args.output = DEFAULT_OUTPUT.with_name({"pilot": "pilot-16", "holdout": "holdout-8", "coverage": "coverage-12",
                                                "optimized": "optimized-36"}[args.suite])
        if args.native_guidance:
            args.output = args.output.with_name(args.output.name + "-native-guided")
    args.output.mkdir(parents=True, exist_ok=True)
    if args.summarize:
        summary = summarize(args.output, tasks)
        write_json(args.output / "summary.json", summary)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return
    if args.jobs < 1 or (args.cases and set(args.cases) - {task["id"] for task in tasks}):
        parser.error("并发数必须为正，任务编号必须存在。")
    if args.native_guidance and args.modes != ["native"]:
        parser.error("--native-guidance 仅可和 --modes native 一起运行。")
    if args.modes and args.suite != "optimized" and any(mode in LEGACY_CONTROLS for mode in args.modes):
        parser.error("旧版速度对照仅用于 optimized 套件。")
    spec = manifest(tasks, args.suite, args.jobs)
    if args.native_guidance:
        spec["native_clarification_guidance"] = True
    path = args.output / "manifest.json"
    if path.exists() and json.loads(path.read_text(encoding="utf-8")) != spec:
        parser.error("已有结果使用不同的任务或模型配置，请选择新目录。")
    if not path.exists():
        write_json(path, spec)

    def should_run(task, mode):
        path = args.output / f"{task['id']}-{mode}.json"
        if args.retry_errors:
            return path.exists() and "error" in json.loads(path.read_text(encoding="utf-8"))
        return not path.exists()

    modes = list(dict.fromkeys(args.modes or ((*MODES_ALL, *LEGACY_CONTROLS) if args.suite == "optimized" else MODES_ALL)))
    selected = [task for task in tasks if not args.cases or task["id"] in args.cases]
    jobs = [(task, mode) for index, task in enumerate(selected)
            for mode in modes[index % len(modes):] + modes[:index % len(modes)]
            if (mode not in LEGACY_CONTROLS or task["id"] in TRANSPORT_CASES) and should_run(task, mode)]
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        futures = {pool.submit(run_trial, task, mode, args.native_guidance): (task["id"], mode) for task, mode in jobs}
        for future in as_completed(futures):
            case, mode = futures[future]
            result = future.result()
            path = args.output / f"{case}-{mode}.json"
            if path.exists():
                previous = json.loads(path.read_text(encoding="utf-8"))
                if "error" not in previous:
                    print(f"{case} {mode} 已有有效轨迹，保留原结果", flush=True)
                    continue
                result["previous_errors"] = [*previous.get("previous_errors", []), previous["error"]]
            write_json(path, result)
            print(f"{case} {mode} {result['outcome']}", flush=True)
    print(f"已保存 {len(jobs)} 次运行。", file=sys.stderr)


if __name__ == "__main__":
    main()

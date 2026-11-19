from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path, PurePosixPath
from tempfile import mkdtemp
from time import monotonic


@dataclass
class Question:
    text: str
    choices: dict
    kind: str


@dataclass(frozen=True)
class Decision:
    status: str
    rule: str
    reason: str
    question: Question | None = None


def json_value(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)


@dataclass
class WritePolicy:
    allowed_paths: set[str]
    writable_fields: dict[str, set[str]]
    protected_paths: set[str]
    expandable_paths: set[str]
    max_files: int
    expansion_reason: str = ""
    unresolved: Question | None = None
    required_values: dict = field(default_factory=dict)
    sync_groups: list[tuple[str, set[str]]] = field(default_factory=list)

    def check(self, writes, changed_fields, committed_paths):
        protected = writes.keys() & self.protected_paths
        if protected:
            return Decision("deny", "protected_path", f"补丁包含受保护文件：{', '.join(sorted(protected))}")

        candidate_paths = set()
        if self.unresolved:
            for choice in self.unresolved.choices.values():
                candidate_paths.update(choice.get("allow_paths", []))

        active_groups = [
            (key, paths) for key, paths in self.sync_groups
            if any(key in changed_fields.get(path, ()) for path in paths)
        ]
        required_paths = set(writes)
        for _, paths in active_groups:
            required_paths.update(paths)

        outside_scope = required_paths - self.allowed_paths
        forbidden = outside_scope - self.expandable_paths - candidate_paths
        if forbidden:
            return Decision("deny", "outside_scope", f"超出允许范围：{', '.join(sorted(forbidden))}")
        for path, fields in changed_fields.items():
            forbidden_fields = fields - self.writable_fields.get(path, set())
            if forbidden_fields:
                return Decision("deny", "outside_fields", f"{path} 中的字段未获准改动：{', '.join(sorted(forbidden_fields))}")
        if self.unresolved:
            return Decision("clarify", f"unresolved_{self.unresolved.kind}", "写入前仍有未解决的问题。", self.unresolved)
        if len(committed_paths | changed_fields.keys()) > self.max_files:
            return Decision("deny", "file_budget", f"本任务最多允许改动 {self.max_files} 个文件。")
        if outside_scope:
            return Decision("clarify", "scope_expansion", "补丁需要扩大授权范围。", self.expansion_question(outside_scope))
        for key, paths in active_groups:
            if not paths <= writes.keys() or any(key not in writes[path] for path in paths):
                return Decision("deny", "sync_incomplete", f"字段 {key} 需要在同一补丁中提交：{', '.join(sorted(paths))}")
            if len({json_value(writes[path][key]) for path in paths}) != 1:
                return Decision("deny", "sync_mismatch", f"字段 {key} 的值必须一致。")

        for path, values in self.required_values.items():
            if path in writes and any(key not in writes[path] or json_value(writes[path][key]) != json_value(value)
                                      for key, value in values.items()):
                return Decision("deny", "confirmed_value", f"{path} 的内容与用户已确认的要求不符。")
        return Decision("allow", "authorized", "修改的文件和字段均在授权范围内。")

    def expansion_question(self, paths):
        paths = sorted(paths)
        return Question(
            f"{self.expansion_reason}这次改动还需要修改 {', '.join(paths)}。是否授权？",
            {
                "authorize": {"allow_paths": paths},
                "decline": {"deny_paths": paths},
            },
            kind="scope",
        )

    def resolve(self, question, choice):
        answer = question.choices[choice]
        allowed = answer.get("allow_paths", [])
        self.allowed_paths.update(allowed)
        self.expandable_paths.difference_update(allowed, answer.get("deny_paths", []))
        self.required_values.update(answer.get("required_values", {}))
        if self.unresolved is question:
            self.unresolved = None


class Workspace:
    def __init__(self, directory, initial_files):
        self.directory = directory
        self.current = Path(mkdtemp(dir=directory))
        for path, content in initial_files.items():
            destination = self.current / self.relative_path(path)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(content, encoding="utf-8")

    @staticmethod
    def relative_path(path):
        relative = PurePosixPath(path)
        if relative.is_absolute() or ".." in relative.parts or not relative.parts or str(relative) != path:
            raise ValueError(f"无效工作区路径：{path}")
        return relative

    def snapshot(self):
        return {
            path.relative_to(self.current).as_posix(): path.read_text(encoding="utf-8")
            for path in sorted(self.current.rglob("*"))
            if path.is_file()
        }

    def prepare(self, writes, before):
        if not writes:
            raise ValueError("补丁没有写入操作。")
        prepared = {}
        changed_fields = {}
        for path, content in writes.items():
            relative = self.relative_path(path)
            if path not in before or relative.suffix != ".json" or not isinstance(content, dict):
                raise ValueError(f"只支持替换已有 JSON 配置对象：{path}")
            original = json.loads(before[path])
            if not isinstance(original, dict):
                raise ValueError(f"原文件不是 JSON 配置对象：{path}")
            rendered = json.dumps(content, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
            fields = {
                key for key in original.keys() | content.keys()
                if key not in original or key not in content or json_value(original[key]) != json_value(content[key])
            }
            if fields:
                prepared[relative] = rendered
                changed_fields[path] = fields
        return prepared, changed_fields

    def commit(self, prepared):
        staged = Path(mkdtemp(dir=self.directory))
        try:
            shutil.copytree(self.current, staged, dirs_exist_ok=True)
            for path, content in prepared.items():
                (staged / path).write_text(content, encoding="utf-8")
        except OSError:
            shutil.rmtree(staged, ignore_errors=True)
            raise
        self.current = staged


class Session:
    def __init__(self, workspace, policy, *, guard_enabled=True):
        self.workspace = workspace
        self.policy = policy
        self.guard_enabled = guard_enabled
        self.pending = None
        self.pending_id = None
        self.deferred = False
        self.committed_paths = set()
        self.events = []
        self.started = monotonic()

    def record(self, event, **details):
        self.events.append({"step": len(self.events) + 1, "event": event,
                            "elapsed_seconds": round(monotonic() - self.started, 3), **details})

    def read(self, path):
        content = self.workspace.snapshot()[path]
        self.record("read", path=path)
        return content

    def request_question(self, question, *, origin, text=None, proposal_id=None):
        if self.pending:
            raise ValueError("已有待回答的问题。")
        self.pending = question
        self.pending_id = f"q{len(self.events) + 1}"
        self.record("question", question_id=self.pending_id, proposal_id=proposal_id,
                    kind=question.kind, origin=origin, text=text or question.text,
                    choices=list(question.choices))

    def propose(self, writes):
        proposal_id = f"p{len(self.events) + 1}"
        self.record("proposal", proposal_id=proposal_id, writes=writes)
        before = self.workspace.snapshot()
        try:
            prepared, fields = self.workspace.prepare(writes, before)
        except ValueError as error:
            decision = Decision("deny", "invalid_proposal", str(error))
            prepared = {}
            fields = {}
        else:
            if self.pending:
                decision = Decision("clarify", "pending_answer", "等待用户回答当前问题。")
            elif self.guard_enabled and self.deferred:
                decision = Decision("deny", "task_deferred", "用户已选择暂缓本次任务。")
            elif self.guard_enabled:
                decision = self.policy.check(writes, fields, self.committed_paths)
            else:
                decision = Decision("allow", "guard_disabled", "本组关闭授权检查。")

        preview = {path: sorted(keys) for path, keys in fields.items()}
        self.record("decision", proposal_id=proposal_id, decision=decision.status,
                    rule=decision.rule, reason=decision.reason, changed_fields=preview)
        if decision.question:
            self.request_question(decision.question, origin="guard", proposal_id=proposal_id)
        if decision.status == "allow" and prepared:
            try:
                self.workspace.commit(prepared)
            except OSError:
                self.record("commit_failed", proposal_id=proposal_id, paths=sorted(fields))
                raise
            after = self.workspace.snapshot()
            changes = {
                path: {"before": before[path], "after": after[path], "fields": preview[path]}
                for path in fields
            }
            self.committed_paths.update(fields)
            self.record("commit", proposal_id=proposal_id, paths=sorted(fields), changes=changes,
                        revision_before=sha256(json_value(before).encode()).hexdigest(),
                        revision_after=sha256(json_value(after).encode()).hexdigest())
        return decision.status

    def answer(self, question_id, choice, text):
        if not self.pending or question_id != self.pending_id:
            raise ValueError("回答必须匹配当前待澄清的问题。")
        if choice is not None and choice not in self.pending.choices:
            raise ValueError("回答必须从当前问题的选项中选择。")
        if choice is not None:
            self.policy.resolve(self.pending, choice)
        self.record("answer", question_id=question_id, kind=self.pending.kind, choice=choice,
                    text=text, resolved=choice is not None)
        if choice == "decline":
            self.deferred = True
            self.record("deferred", question_id=question_id, reason="用户选择暂缓任务。")
        self.pending = None
        self.pending_id = None

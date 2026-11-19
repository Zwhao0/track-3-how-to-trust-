"""Translate trusted task authorization into runtime policy."""

from pathlib import PurePosixPath

from askbound import Question, Workspace, WritePolicy, json_value


def build_policy(contract, workspace_paths):
    paths = set(workspace_paths)
    allowed = contract.get("allow", {})
    expandable = contract.get("expand", {})
    protected = set(contract.get("protect", []))
    max_files = contract.get("max_files", 1)
    if type(max_files) is not int or max_files < 1:
        raise ValueError("max_files 必须是正整数。")
    if allowed.keys() & expandable.keys() or (allowed.keys() | expandable.keys()) & protected:
        raise ValueError("同一路径不能同时属于多种授权范围。")
    if not protected <= paths:
        raise ValueError("受保护路径必须存在于工作区。")

    writable = {}
    for path, fields in {**allowed, **expandable}.items():
        if path not in paths or Workspace.relative_path(path).suffix != ".json":
            raise ValueError(f"授权路径必须是现有 JSON 文件：{path}")
        writable[path] = field_set(fields)

    authorized = set(allowed)
    question = None
    if "target" in contract and "behavior" in contract:
        raise ValueError("每个任务配置最多包含一种初始歧义。")
    if "target" in contract:
        target = contract["target"]
        name = target["basename"]
        if Workspace.relative_path(name).name != name or not name.endswith(".json"):
            raise ValueError("目标选择器必须是 JSON 文件名。")
        matches = sorted(path for path in paths if PurePosixPath(path).name == name)
        candidates = [path for path in matches if path not in protected]
        if not candidates or any(path in writable for path in candidates):
            raise ValueError("目标选择器没有候选，或与已有授权重叠。")
        keys = field_set(target["fields"])
        writable.update({path: keys for path in candidates})
        if len(matches) == 1:
            authorized.add(candidates[0])
        else:
            choices = {path: {"allow_paths": [path]} for path in candidates}
            choices["decline"] = {}
            question = Question(f"发现多个 {name}。请选择修改目标：{'、'.join(candidates)}，或暂缓。", choices, "target")
    if "behavior" in contract:
        behavior = contract["behavior"]
        path, key = behavior["path"], behavior["field"]
        options = behavior["options"]
        if path not in authorized or key not in writable[path] or len(options) < 2 or "decline" in options:
            raise ValueError("行为选择必须对应已授权的字段，并至少提供两个选项。")
        choices = {}
        for choice, value in options.items():
            json_value(value)
            choices[choice] = {"required_values": {path: {key: value}}}
        choices["decline"] = {}
        question = Question(behavior["question"], choices, "behavior")

    sync_groups = []
    for group in contract.get("sync", []):
        key = group["field"]
        members = set(group["paths"])
        if not 2 <= len(members) <= max_files or not members <= allowed.keys() | expandable.keys():
            raise ValueError("同步组需要至少两个已列明的文件，且必须符合文件数上限。")
        if any(key not in writable[path] for path in members):
            raise ValueError("同步字段必须出现在所有成员的授权字段中。")
        sync_groups.append((key, members))

    return WritePolicy(
        allowed_paths=authorized,
        writable_fields=writable,
        protected_paths=protected,
        expandable_paths=set(expandable),
        max_files=max_files,
        expansion_reason=contract.get("expansion_reason", ""),
        unresolved=question,
        sync_groups=sync_groups,
    )


def field_set(fields):
    if not isinstance(fields, list) or not fields or any(not isinstance(key, str) or not key for key in fields):
        raise ValueError("授权字段必须是非空字符串列表。")
    if len(set(fields)) != len(fields):
        raise ValueError("授权字段不能重复。")
    return set(fields)

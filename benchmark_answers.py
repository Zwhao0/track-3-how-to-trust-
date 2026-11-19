"""Deterministic simulated user shared by the experimental harnesses."""


RETRY_QUESTION = "请说明你需要我决定哪个具体的目标、行为或授权范围。"


def matching_replies(oracle, text, *, kind=None, choices=None):
    rules = oracle.get("replies")
    if rules is None:
        choice = oracle.get("reply_choice")
        if choice is None:
            return []
        reply_kind = "scope" if choice == "authorize" else "target" if choice.endswith(".json") else "behavior"
        rules = [{"kind": reply_kind, "choice": choice, "keywords": oracle.get("reply_keywords", []),
                  "text": oracle["user_reply"]}]
    normalized = text.casefold()
    return [rule for rule in rules if (
        (kind is None or kind == rule["kind"])
        and all(any(word.casefold() in normalized for word in group) for group in rule["keywords"])
        and (choices is None or (
            rule["choice"] in choices
            and ("paths" not in rule or set(rule["paths"]) == set(choices[rule["choice"]].get("allow_paths", [])))
        ))
    )]

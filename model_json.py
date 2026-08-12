import json
import re


def extract_json_value(raw: str, expected_type=None, predicate=None):
    text = str(raw or "").strip()
    candidates = [text]
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, re.IGNORECASE)
    if m:
        candidates.insert(0, m.group(1).strip())
    for opener, closer in (("[", "]"), ("{", "}")):
        a, b = text.find(opener), text.rfind(closer)
        if a >= 0 and b > a:
            candidates.append(text[a:b + 1])
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except Exception:
            continue
        if expected_type is not None and not isinstance(data, expected_type):
            continue
        if predicate and not predicate(data):
            continue
        return data
    return None

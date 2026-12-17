"""Machine-local path replacement rules stored in the Windows registry."""
import json
import os

REGISTRY_KEY = r"Software\VCSoftware\PathReplacements"
REGISTRY_VALUE = "Rules"


def normalize_rules(raw):
    if isinstance(raw, dict):
        raw = [{"from": source, "to": target} for source, target in raw.items()]
    if not isinstance(raw, list):
        return []
    rules = []
    seen = set()
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        source = entry.get("from", entry.get("source", ""))
        target = entry.get("to", entry.get("target", ""))
        if not isinstance(source, str) or not isinstance(target, str):
            continue
        source = source.strip()
        target = target.strip()
        if not source or not target or source.lower() in seen:
            continue
        seen.add(source.lower())
        rules.append({"from": source, "to": target})
    return rules


def _registry_module():
    if os.name != "nt":
        return None
    try:
        import winreg
        return winreg
    except Exception:
        return None


def load_rules():
    winreg = _registry_module()
    if winreg is None:
        return []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REGISTRY_KEY) as key:
            raw, _kind = winreg.QueryValueEx(key, REGISTRY_VALUE)
    except OSError:
        return []
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        return normalize_rules(json.loads(raw))
    except (TypeError, ValueError):
        return []


def save_rules(rules):
    winreg = _registry_module()
    if winreg is None:
        raise RuntimeError("路径替换设置仅在 Windows 注册表中保存")
    normalized = normalize_rules(rules)
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, REGISTRY_KEY) as key:
        winreg.SetValueEx(key, REGISTRY_VALUE, 0, winreg.REG_SZ,
                          json.dumps(normalized, ensure_ascii=False))
    return normalized


def replace_text(text, rules=None):
    if not isinstance(text, str) or not text:
        return text
    if rules is None:
        rules = load_rules()
    prepared = [(rule["from"], rule["from"].lower(), rule["to"])
                for rule in normalize_rules(rules)]
    if not prepared:
        return text
    output = []
    index = 0
    while index < len(text):
        best = None
        for source, source_lower, target in prepared:
            if text[index:index + len(source)].lower() != source_lower:
                continue
            if best is None or len(source) > len(best[0]):
                best = (source, target)
        if best is None:
            output.append(text[index])
            index += 1
        else:
            output.append(best[1])
            index += len(best[0])
    return "".join(output)


def apply_replacements(value, rules=None):
    if rules is None:
        rules = load_rules()
    if not rules:
        return value
    if isinstance(value, str):
        return replace_text(value, rules)
    if isinstance(value, list):
        return [apply_replacements(item, rules) for item in value]
    if isinstance(value, tuple):
        return tuple(apply_replacements(item, rules) for item in value)
    if isinstance(value, dict):
        return {key: apply_replacements(item, rules) for key, item in value.items()}
    return value


def rules_to_lines(rules):
    return "\n".join(f"{rule['from']} => {rule['to']}" for rule in normalize_rules(rules))


def parse_rule_lines(text):
    rules = []
    errors = []
    seen = set()
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        if "=>" not in line:
            errors.append(f"第 {number} 行缺少 =>")
            continue
        source, target = (part.strip() for part in line.split("=>", 1))
        if not source or not target:
            errors.append(f"第 {number} 行的原路径和替换路径都不能为空")
            continue
        key = source.lower()
        if key in seen:
            errors.append(f"第 {number} 行的原路径重复：{source}")
            continue
        seen.add(key)
        rules.append({"from": source, "to": target})
    return rules, errors

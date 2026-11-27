"""Read ``resources/pack.schema.json`` and check a manifest against it without third-party code.

The registry remains the authority at load time. This module serves editors, the health report and
the generated field reference, and a test keeps the two descriptions of the manifest in step.
Only the JSON Schema keywords the Pack schema uses are implemented; any other keyword is an error
rather than being silently ignored.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "resources" / "pack.schema.json"
_ANNOTATIONS = {"$schema", "$id", "$defs", "title", "description"}
_TYPES = {
    "object": lambda value: isinstance(value, dict),
    "array": lambda value: isinstance(value, list),
    "string": lambda value: isinstance(value, str),
    "boolean": lambda value: isinstance(value, bool),
    # bool is an int subclass in Python; a JSON true is never a number.
    "number": lambda value: isinstance(value, (int, float)) and not isinstance(value, bool),
}


def load_schema(path=SCHEMA_PATH):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _resolve(schema, root):
    reference = schema.get("$ref")
    if reference is None:
        return schema
    if not reference.startswith("#/$defs/") or reference[8:] not in root.get("$defs", {}):
        raise ValueError(f"unsupported schema reference: {reference}")
    return root["$defs"][reference[8:]]


def _check(value, schema, root, where, errors):
    schema = _resolve(schema, root)
    for keyword, expected in schema.items():
        if keyword in _ANNOTATIONS:
            continue
        if keyword == "type":
            if not _TYPES[expected](value):
                errors.append(f"{where}: 应为 {expected}")
                return
        elif keyword == "enum":
            if value not in expected:
                errors.append(f"{where}: 须为 {' / '.join(map(str, expected))} 之一")
        elif keyword == "const":
            if value != expected or isinstance(value, bool) != isinstance(expected, bool):
                errors.append(f"{where}: 须为 {expected!r}")
        elif keyword == "not":
            if not _errors(value, expected, root, where):
                errors.append(f"{where}: 取值不被允许")
        elif keyword == "oneOf":
            if sum(not _errors(value, option, root, where) for option in expected) != 1:
                errors.append(f"{where}: 不符合允许的任何一种写法")
        elif keyword in ("pattern", "minLength", "maxLength"):
            if isinstance(value, str):
                if keyword == "pattern" and not re.search(expected, value):
                    errors.append(f"{where}: 格式不符")
                elif keyword == "minLength" and len(value) < expected:
                    errors.append(f"{where}: 不能为空")
                elif keyword == "maxLength" and len(value) > expected:
                    errors.append(f"{where}: 超过 {expected} 个字符")
        elif keyword in ("exclusiveMinimum", "maximum"):
            if _TYPES["number"](value):
                if keyword == "exclusiveMinimum" and not value > expected:
                    errors.append(f"{where}: 须大于 {expected}")
                elif keyword == "maximum" and not value <= expected:
                    errors.append(f"{where}: 不得超过 {expected}")
        elif keyword in ("items", "uniqueItems"):
            if isinstance(value, list):
                if keyword == "items":
                    for index, item in enumerate(value):
                        _check(item, expected, root, f"{where}[{index}]", errors)
                elif expected and len({json.dumps(item, sort_keys=True) for item in value}) != len(value):
                    errors.append(f"{where}: 不得重复")
        elif keyword in ("properties", "required", "additionalProperties", "propertyNames"):
            if isinstance(value, dict):
                _check_object(value, keyword, expected, schema, root, where, errors)
        else:
            raise ValueError(f"unsupported schema keyword: {keyword}")


def _check_object(value, keyword, expected, schema, root, where, errors):
    if keyword == "properties":
        for name, child in expected.items():
            if name in value:
                _check(value[name], child, root, f"{where}.{name}", errors)
    elif keyword == "required":
        errors.extend(f"{where}: 缺少 {name}" for name in expected if name not in value)
    elif keyword == "propertyNames":
        for name in value:
            _check(name, expected, root, f"{where} 的键 {name!r}", errors)
    else:
        declared = schema.get("properties", {})
        for name, item in value.items():
            if name in declared:
                continue
            if expected is False:
                errors.append(f"{where}: 不支持的字段 {name}")
            elif isinstance(expected, dict):
                _check(item, expected, root, f"{where}.{name}", errors)


def _errors(value, schema, root, where):
    found = []
    _check(value, schema, root, where, found)
    return found


def validate(manifest, schema=None):
    """Return human-readable problems; an empty list means the manifest fits the schema."""
    schema = load_schema() if schema is None else schema
    return _errors(manifest, schema, schema, "pack.json")


def unknown_fields(manifest, schema=None):
    """Top-level keys the platform does not read: usually a misspelled field name."""
    schema = load_schema() if schema is None else schema
    return sorted(set(manifest) - set(schema["properties"])) if isinstance(manifest, dict) else []


def _kind(schema, root):
    schema = _resolve(schema, root)
    if "oneOf" in schema:
        return " 或 ".join(dict.fromkeys(_kind(option, root) for option in schema["oneOf"]))
    if "enum" in schema:
        return "枚举"
    if "const" in schema:
        return "常量"
    names = {"object": "对象", "array": "数组", "string": "字符串", "boolean": "布尔", "number": "数字"}
    kind = names.get(schema.get("type"), "任意")
    if schema.get("type") == "array" and "items" in schema:
        return f"{_kind(schema['items'], root)}数组"
    return kind


def field_reference(schema=None):
    """Rows of (field, kind, description) for every top-level manifest field, in schema order."""
    schema = load_schema() if schema is None else schema
    return [
        (name, _kind(child, schema), child.get("description", ""))
        for name, child in schema["properties"].items()
        if name != "$schema"
    ]

"""Platform-only OpenAPI normalization; never infer project business policy.

Conservative candidate parser, not a full JSON Schema validator. Unsupported or
conflicting composition is explicit rather than silently becoming an empty object.
"""

from __future__ import annotations

from copy import deepcopy

HTTP_METHODS = frozenset({"get", "post", "put", "delete", "patch", "head", "options"})
UNRESOLVED = "x-platform-unresolved"


def unresolved(reason):
    return {UNRESOLVED: reason}


def merge_constraints(left, right):
    result = deepcopy(left)
    for key, value in right.items():
        if key not in result or result[key] == value:
            result[key] = deepcopy(value)
        elif key == "required" and isinstance(result[key], list) and isinstance(value, list):
            result[key] = list(dict.fromkeys(result[key] + value))
        elif key == "properties" and isinstance(result[key], dict) and isinstance(value, dict):
            for name, field in value.items():
                result[key][name] = merge_constraints(result[key].get(name, {}), field)
        elif key in {"description", "title", "example", "examples"}:
            result[key] = deepcopy(value)
        else:
            return unresolved(f"组合约束 {key} 冲突或暂不支持，需确认完整契约")
    return result


class OpenAPIContract:
    def __init__(self, document):
        self.document = document

    def resolve(self, value, seen=(), depth=0):
        if depth > 40:
            return unresolved("引用展开超过深度限制")
        if isinstance(value, list):
            return [self.resolve(item, seen, depth + 1) for item in value]
        if not isinstance(value, dict):
            return deepcopy(value)
        if "$ref" in value:
            ref = value["$ref"]
            if not isinstance(ref, str) or not ref.startswith("#/"):
                return unresolved(f"不支持外部引用: {ref}")
            if ref in seen:
                return unresolved(f"循环引用: {ref}")
            target = self.document
            try:
                for part in ref[2:].split("/"):
                    target = target[part.replace("~1", "/").replace("~0", "~")]
            except (KeyError, TypeError):
                return unresolved(f"引用不存在: {ref}")
            if not isinstance(target, dict):
                return unresolved(f"引用目标不是对象: {ref}")
            resolved = self.resolve(target, seen + (ref,), depth + 1)
            siblings = self.resolve({k: v for k, v in value.items() if k != "$ref"}, seen, depth + 1)
            return merge_constraints(resolved, siblings)
        result = {}
        for key, child in value.items():
            if key in ("properties", "content", "responses") and isinstance(child, dict):
                result[key] = {name: self.resolve(entry, seen, depth + 1) for name, entry in child.items()}
            elif key in (
                "items",
                "additionalProperties",
                "schema",
                "parameters",
                "requestBody",
                "allOf",
                "oneOf",
                "anyOf",
            ):
                result[key] = self.resolve(child, seen, depth + 1)
            else:
                result[key] = deepcopy(child)
        for keyword in ("oneOf", "anyOf"):
            if keyword in result:
                parts = result[keyword]
                if not isinstance(parts, list) or not parts or any(not isinstance(p, dict) for p in parts):
                    return unresolved(f"{keyword} 必须是非空 schema 对象数组")
        if "allOf" in result:
            parts = result.pop("allOf")
            if not isinstance(parts, list) or any(not isinstance(p, dict) for p in parts):
                return unresolved("allOf 必须是 schema 对象数组")
            for part in parts:
                result = merge_constraints(result, part)
        return result

    def operations(self, prefix=""):
        for path, raw_item in self.document.get("paths", {}).items():
            if not isinstance(path, str) or not path.startswith("/") or not path_matches_prefix(path, prefix):
                continue
            if not isinstance(raw_item, dict):
                continue
            item = self.resolve(raw_item)
            if UNRESOLVED in item:
                raise ValueError(f"{path}: {item[UNRESOLVED]}")
            for method, raw_spec in item.items():
                if not isinstance(method, str) or method.lower() not in HTTP_METHODS or not isinstance(raw_spec, dict):
                    continue
                spec = self.resolve(raw_spec)
                params = {}
                inherited = self.resolve(item.get("parameters") or [])
                declared = spec.get("parameters") or []
                if not isinstance(inherited, list) or not isinstance(declared, list):
                    raise ValueError(f"{method.upper()} {path}: parameters 必须是数组")
                for param in inherited + declared:
                    if (
                        not isinstance(param, dict)
                        or not isinstance(param.get("name"), str)
                        or not param.get("name")
                        or param.get("in") not in {"query", "path", "header", "cookie"}
                    ):
                        raise ValueError(f"{method.upper()} {path}: 无法解析 parameter: {param}")
                    params[(param["in"], param["name"])] = param
                spec["parameters"] = list(params.values())
                spec["x-platform-path-methods"] = [
                    m.upper()
                    for m, op in item.items()
                    if isinstance(m, str) and m.lower() in HTTP_METHODS and isinstance(op, dict)
                ]
                if "security" not in spec and "security" in self.document:
                    spec["security"] = deepcopy(self.document["security"])
                schemes = (self.document.get("components") or {}).get("securitySchemes") or {}
                security_params = []
                for requirement in spec.get("security") or []:
                    for name in requirement:
                        scheme = self.resolve(schemes.get(name, {}))
                        if (
                            scheme.get("type") == "apiKey"
                            and scheme.get("in") in ("header", "cookie")
                            and scheme.get("name")
                        ):
                            security_params.append((scheme["in"], scheme["name"]))
                        elif scheme.get("type") in ("http", "oauth2", "openIdConnect"):
                            security_params.append(("header", "Authorization"))
                if security_params:
                    spec["x-platform-security-parameters"] = security_params
                yield method.upper(), path, spec


def path_matches_prefix(path, prefix):
    """按路径段匹配前缀：/v1/items 匹配 /v1/items 与 /v1/items/page，不匹配 /v1/itemsx。"""
    base = str(prefix or "").rstrip("/")
    if not base:
        return True
    return path == base or path.startswith(base + "/")


def resolve_schema(schema, document=None):
    result = OpenAPIContract(document or {}).resolve(schema)
    return result if isinstance(result, dict) else unresolved("schema 不是对象")


def schema_issues(value):
    if isinstance(value, dict):
        issues = [value[UNRESOLVED]] if UNRESOLVED in value else []
        return issues + [issue for child in value.values() for issue in schema_issues(child)]
    if isinstance(value, list):
        return [issue for child in value for issue in schema_issues(child)]
    return []


def schema_type(schema):
    """Return a single structural type, retaining nullable union in the schema."""
    if "oneOf" in schema or "anyOf" in schema:
        return "union"
    declared = schema.get("type")
    if isinstance(declared, list):
        non_null = [item for item in declared if item != "null"]
        return non_null[0] if len(non_null) == 1 else None
    return declared


# Contract element paths use wire_profile's dotted keys and [] array items.
# Walk the already-normalized operation. resolve() has bounded depth and has
# replaced recursive/external references with an explicit UNRESOLVED marker.
ELEMENT_CONSTRAINTS = (
    "type",
    "enum",
    "minimum",
    "maximum",
    "minLength",
    "maxLength",
    "pattern",
    "format",
    "minItems",
    "maxItems",
    "uniqueItems",
    "nullable",
)


def schema_nodes(schema, path="", required=False, *, branches=True):
    if not isinstance(schema, dict):
        return
    yield path, schema, required
    properties = schema.get("properties") or {}
    required_names = schema.get("required") or []
    for name in dict.fromkeys([*properties, *required_names]):
        child = f"{path}.{name}" if path else name
        yield from schema_nodes(properties.get(name, {}), child, name in required_names, branches=branches)
    if isinstance(schema.get("items"), dict):
        yield from schema_nodes(schema["items"], path + "[]", branches=branches)
    if branches:
        for keyword in ("oneOf", "anyOf"):
            for branch in schema.get(keyword, ()):
                yield from schema_nodes(branch, path, required, branches=True)


def node_constraints(schema, required):
    constraints = {key for key in ELEMENT_CONSTRAINTS if key in schema}
    for exclusive, bound in (("exclusiveMinimum", "minimum"), ("exclusiveMaximum", "maximum")):
        if exclusive in schema:
            constraints.add(bound)
    if required:
        constraints.add("required")
    if isinstance(schema.get("type"), list) and "null" in schema["type"]:
        constraints.add("nullable")
    return constraints


def parameter_constraints(schema, where, required):
    checks = node_constraints(schema, required)
    if where == "path":
        checks.discard("required")
    if where in ("query", "path", "header", "cookie") and schema_type(schema) == "string":
        checks.discard("type")
    return checks


def schema_elements(endpoint, location, schema, required=False, *, prefix=""):
    for path, node, needed in schema_nodes(schema, prefix, required):
        field = f"{location}.{path}" if path else location
        if path.startswith("[]") and location.startswith(("query.", "path.", "header.", "cookie.")):
            field = location + path
        checks = (
            node_constraints(node, needed) if path else parameter_constraints(node, location.partition(".")[0], needed)
        )
        for constraint in sorted(checks):
            yield f"{endpoint}|{field}|{constraint}"


def media_schemas(message):
    for media_type, entry in (message.get("content") or {}).items():
        if isinstance(entry, dict):
            yield media_type, entry.get("schema") or {}


def body_location(media_type):
    base = media_type.partition(";")[0].strip().lower()
    return "body" if base == "application/json" or base.endswith("+json") else "form"


def required_body_elements(endpoint, request):
    if request.get("required") is not True:
        return []
    locations = {body_location(media) for media, _ in media_schemas(request)} or {"body"}
    return sorted(f"{endpoint}|{location}|required" for location in locations)


def parameter_elements(endpoint, param, *checks):
    """Link the parameter used by this scenario, and only the schema checks it exercises."""
    where, name = param["in"], param["name"]
    schema = param.get("schema") or {}
    location = f"{endpoint}|{where}.{name}|"
    available = parameter_constraints(schema, where, param.get("required") is True)
    if where == "body":  # A read POST uses a JSON field as a filter, not an OAS Parameter Object.
        used = location + "type" if "type" in available else f"{endpoint}|body|declared"
    else:
        used = location + "declared"
    return sorted({used, *(location + key for key in checks if key in available)})


def operation_elements(endpoint, spec):
    ids = {f"{endpoint}|operation|success"}
    if "security" in spec:
        ids.add(f"{endpoint}|operation|security")
    for param in spec.get("parameters", []):
        location = f"{param['in']}.{param['name']}"
        ids.add(f"{endpoint}|{location}|declared")
        schemas = [param["schema"]] if "schema" in param else [s for _, s in media_schemas(param)]
        for schema in schemas or [{}]:
            ids.update(schema_elements(endpoint, location, schema, param.get("required") is True))
    body = spec.get("requestBody") or {}
    ids.update(required_body_elements(endpoint, body))
    for media, schema in media_schemas(body):
        ids.add(f"{endpoint}|{body_location(media)}|declared")
        ids.update(schema_elements(endpoint, body_location(media), schema))
    if "requestBody" in spec and not body.get("content"):
        ids.add(f"{endpoint}|body|declared")
    for status, response in (spec.get("responses") or {}).items():
        if str(status).startswith("x-"):
            continue
        location = f"response.{status}"
        ids.add(f"{endpoint}|{location}|declared")
        for _, schema in media_schemas(response):
            ids.update(schema_elements(endpoint, location, schema))
    return ids

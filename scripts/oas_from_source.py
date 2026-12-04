#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从 Spring MVC 源码静态生成 OpenAPI 3 快照，供候选生成器在源项目导不出 OAS 时使用。

只读源码、只做保守的文本解析，不启动 Java、不依赖第三方解析库：

  控制器   → @RestController（或 @Controller + @ResponseBody）上的 @RequestMapping / @GetMapping 等
  参数     → @PathVariable / @RequestParam / @RequestHeader / @RequestBody；无注解的对象参数展开为 query
  字段     → Java 类型、@Schema / @ApiModelProperty 的描述与必填、Java 枚举常量
  约束     → JSR-303 注解；只有参数带 @Valid / @Validated 时才写入 required 与边界
  响应     → 返回类型的泛型按读到的类定义逐层展开，不预设任何项目的信封

解析不了的类型写成 x-platform-unresolved（与 openapi_contract.py 的约定一致），不猜。
快照根节点带 x-platform-contract-source = {origin: static-source, confidence: low}，
候选生成器据此把依赖 required / enum 的候选标为 uncertain。

网关前缀不属于控制器路径，由接入者用 --path-prefix 显式给出。类型定义在别的模块或依赖包里时，
用 --stub-root 追加只提供类型定义的目录（共享模块源码，或接入者在 Pack 里手写的同名桩类）。

用法：
  python3 scripts/oas_from_source.py --path-prefix /svc
  python3 scripts/oas_from_source.py --source-root ../svc --stub-root packs/<id>/contracts/java-stubs --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

import _platform_paths
from atomic_file import atomic_write_text
from openapi_contract import UNRESOLVED, unresolved

CONTRACT_SOURCE = "x-platform-contract-source"
ORIGIN = "static-source"
SOURCE_REPORT = "x-platform-source-report"
UNRESOLVED_INPUTS = "x-platform-unresolved-inputs"
PARTIAL = "x-platform-partial"
CONFLICT = "x-platform-conflict"
CONFLICTING_HANDLERS = "x-platform-conflicting-handlers"
DEFAULT_OUTPUT_NAME = "openapi.static.json"

LIMITS = [
    "路径、参数与字段来自源码注解的文本解析，没有经过运行时验证",
    "必填与枚举只能当提示：校验分组、全局序列化配置、枚举的线上表示都可能与源码声明不同",
    "响应是否被统一包装（ResponseBodyAdvice）、鉴权与拦截器不在解析范围内",
    "只读取字段声明：没有对应字段的 getter 属性、全局命名策略不会体现在 schema 里",
]

# ---- 词法：去掉注释，另出一份把字符串内容抹掉的 mask，结构扫描只看 mask ----
_LEX_RE = re.compile(r'"""[\s\S]*?"""|"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'|//[^\n]*|/\*[\s\S]*?\*/')
_STRING = r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\''
_PAREN_RE = re.compile(_STRING + r"|[()]")
_ANNOTATION_RE = re.compile(_STRING + r"|@\s*[A-Za-z_][\w.]*|[()]")
_FILL = "\x01"
_MODIFIERS = (
    "public|protected|private|static|final|abstract|transient|volatile|synchronized|native|strictfp|default|sealed"
)
_MODIFIER_RE = re.compile(rf"\s*({_MODIFIERS}|non-sealed)\b")
_TYPE_DECL_RE = re.compile(r"(?<![\w.@])(class|interface|enum|record)\s+([A-Za-z_]\w*)")
_DECLARATOR_RE = re.compile(r"^(.*?)([A-Za-z_]\w*)\s*((?:\[\s*\])*)$", re.S)


def lex(source: str) -> tuple[str, str]:
    text, mask, last = [], [], 0
    for match in _LEX_RE.finditer(source):
        plain, token = source[last : match.start()], match.group()
        text.append(plain)
        mask.append(plain)
        if token[0] == "/":
            blank = re.sub(r"[^\n]", " ", token)
            text.append(blank)
            mask.append(blank)
        else:
            quote = 3 if token.startswith('"""') and len(token) >= 6 else 1
            text.append(token)
            mask.append(token[:quote] + re.sub(r"[^\n]", _FILL, token[quote:-quote]) + token[-quote:])
        last = match.end()
    text.append(source[last:])
    mask.append(source[last:])
    return "".join(text), "".join(mask)


def _bracket_pairs(mask: str) -> dict[int, int]:
    stack, pairs = [], {}
    for match in re.finditer(r"[{}()]", mask):
        if match.group() in "{(":
            stack.append(match.start())
        elif stack:
            pairs[stack.pop()] = match.start()
    return pairs


def _match_paren(text: str, start: int) -> int:
    """text[start] 是 "("，返回配对的 ")" 位置；找不到返回末尾。"""
    depth = 0
    for match in _PAREN_RE.finditer(text, start):
        token = match.group()
        if token == "(":
            depth += 1
        elif token == ")":
            depth -= 1
            if depth == 0:
                return match.start()
    return len(text)


def _match_angle(text: str, start: int) -> int:
    depth = 0
    for index in range(start, len(text)):
        if text[index] == "<":
            depth += 1
        elif text[index] == ">":
            depth -= 1
            if depth == 0:
                return index
    return len(text)


def split_top(text: str, sep: str = ",", *, angles: bool = True) -> list[str]:
    """按顶层分隔符切分；括号、花括号、方括号（以及泛型尖括号）和字符串内部不切。"""
    parts, depth, last = [], 0, 0
    for match in re.finditer(_STRING + r"|[(){}\[\]<>]|" + re.escape(sep), text):
        token = match.group()
        if token[0] in "\"'":
            continue
        if token in "({[":
            depth += 1
        elif token in ")}]":
            depth -= 1
        elif token == "<":
            depth += angles
        elif token == ">":
            depth -= angles
        elif depth == 0:
            parts.append(text[last : match.start()])
            last = match.end()
    parts.append(text[last:])
    return [part.strip() for part in parts if part.strip()]


@dataclass
class Annotation:
    name: str
    args: dict


@dataclass(frozen=True)
class TypeRef:
    name: str
    args: tuple = ()
    dims: int = 0


@dataclass
class Member:
    name: str
    type: TypeRef
    annotations: list
    modifiers: frozenset = frozenset()
    init: str | None = None

    def annotation(self, *names):
        return next((item for item in self.annotations if item.name in names), None)


@dataclass
class Method:
    name: str
    ret: TypeRef
    params: list
    annotations: list
    type_params: tuple = ()

    def annotation(self, *names):
        return next((item for item in self.annotations if item.name in names), None)


@dataclass
class JavaFile:
    package: str = ""
    imports: dict = field(default_factory=dict)
    wildcards: list = field(default_factory=list)
    static_imports: dict = field(default_factory=dict)
    static_wildcards: list = field(default_factory=list)
    scan: bool = True


@dataclass
class TypeDecl:
    kind: str
    name: str
    fqn: str
    file: JavaFile
    outer: "TypeDecl | None" = None
    type_params: tuple = ()
    extends: tuple = ()
    implements: tuple = ()
    annotations: list = field(default_factory=list)
    fields: list = field(default_factory=list)
    methods: list = field(default_factory=list)
    constants: list = field(default_factory=list)
    nested: dict = field(default_factory=dict)

    def annotation(self, *names):
        return next((item for item in self.annotations if item.name in names), None)


def _annotation_args(text: str) -> dict:
    args = {}
    for part in split_top(text, angles=False):
        key, value = "value", part
        named = re.match(r"([A-Za-z_]\w*)\s*=(?!=)", part)
        if named:
            key, value = named.group(1), part[named.end() :]
        args[key] = value.strip()
    return args


def split_annotations(text: str) -> tuple[list[Annotation], str]:
    """取出不在括号内的注解，返回注解与去掉注解后的文本（方法参数里的注解留在原处）。"""
    found, kept, pos, depth = [], [], 0, 0
    while True:
        match = _ANNOTATION_RE.search(text, pos)
        if not match:
            kept.append(text[pos:])
            break
        token = match.group()
        if token[0] != "@" or depth:
            depth += (token == "(") - (token == ")")
            kept.append(text[pos : match.end()])
            pos = match.end()
            continue
        kept.append(text[pos : match.start()] + " ")
        pos = match.end()
        name = token[1:].strip()
        if name == "interface":
            kept.append("@interface")
            continue
        rest = len(text) - len(text[pos:].lstrip())
        args = {}
        if text[rest : rest + 1] == "(":
            close = _match_paren(text, rest)
            args, pos = _annotation_args(text[rest + 1 : close]), close + 1
        found.append(Annotation(name.rsplit(".", 1)[-1], args))
    return found, "".join(kept)


def parse_type(text: str) -> TypeRef:
    _, text = split_annotations(text)
    text, dims = text.strip(), 0
    if text.endswith("..."):
        text, dims = text[:-3].rstrip(), 1
    while text.endswith("]"):
        text, dims = text[: text.rindex("[")].rstrip(), dims + 1
    if text.startswith("?"):
        bound = re.match(r"\?\s*extends\s+(.*)$", text, re.S)
        return parse_type(bound.group(1)) if bound else TypeRef("?")
    start = text.find("<")
    if start < 0:
        return TypeRef(re.sub(r"\s+", "", text), (), dims)
    inner = text[start + 1 : _match_angle(text, start)]
    return TypeRef(re.sub(r"\s+", "", text[:start]), tuple(parse_type(item) for item in split_top(inner)), dims)


def _strip_modifiers(text: str) -> tuple[frozenset, str]:
    modifiers = set()
    while True:
        match = _MODIFIER_RE.match(text)
        if not match:
            return frozenset(modifiers), text.strip()
        modifiers.add(match.group(1))
        text = text[match.end() :]


def _parse_param(text: str) -> Member | None:
    annotations, rest = split_annotations(text)
    _, rest = _strip_modifiers(rest)
    match = _DECLARATOR_RE.match(rest)
    if not match or not match.group(1).strip():
        return None
    return Member(match.group(2), parse_type(match.group(1) + match.group(3)), annotations)


def _parse_method(rest: str, annotations: list) -> Method | None:
    _, body = _strip_modifiers(rest)
    type_params = ()
    if body.startswith("<"):
        close = _match_angle(body, 0)
        type_params = tuple(item.split()[0] for item in split_top(body[1:close]) if item.split())
        body = body[close + 1 :].strip()
    start = body.find("(")
    head = _DECLARATOR_RE.match(body[:start].strip())
    if not head or not head.group(1).strip():
        return None  # 构造器
    params = [_parse_param(item) for item in split_top(body[start + 1 : _match_paren(body, start)])]
    return Method(head.group(2), parse_type(head.group(1)), [item for item in params if item], annotations, type_params)


_EXTRA_DECLARATOR_RE = re.compile(r"^([A-Za-z_]\w*)\s*((?:\[\s*\])*)\s*(?:=(?!=)(.*))?$", re.S)
_INITIALIZER_TOKEN_RE = re.compile(_STRING + r"|->|[(){}\[\]<>,]")


def _split_initializer(text: str) -> list[str]:
    """把 `1, b = 2` 这样的初始化段按顶层逗号切开；泛型实参里的逗号不切。"""
    parts, depth, angle, last = [], 0, 0, 0
    for match in _INITIALIZER_TOKEN_RE.finditer(text):
        token = match.group()
        if token in "({[":
            depth += 1
        elif token in ")}]":
            depth -= 1
        elif token == "<":
            angle += 1
        elif token == ">":
            angle = max(angle - 1, 0)
        elif token == "," and depth == 0 and angle == 0:
            parts.append(text[last : match.start()])
            last = match.end()
    return parts + [text[last:]]


def _fields(rest: str, annotations: list, init: str | None) -> list[Member]:
    modifiers, body = _strip_modifiers(rest)
    declarators = split_top(body)
    first = _DECLARATOR_RE.match(declarators[0]) if declarators else None
    if not first or not first.group(1).strip():
        return []
    base = first.group(1)
    out = [Member(first.group(2), parse_type(base + first.group(3)), annotations, modifiers)]
    for extra in declarators[1:]:  # 初始化之前的其余声明：int a, b = 2
        more = _EXTRA_DECLARATOR_RE.match(extra)
        if more:
            out.append(Member(more.group(1), parse_type(base + more.group(2)), annotations, modifiers))
    if init is None:
        return out
    pieces = _split_initializer(init)
    out[-1].init = pieces[0]
    for piece in pieces[1:]:  # 初始化之后的其余声明：int a = 1, b = 2
        more = _EXTRA_DECLARATOR_RE.match(piece.strip())
        if more:
            out.append(Member(more.group(1), parse_type(base + more.group(2)), annotations, modifiers, more.group(3)))
        else:
            out[-1].init = (out[-1].init or "") + "," + piece  # 不是新的声明：仍属于上一个初始化表达式
    return out


class Ambiguous:
    def __init__(self, count: int):
        self.count = count


class SourceIndex:
    """源码根内全部类型声明的索引；类型名只按 Java 的可见性规则解析，不按「全局唯一同名」猜。"""

    def __init__(self):
        self.by_fqn: dict[str, list[TypeDecl]] = {}
        self.file_count = 0
        self.decoded_files: list[dict] = []  # 不是 UTF-8、按其他编码读出的文件
        self.skipped_files: list[dict] = []  # 没有读取的文件与目录

    def add(self, source: str, *, scan: bool = True) -> None:
        text, mask = lex(source)
        self.file_count += 1
        self._members(text, mask, _bracket_pairs(mask), JavaFile(scan=scan), None, 0, len(mask))

    def _register(self, decl: TypeDecl) -> None:
        self.by_fqn.setdefault(decl.fqn, []).append(decl)
        if decl.outer:
            decl.outer.nested[decl.name] = decl

    def _next(self, mask, pairs, start, end, stops: str, jump: str):
        """从 start 找第一个 stops 字符；遇到 jump 里的开括号先跳到配对处。"""
        pattern, pos = re.compile("[" + re.escape(stops + jump) + "]"), start
        while True:
            match = pattern.search(mask, pos, end)
            if not match:
                return end, ""
            if match.group() in jump:
                pos = pairs.get(match.start(), end) + 1
                continue
            return match.start(), match.group()

    def _members(self, text, mask, pairs, java_file, owner, start, end):
        pos = start
        while pos < end:
            first = re.compile(r"[^\s;]").search(mask, pos, end)
            if not first:
                return
            pos = first.start()
            stop, term = self._next(mask, pairs, pos, end, ";{=", "(")
            annotations, rest = split_annotations(text[pos:stop])
            rest = rest.strip()
            if term == "{":
                close = pairs.get(stop, end)
                declared = _TYPE_DECL_RE.search(rest)
                if "@interface" in rest:
                    name = re.search(r"@interface\s+([A-Za-z_]\w*)", rest)
                    if name:
                        self._register(self._decl("annotation", name.group(1), "", annotations, java_file, owner))
                elif declared and "(" not in rest[: declared.start()]:
                    decl = self._decl(
                        declared.group(1), declared.group(2), rest[declared.end() :], annotations, java_file, owner
                    )
                    self._register(decl)
                    body = stop + 1
                    if decl.kind == "enum":
                        body = self._enum_constants(text, mask, pairs, decl, body, close)
                    self._members(text, mask, pairs, java_file, decl, body, close)
                elif "(" in rest and owner is not None:
                    method = _parse_method(rest, annotations)
                    if method:
                        owner.methods.append(method)
                pos = close + 1
            elif term == "=":
                semicolon, _ = self._next(mask, pairs, stop + 1, end, ";", "({")
                if owner is not None:
                    owner.fields.extend(_fields(rest, annotations, text[stop + 1 : semicolon]))
                pos = semicolon + 1
            else:
                if owner is None:
                    self._file_statement(java_file, rest)
                elif "(" in rest:
                    method = _parse_method(rest, annotations)
                    if method:
                        owner.methods.append(method)
                elif rest:
                    owner.fields.extend(_fields(rest, annotations, None))
                pos = stop + 1

    @staticmethod
    def _file_statement(java_file: JavaFile, rest: str) -> None:
        package = re.match(r"package\s+([\w.]+)$", rest)
        if package:
            java_file.package = package.group(1)
            return
        imported = re.match(r"import\s+(static\s+)?([\w.]+?)(\.\*)?$", rest)
        if not imported:
            return
        static, name, wildcard = imported.groups()
        if static and wildcard:
            java_file.static_wildcards.append(name)
        elif static:
            owner, _, member = name.rpartition(".")
            java_file.static_imports[member] = owner
        elif wildcard:
            java_file.wildcards.append(name)
        else:
            java_file.imports[name.rsplit(".", 1)[-1]] = name

    @staticmethod
    def _decl(kind, name, tail, annotations, java_file, owner) -> TypeDecl:
        prefix = owner.fqn if owner else java_file.package
        decl = TypeDecl(kind, name, f"{prefix}.{name}" if prefix else name, java_file, owner, annotations=annotations)
        tail = tail.strip()
        if tail.startswith("<"):
            close = _match_angle(tail, 0)
            params = [split_annotations(item)[1].split() for item in split_top(tail[1:close])]
            decl.type_params = tuple(item[0] for item in params if item)
            tail = tail[close + 1 :].strip()
        if kind == "record" and tail.startswith("("):
            close = _match_paren(tail, 0)
            decl.fields = [item for item in map(_parse_param, split_top(tail[1:close])) if item]
            tail = tail[close + 1 :]
        sections, depth, last, label = {}, 0, 0, None
        for match in re.finditer(r"[<>]|\b(extends|implements|permits)\b", tail):
            if match.group() in "<>":
                depth += 1 if match.group() == "<" else -1
            elif depth == 0:
                if label:
                    sections[label] = tail[last : match.start()]
                label, last = match.group(), match.end()
        if label:
            sections[label] = tail[last:]
        parents = tuple(parse_type(item) for item in split_top(sections.get("extends", "")))
        interfaces = tuple(parse_type(item) for item in split_top(sections.get("implements", "")))
        decl.extends, decl.implements = (parents, interfaces) if kind != "interface" else ((), parents)
        return decl

    def _enum_constants(self, text, mask, pairs, decl, start, end) -> int:
        pos = start
        while True:
            first = re.compile(r"[^\s,]").search(mask, pos, end)
            if not first:
                return end
            pos = first.start()
            if mask[pos] == ";":
                return pos + 1
            stop, _ = self._next(mask, pairs, pos, end, ",;", "({")
            annotations, rest = split_annotations(text[pos:stop])
            name = re.match(r"\s*([A-Za-z_]\w*)\s*(?:[({]|$)", rest)
            if not name:
                return pos
            decl.constants.append(Member(name.group(1), TypeRef(decl.name), annotations))
            pos = stop

    def lookup(self, fqn: str):
        found = self.by_fqn.get(fqn)
        if not found:
            return None
        return found[0] if len(found) == 1 else Ambiguous(len(found))

    def resolve(self, name: str, decl: TypeDecl):
        """按嵌套类型 → 显式 import → 同包 → 通配 import → 全限定名的顺序解析。"""
        head, _, tail = name.partition(".")
        found, scope = None, decl
        while scope is not None and found is None:
            found = scope if scope.name == head else scope.nested.get(head)
            scope = scope.outer
        java_file = decl.file
        if found is None and head in java_file.imports:
            found = self.lookup(java_file.imports[head])
            if found is None:
                return None
        if found is None:
            found = self.lookup(f"{java_file.package}.{head}" if java_file.package else head)
        if found is None:
            hits = [hit for hit in (self.lookup(f"{package}.{head}") for package in java_file.wildcards) if hit]
            found = hits[0] if len(hits) == 1 else Ambiguous(len(hits)) if hits else None
        if found is None and tail:
            parts = name.split(".")
            for size in range(len(parts), 1, -1):
                found = self.lookup(".".join(parts[:size]))
                if found is not None:
                    tail = ".".join(parts[size:])
                    break
        for part in tail.split(".") if tail else []:
            if not isinstance(found, TypeDecl):
                return found
            found = found.nested.get(part)
        return found

    def declarations(self):
        for fqn in sorted(self.by_fqn):
            yield from self.by_fqn[fqn]


# ---- Java 标准库与 Spring 框架类型（不含任何项目类型） ----
_INT32, _INT64 = {"type": "integer", "format": "int32"}, {"type": "integer", "format": "int64"}
_DATE_TIME = {"type": "string", "format": "date-time"}
_SCALARS = {
    "java.lang.String": {"type": "string"},
    "java.lang.CharSequence": {"type": "string"},
    "java.lang.Character": {"type": "string"},
    "char": {"type": "string"},
    "int": _INT32,
    "short": _INT32,
    "byte": _INT32,
    "java.lang.Integer": _INT32,
    "java.lang.Short": _INT32,
    "java.lang.Byte": _INT32,
    "long": _INT64,
    "java.lang.Long": _INT64,
    "java.math.BigInteger": {"type": "integer"},
    "float": {"type": "number", "format": "float"},
    "java.lang.Float": {"type": "number", "format": "float"},
    "double": {"type": "number", "format": "double"},
    "java.lang.Double": {"type": "number", "format": "double"},
    "java.math.BigDecimal": {"type": "number"},
    "java.lang.Number": {"type": "number"},
    "boolean": {"type": "boolean"},
    "java.lang.Boolean": {"type": "boolean"},
    "java.util.Date": _DATE_TIME,
    "java.sql.Timestamp": _DATE_TIME,
    "java.time.LocalDateTime": _DATE_TIME,
    "java.time.Instant": _DATE_TIME,
    "java.time.OffsetDateTime": _DATE_TIME,
    "java.time.ZonedDateTime": _DATE_TIME,
    "java.time.LocalDate": {"type": "string", "format": "date"},
    "java.sql.Date": {"type": "string", "format": "date"},
    "java.time.LocalTime": {"type": "string", "format": "time"},
    "java.sql.Time": {"type": "string", "format": "time"},
    "java.util.UUID": {"type": "string", "format": "uuid"},
}
_BINARY = {
    "org.springframework.web.multipart.MultipartFile",
    "org.springframework.core.io.Resource",
    "org.springframework.core.io.InputStreamResource",
    "org.springframework.core.io.ByteArrayResource",
    "org.springframework.core.io.FileSystemResource",
    "org.springframework.web.servlet.mvc.method.annotation.StreamingResponseBody",
}
_COLLECTIONS = {
    f"java.util.{name}"
    for name in "List ArrayList LinkedList Set HashSet LinkedHashSet TreeSet SortedSet Collection Queue Deque".split()
} | {"java.lang.Iterable"}
_MAPS = {f"java.util.{name}" for name in "Map HashMap LinkedHashMap TreeMap SortedMap".split()} | {
    "java.util.concurrent.ConcurrentHashMap"
}
_UNWRAP = {
    "java.util.Optional",
    "java.util.concurrent.Callable",
    "java.util.concurrent.CompletableFuture",
    "java.util.concurrent.CompletionStage",
    "java.util.concurrent.Future",
    "org.springframework.http.ResponseEntity",
    "org.springframework.http.HttpEntity",
    "org.springframework.web.context.request.async.DeferredResult",
    "org.springframework.web.context.request.async.WebAsyncTask",
    "reactor.core.publisher.Mono",
}
_VOID = {"void", "java.lang.Void"}
_BUILTIN = set(_SCALARS) | _BINARY | _COLLECTIONS | _MAPS | _UNWRAP | _VOID | {"java.lang.Object"}
_JDK_CONSTANTS = {
    "Integer.MAX_VALUE": 2**31 - 1,
    "Integer.MIN_VALUE": -(2**31),
    "Long.MAX_VALUE": 2**63 - 1,
    "Long.MIN_VALUE": -(2**63),
    "Short.MAX_VALUE": 2**15 - 1,
    "Byte.MAX_VALUE": 127,
    "MediaType.APPLICATION_JSON_VALUE": "application/json",
    "MediaType.APPLICATION_JSON_UTF8_VALUE": "application/json",
    "MediaType.APPLICATION_XML_VALUE": "application/xml",
    "MediaType.APPLICATION_PDF_VALUE": "application/pdf",
    "MediaType.APPLICATION_OCTET_STREAM_VALUE": "application/octet-stream",
    "MediaType.APPLICATION_FORM_URLENCODED_VALUE": "application/x-www-form-urlencoded",
    "MediaType.MULTIPART_FORM_DATA_VALUE": "multipart/form-data",
    "MediaType.TEXT_PLAIN_VALUE": "text/plain",
}
_HTTP_STATUS = {"OK": "200", "CREATED": "201", "ACCEPTED": "202", "NO_CONTENT": "204"}
_MAPPINGS = {
    "GetMapping": "get",
    "PostMapping": "post",
    "PutMapping": "put",
    "DeleteMapping": "delete",
    "PatchMapping": "patch",
}
_HTTP_METHODS = ("get", "post", "put", "delete", "patch", "head", "options")
# 由容器注入、不来自请求的参数类型；只在该名字解析不到源码根内的类型时生效
_INJECTED_TYPES = frozenset(
    "HttpServletRequest HttpServletResponse ServletRequest ServletResponse HttpSession WebRequest NativeWebRequest "
    "Principal Authentication Locale TimeZone ZoneId Model ModelMap RedirectAttributes BindingResult Errors "
    "SessionStatus UriComponentsBuilder InputStream OutputStream Reader Writer HttpMethod ServerHttpRequest "
    "ServerHttpResponse ServerWebExchange".split()
)
_RESPONSE_WRITERS = frozenset("HttpServletResponse ServletResponse OutputStream Writer ServerHttpResponse".split())
_SERVER_SIDE_ANNOTATIONS = frozenset("RequestAttribute SessionAttribute AuthenticationPrincipal Value".split())
_BINDINGS = ("PathVariable", "RequestParam", "RequestHeader", "CookieValue", "RequestBody", "RequestPart")
_CONSTRAINTS = frozenset(
    "NotNull NotBlank NotEmpty Size Length Min Max DecimalMin DecimalMax Range Positive PositiveOrZero Negative "
    "NegativeOrZero Pattern Email Digits".split()
)
_PARAM_NEUTRAL = (
    frozenset(
        "Valid Validated Parameter ApiParam Nullable NonNull Nonnull ParameterObject ModelAttribute Schema Hidden".split()
    )
    | _CONSTRAINTS
)
_DOC_ANNOTATIONS = ("Schema", "ApiModelProperty", "Parameter", "ApiParam")
_SIMPLE_TYPES = ("string", "integer", "number", "boolean")
_INACTIVE = "参数没有 @Valid / @Validated，DTO 上的校验注解不生效，未写入 required 与边界"
_INACTIVE_GROUPED = "参数用 @Validated 指定了校验分组，生效的约束取决于分组，未写入 required 与边界"
_UNKNOWN = object()


class Symbol:
    """没有求出字面值的名字引用（枚举常量、类字面量等）。"""

    def __init__(self, name: str):
        self.name = name

    @property
    def last(self) -> str:
        return self.name.rsplit(".", 1)[-1]


@dataclass(frozen=True)
class Resolved:
    kind: str
    name: str
    key: str
    decl: TypeDecl | None = None
    args: tuple = ()
    schema: dict | None = None
    reason: str = ""


def _unescape(body: str) -> str:
    table = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "0": "\0", "s": " "}

    def replace(match):
        token = match.group(1)
        return chr(int(token[1:], 16)) if len(token) == 5 else table.get(token, token)

    return re.sub(r"\\(u[0-9a-fA-F]{4}|.)", replace, body)


def _number(value):
    """Decimal → JSON 数：整数用 int，其余用 float。"""
    return int(value) if value == value.to_integral_value() else float(value)


def _join_path(*parts: str) -> str:
    return "/" + "/".join(part.strip("/") for part in parts if part and part.strip("/"))


class _Unresolvable(Exception):
    pass


class Builder:
    def __init__(self, index: SourceIndex, path_prefix: str = ""):
        self.index = index
        self.path_prefix = path_prefix
        self.components: dict[str, dict] = {}
        self._component_names: dict[tuple, str] = {}
        self.paths: dict[str, dict] = {}
        self.skipped: list[dict] = []
        self.notes: list[str] = []
        self.missing: Counter = Counter()
        self.controllers = 0
        self._operation_ids: Counter = Counter()
        self._operation_sources: dict[tuple, list] = {}
        self._trace: list | None = None  # 路径求值期间收集「哪个常量没求出来」

    # ---- 常量表达式 ----
    def evaluate(self, expr, decl: TypeDecl, depth: int = 0):
        if expr is None:
            return None
        expr = expr.strip()
        if not expr or depth > 8:
            return _UNKNOWN
        while expr.startswith("(") and _match_paren(expr, 0) == len(expr) - 1:
            expr = expr[1:-1].strip()
        if expr.startswith("{") and expr.endswith("}"):
            return [self.evaluate(item, decl, depth + 1) for item in split_top(expr[1:-1], angles=False)]
        parts = split_top(expr, "+", angles=False)
        if len(parts) > 1:
            values = [self.evaluate(item, decl, depth + 1) for item in parts]
            textual = all(isinstance(item, (str, int)) and not isinstance(item, bool) for item in values)
            if textual and any(isinstance(item, str) for item in values):
                return "".join(str(item) for item in values)
            return _UNKNOWN
        if expr.startswith('"""'):
            return _UNKNOWN
        if re.fullmatch(r'"(?:\\.|[^"\\])*"', expr):
            return _unescape(expr[1:-1])
        if re.fullmatch(r"'(?:\\.|[^'\\])*'", expr):
            return _unescape(expr[1:-1])
        if expr in ("true", "false"):
            return expr == "true"
        integer = re.fullmatch(r"([+-]?)(0[xX][0-9a-fA-F_]+|\d[\d_]*)[lL]?", expr)
        if integer:
            digits = integer.group(2).replace("_", "")
            value = int(digits, 16) if digits[:2].lower() == "0x" else int(digits)
            return -value if integer.group(1) == "-" else value
        if re.fullmatch(r"[+-]?(\d[\d_]*\.\d*|\.\d+|\d[\d_]*)([eE][+-]?\d+)?[fFdD]?", expr):
            return float(expr.rstrip("fFdD").replace("_", ""))
        if re.fullmatch(r"[A-Za-z_][\w.]*", expr):
            if expr.endswith(".class"):
                return Symbol(expr[:-6])
            value = self._constant(expr, decl, depth)
            return Symbol(expr) if value is _UNKNOWN else value
        return _UNKNOWN

    def _supertypes(self, decl: TypeDecl, seen: set | None = None) -> list[TypeDecl]:
        """decl 以及源码根内可见的父类、接口（常量与处理方法沿这条链继承）。"""
        seen = seen if seen is not None else set()
        if decl.fqn in seen or len(seen) > 32:
            return []
        seen.add(decl.fqn)
        chain = [decl]
        for parent in decl.extends + decl.implements:
            target = self.index.resolve(parent.name, decl)
            if isinstance(target, TypeDecl):
                chain.extend(self._supertypes(target, seen))
        return chain

    def _constant(self, name: str, decl: TypeDecl, depth: int):
        qualifier, _, member = name.rpartition(".")
        owners, problem = [], ("detail", f"常量 {name} 没有找到定义")
        if qualifier:
            target = self.index.resolve(qualifier, decl)
            owners = self._supertypes(target) if isinstance(target, TypeDecl) else []
            if isinstance(target, Ambiguous):
                problem = ("detail", f"{qualifier} 在源码根内有 {target.count} 处同名定义")
            elif target is None:
                problem = ("missing", qualifier.rsplit(".", 1)[-1])
        else:
            scope = decl
            while scope is not None:
                owners.extend(self._supertypes(scope))
                scope = scope.outer
            imported = [decl.file.static_imports[member]] if member in decl.file.static_imports else []
            for fqn in imported + decl.file.static_wildcards:
                target = self.index.lookup(fqn)
                if isinstance(target, TypeDecl):
                    owners.append(target)
                elif fqn in imported:
                    problem = ("missing", fqn.rsplit(".", 1)[-1])
        for owner in owners:
            for item in owner.fields:
                constant = owner.kind == "interface" or {"static", "final"} <= item.modifiers
                if item.name == member and constant and item.init is not None:
                    return self.evaluate(item.init, owner, depth + 1)
        known = _JDK_CONSTANTS.get(".".join(name.split(".")[-2:]), _UNKNOWN) if qualifier else _UNKNOWN
        if known is _UNKNOWN and self._trace is not None:
            self._trace.append(problem)
        return known

    def _text(self, annotation: Annotation | None, decl: TypeDecl, *keys: str) -> str | None:
        for key in keys if annotation else ():
            value = self.evaluate(annotation.args.get(key), decl)
            if isinstance(value, str) and value.strip():
                return value
        return None

    # ---- 类型解析 ----
    def _unresolved(self, reason: str, name: str = "Unknown") -> Resolved:
        return Resolved("unresolved", name, "?" + reason, reason=reason)

    def _builtin_fqn(self, name: str, java_file: JavaFile) -> str | None:
        if name in _BUILTIN:
            return name
        if "." in name:
            return None
        if name in java_file.imports:
            return java_file.imports[name]
        if f"java.lang.{name}" in _BUILTIN:
            return f"java.lang.{name}"
        return next((f"{pkg}.{name}" for pkg in java_file.wildcards if f"{pkg}.{name}" in _BUILTIN), None)

    def resolve_type(self, ref: TypeRef, decl: TypeDecl, bindings: dict) -> Resolved:
        if ref.dims:
            if ref.name == "byte" and ref.dims == 1:
                return Resolved("scalar", "Bytes", "byte[]", schema={"type": "string", "format": "byte"})
            inner = self.resolve_type(TypeRef(ref.name, ref.args, ref.dims - 1), decl, bindings)
            return Resolved("collection", f"List_{inner.name}", f"[{inner.key}]", args=(inner,))
        name = ref.name
        if name == "?":
            return self._unresolved("通配符类型没有上界")
        if name in bindings:
            return bindings[name]
        scope = decl
        while scope is not None:
            if name in scope.type_params:
                return self._unresolved(f"泛型参数 {name} 未绑定")
            scope = scope.outer
        target = self.index.resolve(name, decl)
        if isinstance(target, Ambiguous):
            return self._unresolved(f"类型 {name} 在源码根内有 {target.count} 处同名定义")
        args = tuple(self.resolve_type(item, decl, bindings) for item in ref.args)
        if target is not None:
            if len(args) != len(target.type_params):
                args = tuple(self._unresolved(f"{name} 未给出泛型实参") for _ in target.type_params)
            label = "_".join([target.name] + [item.name for item in args])
            return Resolved("decl", label, f"{target.fqn}<{','.join(item.key for item in args)}>", target, args)
        fqn = self._builtin_fqn(name, decl.file)
        simple = name.rsplit(".", 1)[-1]
        if fqn in _SCALARS:
            return Resolved("scalar", simple, fqn, schema=_SCALARS[fqn])
        if fqn in _BINARY:
            return Resolved("binary", simple, fqn)
        if fqn in _VOID:
            return Resolved("void", "Void", "void")
        if fqn == "java.lang.Object":
            return Resolved("any", "Object", fqn)
        for kind, table in (("collection", _COLLECTIONS), ("map", _MAPS), ("unwrap", _UNWRAP)):
            if fqn in table:
                arg_key = ",".join(item.key for item in args)
                label = "_".join([simple] + [item.name for item in args])
                return Resolved(kind, label, f"{fqn}<{arg_key}>", args=args)
        self.missing[simple] += 1
        return self._unresolved(f"类型 {name} 不在源码根内", simple)

    # ---- schema ----
    def schema_of(self, resolved: Resolved, validated: bool = False) -> dict:
        kind = resolved.kind
        if kind == "scalar":
            return dict(resolved.schema)
        if kind == "binary":
            return {"type": "string", "format": "binary"}
        if kind in ("any", "void"):
            return {}
        if kind == "unresolved":
            return unresolved(resolved.reason)
        if kind == "collection":
            items = self.schema_of(resolved.args[0], validated) if resolved.args else unresolved("集合元素类型未声明")
            return {"type": "array", "items": items}
        if kind == "map":
            if len(resolved.args) != 2:
                return {"type": "object"}
            return {"type": "object", "additionalProperties": self.schema_of(resolved.args[1], validated)}
        if kind == "unwrap":
            return (
                self.schema_of(resolved.args[0], validated) if resolved.args else unresolved("包装类型未给出泛型实参")
            )
        decl = resolved.decl
        if decl.kind == "enum":
            return self._enum_schema(decl)
        if decl.kind not in ("class", "record"):
            return unresolved(f"{decl.name} 是接口或注解类型，字段取决于实现类")
        validated = validated and self._has_constraints(decl, set())
        return {"$ref": "#/components/schemas/" + self._component(resolved, validated)}

    @staticmethod
    def _enum_schema(decl: TypeDecl) -> dict:
        members = decl.fields + decl.methods + decl.constants
        custom = [
            item.name
            for owner in [decl] + members
            for item in owner.annotations
            if item.name in ("JsonValue", "JsonCreator", "JsonProperty", "JsonFormat", "JsonSerialize")
        ]
        if custom:
            return unresolved(f"枚举 {decl.name} 用 @{custom[0]} 定制了线上取值，需按实际接口确认")
        if not decl.constants:
            return unresolved(f"枚举 {decl.name} 没有解析到常量")
        return {"type": "string", "enum": [item.name for item in decl.constants]}

    def _has_constraints(self, decl: TypeDecl, seen: set) -> bool:
        if decl.fqn in seen:
            return False
        seen.add(decl.fqn)
        if any(
            item.name in _CONSTRAINTS or item.name == "Valid" for member in decl.fields for item in member.annotations
        ):
            return True
        for parent in decl.extends:
            target = self.index.resolve(parent.name, decl)
            if isinstance(target, TypeDecl) and self._has_constraints(target, seen):
                return True
        return False

    def _component(self, resolved: Resolved, validated: bool) -> str:
        key = (resolved.key, validated)
        if key in self._component_names:
            return self._component_names[key]
        base = re.sub(r"[^A-Za-z0-9_.\-]", "_", resolved.name) + (".validated" if validated else "")
        name, serial = base, 2
        while name in self.components:
            name, serial = f"{base}_{serial}", serial + 1
        self._component_names[key] = name
        self.components[name] = {}
        try:
            properties, required, partial = self.collect(resolved.decl, resolved.args, validated)
        except _Unresolvable as exc:
            self.components[name] = unresolved(str(exc))
            return name
        schema = {"type": "object", "properties": properties}
        if required:
            schema["required"] = required
        described = resolved.decl.annotation("Schema", "ApiModel")
        description = self._text(described, resolved.decl, "description", "value")
        if description:
            schema["description"] = description
        if partial:
            schema[PARTIAL] = "；".join(dict.fromkeys(partial))
        self.components[name] = schema
        return name

    def collect(self, decl: TypeDecl, args: tuple, validated: bool, *, json_names: bool = True, seen=frozenset()):
        """展开一个类的属性（含源码根内的父类）→ (properties, required, 不完整说明)。"""
        if json_names and decl.annotation("JsonNaming"):
            raise _Unresolvable(f"{decl.name} 用 @JsonNaming 改写属性名，需按实际接口确认")
        bindings = dict(zip(decl.type_params, args))
        properties, required, partial = {}, [], []
        for parent in decl.extends:
            target = self.resolve_type(parent, decl, bindings)
            inherited = target.kind == "decl" and target.decl.kind in ("class", "record")
            if inherited and target.decl.fqn not in seen:
                parent_props, parent_required, parent_partial = self.collect(
                    target.decl, target.args, validated, json_names=json_names, seen=seen | {decl.fqn}
                )
                properties.update(parent_props)
                required.extend(parent_required)
                partial.extend(parent_partial)
            elif target.kind != "any":
                partial.append(f"父类 {parent.name} 不在源码根内，继承的字段缺失")
        ignored = set()
        ignore_list = decl.annotation("JsonIgnoreProperties") if json_names else None
        if ignore_list:
            value = self.evaluate(ignore_list.args.get("value"), decl)
            ignored = {item for item in (value if isinstance(value, list) else [value]) if isinstance(item, str)}
        for member in decl.fields:
            if "static" in member.modifiers:
                continue
            name, renamed = member.name, None
            if json_names:
                if member.annotation("JsonIgnore"):
                    continue
                if "transient" in member.modifiers:
                    partial.append(f"transient 字段 {name} 是否序列化取决于 Jackson 配置，未列入")
                    continue
                renamed = member.annotation("JsonProperty")
                if renamed and ("value" in renamed.args):
                    value = self.evaluate(renamed.args["value"], decl)
                    if not isinstance(value, str) or not value:
                        partial.append(f"字段 {name} 的 @JsonProperty 名称无法求值，未列入")
                        continue
                    name = value
                if name in ignored:
                    continue
            target = self.resolve_type(member.type, decl, bindings)
            schema = self.schema_of(target, validated and bool(member.annotation("Valid")))
            schema, is_required = self.decorate(schema, member.annotations, decl, validated)
            if json_names and renamed is None and member.type == TypeRef("boolean") and re.match(r"is[A-Z]", name):
                schema["x-platform-name-note"] = "boolean isXxx 字段的 JSON 名取决于 getter 的生成方式"
            properties[name] = schema
            required = [item for item in required if item != name] + ([name] if is_required else [])
        return properties, required, partial

    def decorate(self, schema: dict, annotations: list, decl: TypeDecl, validated: bool):
        """把文档注解与（生效时的）校验注解写进 schema → (schema, 是否必填)。"""
        if UNRESOLVED in schema:
            return schema, False
        schema = dict(schema)
        kind = schema.get("type") or ("object" if "$ref" in schema else None)
        required, declared_optional = None, False
        for item in annotations:
            if item.name not in _DOC_ANNOTATIONS:
                continue
            description = self._text(item, decl, "description", "value", "title")
            if description:
                schema["description"] = description
            example = self.evaluate(item.args.get("example"), decl)
            if isinstance(example, (str, int, float, bool)) and example != "":
                schema["example"] = example
            mode = self.evaluate(item.args.get("requiredMode"), decl)
            flag = self.evaluate(item.args.get("required"), decl)
            if isinstance(mode, Symbol) and mode.last in ("REQUIRED", "NOT_REQUIRED"):
                required = mode.last == "REQUIRED"
                declared_optional = not required
            elif flag is True and required is None:
                required = True
            allowed = self.evaluate(item.args.get("allowableValues"), decl)
            if isinstance(allowed, str) and not allowed.startswith("range"):
                allowed = [part.strip() for part in allowed.split(",") if part.strip()]
            if (
                isinstance(allowed, list)
                and allowed
                and all(isinstance(v, str) for v in allowed)
                and kind in _SIMPLE_TYPES
            ):
                if kind == "integer" and all(re.fullmatch(r"-?\d+", value) for value in allowed):
                    allowed = [int(value) for value in allowed]
                schema["enum"] = allowed
        access = next((item for item in annotations if item.name == "JsonProperty" and "access" in item.args), None)
        mode = self.evaluate(access.args["access"], decl) if access else None
        if isinstance(mode, Symbol) and mode.last in ("READ_ONLY", "WRITE_ONLY"):
            schema["readOnly" if mode.last == "READ_ONLY" else "writeOnly"] = True
        serializer = next((item for item in annotations if item.name == "JsonSerialize" and "using" in item.args), None)
        if serializer:
            using = self.evaluate(serializer.args["using"], decl)
            schema["x-platform-serializer"] = using.last if isinstance(using, Symbol) else "custom"
        if validated:
            constrained, unapplied = self._constraints(schema, annotations, decl, kind)
            if unapplied:
                schema["x-platform-unapplied-constraints"] = unapplied
            if constrained:
                # 生效的校验注解会在运行时拒绝缺失值：以它为准，文档声明相反时标出矛盾
                if declared_optional:
                    names = [
                        item.name
                        for item in annotations
                        if item.name in ("NotNull", "NotBlank", "NotEmpty") and "groups" not in item.args
                    ]
                    schema[CONFLICT] = (
                        f"@{' / @'.join(names)} 在校验生效时要求必填，但文档注解声明 requiredMode = NOT_REQUIRED；"
                        "按运行时校验记为必填"
                    )
                required = True
        return schema, bool(required)

    def _constraints(self, schema: dict, annotations: list, decl: TypeDecl, kind) -> tuple[bool, list]:
        required, unapplied = False, []
        length = {"string": ("minLength", "maxLength"), "array": ("minItems", "maxItems")}.get(kind)
        if kind == "object" and "$ref" not in schema:
            length = ("minProperties", "maxProperties")
        numeric = kind in ("integer", "number")

        def number(item, key):
            value = self.evaluate(item.args.get(key), decl)
            if isinstance(value, str):
                try:
                    value = _number(Decimal(value))
                except InvalidOperation:
                    return None
            return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None

        def bound(key, value, keep):
            schema[key] = keep(schema[key], value) if key in schema else value

        for item in annotations:
            name = item.name
            if name not in _CONSTRAINTS:
                continue
            if "groups" in item.args:
                unapplied.append(f"{name}（限定校验分组，是否生效取决于调用方）")
                continue
            applied = True
            if name == "NotNull":
                required = True
            elif name in ("NotBlank", "NotEmpty"):
                required = True
                if length:
                    bound(length[0], 1, max)
            elif name in ("Size", "Length"):
                low, high = number(item, "min"), number(item, "max")
                applied = bool(length) and not (low is None and high is None)
                if applied and low is not None:
                    bound(length[0], int(low), max)
                if applied and high is not None:
                    bound(length[1], int(high), min)
            elif name in ("Min", "Max", "DecimalMin", "DecimalMax"):
                value = number(item, "value")
                applied = numeric and value is not None
                if applied:
                    lower = name in ("Min", "DecimalMin")
                    bound("minimum" if lower else "maximum", value, max if lower else min)
                    if self.evaluate(item.args.get("inclusive"), decl) is False:
                        schema["exclusiveMinimum" if lower else "exclusiveMaximum"] = True
            elif name == "Range":
                low, high = number(item, "min"), number(item, "max")
                applied = numeric and not (low is None and high is None)
                if applied and low is not None:
                    bound("minimum", low, max)
                if applied and high is not None:
                    bound("maximum", high, min)
            elif name in ("Positive", "PositiveOrZero", "Negative", "NegativeOrZero"):
                applied = numeric
                if applied:
                    lower = name.startswith("Positive")
                    bound("minimum" if lower else "maximum", 0, max if lower else min)
                    if not name.endswith("OrZero"):
                        schema["exclusiveMinimum" if lower else "exclusiveMaximum"] = True
            elif name == "Pattern":
                pattern = self.evaluate(item.args.get("regexp"), decl)
                applied = kind == "string" and isinstance(pattern, str)
                if applied:
                    schema["pattern"] = pattern
            elif name == "Email":
                applied = kind == "string"
                if applied:
                    schema["format"] = "email"
            elif name == "Digits":
                integer, fraction = number(item, "integer"), number(item, "fraction")
                applied = isinstance(integer, int) and isinstance(fraction, int) and (numeric or kind == "string")
                if applied and numeric:
                    step = Decimal(1).scaleb(-fraction)
                    limit = Decimal(10) ** integer - step
                    bound("maximum", _number(limit), min)
                    bound("minimum", _number(-limit), max)
                    if fraction and kind == "number":
                        schema["multipleOf"] = _number(step)
                elif applied:
                    decimals = rf"(\.\d{{1,{fraction}}})?" if fraction else ""
                    schema.setdefault("pattern", rf"^-?\d{{1,{integer}}}{decimals}$")
            if not applied:
                unapplied.append(f"{name}（参数无法求值或不适用于该类型）")
        return required, unapplied

    # ---- 控制器与操作 ----
    def _meta(self, decl: TypeDecl, wanted: str, depth: int = 0) -> Annotation | None:
        """decl 上直接或经由源码根内的组合注解带有 wanted 时，返回最外层那个注解。"""
        for item in decl.annotations:
            if item.name == wanted:
                return item
            target = self.index.resolve(item.name, decl) if depth < 3 else None
            if isinstance(target, TypeDecl) and target.kind == "annotation" and self._meta(target, wanted, depth + 1):
                return item
        return None

    def _mapping_paths(self, annotation: Annotation | None, decl: TypeDecl) -> tuple[list[str] | None, list]:
        """→ (路径列表, [])；不是可求值的字符串常量时 → (None, 没求出来的常量)。"""
        if annotation is None:
            return [""], []
        expr = annotation.args.get("value", annotation.args.get("path"))
        if expr is None:
            return [""], []
        self._trace = []
        try:
            value = self.evaluate(expr, decl)
        finally:
            problems, self._trace = list(dict.fromkeys(self._trace)), None
        values = value if isinstance(value, list) else [value]
        if values and all(isinstance(item, str) for item in values):
            return values, []
        return None, problems

    def _path_reason(self, reason: str, problems: list) -> str:
        """原因里写明缺的常量类，并把它计入「不在源码根内的类型」（路径与文档文本共用）。"""
        details = []
        for kind, value in problems:
            if kind == "missing":
                self.missing[value] += 1
                details.append(f"常量类 {value} 不在源码根内")
            else:
                details.append(value)
        return reason + ("：" + "；".join(details) if details else "")

    def _http_methods(self, method: Method, decl: TypeDecl):
        """→ (mapping 注解, HTTP 方法列表 或 跳过原因)；不是处理方法时返回 (None, None)。"""
        for item in method.annotations:
            if item.name in _MAPPINGS:
                return item, [_MAPPINGS[item.name]]
            if item.name == "RequestMapping":
                value = self.evaluate(item.args.get("method"), decl)
                names = [
                    v.last.lower() for v in (value if isinstance(value, list) else [value]) if isinstance(v, Symbol)
                ]
                if not names or any(name not in _HTTP_METHODS for name in names):
                    return item, "@RequestMapping 没有声明可解析的 HTTP method"
                return item, names
        return None, None

    def build(self) -> None:
        for decl in self.index.declarations():
            if not decl.file.scan or decl.kind != "class":
                continue
            if any(parent.name == "ResponseBodyAdvice" for parent in decl.implements):
                self.notes.append(
                    f"{decl.name} 实现了 ResponseBodyAdvice：响应可能被统一包装，成功响应 schema 需按实际返回确认"
                )
            rest, controller = self._meta(decl, "RestController"), self._meta(decl, "Controller")
            if not rest and not controller:
                if any(self._http_methods(item, decl)[0] for item in decl.methods):
                    self._note_unscanned(decl)
                continue
            self.controllers += 1
            self._controller(decl, body_by_default=bool(rest or decl.annotation("ResponseBody")))

    def _note_unscanned(self, decl: TypeDecl) -> None:
        inherited = any(
            isinstance(self.index.resolve(parent.name, other), TypeDecl)
            and self.index.resolve(parent.name, other) is decl
            for other in self.index.declarations()
            for parent in other.extends
        )
        if not inherited:
            self.notes.append(f"{decl.name} 带映射注解但不是控制器，也没有控制器继承它，未生成接口")

    def _controller(self, decl: TypeDecl, *, body_by_default: bool) -> None:
        marker = self._meta(decl, "RestController") or self._meta(decl, "Controller")
        class_mapping = decl.annotation("RequestMapping")
        class_paths, class_problems = self._mapping_paths(class_mapping, decl)
        class_reason = "类级路径不是可求值的字符串常量"
        composed = marker.name not in ("RestController", "Controller")
        if composed and class_mapping is None and (marker.args or self._meta(decl, "RequestMapping")):
            class_paths, class_reason = None, f"类级路径由组合注解 @{marker.name} 决定，未解析"
        for owner, bindings, method in self._handlers(decl):
            mapping, methods = self._http_methods(method, owner)
            if mapping is None:
                continue
            handler = f"{decl.name}#{method.name}"
            if not body_by_default and not method.annotation("ResponseBody") and method.ret.name != "ResponseEntity":
                continue  # 返回视图的处理方法不是接口
            paths, problems = self._mapping_paths(mapping, owner)
            reason = None
            if isinstance(methods, str):
                reason = methods
            elif class_paths is None:
                reason = self._path_reason(class_reason, class_problems)
            elif paths is None:
                reason = self._path_reason("方法路径不是可求值的字符串常量", problems)
            if reason:
                self.skipped.append({"handler": handler, "reason": reason})
                continue
            for class_path in class_paths:
                for path in paths:
                    full = re.sub(
                        r"\{\s*(\w+)\s*:(?:[^{}]|\{[^{}]*\})*\}",
                        r"{\1}",
                        _join_path(self.path_prefix, class_path, path),
                    )
                    if re.search(r"[*?$]", full):
                        self.skipped.append({"handler": handler, "reason": f"路径 {full} 含通配符或占位符"})
                        continue
                    for http in methods:
                        sources = self._operation_sources.setdefault((full, http), [])
                        if (decl.fqn, id(method)) in sources:
                            continue  # 同一个处理方法经等价的路径写法得到同一条接口
                        sources.append((decl.fqn, id(method)))
                        if len(sources) == 1:
                            operation = self._operation(decl, owner, bindings, method, mapping, full)
                            self.paths.setdefault(full, {})[http] = operation
                        else:
                            self.paths[full][http] = self._conflict(self.paths[full][http], http, full, handler)

    @staticmethod
    def _conflict(existing: dict, http: str, path: str, handler: str) -> dict:
        """多个处理方法声明同一 method + path：不挑其中一个，整条接口记为未解析。"""
        handlers = existing.get(CONFLICTING_HANDLERS, [existing["x-platform-handler"]]) + [handler]
        reason = f"{http.upper()} {path} 由 {'、'.join(handlers)} 同时声明，无法静态确定生效的处理方法"
        return {
            "operationId": existing["operationId"],
            "tags": existing["tags"],
            "parameters": [],
            "responses": {"200": {"description": "处理方法冲突", **unresolved(reason)}},
            UNRESOLVED_INPUTS: [reason],
            CONFLICTING_HANDLERS: handlers,
            "x-platform-handler": handlers[0],
        }

    def _interfaces(self, decl: TypeDecl, bindings: dict, depth: int = 0):
        """decl 直接或间接实现的源码根内接口，连同继承时的泛型实参。"""
        for ref in (decl.extends + decl.implements) if depth < 6 else ():
            target = self.index.resolve(ref.name, decl)
            if not isinstance(target, TypeDecl):
                continue
            args = tuple(self.resolve_type(item, decl, bindings) for item in ref.args)
            inherited = dict(zip(target.type_params, args)) if len(args) == len(target.type_params) else {}
            if target.kind == "interface":
                yield target, inherited
            yield from self._interfaces(target, inherited, depth + 1)

    def _handlers(self, decl: TypeDecl):
        """控制器的处理方法：映射注解写在所实现接口的方法上时，取接口上的声明。"""
        interfaces = list(self._interfaces(decl, {}))
        for owner, bindings, method in self._class_methods(decl):
            if self._http_methods(method, owner)[0] is None:
                for interface, inherited in interfaces:
                    declared = next(
                        (
                            item
                            for item in interface.methods
                            if item.name == method.name
                            and len(item.params) == len(method.params)
                            and self._http_methods(item, interface)[0]
                        ),
                        None,
                    )
                    if declared:
                        owner, bindings, method = interface, inherited, declared
                        break
            yield owner, bindings, method

    def _class_methods(self, decl: TypeDecl):
        """控制器自身与源码根内父类的方法；父类方法按继承时的泛型实参解析。"""
        seen, owner, bindings, depth = set(), decl, {}, 0
        while owner is not None and depth < 8:
            for method in owner.methods:
                signature = (method.name, len(method.params))
                if signature not in seen:
                    seen.add(signature)
                    yield owner, bindings, method
            parent = owner.extends[0] if owner.extends else None
            if parent is None:
                return
            target = self.resolve_type(parent, owner, bindings)
            if target.kind != "decl":
                if target.kind == "unresolved":
                    self.notes.append(
                        f"控制器 {decl.name} 的父类 {parent.name} 不在源码根内；其中若声明了处理方法，未包含"
                    )
                return
            owner, bindings, depth = target.decl, dict(zip(target.decl.type_params, target.args)), depth + 1

    def _operation(self, decl, owner, class_bindings, method, mapping, path) -> dict:
        bindings = dict(class_bindings)
        for name in method.type_params:
            bindings[name] = self._unresolved(f"泛型参数 {name} 未绑定")
        class_validated = bool(decl.annotation("Validated"))
        parameters, notes, multipart, multipart_required = [], [], {}, []
        body, writes_response = None, False
        template = set(re.findall(r"\{(\w+)\}", path))

        def simple(schema: dict) -> bool:
            if UNRESOLVED in schema or schema.get("type") in _SIMPLE_TYPES:
                return True
            return schema.get("type") == "array" and simple(schema.get("items") or {"type": None})

        def add(location, name, schema, required):
            entry = {"name": name, "in": location, "required": bool(required), "schema": schema}
            if isinstance(schema.get("description"), str):
                entry["description"] = schema.pop("description")
            if (location, name) not in {(item["in"], item["name"]) for item in parameters}:
                parameters.append(entry)

        for param in method.params:
            names = {item.name for item in param.annotations}
            binding = next((item for item in _BINDINGS if item in names), None)
            if names & _SERVER_SIDE_ANNOTATIONS:
                continue
            target = self.resolve_type(param.type, owner, bindings)
            simple_name = param.type.name.rsplit(".", 1)[-1]
            if binding is None and target.kind != "decl" and simple_name in _INJECTED_TYPES:
                writes_response = writes_response or simple_name in _RESPONSE_WRITERS
                if target.kind == "unresolved":
                    self.missing[simple_name] -= 1
                continue
            custom = sorted(names - _PARAM_NEUTRAL - set(_BINDINGS))
            if binding is None and custom:
                notes.append(f"参数 {param.name} 带 @{custom[0]}，绑定方式由自定义解析器决定")
                continue
            annotation = param.annotation(binding) if binding else None
            wire_name = self._text(annotation, owner, "value", "name") or param.name
            grouped = bool(param.annotation("Validated") and param.annotation("Validated").args)
            validated = bool(names & {"Valid", "Validated"}) and not grouped
            optional = param.type.name.rsplit(".", 1)[-1] == "Optional" or "Nullable" in names
            if target.kind == "binary" or (
                target.kind == "collection" and target.args and target.args[0].kind == "binary"
            ):
                multipart[wire_name] = self.schema_of(target)
                if binding and self.evaluate(annotation.args.get("required"), owner) is not False and not optional:
                    multipart_required.append(wire_name)
                continue
            if binding == "RequestBody":
                constrained = self._resolved_has_constraints(target)
                body = {
                    "required": self.evaluate(annotation.args.get("required"), owner) is not False,
                    # 字符串请求体由字符串转换器按原文读取，不是 JSON 文档
                    "content": {
                        ("text/plain" if target.key == "java.lang.String" else "application/json"): {
                            "schema": self.schema_of(target, validated)
                        }
                    },
                }
                if constrained and not validated:
                    body["x-platform-validation"] = _INACTIVE_GROUPED if grouped else _INACTIVE
                continue
            if binding == "RequestPart":
                multipart[wire_name] = self.schema_of(target, validated)
                continue
            if binding:
                if target.kind == "map":
                    notes.append(f"参数 {param.name} 用 Map 接收全部 {binding} 值，参数名未知")
                    continue
                schema, constrained = self.decorate(self.schema_of(target), param.annotations, owner, class_validated)
                location = {"PathVariable": "path", "RequestHeader": "header", "CookieValue": "cookie"}.get(
                    binding, "query"
                )
                if location == "path":
                    if wire_name in template:
                        add("path", wire_name, schema, True)
                    continue
                default = self.evaluate(annotation.args.get("defaultValue"), owner)
                declared = self.evaluate(annotation.args.get("required"), owner)
                if isinstance(default, str):
                    schema["default"] = self._coerce(default, schema.get("type"))
                add(
                    location,
                    wire_name,
                    schema,
                    constrained or not (declared is False or isinstance(default, str) or optional),
                )
                continue
            # 无绑定注解：简单类型按 query 参数，对象类型逐字段展开为 query 参数
            if target.kind == "decl" and target.decl.kind in ("class", "record"):
                active = validated and self._has_constraints(target.decl, set())
                if self._has_constraints(target.decl, set()) and not validated:
                    notes.append(f"参数 {param.name}：{_INACTIVE_GROUPED if grouped else _INACTIVE}")
                try:
                    properties, required, partial = self.collect(target.decl, target.args, active, json_names=False)
                except _Unresolvable as exc:
                    notes.append(f"参数 {param.name}：{exc}")
                    continue
                notes.extend(f"参数 {param.name}：{item}" for item in dict.fromkeys(partial))
                for name, schema in properties.items():
                    if simple(schema):
                        add("query", name, schema, name in required)
                    else:
                        notes.append(f"参数 {param.name}.{name} 是嵌套对象或映射，绑定名未展开")
                continue
            schema, constrained = self.decorate(self.schema_of(target), param.annotations, owner, class_validated)
            if target.kind == "unresolved":
                notes.append(f"参数 {param.name}：{target.reason}，无法判断是简单参数还是对象参数")
            elif simple(schema):
                add("query", param.name, schema, constrained)
            else:
                notes.append(f"参数 {param.name}（{param.type.name}）没有绑定注解且不是简单类型，绑定方式未知")

        notes.extend(
            f"路径变量 {name} 没有对应的 @PathVariable 参数"
            for name in sorted(template)
            if ("path", name) not in {(p["in"], p["name"]) for p in parameters}
        )
        operation = {"operationId": self._operation_id(method.name), "tags": [self._tag(decl)]}
        handler = f"{decl.name}#{method.name}"
        for field_name, sources in (
            ("summary", (("Operation", "summary"), ("ApiOperation", "value"))),
            ("description", (("Operation", "description"), ("ApiOperation", "notes"))),
        ):
            for name, key in sources:
                text = self._documented(method.annotation(name), key, owner, handler)
                if text:
                    operation[field_name] = text
                    break
        if method.annotation("Deprecated"):
            operation["deprecated"] = True
        operation["parameters"] = parameters
        if multipart:
            schema = {"type": "object", "properties": multipart}
            if multipart_required:
                schema["required"] = multipart_required
            if body:
                notes.append("同时声明了 JSON body 与文件上传字段，请求体按 multipart 记录")
            body = {"required": True, "content": {"multipart/form-data": {"schema": schema}}}
        if body:
            consumes = self._media(mapping, owner, "consumes")
            if consumes and not multipart:
                body["content"] = {consumes: next(iter(body["content"].values()))}
            operation["requestBody"] = body
        status, response = self._response(owner, bindings, method, mapping, writes_response)
        operation["responses"] = {status: response}
        if notes:
            operation[UNRESOLVED_INPUTS] = list(dict.fromkeys(notes))
        operation["x-platform-handler"] = f"{decl.name}#{method.name}"
        return operation

    def _documented(self, annotation: Annotation | None, key: str, decl: TypeDecl, handler: str) -> str | None:
        """文档注解的一个字符串属性；没写或为空返回 None，写了但求不出值时不写入并记进报告。"""
        expr = annotation.args.get(key) if annotation else None
        if expr is None:
            return None
        self._trace = []
        try:
            value = self.evaluate(expr, decl)
        finally:
            problems, self._trace = list(dict.fromkeys(self._trace)), None
        if isinstance(value, str):
            return value if value.strip() else None
        reason = f"{handler} 的 @{annotation.name}.{key} 不是可求值的字符串常量，未写入"
        self.notes.append(self._path_reason(reason, problems))
        return None

    def _resolved_has_constraints(self, resolved: Resolved) -> bool:
        if resolved.kind == "decl":
            return self._has_constraints(resolved.decl, set())
        return any(self._resolved_has_constraints(item) for item in resolved.args)

    @staticmethod
    def _coerce(value: str, kind):
        if kind == "integer" and re.fullmatch(r"-?\d+", value):
            return int(value)
        if kind == "boolean" and value in ("true", "false"):
            return value == "true"
        return value

    def _media(self, mapping: Annotation, decl: TypeDecl, key: str) -> str | None:
        value = self.evaluate(mapping.args.get(key), decl)
        value = value[0] if isinstance(value, list) and len(value) == 1 else value
        return value.split(";", 1)[0].strip() if isinstance(value, str) and "/" in value else None

    def _response(self, owner, bindings, method, mapping, writes_response) -> tuple[str, dict]:
        status = "200"
        declared = method.annotation("ResponseStatus")
        if declared:
            value = self.evaluate(declared.args.get("value", declared.args.get("code")), owner)
            status = _HTTP_STATUS.get(value.last, status) if isinstance(value, Symbol) else status
        target = self.resolve_type(method.ret, owner, bindings)
        core = target
        while core.kind == "unwrap" and core.args:
            core = core.args[0]
        if writes_response and core.kind == "void":
            return status, {
                "description": "响应由处理方法直接写出",
                **unresolved("处理方法直接写 HttpServletResponse，响应体需按实际接口确认"),
            }
        if core.kind == "void":
            return status, {"description": "无响应体"}
        if core.kind == "binary" or core.key == "byte[]":
            media = self._media(mapping, owner, "produces") or "application/octet-stream"
            return status, {
                "description": "文件",
                "content": {media: {"schema": {"type": "string", "format": "binary"}}},
            }
        if core.key == "java.lang.String":
            return status, {
                "description": "字符串",
                **unresolved("返回 String：媒体类型与是否被包装取决于消息转换器，需按实际接口确认"),
            }
        media = self._media(mapping, owner, "produces") or "application/json"
        return status, {"description": "成功", "content": {media: {"schema": self.schema_of(target)}}}

    def _operation_id(self, name: str) -> str:
        self._operation_ids[name] += 1
        return name if self._operation_ids[name] == 1 else f"{name}_{self._operation_ids[name]}"

    def _tag(self, decl: TypeDecl) -> str:
        tag = decl.annotation("Tag", "Api")
        value = self.evaluate(tag.args.get("name", tag.args.get("tags", tag.args.get("value"))), decl) if tag else None
        value = value[0] if isinstance(value, list) and value else value
        return value if isinstance(value, str) and value else decl.name

    def document(self) -> dict:
        operations = sum(len(item) for item in self.paths.values())
        unresolved_types = [{"name": name, "count": count} for name, count in self.missing.most_common() if count > 0]
        conflicts = [
            {"operation": f"{method.upper()} {path}", "handlers": spec[CONFLICTING_HANDLERS]}
            for path in sorted(self.paths)
            for method, spec in self.paths[path].items()
            if CONFLICTING_HANDLERS in spec
        ]

        def count_conflicts(node) -> int:
            if isinstance(node, dict):
                return (CONFLICT in node) + sum(count_conflicts(child) for child in node.values())
            return sum(count_conflicts(child) for child in node) if isinstance(node, list) else 0

        return {
            "openapi": "3.0.3",
            "info": {"title": "static-source snapshot", "version": "0"},
            CONTRACT_SOURCE: {
                "origin": ORIGIN,
                "confidence": "low",
                "generator": "scripts/oas_from_source.py",
                "pathPrefix": self.path_prefix,
                "limits": LIMITS,
            },
            SOURCE_REPORT: {
                "sourceFiles": self.index.file_count,
                "controllers": self.controllers,
                "operations": operations,
                "skippedHandlers": self.skipped,
                "conflictingOperations": conflicts,
                "requiredConflicts": count_conflicts([self.paths, self.components]),
                "unresolvedTypes": unresolved_types,
                "nonUtf8Files": self.index.decoded_files,
                "skippedFiles": self.index.skipped_files,
                "notes": list(dict.fromkeys(self.notes)),
            },
            "paths": {path: self.paths[path] for path in sorted(self.paths)},
            "components": {"schemas": {name: self.components[name] for name in sorted(self.components)}},
        }


_SKIP_DIRS = frozenset({".git", ".idea", ".gradle", ".mvn", "target", "build", "out", "node_modules"})
_SYMLINK = "符号链接，未读取（目标可能在源码根之外）"


def java_files(root: Path, skipped: list | None = None):
    """根目录下的生产源码；跳过构建产物与 src/test，不跟随符号链接（文件和目录都不读）。"""
    skipped = skipped if skipped is not None else []
    for folder, dirs, files in os.walk(root):
        here = Path(folder)
        parts = here.relative_to(root).parts
        kept = []
        for name in sorted(dirs):
            if name in _SKIP_DIRS or (name == "test" and parts and parts[-1] == "src"):
                continue
            if (here / name).is_symlink():
                skipped.append({"file": (here / name).relative_to(root).as_posix() + "/", "reason": _SYMLINK})
                continue
            kept.append(name)
        dirs[:] = kept
        for name in sorted(files):
            if not name.endswith(".java") or name in ("package-info.java", "module-info.java"):
                continue
            if (here / name).is_symlink():
                skipped.append({"file": (here / name).relative_to(root).as_posix(), "reason": _SYMLINK})
                continue
            yield here / name


def read_source(path: Path) -> tuple[str | None, str]:
    """→ (源码文本, 实际编码)。UTF-8 解码失败时不带着替换字符继续解析：按 GB18030 重试，仍失败返回 (None, 原因)。"""
    data = path.read_bytes()
    utf16 = data[:2] in (b"\xff\xfe", b"\xfe\xff")
    for encoding in ("utf-16",) if utf16 else ("utf-8-sig", "gb18030"):
        try:
            return data.decode(encoding), encoding.replace("-sig", "")
        except UnicodeDecodeError:
            continue
    return None, "不是 UTF-8 / GB18030 / UTF-16 编码，无法可靠解码，未解析"


def build_document(source_roots, stub_roots=(), path_prefix: str = "") -> dict:
    """解析源码根并返回 OpenAPI 文档；stub_roots 只提供类型定义，不扫描其中的控制器。"""
    prefix = path_prefix.strip()
    if prefix and (not prefix.startswith("/") or re.search(r"[\s?#{}*]", prefix)):
        raise ValueError("--path-prefix 必须是以 / 开头的固定路径前缀")
    index = SourceIndex()
    seen = set()  # 源码根互相嵌套或重复给出时，同一个文件只读一次
    skipped_seen: set = set()
    for scan, roots in ((True, source_roots), (False, stub_roots)):
        for root in roots:
            if not Path(root).is_dir():
                raise ValueError(f"源码根不存在或不是目录: {root}")
            root = Path(root).resolve()
            skipped_here: list = []
            for path in java_files(root, skipped_here):
                if path in seen:
                    continue
                seen.add(path)
                label = path.relative_to(root).as_posix()
                try:
                    source, encoding = read_source(path)
                except OSError as exc:
                    raise ValueError(f"无法读取源码文件 {path}: {exc}") from exc
                if source is None:
                    index.skipped_files.append({"file": label, "reason": encoding})
                    continue
                if encoding != "utf-8":
                    index.decoded_files.append({"file": label, "encoding": encoding})
                index.add(source, scan=scan)
            for entry in skipped_here:
                key = (root / entry["file"].rstrip("/")).as_posix()
                if key not in skipped_seen:  # 嵌套的源码根会再次走到同一个链接
                    skipped_seen.add(key)
                    index.skipped_files.append(entry)
    builder = Builder(index, prefix.rstrip("/"))
    builder.build()
    return builder.document()


def _inside(path: Path, root: Path) -> bool:
    path, root = path.resolve(), Path(root).resolve()
    return path == root or root in path.parents


def write_snapshot(document: dict, output: Path, read_only_roots, *, force: bool = False) -> None:
    """写快照；拒绝写进源码根，也不覆盖不是本工具生成的既有快照。"""
    output = Path(output).resolve()
    if output.is_dir():
        raise ValueError(f"--output 指向的是目录，需要给出快照文件的路径: {output}")
    if any(_inside(output, root) for root in read_only_roots):
        raise ValueError(f"输出路径位于只读源码根内，拒绝写入: {output}")
    if output.exists() and not force:
        try:
            existing = json.loads(output.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            existing = None
        origin = (existing.get(CONTRACT_SOURCE) or {}).get("origin") if isinstance(existing, dict) else None
        if origin != ORIGIN:
            raise ValueError(f"{output} 已存在且不是静态源码快照；确认要替换时加 --force")
    try:
        atomic_write_text(output, json.dumps(document, ensure_ascii=False, indent=1) + "\n")
    except OSError as exc:
        raise ValueError(f"无法写入快照 {output}: {exc}") from exc


def _default_output() -> Path:
    from project_inputs import init_project_pack, project_input_path

    configured = project_input_path("PLATFORM_OAS_BASELINE", required=False)
    if configured is not None:
        return configured
    packs = init_project_pack()
    if len(packs) != 1:
        raise ValueError("无法确定输出位置：请用 --output 指定，或选择唯一的项目 Pack")
    return Path(packs[0]["root"]) / "contracts" / DEFAULT_OUTPUT_NAME


def _print_report(document: dict, output: Path | None) -> None:
    report = document[SOURCE_REPORT]
    print(
        f"源码文件 {report['sourceFiles']} 个，控制器 {report['controllers']} 个，"
        f"生成接口 {report['operations']} 个，跳过处理方法 {len(report['skippedHandlers'])} 个"
    )
    for item in report["skippedHandlers"][:20]:
        print(f"  - 跳过 {item['handler']}：{item['reason']}")
    for item in report["conflictingOperations"][:20]:
        print(f"  - 冲突 {item['operation']}：由 {'、'.join(item['handlers'])} 同时声明，整条接口记为未解析")
    if report["requiredConflicts"]:
        print(f"{report['requiredConflicts']} 处校验必填与文档声明矛盾，已按运行时校验记为必填，见字段上的 {CONFLICT}")
    if report["nonUtf8Files"]:
        names = "、".join(f"{item['file']}（{item['encoding']}）" for item in report["nonUtf8Files"][:10])
        print(
            f"{len(report['nonUtf8Files'])} 个文件不是 UTF-8，已按括号内的编码读取，请确认中文描述没有乱码：\n  {names}"
        )
    if report["skippedFiles"]:
        print(f"{len(report['skippedFiles'])} 个文件或目录没有读取：")
        for item in report["skippedFiles"][:20]:
            print(f"  - {item['file']}：{item['reason']}")
    if report["unresolvedTypes"]:
        names = "、".join(f"{item['name']}×{item['count']}" for item in report["unresolvedTypes"][:20])
        print(f"不在源码根内的类型（相关位置已写成 {UNRESOLVED}；可用 --stub-root 补类型定义）：\n  {names}")
    for note in report["notes"][:20]:
        print(f"  - {note}")
    flagged = sum(1 for item in document["paths"].values() for spec in item.values() if UNRESOLVED_INPUTS in spec)
    if flagged:
        print(f"{flagged} 个接口有未解析的入参，见各接口的 {UNRESOLVED_INPUTS}")
    print("快照来源标记为 static-source / 低可信：必填与枚举只能当提示。")
    print(f"已写入 {output}" if output else "--dry-run：未写入文件")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="从 Spring MVC 源码静态生成 OpenAPI 3 快照（低可信）")
    parser.add_argument(
        "--source-root", action="append", type=Path, help="只读源码根，可重复；默认取 PLATFORM_BIZ_CODE_ROOT"
    )
    parser.add_argument(
        "--stub-root", action="append", type=Path, default=[], help="只提供类型定义的目录，可重复；不扫描其中的控制器"
    )
    parser.add_argument("--path-prefix", default="", help="网关或服务名前缀，如 /svc；不从源码推断")
    parser.add_argument(
        "--output",
        type=Path,
        help=f"输出文件；默认 PLATFORM_OAS_BASELINE，未配置时为所选 Pack 的 contracts/{DEFAULT_OUTPUT_NAME}",
    )
    parser.add_argument("--force", action="store_true", help="允许替换不是本工具生成的既有快照")
    parser.add_argument("--dry-run", action="store_true", help="只解析并打印报告，不写文件")
    parser.add_argument("--json", action="store_true", help="把解析报告输出为 JSON")
    args = parser.parse_args(argv)

    try:
        roots = args.source_root
        if not roots:
            from project_inputs import project_code_root

            configured = project_code_root(required=False)
            if configured is None:
                raise ValueError("[incomplete] 未配置 PLATFORM_BIZ_CODE_ROOT；请配置或用 --source-root 指定源码根")
            roots = [configured]
        document = build_document(roots, args.stub_root, args.path_prefix)
        if not document["paths"]:
            raise ValueError("没有解析到任何接口，拒绝生成空快照；请确认源码根指向含 Spring MVC 控制器的目录")
        output = None
        if not args.dry_run:
            output = (args.output or _default_output()).resolve()
            write_snapshot(document, output, list(roots) + list(args.stub_root), force=args.force)
    except ValueError as exc:
        parser.error(str(exc))

    if args.json:
        print(
            json.dumps(
                {"output": str(output) if output else None, **document[SOURCE_REPORT]}, ensure_ascii=False, indent=1
            )
        )
    else:
        _print_report(document, output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

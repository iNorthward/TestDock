"""登记用的类型。写错的登记在创建时就报错，不等到执行。"""
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable, Optional, Sequence

_DECIMAL = re.compile(r"-?(0|[1-9][0-9]*)(\.[0-9]+)?\Z")
_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_]*\Z")
_MAX_DIGITS = 64


def _need(condition, message):
    if not condition:
        raise ValueError(message)


def _texts(owner, **values):
    for name, value in values.items():
        _need(isinstance(value, str) and value.strip(), "%s 的 %s 必须是非空文字" % (owner, name))


def _names(owner, name, values):
    _need(isinstance(values, (list, tuple)) and all(isinstance(value, str) and value for value in values),
          "%s 的 %s 必须是文字列表" % (owner, name))
    _need(len(set(values)) == len(values), "%s 的 %s 有重复" % (owner, name))
    return tuple(values)


# ---- 参数 ----
class _Param:
    """parse(value) 校验原始 JSON 值并返回规范值；view() 是给页面的描述。"""
    required = True

    def _check(self):
        _texts("参数", key=self.key, label=self.label)
        _need(_KEY.match(self.key), "参数 key 只能用字母、数字和下划线：" + self.key)

    def view(self):
        view = dict.fromkeys(("minimum", "maximum", "scale", "maxLength", "options"))
        view.update(key=self.key, label=self.label, type=self.type, default=self.default,
                    required=self.required, help=self.help)
        view.update(self._limits())
        return view

    def _fail(self, message):
        raise ValueError("参数“%s”%s" % (self.label, message))


@dataclass(frozen=True)
class Text(_Param):
    key: str
    label: str
    default: str = ""
    required: bool = True
    max_length: int = 128
    help: str = ""
    type = "text"

    def __post_init__(self):
        self._check()
        _need(type(self.max_length) is int and self.max_length > 0, "max_length 必须是正整数")
        if self.default != "":
            self.parse(self.default)

    def _limits(self):
        return {"maxLength": self.max_length}

    def parse(self, value):
        if not isinstance(value, str):
            self._fail("必须是文字")
        if self.required and not value.strip():
            self._fail("不能为空")
        if len(value) > self.max_length:
            self._fail("最多 %d 个字" % self.max_length)
        return value


@dataclass(frozen=True)
class Amount(_Param):
    """十进制数值；页面、接口和历史里都是字符串，不经过浮点数。"""
    key: str
    label: str
    default: str
    minimum: Optional[str] = "0.01"
    maximum: Optional[str] = None
    scale: int = 2
    help: str = ""
    type = "amount"

    def __post_init__(self):
        self._check()
        _need(type(self.scale) is int and self.scale >= 0, "scale 必须是非负整数")
        for limit in (self.minimum, self.maximum):
            if limit is not None:
                self._decimal(limit)
        self.parse(self.default)

    def _limits(self):
        return {"minimum": self.minimum, "maximum": self.maximum, "scale": self.scale}

    def _decimal(self, value):
        if not isinstance(value, str):
            self._fail("必须用字符串传十进制数，不能传数字或布尔值")
        if len(value) > _MAX_DIGITS or not _DECIMAL.match(value):
            self._fail("必须是普通十进制数，例如 12.50，不能用指数写法")
        if len(value.partition(".")[2]) > self.scale:
            self._fail("最多 %d 位小数" % self.scale)
        return Decimal(value)

    def parse(self, value):
        number = self._decimal(value)
        if self.minimum is not None and number < Decimal(self.minimum):
            self._fail("不能小于 " + self.minimum)
        if self.maximum is not None and number > Decimal(self.maximum):
            self._fail("不能大于 " + self.maximum)
        return value


@dataclass(frozen=True)
class Integer(_Param):
    key: str
    label: str
    default: int
    minimum: int
    maximum: int
    help: str = ""
    type = "integer"

    def __post_init__(self):
        self._check()
        _need(type(self.minimum) is int and type(self.maximum) is int, "整数参数的上下限必须是整数")
        self.parse(self.default)

    def _limits(self):
        return {"minimum": self.minimum, "maximum": self.maximum}

    def parse(self, value):
        if type(value) is not int:
            self._fail("必须是整数")
        if not self.minimum <= value <= self.maximum:
            self._fail("必须在 %d 到 %d 之间" % (self.minimum, self.maximum))
        return value


@dataclass(frozen=True)
class Choice(_Param):
    key: str
    label: str
    options: Sequence
    default: str
    help: str = ""
    type = "choice"

    def __post_init__(self):
        self._check()
        _need(bool(self.options), "选项不能为空")
        for option in self.options:
            _need(isinstance(option, (list, tuple)) and len(option) == 2
                  and all(isinstance(part, str) for part in option), "选项必须写成 (值, 显示名)")
        _names("参数" + self.label, "options", [value for value, _label in self.options])
        self.parse(self.default)

    def _limits(self):
        return {"options": [{"value": value, "label": label} for value, label in self.options]}

    def parse(self, value):
        if not isinstance(value, str) or value not in [option for option, _label in self.options]:
            self._fail("不在可选范围内")
        return value


# ---- 跑完后给人复核的信息 ----
def _rows(owner, name, rows, size):
    _need(isinstance(rows, (list, tuple)) and all(isinstance(row, (list, tuple)) and len(row) == size for row in rows),
          "%s 的 %s 每行要有 %d 项" % (owner, name, size))
    return rows


@dataclass(frozen=True)
class Card:
    """留下的一样东西。rows 是 (名称, 值)，值为空的不显示；checks 是 (说明, 是否满足)；timeline 是 (时间, 说明, 操作人)。"""
    title: str
    rows: Sequence = ()
    number: str = ""
    state: str = ""
    tone: str = ""  # good、bad、warn 或留空
    checks: Sequence = ()
    notes: Sequence[str] = ()
    timeline: Sequence = ()
    link: Optional[Sequence[str]] = None  # (文字, 网址)，显示在编号旁边

    def __post_init__(self):
        owner = "卡片 %s" % self.title
        _texts("卡片", title=self.title)
        _need(self.tone in ("", "good", "bad", "warn"), owner + " 的 tone 不对")
        _rows(owner, "rows", self.rows, 2)
        _rows(owner, "timeline", self.timeline, 3)
        _need(all(type(ok) is bool for _text, ok in _rows(owner, "checks", self.checks, 2)), owner + " 的 checks 结果必须是布尔值")
        _need(self.link is None or len(_rows(owner, "link", [self.link], 2)) == 1, owner + " 的 link 不对")

    def view(self):
        return {"title": self.title, "number": str(self.number), "state": self.state, "tone": self.tone,
                "rows": [{"label": label, "value": str(value)} for label, value in self.rows if value not in (None, "")],
                "checks": [{"text": text, "ok": ok} for text, ok in self.checks], "notes": [str(note) for note in self.notes],
                "timeline": [{"at": str(at), "text": str(text), "actor": str(actor or "")} for at, text, actor in self.timeline],
                "link": {"text": self.link[0], "url": self.link[1]} if self.link else None}


@dataclass(frozen=True)
class Review:
    """look 写复核时重点看什么；expected 和 actual 是同一种写法的概括，不一样就提醒复核。"""
    look: str = ""
    expected: str = ""
    actual: str = ""
    cards: Sequence[Card] = ()

    def __post_init__(self):
        _need(all(isinstance(value, str) for value in (self.look, self.expected, self.actual)), "Review 的说明必须是文字")
        _need(isinstance(self.cards, (list, tuple)) and all(isinstance(card, Card) for card in self.cards), "Review 的 cards 必须是 Card 列表")

    def view(self):
        return {"look": self.look, "expected": self.expected, "actual": self.actual, "cards": [card.view() for card in self.cards]}


# ---- 流程 ----
@dataclass(frozen=True)
class Step:
    """call(ctx) 正常返回就算通过；返回文字时作为这一步的说明。"""
    title: str
    call: Callable[[Any], Any]

    def __post_init__(self):
        _texts("步骤", title=self.title)
        _need(callable(self.call), "步骤 %s 的 call 必须可以调用" % self.title)


@dataclass(frozen=True)
class Flow:
    id: str
    name: str
    group: str
    steps: Sequence[Step]
    needs: Sequence[str] = ()
    params: Sequence = ()
    summary: str = ""
    requires: Sequence[str] = ()
    timeout: Optional[float] = None
    writes: bool = True
    review: Optional[Callable[[Any], Review]] = None  # review(ctx) 在步骤走完、失败或取消后调用，只读不写

    def __post_init__(self):
        owner = "流程 %s" % self.id
        _texts(owner, id=self.id, name=self.name, group=self.group)
        _need(isinstance(self.steps, (list, tuple)) and self.steps
              and all(isinstance(step, Step) for step in self.steps), owner + " 至少要有一个 Step")
        _names(owner, "needs", self.needs)
        _names(owner, "requires", self.requires)
        _need(isinstance(self.params, (list, tuple))
              and all(isinstance(param, _Param) for param in self.params), owner + " 的 params 类型不对")
        _names(owner, "params", [param.key for param in self.params])
        _need(type(self.writes) is bool, owner + " 的 writes 必须是布尔值")
        _need(self.review is None or callable(self.review), owner + " 的 review 必须可以调用")

    @property
    def titles(self):
        return [step.title for step in self.steps]


@dataclass(frozen=True)
class Adopted:
    """接入已有案例：执行仍走原来的案例代码，这里只补分组、数据和步骤标题。"""
    case_id: str
    group: str
    name: Optional[str] = None
    steps: Sequence[str] = ()
    needs: Sequence[str] = ()
    summary: str = ""
    requires: Sequence[str] = ()
    params = ()

    def __post_init__(self):
        owner = "流程 %s" % self.case_id
        _texts(owner, case_id=self.case_id, group=self.group)
        _names(owner, "needs", self.needs)
        _names(owner, "requires", self.requires)
        _need(isinstance(self.steps, (list, tuple))
              and all(isinstance(title, str) and title for title in self.steps), owner + " 的 steps 必须是标题名单")

    @property
    def id(self):
        return self.case_id

    @property
    def titles(self):
        return list(self.steps)


# ---- 数据 ----
@dataclass(frozen=True)
class Ready:
    detail: str = ""


@dataclass(frozen=True)
class Missing:
    detail: str = ""


@dataclass(frozen=True)
class DataItem:
    """check(subject) 返回 Ready 或 Missing；prepare(subject) 必须可以重复执行。"""
    id: str
    name: str
    check: Callable[[str], Any]
    prepare: Optional[Callable[[str], Any]] = None
    needs: Sequence[str] = ()
    help: str = ""

    def __post_init__(self):
        owner = "数据项 %s" % self.id
        _texts(owner, id=self.id, name=self.name)
        _need(callable(self.check), owner + " 的 check 必须可以调用")
        _need(self.prepare is None or callable(self.prepare), owner + " 的 prepare 必须可以调用")
        _names(owner, "needs", self.needs)


@dataclass(frozen=True)
class Subjects:
    """流程在谁身上跑。items() 返回 [{"id","name","tag"}]；default() 返回其中一个 id 或 None。"""
    label: str
    items: Callable[[], Sequence[dict]]
    default: Optional[Callable[[], Optional[str]]] = None

    def rows(self):
        return [{"id": row["id"], "name": row.get("name") or row["id"], "tag": row.get("tag") or ""}
                for row in self.items()]

    def require(self, subject):
        if not isinstance(subject, str) or not subject:
            raise ValueError("请选择" + self.label)
        if all(row["id"] != subject for row in self.rows()):
            raise ValueError("所选%s不存在：%s" % (self.label, subject[:128]))
        return subject

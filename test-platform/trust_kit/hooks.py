"""读取 Pack 登记的钩子。没有登记就返回 None，调用方按“没有这项能力”处理。

pack.json 写法（每一项都可以不写）::

    "trust_kit": {
      "legacy_environment": "packs.sample.trust.legacy_environment:name",
      "source_version": "packs.sample.trust.source_version:current",
      "preflight":      "packs.sample.trust.preflight:plan",
      "proof":          "packs.sample.trust.proof:Host",
      "coverage":       "packs.sample.trust.coverage:measure"
    }

legacy_environment() 返回一个环境名：只有这个环境的运行记录能当验收证据，没写环境的旧记录也归它。
不登记就不按环境名筛选。

proof 登记返回宿主的类或工厂函数，不是现成的对象；由项目自己的命令入口调用，要什么参数由项目定。

值必须指向 Pack 自己的包，格式是 ``模块:名称``。
"""
import importlib

NAMES = ("legacy_environment", "source_version", "preflight", "proof", "coverage")


def load(pack, name):
    """pack 是 pack.json 解析后的字典。返回登记的对象；没有登记返回 None；登记写错抛 ValueError。"""
    if name not in NAMES:
        raise ValueError("不认识的钩子：%s" % name)
    declared = pack.get("trust_kit", {})
    if not isinstance(declared, dict) or set(declared) - set(NAMES):
        raise ValueError("trust_kit 只能登记：" + "、".join(NAMES))
    target = declared.get(name)
    if target is None:
        return None
    prefix = "packs.%s" % pack["id"]
    module, _, attribute = target.partition(":") if isinstance(target, str) else ("", "", "")
    if not attribute.isidentifier() or not (module == prefix or module.startswith(prefix + ".")):
        raise ValueError("trust_kit.%s 必须写成 %s.<模块>:<名称>" % (name, prefix))
    return getattr(importlib.import_module(module), attribute)

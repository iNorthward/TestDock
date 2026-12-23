"""通用流程：Pack 只写登记，平台负责列表、参数、数据准备、逐步执行和环境启停。

本目录只依赖标准库，不认识任何具体业务，也不导入平台其他模块；平台能力由宿主通过
``host.configure`` 和 ``routes.Host`` 传入。写法见 docs/guides/通用流程接入.md。
"""
from . import stepping
from .model import (Adopted, Amount, Card, Choice, DataItem, Flow, Integer, Missing, Ready, Review, Step, Subjects,
                    Text)
from .registry import Registry, discover

__all__ = ["Adopted", "Amount", "Card", "Choice", "DataItem", "Flow", "Integer", "Missing", "Ready", "Registry", "Review",
           "Step", "Subjects", "Text", "discover", "stepping"]

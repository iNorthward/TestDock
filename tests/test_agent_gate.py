"""把 agent-gate 目录自带的自测挂进本仓定向回归（组 agent_gate）。

自测正文在 agent-gate/tests/test_gate.py，随 agent-gate 目录一起复制到其他项目。
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent-gate" / "tests"))

from test_gate import GateTest  # noqa: E402,F401

"""把 agent-gate 目录自带的自测挂进本仓定向回归（组 agent_gate）。

自测正文在 agent-gate/tests/ 的 test_gate.py 和 test_gate_verdict.py，随 agent-gate 目录一起复制到其他项目。
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent-gate" / "tests"))

from test_gate import GateTest  # noqa: E402,F401
from test_gate_verdict import (  # noqa: E402,F401
    EvidenceTest,
    ExplainTest,
    HistoryTest,
    PackEnvironmentTest,
    UnreadableHistoryTest,
)

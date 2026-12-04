# agent-gate：长任务门禁

让 Agent 把交代的长任务跑完，并且拿证据交差。Codex、Cursor（Grok Build）、Claude Code、grok 命令行共用一套。只用 Python 3.9+ 标准库，整个目录可以复制到别的项目。

## 它管什么

| 问题 | 门禁的做法 |
|---|---|
| 做到一半就停 | 停止钩子在会话想结束时检查清单，没做完就把剩余事项发回同一会话，让它接着做 |
| 自己缩小范围 | 给了源项目提交范围时，每个提交都要被清单项覆盖，或者写明为什么不测 |
| 没跑说跑了、失败说通过 | 证据要么是平台运行历史里的运行编号（平台自己写的，查得到状态），要么是本次开始后生成、登记后没再改过的报告文件 |
| 偷偷改源项目 | 开始时记下源项目的 HEAD 和未提交改动，之后的新改动要在授权范围内；不是它改的要说明来源 |
| 卡住不说 | 只允许四种合法停止原因（需要业务口径、连续失败、环境不可用、需要用户批准），并写明细节 |

不在门禁任务里时，钩子什么都不做，平时怎么用还怎么用。

## 你怎么用

在 Codex 或 Cursor 里打开本项目，说一句话就行，例如：

- 「验收源项目」：从上次验收到的提交测到源项目当前 HEAD。
- 「验收源项目，可改源码」：同上，并授权修源项目缺陷。授权只在这一次任务内有效，可以带路径范围，比如「可改源码，限 service 模块」。
- 「按门禁跑完 XX 专项」：不涉及源项目的长任务，同样适用。

Agent 会自己登记清单、跑、登记证据，最后给你一份总结：✅ 完成、⚠️ 部分完成或 ❌ 未完成，需要你处理的事项放在最前面。总结同时存档在 `.run/agent-gate/history/`。验收记录追加到 `agent-gate/ledger.jsonl`，下次「验收源项目」就从这里接着测。

想看进度时，在终端执行：

```bash
python3 agent-gate/agent_gate.py status
```

## Agent 的协议

AGENTS.md 里有一节简要规则，命令细节见下：

```bash
G="python3 agent-gate/agent_gate.py"
$G start --goal "验收源项目新提交" --since-last            # 或 --range A..B；测试环境加 --to <已部署提交>
$G start --goal "..." --since-last --allow-source-write 'service/**' --auth-quote "用户原话"
$G add C1 "提现手续费四舍五入" --covers <sha>                     # 每一项一个编号
$G skip-commit <sha> --reason "只改文档"
$G done C1 --result pass --evidence run:123                       # 平台运行编号，优先使用
$G done C2 --result fail --evidence file:artifacts/xx/report.json --note "源项目缺陷，见报告"
$G block C3 --reason business --detail "退款手续费是否退回，需业务确认"
$G ack-source <源项目名> path/to/File.java --reason "开始前用户已在改"
$G status        # 查看还差什么
$G source add <源项目名> <源项目路径> --note "只读"   # 接入时登记源项目
$G doctor --report /tmp/gate.json                  # 接入体检：源项目、钩子、状态目录
$G finish        # 检查全部通过后输出总结、写验收记录
```

规则：
- 不手改 `.run/agent-gate/` 下的文件，不自己 `abort`（只有用户要求时才作废）。
- `fail` 也是完成，但要有证据；`block` 只用于确实需要用户的情况。
- 被钩子拦下时按消息继续做，不要再问用户「要不要继续」。

## 各工具的钩子

`python3 agent-gate/agent_gate.py install` 会把停止钩子合并写进下面三个文件，已有的其他钩子和设置保留：

| 工具 | 配置文件 | 首次需要做的 |
|---|---|---|
| Claude Code | `.claude/settings.json` | 无 |
| grok 命令行 | 读 `.claude/settings.json`（Claude 兼容） | 项目要受信任：在 grok 里执行 `/hooks-trust`，或启动时加 `--trust` |
| Codex（应用和命令行） | `.codex/hooks.json` | 项目要受信任；第一次打开会提示 Hooks need review，选信任 |
| Cursor / Grok Build 应用 | `.cursor/hooks.json`（`followup_message` 续跑）；它也会执行 `.claude/settings.json` 的钩子，门禁按载荷里的 `cursor_version` 认出后只算一次 | 无 |

装好后在每个工具里各做一次自检：对 Agent 说「运行 `python3 agent-gate/agent_gate.py selftest`，然后按它的提示做」。钩子生效时，它想结束会被拦下，按消息补完后输出 ✅ 完成的总结。如果它直接结束了，说明这个工具没执行钩子：执行 `python3 agent-gate/agent_gate.py status` 看「钩子拦截 0 次」确认，再执行 `abort --reason 自检` 清掉。

## 接入新项目

TestDock 系平台把门禁列为接入必备项，导出的平台自带本目录，接入任务清单 `scripts/project_tasks.py` 里有 `source_gate` 一项。步骤：

1. `python3 agent-gate/agent_gate.py source add <源项目名> <主业务仓库路径>`：只读校验它是 Git 仓库，写进 `project.json`。
2. `python3 agent-gate/agent_gate.py install`：写入各工具的停止钩子。
3. `python3 agent-gate/agent_gate.py doctor --report <文件>`，ready 后用 `project_tasks.py record --task source_gate --evidence <文件>` 登记。
4. 在用到的每个工具里做一次 selftest。

## 复制到别的项目

不是 TestDock 系的项目，手工复制：

1. 把整个 `agent-gate/` 目录复制过去，删掉 `ledger.jsonl`。
2. 改 `agent-gate/project.json`：
   - `sources`：用 `source add` 登记，或手写源项目路径（相对本项目或绝对路径）。没有源项目就留空对象。
   - `evidence.file_roots`：允许当证据的报告目录。
   - `evidence.run_history_globs`：平台运行历史库的位置。TestDock 系项目是 `data/*/run_history.db`。
   - `state_dir`：状态目录，必须被 `.gitignore` 忽略。
3. 执行 `python3 agent-gate/agent_gate.py install` 和 `doctor`，再执行 `python3 -m unittest discover -s agent-gate/tests`。
4. 把本项目 AGENTS.md 里「长任务门禁」一节复制过去，按项目改触发说法和源项目名。
5. 在用到的每个工具里做一次自检。

## 已知限制

- 同一项目同时只能有一个门禁任务。钩子把第一个触发它的会话认作执行会话；同一项目里另开的会话不受影响，但如果另一个会话先结束，会被误认。所以门禁任务进行时，同一项目里别再开第二个干活的会话。
- `file:` 证据只能证明文件是本次生成、之后没改过，证明不了内容是平台写的。能用 `run:` 就用 `run:`。
- 钩子出错时一律放行（记在 `.run/agent-gate/hook-errors.log`），不会把会话卡死。
- 拦截次数有上限（`max_continuations`，默认 10；grok 自己每轮最多续 8 次）。到上限后放行，`status` 里会显示强制停止和剩余问题。

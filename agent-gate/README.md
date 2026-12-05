# agent-gate：长任务门禁

让 Agent 把交代的长任务跑完，并且拿证据交差。Codex、Cursor（Grok Build）、Claude Code、grok 命令行共用一套。只用 Python 3.9+ 标准库，整个目录可以复制到别的项目。

## 它管什么

| 问题 | 门禁的做法 |
|---|---|
| 做到一半就停 | 停止钩子在会话想结束时检查清单，没做完就把剩余事项发回同一会话，让它接着做 |
| 自己缩小范围 | 给了源项目提交范围时，每个提交都要被清单项覆盖，或者写明为什么不测 |
| 该测什么全凭临场判断 | 源项目登记了影响分析命令时，`start` 先算出这段提交的必测案例；每个必测案例都要有相关提交之后的通过记录（清单证据，或平台运行记录里门禁外跑的也算），或用 `skip-case` 写明为什么不跑 |
| 不开门禁时没人提醒 | 会话开始钩子执行 `remind`：上次验收之后有新提交时，列出必测案例还差几个；只提醒，不强制。自己测完用 `accept` 记下验收到哪 |
| 没跑说跑了、失败说通过 | 证据要么是平台运行历史里的运行编号（只认任务开始时 `run_history_globs` 下已有的库，逐个案例看状态，失败的案例不算跑过），要么是本次开始后生成、登记后没再改过的报告文件 |
| 拿无关的运行充数 | 清单项要证明的案例 = `add --cases` 声明的 + 它覆盖的提交在影响分析里关联的必测案例；运行证据里必须有这些案例，报通过时它们必须通过。覆盖了提交却关联不到任何案例的，总结里标成“名义覆盖” |
| 偷偷改源项目 | 开始时记下源项目的 HEAD、分支、未提交改动、被忽略的单个文件、全部分支/标签、stash、skip-worktree 标记、`.git/info/exclude` 和 `.git/config`；之后有变化就拦，文件改动要在授权范围内，其余变化要用户原话确认 |
| 卡住不说 | 只允许四种合法停止原因（需要业务口径、连续失败、环境不可用、需要用户批准），并写明细节；超过一半的清单项 block 时，钩子先让它逐项再确认一次 |
| 没测完却推进验收点 | 只有 ✅ 完成才推进 `--since-last` 的起点；⚠️/❌ 把缺口写进验收记录，`pending` 继续列出 |
| 删状态、改配置、自己作废 | 配置在 `start` 时存进任务快照，之后改 `project.json` 不影响本任务；`current.json` 被删或写坏时钩子拦有限几次；`abort`、`finish --force`、源项目 HEAD/分支/stash 的说明都要用户原话；这些都会在下次会话开始时提醒用户 |

不在门禁任务里时，停止钩子什么都不做，平时怎么用还怎么用；会话开始钩子只在有待验收内容时提醒一次。

## 待验收清单（不开门禁也能用）

待测的必测案例不是门禁任务自己登记的，而是每次现算：**上次验收之后的提交影响到的案例 − 平台运行记录里在相关提交之后已经通过的案例**。案例在面板上手动跑、批量跑、门禁里跑都会写进平台运行记录，都算数；失败、或在相关提交之前跑的不算。

- `pending [源项目] [--brief|--json]`：上次验收到哪、之后的提交、必测案例里哪些已有通过记录、哪些待跑。
- `accept [源项目] --to <提交> --note "怎么测的"`：不开门禁、自己测完后记下验收到哪；还有没跑的必测案例也照实写进验收记录。第一次用它设起点。有进行中的门禁任务时不能用，由 `finish` 记录。上次验收点之后有没结清的 ⚠️/❌ 门禁记录时，必须带 `--user-quote "用户原话"`。
- `remind`：会话开始钩子调用。先列门禁异常（状态文件损坏或丢失、开始了却没有结束记录的任务、被作废或强制结束的任务，后两种只提醒一次）；有进行中的门禁任务时提醒它还差什么，被强制停止过也会写明；否则有待验收提交或没结清的缺口时给出概况；什么都没有就不输出，出错也不输出（记在 `hook-errors.log`）。

验收记录 `ledger.jsonl` 里每个门禁任务有 `start` 和结束（`gate`/`finish`/`abort`）两条。结束记录里 `accepted_to` 是验收点：只有 ✅ 且有提交范围时才等于范围终点，否则为空，`gaps` 里写着缺口（没通过的必测案例、说明不跑的案例、block/失败的清单项、说明不测/没覆盖/没纳入范围的提交）。老记录没有 `accepted_to` 时，按 `result` 是否 ✅ 推断。

“相关提交之后”只能说明时间先后，证明不了服务当时已经部署了新代码；门禁总结会把门禁开始前跑的、自动计入的案例列出来，由用户确认。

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
$G add C1 "提现手续费四舍五入" --covers <sha>                     # 每一项一个编号；覆盖的提交关联的必测案例自动算进这一项
$G add C2 "退款接口" --cases MCPAY-R01 MCPAY-R02                  # 也可以直接声明这一项要证明的案例
$G skip-commit <sha> --reason "只改文档"
$G skip-case MCPAY-X1 MCPAY-X2 --reason "LIVE 案例要写数据，需用户批准"   # 影响分析算出但不跑的必测案例
$G start --goal "..." --since-last --skip-affected "影响分析命令故障：……"   # 会先实际跑一次，确实失败才允许跳过；报错进总结
$G done C1 --result pass --evidence run:123                       # 平台运行编号，优先使用；运行里要有这一项的案例
$G done C2 --result fail --evidence file:artifacts/xx/report.json --note "源项目缺陷，见报告"   # fail/incomplete 必须写 --note
$G done C2 --result pass --evidence run:130                       # 同一项可多次 done：按最后一次判定，历次证据和结果按时间列进总结，每条都照样校验
$G done C3 --result pass --evidence run:131 --kv 拒绝码=2003 --kv 耗时=31m          # 结构化明细，总结里缩进列出
$G done C3 --result pass --evidence run:131 --detail-json artifacts/xx/codes.json   # JSON 对象或对象列表（文件或直接写 JSON），列表按表格列出
$G running C4 --note "run 140，超时案例约 31 分钟"                 # 长时间运行：status/钩子显示「进行中，已 X 分钟」，仍算未完成
$G block C3 --reason business --detail "退款手续费是否退回，需业务确认"                      # --detail 至少 4 个字
$G ack-source <源项目名> path/to/File.java --reason "开始前用户已在改"                         # 文件：Agent 自述，总结里标“未经用户确认”
$G ack-source <源项目名> HEAD --reason "用户自己提交的" --user-quote "用户原话"               # HEAD、refs/...、stash、index-flags、git-meta 必须带用户原话
$G status        # 查看还差什么；--verbose 列出源项目已有改动、结构化明细等全部明细
$G pending       # 不在门禁任务里：上次验收之后的待验收提交和必测案例
$G accept --to <提交> --note "面板手动测完"   # 不开门禁时记下验收到哪
$G source add <源项目名> <源项目路径> --note "只读"   # 接入时登记源项目
$G doctor --report /tmp/gate.json                  # 接入体检：源项目、钩子、状态目录
$G finish        # 检查全部通过后输出总结、写验收记录
$G finish --force --user-quote "用户原话"          # 只在用户要求时：带着未满足的条件结束，结果 ❌，不推进验收点
$G abort --reason "..." --user-quote "用户原话"     # 只在用户要求时：作废；也用来结清状态丢失或损坏、没正常结束的任务
```

规则：
- 不手改 `.run/agent-gate/` 和 `agent-gate/project.json`；`abort`、`finish --force` 和源项目 HEAD/分支/stash 等的说明只在用户明确同意时用，`--user-quote` 原样写用户原话，不要自己编。
- 状态文件丢失或损坏时，钩子会提示几次：把情况原样告诉用户，不要自己修。
- 案例要跑很久时先 `running` 标记，然后留在工具调用里等（例如轮询平台运行记录），跑完 `done`；不要结束会话干等，钩子照样会拦，每拦一次都计入拦截上限。
- 不带提交范围的专项任务，开头只汇总一行「源项目工作区已有 N 处改动（已记入基线）」，明细看 `status --verbose`；越权改动检测不受影响。
- `fail` 也是完成，但要有证据；`block` 只用于确实需要用户的情况。
- 必测案例以 `status` 里列出的为准；平台运行记录里相关提交之后的通过记录自动计入，用 `run:<编号>` 登记的证据也会核对案例编号。
- 被钩子拦下时按消息继续做，不要再问用户「要不要继续」。

## 各工具的钩子

`python3 agent-gate/agent_gate.py install` 会把停止钩子合并写进下面三个文件，已有的其他钩子和设置保留。Claude Code 和 Codex 另外写入会话开始钩子（`SessionStart`，匹配 `startup|resume|clear`，执行 `remind`）；Cursor 没有核实到同类事件，靠 AGENTS.md 约定在会话开始时自己执行一次 `remind`：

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
   - `sources.<名>.affected`（可选）：影响分析命令，参数里的 `{source}`、`{from}`、`{to}`、`{root}` 会被替换，在本项目根目录执行。它须向标准输出打印 JSON：`must_run`（`[{"id": 案例编号, ...}]`，必填），`uncovered`、`broad`（`[{"path", "reason"}]`，写进总结的“测试缺口”）。没配就不做这项检查。
3. 执行 `python3 agent-gate/agent_gate.py install` 和 `doctor`，再执行 `python3 -m unittest discover -s agent-gate/tests`。
4. 把本项目 AGENTS.md 里「长任务门禁」一节复制过去，按项目改触发说法和源项目名。
5. 在用到的每个工具里做一次自检。

## 已知限制

- 同一项目同时只能有一个门禁任务。钩子把第一个触发它的会话认作执行会话；同一项目里另开的会话不受影响，但如果另一个会话先结束，会被误认。所以门禁任务进行时，同一项目里别再开第二个干活的会话。
- 门禁和 Agent 在同一个系统用户下运行，**防不住存心删改**，只保证“改了一定留痕、用户看得到”：配置被改会在 `status`/总结里列出且本任务按快照检查；`current.json` 被删或写坏时钩子只拦 3 次（避免卡死），之后放行，但 `remind`、`status` 会一直提醒，也开不了新任务，直到用户原话 `abort`；整个状态目录被删时钩子放行，但验收记录里的 `start` 记录会让 `remind` 报“开始了却没有结束记录”。验收记录、`project.json` 本身也能被改，靠 Git 差异发现；把 `state_dir` 改到别处能让钩子找不到任务，同样只能靠 `project.json` 的 Git 差异和 `remind` 发现。
- `run:` 证据只认任务开始时已有的平台运行库，但 Agent 仍可以直接往正规库里插一条伪造的运行记录。要彻底防住需要平台给运行记录签名或另存只读副本，门禁现在做不到。
- `file:` 证据只能证明文件是本次开始后改过、登记后没再改，证明不了内容是平台写的：把旧文件 `touch` 一下、或在报告目录里自己写一个 `{"result":"pass"}` 都能过。能用 `run:` 就用 `run:`。彻底解决要平台在 `runs.metadata_json` 里登记产物路径和哈希，门禁只认平台登记过的文件。
- 必测案例的“相关提交时间”用的是提交的 committer date，可以伪造，也不代表部署时间；“相关提交之后有通过记录”只说明时间先后。测试环境请用 `--to <已部署提交>`，总结里门禁开始前跑的、自动计入的案例由用户确认当时服务已是新代码。
- 源项目整个被忽略的目录（如 `target/`）不展开检查；被忽略的单个文件里，`.idea/`、`*.log`、`target/`、`build/`、`node_modules/` 等默认不看，可在 `sources.<名>.ignored_skip` 里改。IDE 自动 fetch 会改远程分支引用，也会被拦，需要用户确认。
- `skip-case`、`skip-commit`、文件的 `ack-source` 理由是 Agent 自己写的，只在总结里列给用户确认。
- 钩子遇到意外错误时放行（记在 `.run/agent-gate/hook-errors.log`），不会把会话卡死；`project.json` 写坏时仍按任务快照照常拦截；载荷读不懂时当空载荷照常检查。
- 拦截次数有上限（`max_continuations`，默认 10；grok 自己每轮最多续 8 次）。到上限后这个任务的停止钩子不再拦，`status` 会显示强制停止和当时剩余的问题，`remind` 也会提醒用户，总结判为 ❌。

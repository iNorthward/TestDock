# 任务完成汇报

汇报任务结果时，先给出整体状态，并让成功与异常一眼可分：

- `✅ 完成`：已完成且没有需要用户处理的异常。
- `⚠️ 部分完成`：明确列出未完成项、异常和需要用户处理的事项。
- `❌ 未完成`：明确说明阻塞原因和当前无法完成的部分。

整体状态后单独列出 **需关注**；有失败、异常、未验证、待确认或未解决缺口时置顶列出，没有时明确写“无”。随后再列 **已完成**、**验证**（区分通过、失败、未执行）和相关**数据变更**。不得把未执行/未验证写成通过，也不得把待确认事项混在成功项中。


# 接口案例序列化规则

新增或修改接口案例、请求构造、响应/对账校验、OAS 或 wire 清单前，必须阅读并遵守 `docs/architecture/平台序列化与反序列化规范.md`。先校验原始 JSON 类型再转换计算；请求/响应/DB 表示分别核实；项目策略归 Pack / Adapter，不按 OAS、Java 类型或字段名猜 ID/金额线型。只运行受影响的定向测试，遵守用户禁止全量案例执行的要求。

# 候选案例生成规则

从 OAS 规划案例、修改候选生成器（`scripts/gen_*_series_candidates.py`、`candidate_rules.py`）或分页/筛选/安全断言 helper 前，阅读 `docs/guides/候选案例生成规则.md`。分页参数名、响应信封、POST 查询、归属 id、认证方式等项目约定写进所属 Pack 的 `candidate_profile` 与 `e_series_*`，先用 `scripts/candidate_profile.py --suggest` 核对；不往 Core 词表里加业务词。候选不是案例：落地时用 `covers` 关联候选键，无样本记 incomplete，写接口上的候选默认 live。新增候选 kind 须同时登记 `candidate_rules.KIND_META`。

# 平台项目隔离规则

修改 Core、Pack、Adapter、启动配置或项目资源路径前阅读 `docs/architecture/平台与项目隔离规范.md`。每进程只装载一个项目 Pack；配置、案例来源、数据目录与服务进程归属须核实。业务规则与运维配置归 Pack，Core 不固定项目资产或直接导入业务实现。`common/` 只放已登记的通用组件；业务案例与 helper 放入所属 Pack，使用包路径导入，旧导入兼容入口只由所属 Pack 注册。修改隔离机制后运行 `scripts/check_platform_isolation.py` 与受影响的定向测试，不执行全量案例。

# 项目接入工作流

接入新业务先读 docs/onboarding/AGENT_INTEGRATION.md，使用 create_project_pack.py 与 verify_project_pack.py。业务认证、契约、案例、helpers、数据与写入策略归所属 Pack，不修改 Core 迁就业务。运行配置统一使用 PLATFORM_*；不同项目独立环境文件、数据根与端口。维护平台发行时运行 check_neutral_distribution.py，禁止泄漏源项目名称、个人路径、业务资产或凭据。新增接入工具同时登记 Core 归属和定向回归。真实业务验收与 mock 验收分开报告。

接入入口为 docs/onboarding/QUICKSTART.md。已确认 HTTP GET 契约时使用 create_project_pack.py --http-contract；不猜真实字段。案例注册须包含 CAT 字典。未完成/未执行结果统一 ok=None 与 status=incomplete；真实失败用 ok=False。交付前在允许本机回环服务的环境执行 accept_project_integration.py，并保留报告。

接入、升级与任务接续同时阅读 docs/onboarding/AGENT_OPERATIONS.md。真实验收和 mock 分开，证据变化后重验；平台版本门禁不得绕过。只读进程隔离须由 Pack 明确列出 case ID，写操作不得强杀冒充恢复。

# 长任务门禁（agent-gate）

用户说「验收源项目」「按门禁跑完……」或交代需要跑很久的测试任务时，用 `agent-gate/` 管理，用法见 `agent-gate/README.md`；源项目登记在 `agent-gate/project.json` 的 `sources`。接入新项目时登记源项目并通过 `doctor` 是必备项，步骤见 `docs/onboarding/AGENT_INTEGRATION.md` 第 15 节；中性底座本身没有源项目，只用于本仓的长任务。用户只要求读代码、问答或单条操作时不用。

1. 先 `python3 agent-gate/agent_gate.py start`：验收源项目用 `--since-last`（首次没有记录时问用户起点，或用 `--range`）；用户授权写源码时同时带 `--allow-source-write` 和 `--auth-quote`。
2. 读完提交范围再 `add` 清单：每个源项目提交都要被某一项 `--covers`，不测的用 `skip-commit` 写理由。清单要覆盖用户交代的全部范围，不得自行缩小。运行证据必须包含该项的案例（`--covers` 提交关联的必测案例，或 `--cases` 声明的），不能拿无关运行充数。源项目登记了影响分析命令时，`start` 会自动跑影响分析，`status` 列出的必测案例都要算通过（登记的 `run:` 证据和平台运行记录用同一套规则，面板手动跑的也自动计入）：以最近一次结果为准，被测版本要包含相关提交，不跑的用 `skip-case` 写理由（已经失败的案例写了也不能得到 ✅）；总结里的“没有案例在管的改动”“大范围改动”和“没验全”的数量按实际情况补测或报告，不得当作已验证。
3. 逐项执行，每完成一项立即 `done` 登记证据：优先用平台运行编号 `run:<id>`，其次是本次生成的报告文件 `file:<路径>`。失败也登记为 `--result fail` 并附证据；修好后对同一项再 `done` 一次，按最后一次判定，历次结果都会进总结。案例先失败后通过的，查清后用 `explain-retry <案例> --cause env|data|case|source|unknown --note ...` 写原因（`source` 附 `--ref`）；查不清就写 `unknown`，不得猜一个原因，此时不能得到 ✅。要跑很久的案例先 `running <项> --note ...` 标记，留在会话里等它跑完。拒绝码等明细用 `--kv key=value` 或 `--detail-json`，不要全塞进备注。源项目缺陷在未授权时只报告不修。Pack 登记了改错验证（`trust_kit.proof`）时，缺陷的回归案例要附修复前失败的报告，结论须是“已发现”。
4. 只有四种情况可以 `block` 交给用户：需要业务口径、同一项连续三轮修不好、环境不可用且无法自行恢复、需要用户批准的操作。其余情况自己处理，不问用户「要不要继续」。
5. 全部处理完运行 `finish`，把输出的总结原样交给用户。会话结束时停止钩子会核对这些条件，未满足会把剩余事项发回本会话，按消息继续即可。只有 ✅ 才推进验收点，⚠️/❌ 的缺口下次会继续列出。
6. 不得手改 `.run/agent-gate/` 和 `agent-gate/project.json`。`abort`、`finish --force`、`ack-source <源项目> HEAD|refs/...|stash|index-flags|git-meta`、越过未结清缺口的 `accept` 都必须带 `--user-quote` 原样写用户原话，用户没说过就先问，不得自己编；门禁提示状态文件丢失或损坏时，原样告诉用户，不要自己修。会话开始时 `remind` 输出里带 ⚠️ 的提醒原样转告用户。

源项目默认只读。用户在发起门禁任务的同一条消息里明确说「可改源码」（可附路径范围）时，才算本次任务的写授权：把原话写进 `--auth-quote`，范围写进 `--allow-source-write`，只改该范围内的文件，不 checkout、不暂存、不提交；任务 finish 或 abort 后授权失效。

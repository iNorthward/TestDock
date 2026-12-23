# TestDock 独立测试平台架构白皮书

> 文档版本：v2.2 · 核对日期：2026-10-21
> 适用范围：当前独立平台源码与已交付验收证据。文档版本与平台 API 版本独立；当前 API 为 1.1。下文带日期的历史验收记录保留原适用范围。

## 1. 定位与验收目标

这是供不同主业务项目接入的测试平台基座。Core 提供通用装载、请求、执行、任务、资源互斥、结果和历史；业务项目通过自己的 Pack 与 Adapter 接入。平台默认提供纯离线 demo，不需要真实账号、数据库或业务网络。

接入目标是新业务项目无需修改 Core，即可生成骨架、明确配置、注册自身协议、完成 mock 与定向回归、运行已授权的真实案例，并交接可核验的证据。具体业务认证、角色、字段、成功与拒绝码、数据库口径及恢复策略均由业务所有者确认。

平台无需 Git 才能生成、启动或验收 Pack。独立发行不包含仓库元数据、私有环境、账号池、历史库或真实业务资产。没有 Git 时执行证据的 codeRevision 可为空，代码指纹仍有效。

## 2. 结构与归属

| 层 | 源码与资源位置 | 责任 |
| --- | --- | --- |
| Core | resources/platform-core-files.json 登记的 Python、test-platform 通用运行时、通用 scripts、platform_config.py、timezone_config.py | 协议、装载、执行、结果、历史与平台工具 |
| 通用组件 | test-platform/common | HTTP、token/header/decoder/envelope 注册点、类型校验等已登记组件 |
| Pack | packs/<id> | 案例、helpers、Adapter、契约、Schema、业务工具、环境默认值及资源分类 |
| 通用界面 | test-platform/panel.html、insights.html、assets | 工作台、诊断、历史和共享主题 |
| 离线与接入样例 | examples/demo_pack、http_pack_template、adapter_recipes | 合成 transport、显式 HTTP 契约及按需复制到 Pack 的配方 |

Core 不直接导入业务实现、不提供业务账号或专属字段回退。所有者以源码归属清单、manifest 和路径校验为准；放入 common 目录不能自动变成通用能力。

## 3. 项目选择与装载顺序

```mermaid
flowchart LR
    Env[独立环境文件] --> Pack[单个 Pack manifest]
    Pack --> Version[归属与协议兼容校验]
    Version --> Bootstrap[bootstrap 注册 Adapter]
    Bootstrap --> Catalog[案例索引]
    Catalog --> Admission[执行容量与资源门禁]
    Admission --> Runner[当前 Pack runner]
    Runner --> Result[案例四态与历史证据]
```

PLATFORM_ENV_FILE 选择环境文件，PLATFORM_PACKS 选择单个 Pack，可选的 PLATFORM_PACKS_ROOT 把 packs 目录指向业务仓库。每个进程只装载一个项目；不同项目用独立环境文件、端口、数据根和证据目录。默认离线面板端口为 8801，生成新项目时显式指定其端口。

案例模块必须导出 SUITES、CATALOG、CAT、RUNNERS、RUNNER_API、exec_case。CAT 由当前 CATALOG 构建；唯一 ID、suite 归属、expect runner、mode 和 API 映射须一致。manifest 或注册机制变更后重启，不能把案例热重载当完整运行时升级。

## 4. manifest 与扩展协议

| 字段或能力 | 职责与约束 |
| --- | --- |
| case_dirs / bootstrap | 声明所属案例目录与启动注册函数，先校验归属再装载 |
| platform_api | min、max_exclusive 使用 major.minor；features 为唯一能力名称数组，不兼容时在 bootstrap 前拒绝 |
| required_environment | 只保存必需配置键名，配置值留在所属项目私有环境文件 |
| config_defaults / config_aliases | 项目默认值及显式兼容；Core 不猜业务变量 |
| resource_pool | enabled、标题、说明、分类、显示字段及维护策略；未启用时隐藏资源入口 |
| panel_services / panel_extension | 当前 Pack 服务与可选 dispatch 路由，startup、execution_options 等 hook |
| catalog_extension | 目录增强、分区、执行前 hook、case_context、运行环境 run_environment 和 reload 清理 |
| cli_tools | 兼容命令对应的所属实现；缺能力报告 incomplete |
| execution_contract_sources | 契约名称到项目路径配置键，用于执行版本指纹 |
| execution_policy | 明确允许隔离的只读案例 ID 与执行时限，不是写操作回滚策略 |

字段的类型与约束以 `resources/pack.schema.json` 为机器可读描述，完整列表见[Pack 清单字段参考](../guides/Pack清单字段参考.md)；装载时仍由注册表校验。

当前平台 API 1.1 声明 request_id、request_receipt_lookup、resource_pool、diagnostics、response_decoder、bounded_queue、history_compare、isolated_readonly、prepared_requests、bounded_attachment_response、capability_adoption、workbench_components、flow_steps。GET /api/platform 返回版本、平台支持能力、当前 Pack 兼容结果和独立的 capabilityAdoption。未声明 platform_api 的旧 Pack 暂按现有协议兼容，体检提示补显式范围；兼容和采用声明均不证明运行或业务正确。

资源池没有必选用户、代理、管理用户、场景或夹具模型。接入者可以定义适合自身项目的分类，也可以完全关闭资源能力。分类标签不能替代业务角色授权，维护建议不能代替真实账号有效性测试。

## 5. 请求、认证与响应契约

ApiSession 使用当前项目的 TokenProvider、RequestAuthProvider、HttpTransport、可选 ResponseDecoder；ResponseEnvelope 提供成功、拒绝、业务码、消息、payload 与信封校验。注册入口位于通用组件，具体 OAuth、签名、请求头、租户、字段与拒绝码实现放在 Pack。

配方覆盖显式登录回调、token 缓存、过期与并发复用、配置化响应信封、分页路径和无损解码。复制到所属 Pack helpers 后按完整包路径导入；不把业务实现追加进 Core。登录失败不回退过期 token，401 不自动重放业务写操作。

先验证原始 JSON 类型，再做数值转换或业务计算。请求、响应 wire 和 DB 分别核实；bool 不能冒充 integer，大整数和金额按项目策略解码与校验。HTTP 200 不证明业务成功，权限拒绝也可能通过自定义业务码表达；须依据明确的业务契约断言，不在 Core 固定码或默认信封。

协议细节见[序列化与反序列化规范](平台序列化与反序列化规范.md)与[Adapter 配方](../../examples/adapter_recipes/README.md)。

API 1.1 增加可选请求准备路径：Adapter 编码 → 冻结目标与 bytes → Adapter 签名 → 默认网络或 prepared transport 原样发送。旧 transport 与默认 JSON 行为继续可用。新路径拒绝重定向，不自动重试写请求；无正文、空正文和 JSON null 分别表示，算法、查询与数值策略不进入 Core。迁移与样例见[请求准备与签名](../guides/请求准备与签名.md)。

## 6. 接入与 Agent 证据闭环

1. 从完整接入手册确认范围、角色、接口、字段与只读证据。
2. create_project_pack.py 生成所属骨架、独立环境模板和测试清单；已确认 GET 契约可使用 --http-contract。
3. project_doctor.py 核对 manifest、版本、环境、目录、端口、必需配置、Adapter 和目录；指定 --mock-case 才执行该离线 smoke。
4. targeted_regression.py 运行本 Pack 的受影响离线组，使用清理后的环境与临时数据。
5. project_tasks.py 以 scope、environment、adapter、mock、regression、real_readonly 记录证据路径和 SHA-256。
6. 独立实例逐例真实验收，生成脱敏报告，再核对恢复与清理。

证据缺失不能完成任务，文件改变或删除会变成 stale。--require-real 将真实验证设为必需；mock 成功不能关闭真实任务。scope 约束真实 case ID，报告不能越界。证据来自可信接入者，平台不将其冒充远端服务的签名证明。

体检不登录、不请求真实业务；ready 仅说明所查接入条件成立。它不代替真实字段、认证、数据有效性或数据库正确性验收。下一步具体命令见[快速接入](../onboarding/QUICKSTART.md)、[完整 Agent 手册](../onboarding/AGENT_INTEGRATION.md)与[操作及证据手册](../onboarding/AGENT_OPERATIONS.md)。

capability_adoption 显式记录 Core 复用、Pack 实现、主动关闭、未配置或不可用，独立保留验证状态和范围。doctor、任务状态、API 和默认页面复用同一投影。能力报告绑定当前声明、平台版本和相关 Adapter 源码，报告或输入改变后失效；旧 Pack 未声明可继续装载，必需能力缺证据为 incomplete。详见[能力采用清单](../guides/能力采用清单.md)。

自定义工作台可组合使用局部反馈、任务恢复、详情弹框、白名单表单、只读列表与精确文本展示组件，沿用现有安全与执行客户端。Pack 保留业务状态解释、作用域、字段投影及排序分页策略。两个不同页面仅为合成示例，见[组件指南](../guides/工作台交互组件.md)。

流程步骤与重跑是可选模块，由 `flow_steps.enabled` 启用，默认关闭；接入方式与边界见[流程步骤与重跑](../guides/流程步骤与重跑.md)。启用后，Pack 还可以登记流程、数据准备项和测试环境，得到同一套流程页，见[通用流程接入](../guides/通用流程接入.md)。

结果可信（`test-platform/trust_kit/`）只用标准库，不导入平台其他模块：门禁判定、被测版本、不稳定案例统计、跑前检查、改错验证、代码行对照和参数表案例。项目差异由 Pack 在 `trust_kit` 登记钩子提供，不登记时行为不变，见[结果可信接入](../guides/结果可信接入.md)。

## 7. 执行容量、去重与停止

进程默认最多同时执行 2 项，后台排队容量 32。PLATFORM_EXECUTION_WORKERS 可配置 1–16，PLATFORM_EXECUTION_QUEUE_LIMIT 可配置 1–1000；修改后重启。后台 FIFO，同步兼容入口共享执行上限，满额时返回 incomplete 且操作未开始。此限制是进程内的，不是跨进程或跨主机全局调度。

工作台以 background=true 提交持久任务，用 executionId 查询终态；查询失败保留标识，刷新后可以恢复查询。requestId 对相同操作和参数去重，冲突拒绝；重试同一标识不会重新调用业务。确认终态后浏览器释放旧标识，下次明确执行生成新标识。

排队取消释放容量；运行中取消先请求停止并等待结果。协作检查点防止新增业务操作，恢复由 Pack 承担。只有 execution_policy 明确列入的 SAFE、无写入开关案例才可独立进程执行；父进程监控超时和取消，必要时终止自有进程组。GET 或 SAFE 标签本身不能证明无副作用，接入者须先核对实现。

已验证的进程组终止环境是 macOS/POSIX；Windows 后代进程树终止未验证。任意未声明隔离的阻塞 runner 不承诺强制终止。写案例不能用强杀冒充回滚，进程隔离也不是运行不受信任代码的安全沙箱。

## 8. 案例状态与任务状态

| 维度 | 状态 | 判断 |
| --- | --- | --- |
| 案例 | passed / failed / skipped / incomplete | passed 对应 ok=True，failed 对应 ok=False，skipped/incomplete 对应 ok=None |
| 任务活动态 | queued / running / cancel_requested | 未到终态，不能宣布通过或已经取消 |
| 任务终态 | done / failed / incomplete / skipped / interrupted / cancelled / timed_out | 调度、执行或停止结论，须同时读取 result 中的案例状态 |

数据库连接池等待超时属于基础设施未就绪，案例记为 incomplete 而不是 failed；连接池是 Core 通用基础设施，归还时用 COM_RESET_CONNECTION 清空会话，详见[数据库连接池指南](../guides/数据库连接池.md)。

cancelled 和 timed_out 是任务生命周期终态。停止后的未完整案例保持 incomplete，而不是把 cancelled 当第五种案例状态。缺配置、未执行或不完整子断言不能算 passed；进程中断不自动重放可能已触发的业务操作。

## 9. 历史、差异与平台 API

历史保存结果、子断言、来源、耗时、Pack、代码指纹、已声明契约指纹和脱敏选项。落盘失败须报告 historySaved=False；代码版本缺失、契约指纹缺失需要明确标记。

GET /api/history/compare?before=1&after=2 比较案例增删、状态、子断言、代码与契约指纹；重复断言标签按出现次序比较，不重新执行。明确属于不同 Pack 的历史拒绝比较；旧历史缺身份或指纹时不推断缺失证据。契约漂移是关联证据，不证明它必然导致某个失败。

| API | 用途 |
| --- | --- |
| GET /api/platform、/api/catalog | 项目、能力、兼容性与目录 |
| POST /api/run-case、/api/run | 单例或套件执行；后台请求返回任务标识 |
| GET /api/execution/queue、/api/execution/job?id=… | 进程容量和持久任务查询 |
| POST /api/execution/cancel | 请求取消所属任务 |
| GET /api/history、/api/history/compare | 历史和两次执行的差异 |
| GET /api/validate | 目录结构诊断 |

这是主要接口索引，不表示所有业务专项路由已启用。可选诊断和资源路由按当前 Pack 能力声明展示，未提供业务能力时不自动加载其他项目实现。

## 10. 发行与已验证范围

export_platform.py 生成独立平台与可选业务包，并记录逐文件 SHA-256。只复制声明的源码、通用测试、主题、说明与合成样例；过滤私有环境、真实账号池、运行库、缓存状态和仓库元数据。交付后运行数据与源代码清单分开，修改发行文件后需刷新清单并核验链接。

2026-10-09 的验收快照：147 项 Python、9 项 JavaScript 定向检查；独立双项目模拟业务 24 项检查；最后发行修复后 9 项发行检查通过。临时真实业务覆盖三类角色、五项只读案例，正向查询、未登录拒绝和角色越权拒绝最终通过；请求去重、隔离执行和历史对比已验证。

首轮临时权限断言不匹配已正确记录为失败，核对业务错误定义后在所属临时 Pack 修正，再重测通过。平台没有加入该业务错误码或真实业务资产。临时 Pack、私有凭据、历史与进程已清理；所检源文件和 Git 状态未改变。认证产生的远端会话与审计按服务策略保留，不宣称删除本地文件等于撤销 token。

这些是有限样本结论，不是整个平台可靠性百分比。真实写入、DB 对账、生产、全量业务案例及其他操作系统未验证；浏览器渐变背景对比度仍有一类自动判定缺口。完整证据见[六项优化及真实只读验收](../reports/six-improvements/进度.md)，不得把 mock 或历史报告中的通过外推到下一业务项目。

## 11. 测试系列与案例结构

平台沿用 R/F/D/E/LIVE 的测试组织方式，各系列的生成与落地规则见[候选案例生成规则](../guides/候选案例生成规则.md)；实际系列、业务断言与写入策略由当前 Pack 提供，不把示例案例数当作业务覆盖。

| 系列 | 目的 | 执行约束 |
| --- | --- | --- |
| R | 只读接口契约、响应结构与分页 | 已确认只读后使用 SAFE |
| F | 查询参数与筛选效果 | 断言须证明筛选实际生效 |
| D | API 与数据库字段、数量、聚合对账 | 先校验响应原始类型，再按项目策略计算 |
| E | 认证、权限、非法参数与边界 | 拒绝行为以项目契约为准 |
| LIVE | 创建、修改、删除及写路径闭环 | 项目明确授权写入范围与恢复契约后执行 |

案例文件位于 Pack 的 `case_dirs`，以完整包路径导入；声明 SUITES、CATALOG、RUNNER_API 与 RUNNERS，并通过 `exec_case` 执行。CATALOG 记录案例 ID、所属 suite、描述、执行模式和 runner；生成的接入案例还须提供 CAT 字典。字段与注册细节见[完整接入手册](../onboarding/AGENT_INTEGRATION.md)。业务认证和响应信封由 Adapter 注册，Core 不猜业务成功码、角色或金额线型。

## 12. 自动化工具与巡检闭环

| 能力 | 通用工具 | 结果与限制 |
| --- | --- | --- |
| 静态契约快照 | oas_from_source.py | 源项目导不出 OAS 时从 Spring MVC 源码只读生成快照；来源标记为低可信，必填与枚举只能当提示 |
| 候选画像 | candidate_profile.py、candidate_rules.py | 查看或按 OAS 统计推荐 Pack 的 candidate_profile；建议须核对后写入 Pack |
| R/F/D/E/LIVE 候选生成 | gen_r_series_candidates.py、gen_f_series_candidates.py、gen_d_series_candidates.py、gen_e_series_candidates.py、gen_live_series_candidates.py | 候选是待审阅输入，不等同于已注册或已通过案例 |
| 接口画像 | gen_interface_profile.py | 依赖当前项目输入，不能仅按字段名猜业务规则 |
| 覆盖评分与异常缺口 | coverage_scorecard.py、contract_element_inventory.py、check_e_coverage_gap.py | 对照 OAS 声明、候选和案例关联查看覆盖范围。静态覆盖不证明业务通过。解读结果见[结果能证明什么](../guides/候选案例生成规则.md#12-结果能证明什么) |
| 目录与 schema 体检 | validate_catalog.py、validate_schema_refs.py | 校验注册和引用，不能替代真实响应验证 |
| Apifox 巡检 | fetch_apifox_oas.py、run_apifox_inspection.py、gen_apifox_coverage_wiki.py | 拉取在线快照、对比已确认基线、分析覆盖并归档报告；默认页面跳过 SAFE 执行 |
| 数据库巡检 | sync_db_schema.py、db_schema_impact_audit.py | 对比线上结构与项目 schema，分析影响并生成修复证据；结构相同不证明业务数据正确 |

以上工具由当前项目的环境、Pack 契约、数据根和报告目录提供输入。Apifox 与数据库巡检是平台内置诊断入口；未配置时明确提示缺项，不能从另一个项目借用凭据或基线。候选生成、用例修复、基线推进和真实执行分开审阅，不自动把契约漂移接受为新正确行为。

## 13. 接口验收工作流与文档阅读

1. 按[快速接入](../onboarding/QUICKSTART.md)建立独立 Pack、环境、数据和端口。
2. 核实接口契约、Adapter 认证、响应原始线型与数据库表示；保留已确认基线。
3. 使用巡检、接口画像、候选与覆盖工具定位缺口，在所属 Pack 注册案例和断言。
4. 运行受影响的定向测试；mock、真实只读、真实写入分别记录，缺证据标记 incomplete。
5. 按[操作及证据手册](../onboarding/AGENT_OPERATIONS.md)保留报告、指纹和交接状态；漂移后重新验证。

白皮书在工作台侧栏独立展示，不属于平台诊断标签页。工作台、白皮书与手册共用分组导航、可关闭工作标签、侧栏宽度与主题设置；白皮书正文目录可跳转各节。文内规范、接入手册与报告链接按 Markdown 文件所在目录解析。首页按模块进入用例，分组地址通过 URL hash 保持，系列筛选、详情展开、后台执行与结果展示属于通用界面。业务专属操作仍由 Pack 提供。

本发行保留通用机制。业务专属场景池、资金操作、造数与压测由所属 Pack 实现；契约版本包的暂存、原子激活和回滚目前尚未迁移，现有指纹不能冒充这项能力。

## 14. 源项目验收与长任务门禁

`agent-gate/` 管两件事：源项目改动之后该测什么（待验收清单），以及交代给 Agent 的长任务必须跑完、拿证据交差（门禁任务）。本节只讲两条入口怎么连成一个闭环，命令与参数见 [agent-gate 说明](../../agent-gate/README.md)。

```mermaid
flowchart TD
    subgraph A[入口一：源项目提交变更]
        A1[源项目提交代码] --> A2[源项目收尾调用本项目影响分析<br/>可选，只读，只提醒]
        A2 --> A3[打开本项目会话<br/>SessionStart 执行 remind]
        A1 -. 没接收尾也照样 .-> A3
        A3 --> A4[算待测案例<br/>新提交影响的案例 − 已通过的运行]
        A4 --> A5{用户选择}
        A5 -->|自己测| A6[面板手动跑<br/>accept 记录验收到哪]
    end
    subgraph B[入口二：用户在本项目发起门禁任务]
        B0[「验收源项目」<br/>可附「可改源码」] --> B1[start：记源项目基线<br/>跑影响分析]
        B1 --> B2[add 清单<br/>覆盖每个提交与必测案例]
        B2 --> B3[逐项执行，done 登记证据<br/>run:运行编号 / file:报告]
        B3 --> B4{想结束：Stop 钩子 check_run}
        B4 -->|未满足，发回同一会话| B3
        B4 -->|全部满足| B5[finish 输出总结]
        B4 -->|到拦截上限| B6[强制放行，结果 ❌<br/>下次 remind 提醒用户]
    end
    A5 -->|开门禁| B0
    A6 --> L[(agent-gate/ledger.jsonl 验收点)]
    B5 --> L
    L -. 下次从验收点往后算 .-> A4
```

### 入口一：源项目变更触发（只提醒）

- 源项目不向本项目投递任务，也不写本项目的任何文件。本项目在会话开始时由 `remind` 读源项目的 Git 提交，自己发现变化。
- 源项目可以在收尾脚本里到本项目目录执行登记的影响分析命令，把必测案例和测试缺口写回源项目自己的报告目录；这一步只提醒，不阻断源项目交付。
- 待测案例每次现算：上次验收点之后的提交影响到的案例，减去平台运行记录里在相关提交之后已经通过的案例。面板手动跑、批量跑、门禁里跑都算；失败或早于相关提交的不算。没有配置影响分析命令时只列新提交。
- 还没有任何验收记录时不计算，先用 `accept --to <提交>` 或门禁任务的 `--range` 设起点。
- `remind` 只提醒，不自动开测。Claude Code 与 Codex 由会话开始钩子执行；Cursor 没有同类事件，按 AGENTS.md 约定在会话开始时自己执行一次。

### 入口二：用户发起门禁任务（强制跑完）

- `start` 记下源项目的 HEAD、分支、未提交改动、引用与 stash 等基线，并把门禁配置存进任务快照。源项目默认只读；「可改源码」只在本次任务、授权路径内有效。
- 清单要覆盖范围内每个提交（不测的用 `skip-commit` 写理由）和每个必测案例（不跑的用 `skip-case` 写理由）。证据优先用平台运行编号，运行里必须包含该项的案例，报通过时它们必须通过。
- Agent 每次想结束，停止钩子执行 `check_run`：没满足就把剩余问题发回同一会话；超过一半的清单项标成需要用户处理时先要求逐项复核；拦截次数达到 `max_continuations`（默认 10）后放行，记为强制停止，结果判 ❌。
- `finish` 输出 ✅ 完成、⚠️ 部分完成或 ❌ 未完成的总结，存档在 `.run/agent-gate/history/`。

### 汇合：验收点

- `accept` 和 `finish` 都写 `agent-gate/ledger.jsonl`。只有 ✅ 且有提交范围时验收点才推进；⚠️/❌ 把缺口写进记录，下次 `pending`、`remind` 继续列出。
- 钩子由 `agent_gate.py install` 写入 `.claude/settings.json`（grok 命令行同读）、`.codex/hooks.json` 和 `.cursor/hooks.json`。
- 门禁和 Agent 在同一个系统用户下运行，只保证改动留痕、用户看得到，防不住存心删改；具体限制见 agent-gate 说明的“已知限制”。

### 本项目接入情况

中性底座没有登记源项目（`sources` 为空），门禁只用于本仓自己的长任务，入口一不生效。派生项目接入时登记源项目并通过 `doctor` 是必备项，由 `project_tasks.py` 的 `source_gate` 任务记录证据，步骤见[完整 Agent 手册](../onboarding/AGENT_INTEGRATION.md)。

## 15. 维护规则

架构以当前源码、归属清单和 manifest 为准；完整流程维护在 onboarding，细节规则维护在架构专题，验收报告保留日期与覆盖范围。平台扩展、版本门禁、状态、执行生命周期、接入工具或发行边界变化时同步更新本白皮书和受影响入口。

文档版本升级不自动升级平台 API，不代表重新完成真实验收。纯文档修订只做链接、代码与声明对照、发行指纹和残留检查，不触发真实接口、全量案例或服务重启。

# TestDock · 测试平台

供任意业务项目接入的独立测试与诊断平台。Core 提供案例目录、执行互斥、后台任务、结果与历史、通用 HTTP、契约校验、可选资源池和界面主题；业务认证、接口规则、数据、契约和案例由项目 Pack 提供。

## 快速体验

支持 macOS 与 Linux；Windows 当前不支持（文件锁和进程隔离依赖 POSIX）。需要 Python 3.9+；JavaScript 回归需要 Node.js 20+。离线 demo 无需数据库或真实账号。

```sh
test -f .env.local || cp .env.example .env.local
./start.sh start
./start.sh status
./stop.sh
```

默认打开 http://localhost:8801/，选择 DEMO-R01 运行本地 mock。`/insights?tab=history` 查看运行历史。配置在本项目 `.env.local`，示例在 `.env.example`。每个 Pack 使用独立数据目录、环境文件和端口。

## 接入项目

首次使用可先读[面向维护者的上手说明](docs/onboarding/HUMAN_QUICKSTART.md)。Agent 从[快速接入入口](docs/onboarding/QUICKSTART.md)与[完整接入手册](docs/onboarding/AGENT_INTEGRATION.md)开始，先生成一个独立的离线项目骨架：

```sh
python3 scripts/create_project_pack.py --id sample_app --name '示例应用' --port 8802
python3 scripts/verify_project_pack.py --pack sample_app --mock-smoke
PLATFORM_ENV_FILE=.env.sample_app ./start.sh start
```

骨架先验收通过，再把项目自己的认证、响应信封、transport、契约和受影响案例接进 Pack，无需修改 Core。生成器不修改真实主业务项目、不复制凭据、不调用网络。常用变体：

- 已有审阅过的只读 GET 契约：加 `--http-contract <契约文件>`，直接生成认证、HTTP 请求和原始 JSON 断言。
- Pack 放在业务仓库而不是平台仓库：加 `--packs-root <业务仓库>/packs`，此后用 `PLATFORM_PACKS_ROOT` 指向它。
- 交付前的端到端自检：`python3 scripts/accept_project_integration.py --report /tmp/integration.json`，只使用本机合成服务。

## 日常检查

```sh
bash scripts/check.sh --group execution --group execution-ui
```

`check.sh` 先跑静态门禁，再跑所选回归组的离线测试；`--group` 换成受改动影响的组。静态门禁依次检查中性发行、Core/Pack 隔离、案例目录结构、代码风格、回归清单和发行摘要清单。

- 不执行全量业务案例。选测组叠加覆盖全部测试模块时门禁会拒绝，应缩小 `--group` / `--file` 范围。
- 代码风格用 ruff，首次使用在隔离虚拟环境执行 `pip install -r requirements-dev.txt`；格式问题用 `python3 -m ruff format .` 修复。`packs/` 下的业务代码和文档示例不在检查范围内。
- 改了源码后发行摘要清单会过期，审阅改动后运行 `python3 scripts/export_platform.py --seal-source`。
- 可选的提交前检查：`ln -s ../../scripts/pre-commit.sh .git/hooks/pre-commit`，只跑静态门禁。
- 离线回归在禁网沙箱里运行。需要本机回环端口的测试登记在 `resources/targeted-regression.json` 的 `loopback_tests`：第一阶段跳过它们，随后在只放行 localhost 的第二阶段沙箱里自动重跑，结果写在报告的 `loopbackPhase`。仍未执行的跳过逐项列在 `unresolvedSkips`，跳过不计为通过。新增此类测试时，用 `PLATFORM_OFFLINE_CONTEXT` 且 `PLATFORM_OFFLINE_LOOPBACK` 不为 1 作为跳过条件，并登记 id 和原因。端到端验收 `accept_project_integration.py` 与 `accept_foundation_extensions.py` 仍需单独运行（都只用本机合成服务）。回环测试和端到端验收会导出平台副本，发行摘要清单过期时会以“摘要不匹配”报错，先刷新摘要再运行。
- 需要数据库能力时在隔离虚拟环境安装 `requirements.txt`，见[数据库连接池指南](docs/guides/数据库连接池.md)；业务 Pack 的依赖由 Pack 自己声明。

门禁的完整规则见[平台执行隔离与任务规范](docs/architecture/平台执行隔离与任务规范.md)的“定向回归门禁”。

## 结果与安全要点

- 案例结果只有四种：passed 通过，failed 失败，skipped 跳过，incomplete 缺条件未完成。未执行和未完成不算通过。
- mock 与真实业务验证分开记录，mock 通过不代表真实接口已验证。
- 面板只监听回环地址，API 请求须带会话 token；写操作还需要启动环境与请求两处显式确认。细节见[面板请求保护](docs/architecture/平台执行隔离与任务规范.md)。
- 执行请求按 `requestId` 去重，重试不会重放业务操作；结果未知时先核验业务状态。

## 文档地图

| 想了解 | 文档 |
| --- | --- |
| 整体架构、Core / Pack / Adapter 边界 | [平台架构白皮书](docs/architecture/TEST_PLATFORM_ARCHITECTURE.md) |
| 项目隔离、外部 packs 目录、有意保留的兼容面 | [平台与项目隔离规范](docs/architecture/平台与项目隔离规范.md) |
| 执行、任务、去重、面板保护、回归门禁 | [平台执行隔离与任务规范](docs/architecture/平台执行隔离与任务规范.md) |
| 请求、响应与数据库三种表示的类型规则 | [平台序列化与反序列化规范](docs/architecture/平台序列化与反序列化规范.md) |
| 资源池与身份池 | [平台资源能力接入](docs/architecture/平台资源能力接入.md)、[平台身份池模型规范](docs/architecture/平台身份池模型规范.md) |
| 接入一个新项目 | [快速接入](docs/onboarding/QUICKSTART.md)、[完整接入手册](docs/onboarding/AGENT_INTEGRATION.md) |
| 体检、证据任务清单、升级、执行队列、历史对比 | [Agent 操作手册](docs/onboarding/AGENT_OPERATIONS.md) |
| 从 OAS 规划 R/F/D/E 案例、声明项目的分页与信封约定 | [候选案例生成规则](docs/guides/候选案例生成规则.md) |
| `pack.json` 的全部字段 | [Pack 清单字段参考](docs/guides/Pack清单字段参考.md) |
| 请求签名、能力采用声明、自定义工作台 | [请求准备与签名](docs/guides/请求准备与签名.md)、[能力采用清单](docs/guides/能力采用清单.md)、[工作台交互组件](docs/guides/工作台交互组件.md) |
| 设计新页面 | [统一 UI 场景规范](docs/guides/统一UI场景规范.md)，或在工作台侧栏打开「UI 场景选型」（`/ui-scenes`） |
| 发行与独立副本升级 | [中性发行与升级](docs/guides/中性发行与升级.md) |
| 长任务的取消、未知回复与清理 | [长任务证据配方](docs/guides/长任务证据配方.md) |
| 历次验收的证据 | [六项优化及真实只读验收](docs/reports/six-improvements/进度.md) |

## 当前限制

- Pack 的原子升级尚不支持。位于外部 packs 目录的 Pack 由其所在仓库发行，平台不为它打包。
- 默认时区固定为 `Asia/Shanghai`。
- Core 内置的契约拉取和数据库巡检分别面向 Apifox 与 MySQL；其他来源须由 Pack 自行适配，目前没有统一的多供应商插件接口。
- 本项目按本机 macOS 定向验收，不配置远端 CI；Windows 不支持。

## 项目名称与版本管理

项目展示名为 TestDock，本地目录名为 testDock；仓库地址为 https://github.com/iNorthward/TestDock。Git 用于源码版本管理，不是平台启动或业务接入的前置依赖。

历史验收报告记录各次验证时的快照，其中“无 Git”证明平台可以脱离仓库元数据运行，不表示当前开发目录禁止初始化 Git。发行工具继续排除 Git 元数据、凭据和运行数据。

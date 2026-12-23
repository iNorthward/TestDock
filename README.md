<div align="center">

<img src="assets/icons/favicon.svg" width="88" height="88" alt="TestDock">

# TestDock

**本地 API 测试与验收平台**

每个业务项目使用一份独立的 TestDock，在自己的工作台运行用例、对比回归结果。

[![License: MIT](https://img.shields.io/badge/license-MIT-16a34a.svg)](LICENSE)
![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-3776ab.svg)
![macOS | Linux](https://img.shields.io/badge/platform-macOS%20%7C%20Linux-52525b.svg)

[English](README.en.md) · [快速开始](#快速开始) · [接入项目](#接入项目) · [文档](#文档)

</div>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/workbench-dark.png">
    <img src="docs/images/workbench.png" width="900" alt="TestDock 工作台。离线用例 DEMO-R01 已通过，预期结果为 status=ready。">
  </picture>
</p>

## 快速开始

先用内置的离线示例跑一条用例。下载代码后，无需安装 Python 第三方包、配置业务账号或连接外部数据库。

**运行环境**　macOS 或 Linux，Python 3.9+、Bash、`curl`、`lsof`、`ps` 和 `seq`。下方命令用 Git 下载代码，已有源码可直接从项目根目录启动。

```sh
git clone https://github.com/iNorthward/TestDock.git
cd TestDock
test -f .env.local || cp .env.example .env.local
./start.sh start
```

1. 打开 [本地工作台](http://localhost:8801/)，在侧栏选择 **Demo · 离线只读样例**。
2. 找到 `DEMO-R01`，单击 **执行**。看到 `passed`，说明模拟的 `GET /health` 返回 HTTP 200 和 `status=ready`。
3. 再执行一次，打开 [回归历史](http://localhost:8801/insights?tab=history)，单击 **对比两次执行**，查看用例状态、断言和契约变化。

示例只读取本地模拟数据。要验证真实服务，需要接入该项目的接口和断言。

```sh
./start.sh status   # 查看示例服务状态
./stop.sh           # 停止示例服务
```

如果 8801 已占用，在 `.env.local` 中修改 `PLATFORM_PANEL_PORT`，重新启动后使用终端显示的地址。

## 什么时候适合用 TestDock

- **项目需要独立的测试环境**。项目通过自己的 Pack 管理认证、接口契约和用例。每个工作台进程只加载一个 Pack，使用独立的环境文件、端口和数据目录。
- **接口契约经常变动**。从 OpenAPI 规划只读契约、筛选覆盖、数据对账和异常处理等候选用例。候选需要补齐样本和断言，才能用于验收。
- **需要解释回归差异**。工作台区分通过、失败、跳过和未完成，支持对比两次运行，也能找出时而通过、时而失败的用例。
- **团队有 AI 编码代理参与**。用 [接入手册](docs/onboarding/AGENT_INTEGRATION.md) 组织项目资产，用 [长任务门禁](agent-gate/README.md) 记录测试范围、证据和未完成项。

## 接入项目

在为该项目准备的 TestDock 副本根目录下，生成离线示例 Pack `sample_app`，验证用例能否加载和执行。

```sh
python3 scripts/create_project_pack.py --id sample_app --name '示例应用' --port 8802
python3 scripts/verify_project_pack.py --pack sample_app --mock-smoke
PLATFORM_ENV_FILE=.env.sample_app ./start.sh start
```

验证输出中的 `mockPassed` 应为 `SAMPLE_APP-R01`。打开 [示例应用](http://localhost:8802/) 即可运行这条用例。停止该项目时使用同一个环境文件。

```sh
PLATFORM_ENV_FILE=.env.sample_app ./start.sh stop
```

生成器会在 `packs/sample_app/` 写入代码，在根目录创建 `.env.sample_app`。请保留本地配置，不要提交真实凭据。

- 已有经确认的只读 GET 接口时，可参考 [契约模板](examples/http_pack_template/contract.example.json)，为新 Pack 指定 `--http-contract`。模板支持配置请求头和原始 JSON 类型检查。
- 希望把用例留在业务仓库时，用 `--packs-root` 指定该仓库下的 `packs/`。生成器会在那里写入 Pack。验证时还需设置 `PLATFORM_PACKS_ROOT`，详见 [接入步骤](docs/onboarding/QUICKSTART.md)。

## 工作原理

```mermaid
flowchart LR
    UI["本地工作台"] --> Core["TestDock Core"]
    Core --> Pack["项目 Pack"]
    Pack --> Mock["本地模拟数据"]
    Pack --> API["被测 API"]
```

**Core** 负责任务调度、执行互斥和结果记录。**Pack** 提供项目专属的用例和断言，其中的 **Adapter** 负责认证、发起请求和解析响应。离线示例走模拟分支。

### 如何判断结果

| 用例状态 | 含义 |
| --- | --- |
| `passed` | 本次执行的断言通过。判断验收范围时还要区分模拟数据和真实服务。 |
| `failed` | 用例执行或断言失败，查看详情定位原因。 |
| `skipped` | 用例被明确跳过，不计入通过。 |
| `incomplete` | 缺少前置条件或未完成执行，结论仍待确认。 |

### 写入和重试

- 工作台按 SAFE 和 LIVE 区分执行范围。LIVE 及标记为需要写入确认的用例须启用 `PLATFORM_ALLOW_LIVE=1`，并由服务端校验确认信息。Pack 自己的写入限制仍然生效。
- 同一项目的任务库保留去重记录时，使用相同 `requestId`、操作和参数重试可复用原任务。复用标识但更改操作或参数会收到 HTTP 409。写请求超时后应先核对业务状态，再决定是否发起新请求。

## 文档

| 目标 | 入口 |
| --- | --- |
| 第一次接入 | [上手说明](docs/onboarding/HUMAN_QUICKSTART.md) · [快速接入](docs/onboarding/QUICKSTART.md) · [完整手册](docs/onboarding/AGENT_INTEGRATION.md) |
| 理解项目结构 | [架构白皮书](docs/architecture/TEST_PLATFORM_ARCHITECTURE.md) · [项目隔离](docs/architecture/平台与项目隔离规范.md) · [Pack 字段](docs/guides/Pack清单字段参考.md) |
| 编写用例 | [候选生成](docs/guides/候选案例生成规则.md) · [请求签名](docs/guides/请求准备与签名.md) · [序列化与类型校验](docs/architecture/平台序列化与反序列化规范.md) |
| 管理资源 | [资源池](docs/architecture/平台资源能力接入.md) · [身份池](docs/architecture/平台身份池模型规范.md) · [数据库连接池](docs/guides/数据库连接池.md) |
| 扩展工作台 | [能力声明](docs/guides/能力采用清单.md) · [交互组件](docs/guides/工作台交互组件.md) · [流程步骤与重跑](docs/guides/流程步骤与重跑.md) · [通用流程](docs/guides/通用流程接入.md) · [结果可信](docs/guides/结果可信接入.md) · [UI 场景](docs/guides/统一UI场景规范.md) |
| 执行和维护 | [执行与去重](docs/architecture/平台执行隔离与任务规范.md) · [Agent 操作](docs/onboarding/AGENT_OPERATIONS.md) · [发行与升级](docs/guides/中性发行与升级.md) |

## 当前限制

- 工作台仅监听本机回环地址。Pack 会执行 Python 代码，请只加载可信来源的 Pack。
- 运行依赖 POSIX 文件锁和进程机制，暂不支持 Windows。平台时区为 `Asia/Shanghai`。
- 内置契约拉取面向 Apifox，数据库巡检面向 MySQL。其他服务由项目自行适配。
- 外部 Pack 由所在仓库发布。当前不支持 Pack 原子升级。

## 反馈与贡献

遇到问题请在 [GitHub Issues](https://github.com/iNorthward/TestDock/issues) 中附上系统版本、复现步骤和脱敏结果。提交代码前请阅读 [贡献指南](CONTRIBUTING.md)。

## 许可证

TestDock 源码采用 [MIT 许可证](LICENSE)。随附字体采用 [SIL Open Font License 1.1](assets/fonts/OFL.txt)，详见 [字体来源](assets/fonts/README.md)。

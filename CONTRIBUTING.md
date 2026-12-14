# 参与贡献

欢迎改进 TestDock。文档修正、最小复现和测试用例都很有帮助。AI 编码代理另请阅读 [AGENTS.md](AGENTS.md)。

## 报告问题

请在 [Issues](https://github.com/iNorthward/TestDock/issues) 中说明系统与 Python 版本、复现步骤、预期结果和实际表现。优先使用内置示例或合成数据。发出前请先去掉日志和截图里的账号、凭据、内部地址及客户信息。

## 基本原则

- **Core 不迁就业务。** 业务认证、契约、案例、helpers、数据和写入策略归所属 Pack；Core 不导入业务实现，也不内置业务字段。修改 Core、Pack、Adapter 或启动配置前，先读[平台与项目隔离规范](docs/architecture/平台与项目隔离规范.md)。
- **不执行全量业务案例。** 只跑受改动影响的定向回归。
- **不猜真实字段。** 接口案例、请求构造和响应校验遵守[平台序列化与反序列化规范](docs/architecture/平台序列化与反序列化规范.md)：先校验原始 JSON 类型，再转换计算。
- **不提交凭据和运行数据。** `.env.local`、账号池、运行历史只留在本机；发行内容不得出现个人路径或源项目名称。

## 开发环境

运行离线示例请先看 [README](README.md#快速开始)。开发使用 Python 3.9+，JavaScript 回归需要 Node.js 20+。离线测试在 macOS 使用 `sandbox-exec`，在 Linux 需要 Bubblewrap（`bwrap`）。

在项目根目录安装开发工具。

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -r requirements-dev.txt
```

只有用到数据库功能时才需要安装 `requirements.txt`，具体见[数据库连接池](docs/guides/数据库连接池.md)。业务 Pack 单独声明自己的依赖。

## 本地检查

先选择受改动影响的回归组。若修改了发行范围内的源码、文档或图片，请先检查改动，再运行 `python3 scripts/export_platform.py --seal-source` 并复核 `resources/platform-distribution-files.json` 的差异。只在维护平台源码时刷新这份清单。

下例适用于同时修改执行逻辑和工作台交互的情况。

```sh
bash scripts/check.sh --group execution --group execution-ui
```

`check.sh` 先跑静态门禁，再跑所选回归组的离线测试；把 `--group` 换成受改动影响的组。静态门禁依次检查中性发行、Core/Pack 隔离、案例目录结构、代码风格、回归清单和发行摘要清单。

- 选测组叠加起来覆盖了全部测试模块时，门禁会拒绝执行，请缩小 `--group` / `--file` 范围。
- 代码风格由 Ruff 检查。仅格式化本次涉及的文件，例如 `python3 -m ruff format path/to/file.py`。`packs/` 下的业务代码和文档里的代码示例不在检查范围内。
- 可选的提交前钩子（只跑静态门禁）：`ln -s ../../scripts/pre-commit.sh .git/hooks/pre-commit`。

### 离线与回环测试

离线回归在禁网沙箱里运行。需要本机回环端口的测试登记在 `resources/targeted-regression.json` 的 `loopback_tests`：第一阶段跳过它们，随后在只放行 localhost 的第二阶段沙箱里自动重跑，结果写在报告的 `loopbackPhase`。仍未执行的跳过逐项列在 `unresolvedSkips`，跳过不计为通过。

新增此类测试时，以"设置了 `PLATFORM_OFFLINE_CONTEXT` 且 `PLATFORM_OFFLINE_LOOPBACK` 不为 1"作为跳过条件，并登记测试 id 和原因。

端到端验收 `accept_project_integration.py` 与 `accept_foundation_extensions.py` 需要单独运行，都只使用本机合成服务。回环测试和端到端验收会导出平台副本，发行摘要清单过期时会报"摘要不匹配"，先刷新摘要再运行。

门禁的完整规则见[平台执行隔离与任务规范](docs/architecture/平台执行隔离与任务规范.md)中的"定向回归门禁"。

## 提交 Pull Request

- 向 `main` 提交 PR。每次聚焦一件事，说明改动动机和影响范围。
- 写明跑了哪些检查、结果如何；未执行或跳过的检查如实写出，不要写成通过。
- mock 验收与真实业务验收分开报告，mock 通过不代表真实接口已验证。
- 新增接入工具时，同时登记 Core 归属和定向回归。

## 关于 Git 与历史报告

Git 只用于源码版本管理，不是平台启动或业务接入的前置条件；发行工具会排除 Git 元数据、凭据和运行数据。`docs/reports/` 下的历史验收报告记录的是各次验证时的快照，其中"无 Git"一类结论只说明平台可以脱离仓库元数据运行。

# 测试目录说明

这里是平台自有的离线测试：Python（unittest）和 Node.js 测试文件。当前分组见 [定向回归清单](../resources/targeted-regression.json)。它们只用合成数据，不连接真实业务服务或数据库。Pack 的测试放在各自的 `packs/<id>/tests/`。

## 找到一个源码文件对应的测试

```sh
python3 scripts/targeted_regression.py --file test-platform/run_history.py --plan
```

输出里的 `groups` 是该文件所属的回归组，`python` / `javascript` 是会被选中的测试。选择规则有两条：

- 同名约定：`x.py` 对 `tests/test_x.py`，`x-y.js` 对 `tests/test_x_y.js`，自动选中。
- 回归组：`resources/targeted-regression.json` 把一组源码映射到一组测试，用于跨模块的行为。

新增源码时优先写同名测试；需要连带其他测试时再把源码加进回归组。`python3 scripts/targeted_regression.py --audit` 会列出没有任何测试覆盖的源码。

## 运行

不要用 `unittest discover` 跑整个目录。按受影响的回归组运行，测试在禁网沙箱和临时数据目录里执行：

```sh
bash scripts/check.sh --group execution
```

需要本机回环端口的测试在禁网阶段跳过，登记在 `loopback_tests` 后由定向回归的回环阶段自动重跑，规则见根目录 [CONTRIBUTING.md](../CONTRIBUTING.md) 的“离线与回环测试”。

## 按评审批次命名的四个文件

下面四个文件以当时的评审批次命名，内容按主题混排。历史验收报告按这些文件名记录证据，所以保留原名，不做拆分：

| 文件 | 实际覆盖 |
| --- | --- |
| `test_audit_fixes.py` | 面板请求保护（Origin、Host、token、请求体）、LIVE 授权、跨线程会话 token、重载与注册表锁、历史脱敏、密码引用；`RealPanelHTTPTests` 用真实回环 HTTP 复核同一批规则 |
| `test_recheck_fixes.py` | 案例目录的手动与自动重载、token 上下文的生命周期、生成的 Pack 文档与体检提示 |
| `test_execution_safety_fixes.py` | 批次执行的写入确认、停止与取消后的结果保留、同步响应与日志的脱敏 |
| `test_db_pool_fixes.py` | 连接池耗尽与依赖缺失记为未完成、会话时区的单一来源、依赖预检、连接池指南的发行 |

其余文件名即其主题。共用的夹具在 `identity_fixtures.py`；`_platform_paths.py` 是各入口目录共有的导入路径引导，见 `platform_paths.py`。

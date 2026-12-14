<div align="center">

<img src="assets/icons/favicon.svg" width="88" height="88" alt="TestDock">

# TestDock

**A local API testing and acceptance platform**

Each project runs its own copy of TestDock. Use the project's workbench to run tests and compare results across runs.

[![License: MIT](https://img.shields.io/badge/license-MIT-16a34a.svg)](LICENSE)
![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-3776ab.svg)
![macOS | Linux](https://img.shields.io/badge/platform-macOS%20%7C%20Linux-52525b.svg)

[简体中文](README.md) · [Quick start](#quick-start) · [Setup](#add-a-project) · [Guides](#guides)

</div>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/workbench-dark.png">
    <img src="docs/images/workbench.png" width="900" alt="The TestDock workbench shows a passing DEMO-R01 case using local mock data.">
  </picture>
</p>

## Quick start

Try the offline demo first. Once you have the source files, it needs no third-party Python packages, service credentials or external database. The interface and detailed guides are in Chinese.

**Requirements**　macOS or Linux with Python 3.9+, Bash, `curl`, `lsof`, `ps` and `seq`. The first two commands use Git to download the project. Skip them if you already have the source directory open.

```sh
git clone https://github.com/iNorthward/TestDock.git
cd TestDock
test -f .env.local || cp .env.example .env.local
./start.sh start
```

1. Open the [local workbench](http://localhost:8801/) and select **Demo · 离线只读样例** in the sidebar.
2. Click **执行** (Run) on the `DEMO-R01` row. A `passed` result means the simulated `GET /health` returned HTTP 200 and the expected `status` of `ready`.
3. Run it again, open [run history](http://localhost:8801/insights?tab=history) and click **对比两次执行** (Compare runs) to see changes in results, assertions and contract fingerprints.

The demo reads local fixtures. To verify a real service, connect your own API and define the assertions your project needs.

```sh
./start.sh status   # Check the demo server
./stop.sh           # Stop the demo server
```

If port 8801 is busy, set `PLATFORM_PANEL_PORT` in `.env.local`, start the server again and use the address printed in the terminal.

## When to use TestDock

- **Give a project its own test environment.** The project's Pack manages authentication, API contracts and test cases. Each workbench process loads one Pack and uses a separate environment file, port and data directory.
- **Keep tests aligned with API changes.** Use OpenAPI to plan coverage for read-only contracts, filters, data reconciliation and error handling. Add fixtures and assertions before using a candidate as an acceptance test.
- **Investigate regressions.** Compare two runs, identify flaky tests and distinguish skipped or incomplete cases from passes and failures.
- **Work with coding agents.** Follow the [integration guide](docs/onboarding/AGENT_INTEGRATION.md) and use the [task gate](agent-gate/README.md) to track scope, evidence and unfinished checks.

## Add a project

From the root of the project's own copy of TestDock, generate an offline sample Pack called `sample_app` and verify that its test case loads and runs.

```sh
python3 scripts/create_project_pack.py --id sample_app --name 'Sample App' --port 8802
python3 scripts/verify_project_pack.py --pack sample_app --mock-smoke
PLATFORM_ENV_FILE=.env.sample_app ./start.sh start
```

Look for `SAMPLE_APP-R01` in the `mockPassed` field. You can also run the case from the [sample workbench](http://localhost:8802/). Use the same environment file to stop this project.

```sh
PLATFORM_ENV_FILE=.env.sample_app ./start.sh stop
```

The generator writes the Pack to `packs/sample_app/` and creates `.env.sample_app` in the repository root. Keep real credentials out of version control.

- For a known read-only GET endpoint, review the [contract example](examples/http_pack_template/contract.example.json) and pass your file with `--http-contract`. The template supports request headers and checks on raw JSON types.
- To keep the Pack in a separate repository, point `--packs-root` to a directory named `packs/` in that repository. The generator writes there. Set `PLATFORM_PACKS_ROOT` for verification as shown in the [setup guide](docs/onboarding/QUICKSTART.md).

## How it works

```mermaid
flowchart LR
    UI["Workbench"] --> Core["TestDock Core"]
    Core --> Pack["Project Pack"]
    Pack --> Mock["Local fixtures"]
    Pack --> API["Service API"]
```

The **Core** schedules work, coordinates access to shared resources and records results. A **Pack** supplies cases and assertions. Its **Adapter** handles authentication, requests and response parsing. The offline demo uses local fixtures.

### Reading results

| Case status | Meaning |
| --- | --- |
| `passed` | The checks passed for this run. Check whether they used fixtures or a live service. |
| `failed` | Execution or an assertion failed. Review the case details. |
| `skipped` | The case was explicitly excluded. It does not count as a pass. |
| `incomplete` | A prerequisite was missing or execution was incomplete. The outcome is unresolved. |

### Writes and retries

- The workbench separates SAFE and LIVE runs. LIVE cases and cases flagged for write confirmation require `PLATFORM_ALLOW_LIVE=1` and server validation of the confirmation. The Pack's write restrictions still apply.
- When the project's job store retains the deduplication record, retrying with the same `requestId`, operation and parameters reuses the original job. Changing the operation or parameters with that ID returns HTTP 409. Check the service state after a timed-out write before sending a new request.

## Guides

The following guides are in Chinese.

| Task | Documentation |
| --- | --- |
| Set up a project | [First steps](docs/onboarding/HUMAN_QUICKSTART.md) · [Pack setup](docs/onboarding/QUICKSTART.md) · [Full guide](docs/onboarding/AGENT_INTEGRATION.md) |
| Understand the platform | [Architecture](docs/architecture/TEST_PLATFORM_ARCHITECTURE.md) · [Isolation](docs/architecture/平台与项目隔离规范.md) · [Manifest fields](docs/guides/Pack清单字段参考.md) |
| Write cases | [Candidates](docs/guides/候选案例生成规则.md) · [Request signing](docs/guides/请求准备与签名.md) · [Serialization](docs/architecture/平台序列化与反序列化规范.md) |
| Manage resources | [Resource pools](docs/architecture/平台资源能力接入.md) · [Identities](docs/architecture/平台身份池模型规范.md) · [Database pools](docs/guides/数据库连接池.md) |
| Extend the workbench | [Capabilities](docs/guides/能力采用清单.md) · [Components](docs/guides/工作台交互组件.md) · [UI patterns](docs/guides/统一UI场景规范.md) |
| Run and maintain | [Execution](docs/architecture/平台执行隔离与任务规范.md) · [Agent operations](docs/onboarding/AGENT_OPERATIONS.md) · [Releases and upgrades](docs/guides/中性发行与升级.md) |

## Limitations

- The workbench listens on loopback only. Packs execute Python code, so load only Packs you trust.
- The runtime uses POSIX file locks and process controls. Windows is unsupported. The platform time zone is `Asia/Shanghai`.
- Built-in contract fetching targets Apifox and database inspection targets MySQL. Projects can adapt other providers in their Packs.
- External Packs follow their own repository's release process. Atomic Pack upgrades are currently unsupported.

## Help and contributions

Use [GitHub Issues](https://github.com/iNorthward/TestDock/issues) for questions and suggestions. Include your OS, steps to reproduce and redacted examples of expected and observed results. Read the [contribution guide](CONTRIBUTING.md) before submitting code.

## License

The TestDock source code uses the [MIT License](LICENSE). Bundled fonts use the [SIL Open Font License 1.1](assets/fonts/OFL.txt). See [font credits](assets/fonts/README.md).

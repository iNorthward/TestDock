# Pack 清单字段参考

> 本页由 `python3 scripts/gen_pack_manifest_reference.py` 从 `resources/pack.schema.json` 生成，请勿手改。

`pack.json` 的全部顶层字段。装载时以 `pack_registry` 的校验为准；schema 描述同一份约定，用于编辑器补全、`project_doctor.py` 的字段检查和本页。未列出的顶层字段会被平台忽略，体检会把它们列为可能的拼写错误。路径类字段写逻辑路径，`packs/<id>/...` 始终指向当前生效的 packs 目录。

在 manifest 顶部加入 `"$schema": "../../resources/pack.schema.json"`（位于平台仓库内的 Pack），多数编辑器即可提供补全与即时校验。

## 顶层字段

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | 字符串 | Pack 标识，必须与所在目录名一致。缺省取目录名。 |
| `display_name` | 字符串 | 界面展示名。缺省为 id。 |
| `default` | 布尔 | 未设置 PLATFORM_PACKS 时是否作为默认项目；同一 packs 目录下最多一个。 |
| `platform_api` | 对象 | 本 Pack 要求的平台协议范围与能力；不兼容时在 bootstrap 之前拒绝装载。未声明的旧 Pack 按现有协议兼容。 |
| `bootstrap` | 字符串 | 启动注册入口 module:function；只注册 Adapter，不联网、不查库。 |
| `case_dirs` | 字符串数组 | 案例目录（逻辑路径，如 packs/&lt;id&gt;/cases），其中的 *_cases.py 会被发现。 |
| `module_order_hint` | 字符串数组 | 案例模块的展示顺序提示；不改变归属。 |
| `navigation` | 对象数组 | 导航树；节点 id 在 Pack 内唯一，案例 suite.parent 须对应其中的节点。 |
| `config_defaults` | 对象 | 非秘密的项目默认配置，键为环境变量名、值为字符串；不得声明 PLATFORM_PACKS 或 PLATFORM_ENV_FILE。 |
| `config_aliases` | 对象 | PLATFORM_* 键到本项目兼容键名的显式映射；新接入不需要。 |
| `required_environment` | 字符串数组 | 本项目必需的环境键名（只写名称，值留在私有环境文件）。 |
| `optional_environment_checks` | 对象数组 | 可选配置检查，只展示键名。 |
| `execution_contract_sources` | 对象 | 契约名称到项目路径配置键的映射，用于执行版本指纹。 |
| `execution_policy` | 对象 | 只读案例的进程隔离策略；不是写操作回滚策略。 |
| `catalog_policy` | 对象 | 可选的目录规范；缺省不强制业务命名。 |
| `case_doc_exceptions` | 对象 | 案例编号到保留差异原因的映射；不是跳过错误的通用通道。 |
| `regression_manifest` | 字符串 | 本 Pack 的定向回归清单（逻辑路径），须位于 Pack 目录内。 |
| `panel_html` | 字符串 | 可选的项目自有面板页面（逻辑路径）；缺省使用共享工作台。 |
| `panel_services` | 对象 | 面板扩展可用的服务：名称到模块的映射。 |
| `optional_panel_services` | 字符串数组 | 允许缺失的 panel_services 名称；模块内部异常不会被隐藏。 |
| `shared_core_services` | 字符串数组 | 引用平台通用服务的 panel_services 名称；其模块须为 run_history、identity_pool、platform_config 或 timezone_config。 |
| `panel_extension` | 字符串 或 字符串数组 | 面板扩展工厂 module:factory，可为数组。 |
| `catalog_extension` | 字符串 或 字符串数组 | 目录扩展工厂 module:factory，可为数组。 |
| `cli_tools` | 对象 | 通用命令别名到本 Pack 实现模块的映射；缺少时对应工具报告 incomplete。 |
| `flow_steps` | 对象 | 可选的流程步骤模块：看步骤与报文、从历史重跑，面板扩展提供 flow_registry() 时还有通用流程页；缺省关闭。 |
| `trust_kit` | 对象 | 可选的结果可信钩子，值为本 Pack 内的 module:name；不登记就没有对应能力，其他行为不变。 |
| `diagnostic_capabilities` | 枚举数组 | 启用的可选诊断入口。 |
| `adapter_files` | 字符串数组 | 位于 Pack 目录之外、归本项目所有的源码文件（逻辑路径）；不能声明 Core 文件。 |
| `compatibility_files` | 字符串数组 | 旧裸名导入的兼容入口文件；不得是 Core 文件或凭据。 |
| `distribution_excludes` | 字符串数组 | 打包发行时排除的文件模式（相对 Pack 目录）。 |
| `resource_pool` | 对象 | 可选资源池；缺省关闭，关闭时不得声明分类。 |
| `identity_pool_file` | 字符串 | 资源池数据文件，相对 Pack 目录且不得逃出。缺省 data/identity_pool.json。 |
| `identity_requirements` | 对象 | 各分类所需的角色与场景声明；结构由资源池分类决定。 |
| `identity_registration_policy` | 对象 | 登记限制。 |
| `identity_alias_policy` | 对象 | 别名来源策略；为空对象表示不使用。 |
| `identity_password_policy` | 对象 | 密码策略。 |
| `module_metadata` | 对象 | 案例模块名到展示元数据（如 label）的映射。 |
| `e_series_role_map` | 对象数组 | 异常候选的路径前缀到端角色映射。每项可用 auth_headers 声明 token 或签名头、tenant_headers 声明租户头，两者分别为不区分大小写的头名数组，按该前缀的 auth_scheme 和 tenant_isolation 生效。 |
| `e_series_public_path_segments` | 字符串数组 | 视为公开接口的路径片段。 |
| `e_series_public_operations` | 字符串数组 | 逐接口声明的公开接口清单，写作 "GET /path" 或 "/path"（任意方法）；适用于公开与否没有路径规律的项目。 |
| `candidate_profile` | 对象 | 候选生成器使用的项目约定；未声明的字段使用平台默认值。可用 scripts/candidate_profile.py --suggest 按 OAS 统计后核对填写。 |
| `wire_profile` | 对象 | 逐字段线型画像：字段在请求、响应、DB 三种表示下的类型与空值表示，供 R 候选与 wire_profile.check_wire / check_db_row 断言使用；越具体的规则越优先（逐接口 &gt; 路径正则或表 &gt; 全局，精确字段 &gt; 字段名正则），同级结论不同即冲突。可用 scripts/wire_type_profile.py --suggest 按 OAS 与样本统计后核对填写。 |
| `capability_adoption` | 对象 | 平台能力的采用方式声明；声明不等于运行验证。 |
| `error_contract` | 对象 | 分层错误契约：网关、框架、业务三层失败响应各自的识别方式与语义类别；E 候选与 security_helpers 据此判定「被正确拒绝」。判定时按 business → framework → gateway 找第一个 body 形状吻合的层，再按该层规则定类别。可用 scripts/error_contract_profile.py --suggest 按 OAS 与样本统计后核对填写。 |

## `platform_api` 的字段

| 字段 | 说明 |
| --- | --- |
| `min` | 最低平台 API 版本，major.minor。 |
| `max_exclusive` | 不兼容的首个平台 API 版本，major.minor，须大于 min。 |
| `features` | 必须由平台提供的能力名称，不得重复。 |

## `execution_policy` 的字段

| 字段 | 说明 |
| --- | --- |
| `isolated_case_ids` | 已确认无业务写副作用、允许在独立进程执行并可被强制终止的 SAFE 案例 ID。 |
| `case_timeout_seconds` | 隔离进程的执行时限（秒），缺省 30。 |

## `catalog_policy` 的字段

| 字段 | 说明 |
| --- | --- |
| `group_tokens` | 案例 group 标签必须包含的标记之一。 |
| `require_readonly_baseline` | 是否建议每个接口先有 R 只读基线。 |

## `flow_steps` 的字段

| 字段 | 说明 |
| --- | --- |
| `enabled` | 是否启用。 |

## `trust_kit` 的字段

| 字段 | 说明 |
| --- | --- |
| `legacy_environment` | 返回一个环境名（文字）：门禁只认这个环境的运行记录，没写环境的旧记录也归它。不登记就不按环境名筛选。 |
| `source_version` | current(case_ids) 返回 (40 位提交号, 来源名)，证明不了返回 None；写进每条运行记录，门禁据此核对被测版本。 |
| `preflight` | 返回 trust_kit.preflight.Plan：跑前要检查什么、冒烟跑哪些案例。 |
| `proof` | 返回改错验证宿主的类或工厂函数，由项目的命令入口调用。宿主负责导出源码副本、启动、跑案例、停止，需要的方法见 trust_kit/proof.py。 |
| `coverage` | 返回 trust_kit.coverage.Measurement 和报告目录，用来列出改了但没执行到的代码行。 |

## `resource_pool` 的字段

| 字段 | 说明 |
| --- | --- |
| `enabled` | 是否启用资源入口。 |
| `title` | 入口标题。 |
| `description` | 入口说明。 |
| `categories` | 资源分类。 |
| `relationship_fields` | 表示资源间关系的字段名。 |

## `identity_registration_policy` 的字段

| 字段 | 说明 |
| --- | --- |
| `existing_only` | 只能登记既有身份的分类。 |

## `identity_alias_policy` 的字段

| 字段 | 说明 |
| --- | --- |
| `category` |  |
| `role` |  |
| `source_kind` |  |

## `identity_password_policy` 的字段

| 字段 | 说明 |
| --- | --- |
| `default_categories` | 使用默认密码引用的分类。 |

## `candidate_profile` 的字段

| 字段 | 说明 |
| --- | --- |
| `page_params` | 页码参数名；默认 current。 |
| `size_params` | 每页条数参数名；默认 size。 |
| `cursor_params` | 游标分页的游标参数名（如上一页最后一条的 id）；声明后生成游标前进与游标滥用候选，不按页码越界处理。 |
| `sort_params` | 排序参数名；匹配时不区分大小写。 |
| `page_records_fields` | 分页响应中记录数组的字段名；默认 records。 |
| `page_total_fields` | 分页响应中总数的字段名；默认 total。 |
| `envelope_fields` | 统一响应信封的全部顶层字段；响应声明了全部字段才按信封处理。默认 success、code、msg、data。 |
| `envelope_data_field` | 信封中承载业务数据的字段名，必须出现在 envelope_fields 中；默认 data。 |
| `read_post_paths` | 用 POST 提交筛选条件的查询接口路径正则；匹配的 POST 按读接口生成 R/F/D 候选，E 不再按写接口生成。 |
| `exclude_paths` | 不生成 R/F/D 候选的路径正则。 |
| `owner_id_params` | 表示数据归属的资源 id 参数名，用于水平越权候选；追加在通用归属名词之上。 |
| `fuzzy_params` | 按模糊匹配生成筛选候选的参数名。 |
| `exact_params` | 按精准匹配生成筛选候选的参数名。 |
| `element_waivers` | 契约要素豁免。每项含 element（精确要素 ID 或完整匹配正则）和非空 reason；盘点时核对整份快照，未命中报错。 |
| `active_write_path_words` | 路径中表示活跃写入数据的词；命中的对账候选附带稳定窗口或重试提醒。 |

## `wire_profile` 的字段

| 字段 | 说明 |
| --- | --- |
| `rules` | 线型规则；每条含 direction、field 或 name、wire（db 为 db_type）、empty、evidence，可选 id、operations 或 path（db 为 table）、enum。 |

## `capability_adoption` 的字段

| 字段 | 说明 |
| --- | --- |
| `version` | 声明格式版本。 |
| `items` | 能力标识到采用声明的映射。 |

## `error_contract` 的字段

| 字段 | 说明 |
| --- | --- |
| `description` | 说明。 |
| `gateway` | 网关层（如 HTTP 401/403/429/502 与网关自有 body）；常只靠 HTTP 状态识别，可不写 body_fields。 |
| `framework` | 框架层（参数绑定与反序列化失败、方法不支持、路由 404 等框架默认错误 body）。 |
| `business` | 业务层（统一信封里的业务码与消息，含 HTTP 200 + 业务失败码的风格）。 |
| `success` | 成功的判定：{http_status?, field?, equals?}；未声明时用 Adapter 信封的 is_ok，再不行按 2xx。 |
| `expectations` | 按候选 kind 改写期望：{"no_token": {"categories": [...], "layers": ["gateway"]}}。 |
| `leak_patterns` | 在平台默认之外追加的泄露识别正则（堆栈、内部异常）。 |

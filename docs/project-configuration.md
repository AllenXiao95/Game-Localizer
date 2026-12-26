# `project.yaml` 配置说明

**中文** | [English](en/project-configuration.md)

## 在 Web 和 Tauri 中修改

用本机可写的 Dashboard 或 Tauri 打开游戏，从侧栏进入「项目配置」。新项目可以先在「翻译记忆库」接入已有汉化。已有译文足够时，无需配置模型即可构建。

1. 在「模型服务」中填写兼容 OpenAI 的服务根地址、模型 ID 和密钥环境变量名。可展开调整并发、超时、温度和令牌上限。密钥和打包密码只放在系统环境或任务指定的 `.env` 文件中。更改系统环境变量后需重启程序以继承新值。
2. 在「项目与资源」中设置显示名称、游戏版本和资源目录。多环境项目只修改当前环境的资源目录，其余设置由该项目各环境共享。「翻译记忆库」控制跨坐标复用策略。「构建输出」控制后续 ZIP 的命名、目录、压缩和加密。
3. 点击「验证更改」，核对差异和当前环境的翻译计划。先看 TM 命中、资源内译文和待译数量，再决定是否保存。验证和保存都不会请求模型或写入 TM。资源不可用时无法修改资源目录或复用策略。
4. 队列空闲时点击「保存并应用」。当前实例会更新各环境的配置并清除旧预检。回到「新建翻译任务」，核对任务预设与临时覆盖值，重新预检。其他已打开的实例请重新打开项目。

在「模型服务 → 本地分词器」中可以选择缓存中的仓库或输入仓库 ID，留空使用内置估算器。项目初始化、修改服务端模型 ID、选择分词器或更改版本时，页面会按当前 `provider.tokenizer` 的仓库和版本校验本地缓存，实际加载分词器并测试编码。切换分词器会清空旧版本，留空按 `main` 解析。服务端模型 ID 不会覆盖分词器选择。

自动检查只读本地缓存。缺失或不完整时，核对仓库 ID 和版本，点击「下载分词器」。程序只将所选版本的分词器文件下载到当前项目配置的缓存目录，随后自动重新加载并测试编码。下载不会保存表单、修改 TM 或获取模型权重。下载失败可直接重试，手动补齐缓存后也可点「重新检查」。

已保存「仅使用本地缓存」时，需要先切换到「缓存缺失时允许下载」并保存配置。运行环境启用离线模式时下载也会禁用。纯 TM 构建仍可继续。只有出现待译内容时，任务预检才会按加载策略初始化分词器。

保存前会将原文件备份到项目的 `.localizer/config-backups/`。如需恢复，请关闭该项目，用页面提示的备份还原原配置文件，再重新打开。若文件在外部被改动，请重新读取，运行配置不一致时需重新打开项目。

页面保留项目 ID、语言对、TM 路径和质量门。适配器、发布目标等高级设置仍在 YAML 中维护。含锚点、别名或待修改的多行标量时，请直接编辑配置文件。

## 阅读方式

`project.yaml` 描述“翻译什么、用什么规则和模型、把结果放哪里”。它不保存 API 密钥，也不保存运行状态。

配置使用严格 schema：未知字段、拼错字段和不合法组合会在 `validate-config` 阶段报错。所有相对路径均以 `project.yaml` 所在目录为基准。

先从 [`projects/example/project.yaml`](https://github.com/AllenXiao95/Game-Localizer/blob/master/projects/example/project.yaml) 复制，再按本文修改。不要一开始就启用远端发布、AES 或旧系统迁移等高级能力。

## 一份可读的最小配置

```yaml
schema_version: 1

project:
  id: my-project             # 稳定机器标识；建库后不要随意修改
  name: My Project           # 展示名称
  game_version: 1.0.0        # 游戏/资源版本；不要写开头的 v

paths:
  source: ./source           # 原始资源，只读输入
  workspace: ../../var/my-project/workspace
  output: ../../var/my-project/output

languages:
  source: en-US
  target: zh-Hans

resources:
  adapters:
    - type: gettext
      include: ["**/*.po", "**/*.mo"]
      exclude: []
      options:
        layout: standard
        empty_source: skip
        source_filter: all

prompt:
  template: ./prompt.md
  background: ./background.md

glossary:
  file: ./glossary.yaml
  auto_discovery: candidate_only

rules:
  file: ./rules.yaml

provider:
  type: openai_compatible
  base_url: https://api.example.com/v1
  api_key_env: LOCALIZER_API_KEY
  model: provider-model-name
  concurrency: 4
  timeout_seconds: 120
  context_window: 32768
  max_output_tokens: 4096

tm:
  database: ../../var/my-project/localizer.sqlite
  global_exact_match: reviewed_only
  commit_policy: quality_gate

workflow:
  mode: local

build:
  format: zip
  release_channel: stable
  artifact_prefix: localization
  compression: deflate
  encryption: none

publish:
  targets:
    - type: local
      destination: ../../releases/my-project
      versioned_prefix: true
```

## 配置字典

### `schema_version`

| 字段 | 必填 | 语义 |
| --- | --- | --- |
| `schema_version` | 是 | 当前只能为 `1`。它是配置格式版本，不是游戏版本。 |

### `project`

| 字段 | 必填 | 语义 |
| --- | --- | --- |
| `id` | 是 | 项目的稳定 ID，参与 TM 坐标。开始积累 TM 后修改它会让旧记录无法按原坐标命中。 |
| `name` | 是 | 面向人的展示名称，不参与路径和 TM 身份计算。 |
| `game_version` | 是 | 本轮资源/游戏版本，进入制品元数据和发布身份。允许字母、数字、点、横线、下划线；不要以 `v` 开头。 |

Dashboard 的新任务表单按当前项目和资源环境读取最近使用的版本，将末尾数字加一并保留前导零，例如 `1.44.0.009` → `1.44.0.010`。首次使用或没有可递增的历史版本时，表单使用 `project.game_version`。手动填写和显式选择的预设优先。

### `paths`

| 字段 | 必填 | 语义 |
| --- | --- | --- |
| `source` | 二选一 | 单资源目录。简单项目优先使用。 |
| `sources` | 二选一 | `变体名: 目录` 映射，用于正式/测试、渠道或平台等并行资源。 |
| `default_variant` | 否 | 未传 `--variant` 时默认选择的 `sources` 键。多个变体且无默认值时必须在命令行选择。 |
| `workspace` | 是 | checkpoint、运行状态、报告、备份等中间数据的根目录。 |
| `output` | 是 | 渲染后的资源、preview/release 制品及 manifest 的根目录。 |

`source` 与 `sources` 至少提供一个。使用 `sources` 后，各变体的 workspace/output 自动放到同名子目录，但 TM、术语和规则仍共享。

### `cache`

| 字段 | 默认值 | 语义 |
| --- | --- | --- |
| `root` | `../../var/cache` | 可再生成缓存的根目录；Hugging Face 快照放在其 `tokenizers` 子目录。 |
| `scope` | `shared` | 缓存归属提示，可为 `shared` 或 `project`。当前路径隔离仍由 `root` 决定；选择 `project` 时应同时给该项目独立的 `root`。 |

缓存不应提交到 Git。

### `environment`

| 字段 | 默认值 | 语义 |
| --- | --- | --- |
| `dotenv_files` | `[]` | 显式加载的 `.env` 文件列表。 |
| `auto_discover` | `false` | 从配置目录向仓库根方向查找 `.env`。 |
| `override_existing` | `false` | `.env` 是否覆盖进程中已存在的环境变量。建议保持 `false`。 |

YAML 中所有 `*_env` 字段都只能写大写环境变量名，例如 `LOCALIZER_API_KEY`，不能直接写密钥。

### `languages`

| 字段 | 必填 | 语义 |
| --- | --- | --- |
| `source` | 是 | 源语言 locale，例如 `en-US`。用于 TM 元数据和语言规则选择。 |
| `target` | 是 | 目标语言 locale，例如 `zh-Hans`。 |

locale 是项目语义，不会自动决定某个资源适配器的目录布局；特殊目录映射在 adapter `options` 中配置。

### `resources.adapters[]`

通用字段：

| 字段 | 默认值 | 语义 |
| --- | --- | --- |
| `type` | 无 | 已注册适配器名：`gettext`、`paratranz_json` 或 `paradox_yml`。 |
| `include` | `["**/*"]` | 相对于 source 的包含 glob。 |
| `exclude` | `[]` | 排除 glob，适合忽略备份、临时或不应翻译的文件。 |
| `options` | `{}` | 适配器专属选项，未知字段同样会报错。 |

Gettext 选项：

| 字段 | 默认值 | 语义 |
| --- | --- | --- |
| `layout` | `standard` | `standard` 表示 `msgid` 是源文、`msgstr` 是译文；`keyed_source` 表示 `msgid` 是稳定键、`msgstr` 是待翻译源文。 |
| `empty_source` | `skip` | 源文为空时跳过；设为 `error` 则把它当配置/数据错误。 |
| `source_filter` | `all` | `all` 处理所有源文；`cyrillic_without_cjk` 是旧兼容过滤策略，通用项目通常不应启用。 |

ParaTranz JSON 选项用于映射 `key_field`、`source_field`、`translation_field`、`context_field`、`stage_field`、`id_field`。前三个字段名必须互不相同。

Paradox YAML 的 `locale_folders` 是 `locale: 安全目录名` 映射，用于项目目录名与标准 locale 不一致的情况。

### `prompt`

| 字段 | 必填 | 语义 |
| --- | --- | --- |
| `template` | 是 | 项目级翻译要求：目标语言、语气、专名和格式约束。流水线会在其外部组装批次数据。 |
| `background` | 否 | 世界观、UI 场景、角色关系等背景。不要放凭据或会频繁变化的运行数据。 |
| `tm_references` | 否 | 默认 `disabled`。设为 `reviewed` 后，允许将本项目已审核的相似原文与译文发送给模型服务。 |
| `reference_limit` | 否 | 每批最多引用的译文对数，默认 3，范围 1–8。 |
| `reference_tokens` | 否 | 每批参考内容的 Token 上限，含说明文字。默认 384，范围 1–2048。 |
| `neighbor_context` | 否 | 默认 `disabled`。`same_group` 允许发送同一文件、同语言对、相同语境或分组中相邻的待译原文。 |

相邻上下文只取当前批次以外的待译原文。过滤条目、已复用的译文和含已知占位标记的相邻原文会跳过。程序先放必要输入和术语，再放已审核示例，最后给相邻原文最多 256 Token。空间不足时直接省略，修复请求不附带两类参考。启用前请确认允许模型服务接收这些原文。

提示词应明确要求保留占位符，但不要在这里复制整份术语表；术语应由 `glossary.file` 结构化维护。

Web 和 Tauri 都可在 **项目配置 → 翻译记忆库 → 待译条目的 TM 参考** 中调整这些设置。使用外部模型服务前，请确认项目允许共享参考原文和译文。关闭参考后，TM 仍在本地正常匹配。

1. 先按原有策略匹配 TM 和资源内译文。没有待译条目时，构建无需调用模型，也无需加载分词器。
2. 对待译条目，系统按原文、语言、文件范围和排除规则选择已审核术语，并带上可用的 PO 场景、复数序号或 JSON 上下文。避免在这些字段中填入密钥。
3. 开启参考后，系统从当前资源中挑选同一项目、同一语言对、原文仍匹配且通过 QA 的正式审核译文。优先选取相似措辞及相同文件或场景的例句。已隔离、撤销、未审核或存在冲突的译文不作为参考。参考不会增加 TM 命中数，也不会自动写回。
4. 先给待译文本和必要约束分配预算，剩余空间不足时省略参考。内容检查失败时，仅对失败条目重试一次，并提示具体原因。空间有限时先省略上次的错误译文。重试仍失败的条目保留在 QA 结果中。

### `glossary`

| 字段 | 默认值 | 语义 |
| --- | --- | --- |
| `file` | 无 | 术语 YAML 路径。即使没有术语，也应提供 `schema_version: 1` 和空 `terms`。 |
| `auto_discovery` | `candidate_only` | `candidate_only` 表示自动发现结果只能作为候选，不能自动晋升为强制术语；`disabled` 关闭候选发现策略。 |

术语自身可声明 exact/word 匹配、locale、审核状态、来源及可选路径 scope。参考 [`projects/example/glossary.yaml`](https://github.com/AllenXiao95/Game-Localizer/blob/master/projects/example/glossary.yaml)。

### `rules`

`file` 指向 QA、过滤和规范化规则。空规则文件至少包含：

```yaml
schema_version: 1
```

可配置源语言残留画像、允许保留词、按 adapter/path/key/source 过滤的条目，以及按 adapter/path 生效的规范化正则。参考 [`projects/example/rules.yaml`](https://github.com/AllenXiao95/Game-Localizer/blob/master/projects/example/rules.yaml)。过滤规则会让命中项不送模型也不参与 QA，应谨慎使用。

### `provider`

| 字段 | 默认值 | 语义 |
| --- | --- | --- |
| `type` | `openai_compatible` | 当前唯一 provider 类型。 |
| `base_url` | 无 | API 根地址，程序会追加 `/chat/completions`。不要把完整的该端点重复写两次。 |
| `api_key_env` | 无 | API 密钥所在的环境变量名。 |
| `model` | 无 | 服务端模型 ID。 |
| `temperature` | `0.3` | 请求温度。稳定翻译通常保持较低。 |
| `timeout_seconds` | `120` | 单次请求超时秒数。 |
| `concurrency` | `4` | 多文件按文件并行，只有一个待译文件时按批次并行。实际最多 64 路。按原顺序汇总，由主线程提交 TM。 |
| `run_request_limit` | 自动 | 每次运行最多提交的模型请求数。留空时取 `max(16, 8 × 需模型处理的词条数)`。 |
| `run_token_limit` | `1000000` | 整次运行的输入与输出总预算。所有工作线程、拆批和重试共享。正整数。 |
| `rpm` / `tpm` | 空 | 预留的请求/Token 限额字段。当前 runner 尚未把它们接入限流器，不能把填写它们当作已生效的供应商限流保护。 |
| `context_window` | `32000` | 模型总上下文窗口，用于本地组批。 |
| `max_output_tokens` | `4096` | 每次请求最大输出 token，必须小于 `context_window`。 |
| `custom_parameters` | `{}` | 合并到请求 JSON 的供应商扩展参数，例如 `top_p`。不能覆盖 model/messages/max_tokens/temperature 等框架字段，也不能包含凭据。 |

#### 执行预算与恢复

Web 和 Tauri 在 **项目配置 → 模型服务 → 并发与生成参数** 编辑上述上限。每次请求先预留估算输入与 `max_output_tokens`。并发预留占满时等待，剩余额度无法容纳单次请求时停止该请求，未完成条目标记 `budget_exceeded`，已成功的条目保留。假设上限 10,000，输入估算 700，最大输出 4,096，两个请求可同时预留 9,592。若第一个请求报告输入 700、输出 300，它最终扣减 1,000，余下请求可以继续竞争剩余额度。

服务缺少完整用量或传输失败时按预留扣减。运行详情列出扣减数、估算请求数、断点命中和累计请求耗时。并发时累计请求耗时可能长于实际等待时间。分词差异、服务端额外开销或断点落盘失败都可能造成偏差。需要金额硬上限时请同时设置服务商账户限额。

恢复同一运行会计入断点中已记录的请求和用量。只有源文、语言、模型、规则、模板及关联术语、示例、相邻原文等输入摘要匹配的成功条目才能直接恢复。旧断点缺少摘要时可能重译。显式从父运行重建仍使用原有的父子运行复用规则。新运行的额度独立。全部命中 TM 时无需模型、密钥或分词器。

可选 tokenizer：

```yaml
provider:
  tokenizer:
    type: huggingface
    model: organization/tokenizer-repository
    revision: pinned-revision
    local_files_only: false
```

保留这个块就必须安装 `.[tokenizer-huggingface]`。`model` 是 tokenizer 身份，与上面的服务端 `model` 独立；删除整个块则使用保守估算器。

`revision` 省略、设为 `null` 或留空时使用仓库默认分支 `main`；指定 commit 或 tag 时按该版本加载。切换 tokenizer 仓库后需要下载对应文件，旧模型的缓存不会自动复用。

程序优先加载指定模型与版本的本地缓存；缓存齐全时，即使 `local_files_only: false` 也不会联网。缺少缓存时允许下载；如果 `hf-mirror.com` 加载失败，会自动通过显式端点尝试 `https://huggingface.co`，只补齐同一模型与版本的 tokenizer 文件，不下载模型权重，也不修改进程的 `HF_ENDPOINT`。官方源成功后从本地快照加载；两处都失败会在错误中分别报告原因。自定义 Hub 不会自动切换到官方源。

日常使用建议保留 `local_files_only: false`，便于更换模型时自动下载；`true` 表示严格离线，缓存缺失时必须先手动补齐或改回 `false`，不会触发官方源回退。设置 `HF_HUB_OFFLINE` 或 `TRANSFORMERS_OFFLINE` 也会禁止回退。更换 tokenizer 仓库时应同时更新或清空旧的 `revision`，避免把旧仓库的 commit 用于新仓库。

### `tm`

| 字段 | 默认值 | 语义 |
| --- | --- | --- |
| `database` | 无 | SQLite 文件路径。首次写流程自动创建。 |
| `global_exact_match` | `reviewed_only` | 跨坐标相同源文复用策略。`disabled` 禁用；`reviewed_only` 只复用人工审核记录；`reviewed_or_legacy_converged` 还允许已收敛的旧记录。 |
| `context_policy` | 已有配置缺省 `classic` | 新建项目写入 `contextual`。语境校验仅收紧已启用的跨坐标复用。 |
| `commit_policy` | `quality_gate` | 当前唯一策略：机器结果通过质量闸门后才成为正式 TM。 |

同一个 SQLite 可以给同项目的多个资源变体使用，但不建议让不同 `project.id` 共用同一条无治理的数据库路径。

在 **项目配置 → 翻译记忆库** 切换策略并验证，可在同一份资源和 TM 上对照两种方案的命中与待译数。保存前不会切换。切回 `classic` 即可恢复兼容策略，TM 表结构和已审核记录保持不变。

同坐标且源文指纹一致的记录优先。`contextual` 比较显式语境，其次看相同适配器下的完整键、父级分组或简单键移动。键结构只能作为启发式证据。语境缺失或冲突、跨组、只有旧库共识时，相应条目进入待译，不把可疑译文发给模型。已审核同文存在异译或目标校验失败时，先在 **翻译记忆库 → 接入已有汉化** 核对当前坐标并导入已审核译文，再重新预检。配置对比、接入预检和[离线评测](m8-evalcase-v1-contract.md)均不会调用模型。

### `quality_gate`

`legacy_debt_baseline` 是可选的历史问题基线文件。未配置时，release 对所有新增 error 零容忍。配置后也不会放过本次机器翻译产生的新 error，只允许明确登记的存量债务暂时存在。

### `workflow`

本地项目使用：

```yaml
workflow:
  mode: local
```

`paratranz` 模式还要求 `project_id`、`token_env`，可声明 `minimum_release_stage` 和 `sync.dry_run_by_default/delete_policy`。当前仓库只有配置模型和离线同步组件，在线 API 客户端尚未实现，因此新项目不要把它当作可直接运行的在线工作流。

### `build`

| 字段 | 默认值 | 语义 |
| --- | --- | --- |
| `format` | `zip` | 当前只支持 zip。 |
| `release_channel` | `local-release` | 写入构建元数据的发布通道名，如 stable/beta。 |
| `variant` | 空 | 公开制品身份中的变体名；与 `paths.sources` 的资源变体不是同一概念。 |
| `artifact_prefix` | `i18n` | 制品文件名前缀。 |
| `compression` | `deflate` | `deflate`、`lzma` 或 `stored`。兼容优先选 deflate。 |
| `encryption` | `none` | `none` 或 `aes256`。AES 需要 `.[artifact-aes]`。 |
| `password_env` | 空 | AES 密码的环境变量名；仅在 `aes256` 时允许。 |
| `archive_root` | 空 | 压缩包内部统一增加的安全相对路径前缀。 |

`compatibility_metadata` 用于需要旧版 `metadata.json` 的下游：`enabled` 开关、`format` 当前只能是 `legacy_v6`、`filename` 是包内文件名、`env` 是下游环境标识。通用新项目保持关闭。

`variant_overrides` 把 `paths.sources` 的资源变体映射为公开发布身份：

```yaml
build:
  variant_overrides:
    stable:
      variant: desktop
      compatibility_env: DESKTOP
```

映射键必须是已声明的 source 变体。

### `review`

| 字段 | 默认值 | 语义 |
| --- | --- | --- |
| `decisions_file` | 项目默认位置 | append-only 人工决策日志的基准路径；实际按月分片。 |
| `reviewer` | 当前 OS 用户 | Dashboard 修订记录中的操作者显示名，不是认证身份。 |

### `security`

`credential_rotation_required` 默认是 `false`，表示没有声明凭据泄露或强制轮换事件，不会仅因轮换记录为空而拦截远端发布。确认发生泄露、误提交或强制轮换时将它设为 `true`；此后必须同时填写 `credential_rotation_completed_at` 和 `rotation_record` 才会重新放行远端目标。不要为了通过校验而填写虚假值。

### `publish.targets[]`

共同字段：`type` 选择发布器，`prefix` 是目标内前缀，`versioned_prefix` 决定是否追加版本化路径，`timeout_seconds` 是远端超时。

| 类型 | 必需字段 | 对应可选依赖 |
| --- | --- | --- |
| `local` | `destination` | 无 |
| `github_release` | `repository`, `token_env`；`tag` 可选 | 无额外 Python 包 |
| `cloudflare_r2` | `bucket`, `access_key_env`, `secret_key_env`，以及 `account_id` 或 `endpoint_url` | `publish-r2` |
| `alibaba_oss` | `endpoint`, `bucket`, `sts_token_url`, `sts_token_env`；`sts_token_header` 可选 | `publish-oss` |

所有凭据字段保存的都只是环境变量名。

Windows 上的 GitHub 发布优先通过 `truststore` 使用系统证书链验证。未安装桌面端依赖时，发布器用基础安装自带的 `certifi` 补充 Python 默认信任的根证书。若设置了 `SSL_CERT_FILE` 或 `SSL_CERT_DIR`，则沿用 Python 的证书配置。证书校验失败时，请检查报错域名的证书链和发布进程的 CA 设置。

## 配置修改后的验证顺序

```powershell
localizer validate-config projects/my-project/project.yaml
localizer scan projects/my-project/project.yaml
localizer dashboard projects/my-project/project.yaml --host 127.0.0.1 --port 8765
```

先让结构校验通过，再检查扫描数量，最后看 Dashboard 预检。这样可以把 YAML 错误、资源匹配错误和运行时依赖错误分开定位。

## 复核项目里的同文异译

在 Web 或 Tauri 的 TM 接入预览中展开 **整库复核**。统计范围是当前版本、当前资源和已解析译文。被过滤、待译和已退出该版本的条目不参加异译比较。先按项目、语言对和原文精确分组，再按显式语境或同文件键路径找出可能需要统一的译法。键的末级可能区分方向、货币、长短标签或动作对象。核对后再决定是否需要修改 TM。预览本身只读，结果不作为发布门槛。

`tm.context_policy: contextual` 优先原坐标与原文指纹。跨坐标同文只有在译文通过目标校验后才考虑复用。显式语境不一致优先拦截。审核冲突需要人审。对于键式 Gettext，完整技术键相同可提供结构证据。只有父路径或编号系列相同时，至少需要同一文件内两个活跃的已审核例子。只有文件相同、缺失语境或组名不同都不足以自动批准。旧库还需干净、未过滤、同文件同组或编号系列中至少两个当前坐标的原文完全相同，且合格候选一致。结构判断可能出错，优先复核短标签和多义词。

在项目配置中选择 `prompt.neighbor_context: same_group` 才可向模型附加同组相邻待译原文，以及 `layout: keyed_source` 的技术键和目录文件名。不会附加父目录、任意注释或标准 Gettext 的原始 msgid。仅使用剩余预算，最多 256 Token。修复重试会省略这些提示。开启可能增加输入和缓存未命中，建议先做[小样本对照](m8-evalcase-v1-contract.md)。关闭该选项不影响本地 TM 语境判断。

在 **项目配置 → 翻译记忆** 设定 `tm.review_threshold`（整数 0–100，默认 80）。只有评分严格高于阈值的建议进入复核清单，按分数从高到低显示前 12 组。阈值为 100 时隐藏全部建议。可见数量和完整统计分开显示。反馈只影响建议列表，不改变 TM 复用、审核冲突、阻断校验或匿名对比。

评分是可解释的规则分值，不是经过校准的概率。同一显式语境内的异译为 90 分。某译法至少有 3 个位置且占比达到 80% 时，显式语境给 95 分，结构分组给 85 分。仅共享路径给 55 分。仅大小写、标点和空白等呈现差异给 20 分。游戏中的符号和大小写也可能有含义，建议根据资源类型调整阈值。

发送模型请求前会持久化本次请求数与预留 Token。若进程在收到用量前中断，恢复相同运行时保留该笔预留。预留写入失败时停止提交，先检查工作目录的可写性。

关联 [#30](https://github.com/AllenXiao95/Game-Localizer/issues/30)、[Gettext 兼容性 #34](https://github.com/AllenXiao95/Game-Localizer/issues/34) 和[资源适配器合同 #35](https://github.com/AllenXiao95/Game-Localizer/issues/35)。仅使用现有 PO/MO 布局，TM 存储结构不变。

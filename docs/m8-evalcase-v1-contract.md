# M8 EvalCase v1 契约

**中文** | [English](en/m8-evalcase-v1-contract.md)

- 状态：首个公开评测切片的 maintainer contract
- Parent roadmap：#30
- Parent capability：#9
- 协调任务：#13 fixtures/checks、#15 schema validation
- 契约版本：`EvalCase schema_version = 1`

## 1. 为什么需要这个契约

#13 被刻意设计为 contributor-sized 任务，#15 会独立实现 schema 校验。两者不能各自发明一套评测格式。

本文只冻结二者共同需要的**最小契约**。它不是 evaluator 实现，也不依赖 AgentRuntime、模型 Provider、baseline runner 或 semantic judge。

边界如下：

```text
EvalCase 定义
    +
Evaluation candidate
    ↓
与 Provider 无关的 deterministic check
    ↓
AssertionResult 证据
```

Case 定义中不得包含 Provider 凭据、隐藏 Prompt 材料、运行时秘密，也不得包含禁止进入 Prompt composition 的 locked-test 答案。

## 2. 目录边界

目标目录：

```text
evals/i18n-prompt/
├── manifest.yaml
├── cases/
│   ├── dev/
│   │   ├── protocol.jsonl
│   │   └── placeholders.jsonl
│   └── locked/
├── rubrics/
└── baselines/
```

对 #13 而言，只要求 `cases/dev/protocol.jsonl` 与 `cases/dev/placeholders.jsonl`。

`locked/` 的含义是：**不得进入 Prompt/background/few-shot composition path**。它不意味着提交在公开仓库中的文件是秘密数据。Prompt 构造代码不得读取 locked cases。

`rubrics/` 和 `baselines/` 属于后续 #9 范围，不属于 #13/#15 的首轮实现。

## 3. EvalCase v1

公开 case 使用 JSONL，每行一个 JSON object。

### 3.1 必填字段

| 字段 | 类型 | 契约 |
| --- | --- | --- |
| `schema_version` | integer | 本契约必须为 `1`。 |
| `id` | string | 稳定的小写 case ID，见 §3.3。 |
| `source_locale` | string | 规范化的 BCP-47 风格 locale，如 `en-US`。 |
| `target_locale` | string | 规范化的 BCP-47 风格 locale，如 `zh-Hans`。 |
| `domain` | string | 简短稳定领域，如 `game-ui`；不要编码真实私有项目名。 |
| `source` | string | 提交给翻译系统的源文。 |
| `assertions` | array | 一个或多个 §4 中定义的 assertion object。 |
| `provenance` | object | §3.4 定义的来源/再分发元数据。 |

### 3.2 可选字段

| 字段 | 类型 | 契约 |
| --- | --- | --- |
| `context` | object | 评测所需的非敏感上下文，例如页面角色、长度预算。 |
| `required_tokens` | array[string] | assertion 使用时必须保留/出现的 literal token，默认 `[]`。 |
| `references` | array[string] | 适合 reference scoring 时的可接受参考译文，默认 `[]`；#13 不需要评分。 |
| `difficulty` | string | `basic`、`intermediate` 或 `advanced`。 |
| `tags` | array[string] | 稳定的小写检索/过滤标签。 |

未来新增字段不得静默改变 v1 既有字段的含义。#15 可以选择拒绝未知字段，或显式定义向前兼容扩展点，但不得重解释已有字段。

### 3.3 稳定 ID

使用小写 ASCII segment，并用 `.` 分隔。推荐：

```text
<dimension>.<subtype>.<three-digit-sequence>
```

例如：

```text
placeholder.printf.001
placeholder.python.004
protocol.item-count.002
protocol.terminator.003
```

Case ID 合并后视为稳定身份，不得复用于语义已经变化的 case。若 case 含义发生实质变化，应新增 ID。

### 3.4 Provenance

`provenance` 至少包含：

```json
{
  "kind": "synthetic",
  "license": "GPL-3.0-or-later"
}
```

v1 允许的 `kind`：

- `synthetic`
- `public-domain`
- `compatible-licensed`
- `authorized-regression`

`license` 必须是明确的 SPDX 风格 license expression，或 maintainer 接受的其他清晰再分发声明。不得填写 `unknown`、`fair-use` 或空值。

外部/派生材料还应记录 `source` 标识或 URL；如有转换，记录简短 `transformation`。`authorized-regression` 必须脱敏，不得暴露受限制的游戏/项目文本。

## 4. Assertion vocabulary v1

Assertion 使用 object，而不是裸字符串：

```json
{
  "name": "placeholder_integrity",
  "severity": "hard",
  "params": {
    "syntax": "printf",
    "allow_reorder": true
  }
}
```

`severity` 为 `hard` 或 `report`。#13 的 protocol/placeholder deterministic regression 使用 `hard`。

### 4.1 #13 必须实现的 assertion

#### `protocol_complete`

独立于翻译质量，检查返回协议结构。参数可包括：

- `expected_items`：正整数；
- `terminator`：协议使用终止符时的可选 literal；
- `allow_extra_items`：boolean，默认 `false`。

通过条件是协议结构完整。缺少 item、不允许的额外 item、item boundary malformed、必需 terminator 缺失或 malformed 都应失败。

#### `placeholder_integrity`

检查**placeholder identity + multiplicity**，不是普通 set membership。刻意不用 `placeholder_set` 命名，因为 `%s %s` 变成 `%s` 必须失败。

参数：

- `syntax`：`auto`、`printf`、`python`、`icu` 或 `custom`；
- `allow_reorder`：boolean，默认 `true`。

通过条件是每个预期 placeholder/token 的出现次数和内容都得到保留，没有 mutation、丢失或非预期 duplication。只有在 `allow_reorder=true` 且对应语法允许时才能重排。

### 4.2 为 #9/#15 预留的 deterministic 名称

以下 assertion name 属于合法 v1 vocabulary，但 **#13 不要求实现**：

- `number_fidelity`
- `required_tokens`
- `forbidden_renderings`
- `max_chars`

其可执行语义由 #9 实现。#15 可以校验结构，但首个 #13 PR 应聚焦 protocol 与 placeholder。

新增 assertion name 属于 additive contract change，必须先文档化后才能被 fixture 使用；已有 assertion name 不得静默改义。

## 5. Case definition 不等于 candidate output

公开 case file 描述的是**评测什么**，不是某次模型/Provider 输出的 canonical answer。

Deterministic checker 接收独立 candidate，概念结构如下：

```json
{
  "case_id": "placeholder.printf.001",
  "text": "Welcome, %s! You have %d coins.",
  "raw_response": null
}
```

- `text`：用于 content assertion 的已解码 candidate translation；
- `raw_response`：可选。当 `protocol_complete` 需要检查 Provider 原始 batch/protocol response 时使用。

#13 可以在测试代码中使用少量 candidate test vector。它们是测试输入，不替代公开 EvalCase schema。

## 6. Deterministic result 契约

每个 check 都必须输出结构化 evidence。最少包含：

```json
{
  "case_id": "placeholder.printf.001",
  "assertion": "placeholder_integrity",
  "passed": false,
  "severity": "hard",
  "code": "placeholder_missing",
  "message": "Expected placeholder %d is missing.",
  "evidence": {
    "expected": ["%s", "%d"],
    "actual": ["%s"]
  }
}
```

必填 result field：

- `case_id`
- `assertion`
- `passed`
- `severity`
- `code`
- `message`
- `evidence`（object；通过时可以为空）

`code` 必须 machine-stable；人类可读 `message` 可以改进而不改变 result identity。Evidence 只应包含理解/复现 deterministic result 所需的最小事实，不得包含凭据或无关原文。

建议 #13 failure code：

```text
protocol_missing_item
protocol_extra_item
protocol_malformed_item
protocol_missing_terminator
placeholder_missing
placeholder_extra
placeholder_mutated
placeholder_count_mismatch
```

这些 code 对 #13 是 guidance；如果实现过程中发现更清晰的最小划分，可以在 merge 前由 maintainer 调整，但 result field 结构应保持稳定。

## 7. 最小示例

该示例仅用于说明 contract，不属于 #13 fixture corpus：

```json
{
  "schema_version": 1,
  "id": "placeholder.printf.001",
  "source_locale": "en-US",
  "target_locale": "zh-Hans",
  "domain": "game-ui",
  "source": "Welcome, %s! You have %d coins.",
  "required_tokens": ["%s", "%d"],
  "references": [],
  "assertions": [
    {
      "name": "placeholder_integrity",
      "severity": "hard",
      "params": {"syntax": "printf", "allow_reorder": true}
    }
  ],
  "provenance": {"kind": "synthetic", "license": "GPL-3.0-or-later"},
  "difficulty": "basic",
  "tags": ["printf", "placeholder"]
}
```

## 8. 各 Issue 的兼容责任

### #13

实现 synthetic dev fixtures，以及 `protocol_complete` / `placeholder_integrity` 的 provider-independent deterministic checks。不得另建 schema。

### #15

把同一个 v1 field meaning 和 assertion vocabulary 编码为 actionable offline schema validation。不得另建 case model。

### #9

负责后续 evaluator/report/baseline runtime 和 additive assertion vocabulary。未来若出现 major schema version，必须继续接收有效 v1 case 或提供明确迁移路径。

## 9. 本前置任务不覆盖的内容

本契约不定义 semantic model judge、BLEU/COMET 类指标、Prompt patch、baseline acceptance policy、Provider adapter、AgentRun integration、release gate 或隐藏 benchmark 分发机制。

## 10. 离线评测的使用与边界

离线评测器 [#9](https://github.com/AllenXiao95/Game-Localizer/issues/9) 连接 [#13](https://github.com/AllenXiao95/Game-Localizer/issues/13) 的[公开样本](https://github.com/AllenXiao95/Game-Localizer/tree/master/evals/i18n-prompt)和 [#15](https://github.com/AllenXiao95/Game-Localizer/issues/15) 的 v1 契约。整体进度见 [M8 路线图](https://github.com/AllenXiao95/Game-Localizer/issues/30)。

在启用本地任务的 Web 或 Tauri 中打开 **翻译记忆库 → 离线翻译评测**。载入示例，或从同一评测集选择一个或多个 UTF-8 用例文件。点击 **校验用例** 即可查看用例数、检查项数、来源类型和评测集指纹。导入候选及可选基线后点击 **运行评测**。匿名对比需要两组译文，每条随机交换左右位置，单独记录偏好和耗时。导出的 JSON 报告可作为下一次基线。桌面内嵌视图会选中报告文本，方便复制保存。清空或切换项目会清除本页输入。

```shell
localizer quality-eval --cases ui.jsonl --cases messages.jsonl --validate-only
localizer quality-eval --cases cases.jsonl --candidates candidates.jsonl --suite dev --report first.json
localizer quality-eval --cases cases.jsonl --candidates next.jsonl --suite dev --baseline first.json --report next.json
```

命令无需项目配置、模型、密钥、分词器或数据库。它只消费已有输出。指定 `locked` 可将评测集与 `dev` 的基线隔离。两组数据都不会送入提示词或写入 TM。Web 接口 `POST /api/quality/evaluate` 只接受内联数据，单次上限 4 MiB、2,000 条用例，沿用本机任务权限和桌面会话校验。

每个 ID 恰好一条候选。`metrics` 可选，按用例分摊填写，避免同一批次重复计费。

```json
{"case_id":"placeholder.printf.001","text":"欢迎，%s","metrics":{"input_tokens":30,"output_tokens":5,"requests":1,"retries":0,"latency_ms":640,"edit_ms":0,"cost":0.002}}
```

CLI 可重复指定 `--cases`。单个输入可为 JSONL、一个对象或 JSON 数组。Web 接口兼容原数组和内联 JSON 文本。单独校验时传入 `validate_only: true`，省略 `candidates` 和 `baseline`。重复字段、重复 ID、非有限数值会在评分前报错。CLI 会核对 `cases/dev`、`cases/locked` 与 `--suite`。粘贴文本或使用其他目录时，请自行选择正确的评测集。

报告的 `case_results` 按 ID 保留语言对、领域、来源与许可。`comparison.delta` 用当前值减去基线值，包含硬性失败、通过用例、参考匹配和各项消耗。基线含逐例结果时，还会列出新增及失去参考匹配的 ID。旧版 v1 报告仍支持汇总对比。评测器版本有变化时，建议用同一版本重新评测两组候选。仅参考不一致不会判定失败。

候选可携带外部已有评分，如 `"judge":{"model":"example/v1","rubric":"ui.1","dimension":"style","score":0.8}`。维度限 `semantics` 或 `style`，分数为 0 至 1。评测器只保留来源和分数供审阅，不会调用裁判模型，评分无法抵消硬性失败。

同组费用应使用同一币种和计价口径。任一用例缺少某项指标，该指标总数及相应差值显示未知。每个通过用例的费用为总费用除以通过硬检查的用例数，分母为零时显示未知。报告保留检查证据，分享前请检查是否包含敏感片段。

载入带 `case_results` 的基线时，评测器按用例 ID 重算 Token、请求、重试、耗时、人工修订时间、费用和每个通过用例的费用。明细与汇总不符时停止对比。请从原始候选重新生成基线。只有汇总的旧版 v1 报告仍可使用，但无法复核缺失的明细。此检查只能确认报告内部一致。

| 检查 | 本地判据 |
| --- | --- |
| `protocol_complete` | 检查 `raw_response` 中从 `[1]` 开始的连续编号，允许同一条译文跨行。声明的 `terminator` 必须独占末行。`finish_reason: "length"` 判为截断。以 `---END---` 结尾的标准批次通过独立检查后还会由生产解析器复验。 |
| `placeholder_integrity` | 逐个比对完整字段及出现次数。无编号的 printf 参数和 Python 匿名字段保留顺序。自定义标记用 `params.tokens` 声明。 |
| `number_fidelity` | 比对数字字面量与次数，含正负号、常见小数分隔符和百分号。 |
| `required_tokens`、`forbidden_renderings` | 通过 `params.tokens` 声明必需或禁用的字面量。必需项也可放在 `required_tokens`。 |
| `max_chars` | 按 Unicode 码位数检查正整数 `params.limit`，不测量游戏内像素宽度。 |

一条译文内可以有 `1) 保存`、`2) 退出` 这样的多行列表。`[5%]`、`[2x]` 和 `[12:30]` 可作为正文。进入新条目后重新判断列表。若 `[1]` 的续行单独以 `2)` 开头，且此前没有列表，评测器会将它视为可疑的下一条编号并拒绝。下一条应使用 `[2]`。

比较基线时检查用例内容、断言顺序和评测集指纹，允许调整用例行顺序。协议、占位符和硬性检查必须全部通过。新增失败按用例和断言逐项统计，修复其他项不能抵消。参考译文一致率和人工偏好独立展示。退出码 `0` 表示通过，`1` 表示未通过，参数错误返回 `2`。这些检查无法证明语义准确，也不会自动批准构建或改动正式 TM。

### 格式字段的评测边界

- `printf` 将参数编号、标志、宽度、精度、长度和转换类型作为一个字段比较。例如 `%3$*1$.*2$f` 从参数 1、2 读取宽度和精度，格式化参数 3。调换星号绑定会失败。允许重排时，可移动完整的显式编号字段。`%*.*f` 依赖参数顺序。字段内混用编号和隐式位置、编号为零或可识别的残缺绑定都会报错。`%%` 表示字面百分号。

- `python` 将 `{value!r:>{width}}` 视为一个完整字段，保留转换标记和一层动态格式参数。宽度、精度或外层字段改名均会失败。`{{` 和 `}}` 表示字面花括号。检查时只解析语法，不求值。
- `icu` 支持简单参数，以及 `number`、`date`、`time`、`spellout`、`ordinal`、`duration` 参数。字段的名称、类型和样式按原样比较，包括内部空白。显式选择 `icu` 可处理用单引号转义的花括号。分支消息和未知类型会报告不支持。
- `auto` 可混用 printf、Python 字段和带类型的 ICU 参数。它沿用 Python 的双花括号转义。已知语法时优先显式指定。格式不完整或不支持时，检查阻断通过，`evidence.side` 标明问题来自 `source` 还是 `candidate`。

复验旧报告时请用当前版本同时重算基线和候选。旧版可能漏掉带类型的 ICU 参数或 Python 外层字段。

## 可选语义复核

[评测 #9](https://github.com/AllenXiao95/Game-Localizer/issues/9) 在本地读取 `context.semantic_review`。它是可选的报告元数据，沿用 v1 断言词表。每个用例可定义至多 16 条判据。例如下列片段可用于验证动作和物品。

```json
{"context":{"role":"shop action","semantic_review":[
  {"kind":"action","accept":["兑换","换取"],"avoid":["出售"],"match":"contains"},
  {"kind":"item","accept":["礼盒","礼包"],"match":"contains","group":"shop.reward"}
]}}
```

- `kind` 可选 `proper_name`、`item`、`action`、`meaning`。每条需提供 1 至 16 个 `accept` 值。任一命中即可。`avoid` 按子串排除，优先于允许项。默认 `exact` 整句匹配，`contains` 按字面子串匹配。采用 NFC 和空白归一，区分大小写。子串无法识别否定、词边界或修饰关系。
- 仅在需要统一表述时指定 `group`。同一语言对、领域、类别与组中，至少两个用例有唯一明确译法才能比较。组内出现多个不同译法会提示复核。不同角色应分组。没有判据的用例单列为未评。
- 报告中的 `semantic_review` 单独列出覆盖、证据、新增及消除的提示。盲评隐藏判据。语义提示不会改变硬检查、写入 TM 或调用模型。冻结判据后再生成候选，若修订评分器，应保存原结果并对两组一起重算。

项目配置中的 `tm.review_threshold` 同样控制离线语义提示。CLI 可使用 `--review-threshold 80`。命中禁用表达为 95 分，声明的一致性组出现异译为 85 分，缺少许可表达为 70 分，组内有多种候选为 50 分。只有分数严格高于阈值的条目带有 `needs_review: true`。原始证据、基线对比和硬检查独立保留。

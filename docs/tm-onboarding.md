# 接入新游戏与已有汉化

**中文** | [English](en/tm-onboarding.md)

新游戏先确定稳定的资源键和独立的 SQLite 翻译记忆库（TM）。接入预检使用正式构建的翻译计划和单条 QA，可以离线运行。只有人工确认过的候选才会作为正式人工译文写入。机器翻译仍走正常任务和发布质量门。

## 1. 创建项目

已有 `project.yaml` 时直接进行预检。新项目准备一个游戏资源目录和一个尚不存在的项目目录，后者应位于资源目录之外。例如，游戏的 `ui.json` 使用以下字段。

```json
[
  {"id": 101, "en": "Start", "zh": "开始"},
  {"id": 102, "en": "Welcome {name}", "zh": ""}
]
```

```powershell
localizer project-init projects/harbor --project-id harbor --name 港湾 `
  --source D:/Games/Harbor/strings --adapter paratranz_json `
  --json-key id --json-source en --json-translation zh `
  --source-locale en-US --target-locale zh-Hans --game-version 1.0.0
$config = "projects/harbor/project.yaml"
localizer scan $config
```

| 资源结构 | 选项 |
| --- | --- |
| 标准 PO / MO，msgid 是原文 | `--adapter gettext` |
| 键式 PO / MO，msgid 是键，msgstr 是原文 | `--adapter gettext --gettext-layout keyed_source` |
| JSON 对象数组 | `--adapter paratranz_json`，默认字段为 `key`、`original`、`translation` |
| Paradox YML | `--adapter paradox_yml`，按语言目录、文件名及文件头匹配已有目标文件 |
| 通用 YAML | `--adapter yaml`，默认递归提取映射中的非空字符串，按下面的布局选择范围 |

混合格式可多次传 `--adapter`。扫描、入库预览和任务预检共用资源识别和抽取流程。初始化会先验证能抽取出词条，不覆盖已有项目。原游戏文件保持不变。

新目录包含配置、提示词、空术语表、规则和忽略文件。首轮扫描不会创建 TM，也不读取上级目录的 `.env`。数据库、工作区和输出分别位于项目下的 `.localizer/tm.sqlite`、`.localizer/workspace` 和 `.localizer/output`。不同游戏应使用不同 ID。同一游戏的不同版本可使用 [资源变体](project-configuration.md)，共享 TM 并分别保存运行结果。

### 通用 YAML

在 Tauri 的「新建游戏」中选择 YAML 和布局。Web 使用 CLI 创建或已有的项目，两端都可以在「翻译记忆库」预览、复核和确认。把资源目录限定到本地化文件，避免把游戏逻辑里的字符串送入翻译。

| `--yaml-layout` | 如何选择 |
| --- | --- |
| `mapping` / `nested` | 仅顶层字符串，或递归进入映射。数组要显式指定 |
| `records` | `--yaml-records 'story.lines[*]' --yaml-key id --yaml-source text --yaml-translation zh --yaml-context speaker`。根数组用 `'[*]'`。省略译文字段会在输出副本中替换原文字段 |
| `mixed` | 嵌套映射加一个具名数组。使用上面的数组参数 |
| `multilingual` | 每个词条内含多个语言字段，例如 `--yaml-source en --yaml-translation zh`。默认使用项目语言标签 |
| `paired` | 两个相对目录中的同名文件按键路径配对。指定数组时仅按稳定 ID 配对该数组 |

例如，解包后把原文放在 `original/Strings/ru.yaml`，把已有汉化放在 `localized/Strings/ru.yaml`。两份文件都使用游戏要求的文件名。文件顺序可以不同。

```powershell
localizer project-init projects/demo-ru --project-id demo-ru --source D:/StringsWork --adapter yaml --yaml-layout paired --yaml-source-dir original --yaml-target-dir localized --source-locale ru-RU --target-locale zh-Hans
localizer scan projects/demo-ru/project.yaml
```

在 `project.yaml` 的适配器 `options` 下可通过 `translate.include_keys` 和 `translate.exclude_keys` 缩小映射范围。匹配叶子键或完整路径。路径中键名的 `~` 和 `/` 分别编码为 `~0` 和 `~1`。对象数组按 ID 定位，调整行序不会改变坐标。仅支持 UTF-8 单文档、字符串正文和无歧义的键。对布尔值等容易触发类型推断的键或文本请加引号。重复键、缺失或重复 ID、锚点、别名和显式标签会中止处理。

Web 和 Tauri 的检查结果会单列配对文件、未识别文件、没有词条的文件和未匹配的数组。待译数量只包括成功提取的词条。新建 YAML 项目会把匹配范围内的 `.yaml.dvpl` 和 `.yml.dvpl` 列为未识别文件。请使用已解包的明文，构建产物也是明文。容器封装、字体和游戏内显示需要单独验证。

## 2. 核对翻译计划

配对译文在审核入库前只作为候选。正式 TM 命中优先。原文变化后，旧译文会停止自动复用，即使旧记录已归档。确认源文版本和译文后，通过当前版本的 Seed 或正常翻译流程补齐。

```powershell
$review = localizer tm-onboard $config | ConvertFrom-Json
$review.plan
$review.counts
$review.rows | Format-Table relative_path,logical_key,source_text,translation,status,issues
```

多变体项目的每条命令都可加上相同的 `--variant <名称>`。示例会得到一条 `candidate` 和一条 `pending`。计划统计整个游戏的命中来源、文件、原有译文、过滤项和待译缺口。明细只包含本次待核对的资源或 Seed。

| 状态 | 处理 |
| --- | --- |
| `candidate` | 通过单条 QA，使用规范化后的译文，等待人工确认 |
| `pending` | 本次输入没有译文，保留原计划 |
| `covered` / `conflict` | TM 已命中。译文不同会标为冲突，保留 TM 结果 |
| `protected` | 保留现有 TM 记录，包括过期源文、未定稿记录，以及受保护的外部状态 |
| `filtered` | 由项目规则跳过，保留资源内容 |
| `blocked` | 整批暂停。检查坐标、源文、占位符、术语、模糊标记及其他 QA 问题 |

## 3. 可选的外部译文

```powershell
localizer tm-onboard $config --template harbor-seed.json
```

模板只包含当前可补充的坐标，译文留空。保留适配器、相对路径、键和原文，只填写已经核对的 `translation`。例如将第二条填为 `欢迎 {name}`。只要指定 `--seed`，本批就只审核 Seed 中的条目。多个文件可重复传 `--seed`。已有内嵌译文可另行从资源接入。

模板沿用 [TM Seed v1](tm-bootstrap.md)。它不携带游戏 ID 或语言，使用前需核对所属游戏与语言。重复、坐标不匹配、源文失效、尝试为过滤项写入译文或 QA 报错都会阻止整批写入。直接导入没有当前资源可核对的历史资料时，另见 [离线导入](tm-bootstrap.md)。

## 4. 确认入库并验证

选择一组输入，查看明细，确认全部候选均已人工复核。以下是外部 Seed 的示例。直接接入资源时，两次命令都省略 `--seed harbor-seed.json`。

```powershell
$review = localizer tm-onboard $config --seed harbor-seed.json | ConvertFrom-Json
$review.rows | Format-List
$review.can_apply
```

只有 `can_apply` 为真且已经核对整批内容时，才执行下列命令。将审核人替换为实际署名。

```powershell
localizer tm-onboard $config --seed harbor-seed.json `
  --apply --fingerprint $review.fingerprint --accepted-by localization-owner
localizer tm-onboard $config
```

入库时会在 SQLite 写事务内重新核对计划。资源、规则、输入、相关 TM 结果或变体发生变化时，请重新预检。已有库先通过 SQLite 备份到同级 `backups` 目录，首次建库没有旧库备份。回执包含审核人、时间、指纹、写入坐标和备份路径，与新记录在同一事务提交。已命中项再次预检不会重复入库。

在 Dashboard 的「翻译记忆库 → 接入已有汉化」中也可完成以上操作。页面使用当前项目配置的资源根目录，筛选明细只影响显示。浏览器可下载空白模板，桌面窗口可复制模板另存为 UTF-8 JSON。上传请求上限为 8 MiB，较大的 Seed 可通过命令行处理。

## 5. 只为缺口调用模型

再次预检，查看 `plan.tm_hits`、`plan.by_match_scope` 和 `plan.pending_units`。同项目审核过的同源译文只有在结果一致时才会跨坐标复用。正式构建仍会执行完整 QA。

```powershell
localizer build $config --mode preview --run-id first-preview
```

上例补齐第二条后即可离线预览。若仍有缺口，在 Web 或 Tauri 的[项目配置](project-configuration.md)中设置服务根地址、模型 ID 和密钥环境变量名。验证时先核对 TM 命中和待译数量，保存并应用后重新预检。密钥值保存在环境变量或任务指定的 `.env` 文件中。机器候选仍需通过 release 质量门才能晋升。新项目无需执行旧库权威切换。

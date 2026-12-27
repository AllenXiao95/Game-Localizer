# 提示词工作台

[English](en/prompt-workbench.md)

Web、Windows 桌面和 `localizer prompt` 使用相同的工作台。提示词、可选背景、术语表和规则组成一组材料。先审查逐文件补丁，再用同一套 [EvalCase v1 用例](m8-evalcase-v1-contract.md) 比较两组已有输出。只有审核人明确接受通过评测的版本，工作台才会修改材料并锁定基线。

## Web 和 Windows 桌面

在项目目录运行 `localizer dashboard project.yaml`，打开终端显示的本机地址。也可以在 Windows Tauri 客户端打开项目。选择侧栏的 **提示词工作台**。只读服务不提供此入口。页面不保存草稿，切换项目或关窗前请导出提案。

1. 在 **当前材料** 检查语言、文件摘要、基线和冲突位置。展开 **材料清单与基线** 可查看完整版本和基线编号。文件在外部发生变化时，先保留所需编辑，再点 **重新检查**。
2. 选择 **编辑材料**，在各材料间切换，直接编辑或导入 UTF-8 文件。点击 **查看补丁**。也可导入 CLI 生成的 JSON 提案，或在 **按风格生成提示词初稿** 中填写风格目标。样本数为 0 时不读资源，填入正数即授权读取当前环境的翻译单元特征。
3. 核对每个文件的增删行和摘要。**导出提案** 可在隔离副本中复现补丁，生成对应的候选译文。Web 下载 JSON，桌面会选中 JSON 文本，复制后另存为 UTF-8。评测证据也可按同样方式导出。
4. 在 **前后评测** 选择开发集或锁定集。粘贴或导入用例及两组候选译文，可一次多选同一组的 JSONL 用例。点击 **比较译文**，核对回归、硬性失败、参考匹配、费用、Token 和延迟。缺失指标不计为零。单次请求含提案和评测输入，JSON 编码后上限为 16 MiB。更大的评测请使用 CLI。
5. 填写审核人，复核并勾选确认。**拒绝提案** 会记录拒绝且保留原件。**接受并锁定基线** 仅在评测通过后可用。改变输入会撤销确认，接受时服务会重新评分。排队或运行中的项目任务会阻止决定。接受后请重新预检翻译任务。

下方离线示例的两份用例文件、筛选后的 `mutations.jsonl` 和 `valid.jsonl` 可直接在页面试用。不要把锁定集或运行日志作为材料导入。工作台只处理提交的评测内容，浏览器不会发送服务端文件路径，请确认所选评测集和候选版本。

## 离线试用

在仓库根目录激活已安装本项目的 Python 环境。下面的 PowerShell 命令复制内置示例到一个新目录。请在副本中试用。运行过程无需模型服务、密钥、分词器或 TM。

```powershell
$demo = Join-Path ([System.IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString())
Copy-Item -Recurse projects/example $demo
$eval = (Resolve-Path evals/i18n-prompt).Path
Push-Location $demo
localizer prompt inspect project.yaml
localizer prompt scaffold project.yaml --style "用自然简短的中文，按钮优先使用动词" --samples 6 --out proposal.json
```

检查 `patches`。每个材料包含一组原文件行号（从 1 开始）、移除行和插入行。脚手架生成一份替换模板的提案。默认不读资源。显式指定 `--samples 1` 到 `50` 后，现有扫描器和适配器读取所选目录，工作台只使用抽样单元的语境、复数及换行特征。多环境项目可以加 `--variant`。不会把样本文本、译文或评测答案塞进脚手架。

仓库自带的样例包含多种语言对。以下命令只选用与示例项目匹配的 21 条协议和翻译约束用例，将合成错误输出作为修改前样本，通过检查的输出作为修改后样本。这组数据只演示评测和审批机制，不能证明新模板改善了翻译。

```powershell
foreach ($set in 'mutations', 'valid') {
  Get-Content "$eval/examples/$set.jsonl" -Encoding UTF8 |
    Where-Object { ($_ | ConvertFrom-Json).case_id -match '^(quality|response)\.' } |
    Set-Content "$set.jsonl" -Encoding UTF8
}
$inputs = @(
  '--cases', "$eval/cases/dev/response-boundaries.jsonl",
  '--cases', "$eval/cases/dev/translation-constraints.jsonl",
  '--before', 'mutations.jsonl', '--after', 'valid.jsonl'
)
$review = localizer prompt evaluate project.yaml proposal.json @inputs | ConvertFrom-Json
$review.comparison | ConvertTo-Json -Depth 6
$review.gate_passed
$review.review_id
```

检查修改内容、`gate_passed` 和 `comparison` 后，**在以下操作中二选一**。接受时须填入审核人姓名，并提供刚刚审核过的 `review_id`。下例在示例副本中接受补丁。

```powershell
localizer prompt evaluate project.yaml proposal.json @inputs --accept $review.review_id --reviewer "demo-reviewer"
localizer prompt verify project.yaml
Pop-Location
```

如决定拒绝，在示例副本中改用 `localizer prompt reject project.yaml proposal.json --reviewer "demo-reviewer"`，再执行 `Pop-Location`。拒绝只记录决定，原提案随后不可接受。修改方案后生成新提案。

## 使用实际项目

1. 运行 `localizer prompt inspect project.yaml`。只读清单包括材料 SHA-256、字节数、语言对、上下文配置、Python 组装器与协议版本。未配置背景时显示 `null`。检查不会加载环境文件。行号指原始文本，术语索引从 0 开始。
2. 在独立副本中编辑材料。用 `localizer prompt propose project.yaml --prompt edited.md --background world.md --glossary terms.yaml --rules policy.yaml --out patch.json` 组合改动。只传需要更新且已配置的材料。输出必须是新文件。查看 `source`、`proposed`、`findings` 和 `patches`。注意补丁包含实际文本，请妥善保管。
3. 分别用原材料和拟议材料生成两份独立的候选文件，控制模型、配置和测试集一致。工作台沿用 #9 的离线输入，**不会调用模型生成译文**。以 `--before` 和 `--after` 指定两份 EvalCase 候选 JSON/JSONL。直接传入时由操作者确认来源，报告标为 `supplied_by_operator`。也可包装为 `{"bundle_revision":"<对应清单的 revision>","candidates":[...]}`，工作台会校验版本，标为 `declared`。声明不证明模型实际使用了该版本。
4. 运行上述评测命令，换用项目自己的用例和候选。每个用例必须和项目语言对相同。可重复传 `--cases`。默认使用 `dev`。封存集需传 `--suite locked`，只通过评测入口输入。不得将封存答案粘贴到任何材料。评测会拦截补丁中直接出现的封存参考译文。
5. 对比报告中差值为修改后减修改前。缺测指标保留 `null`。协议、占位符、硬性失败和新增断言回归沿用 #9 的判定。语义提示与人工偏好不抵消失败。接受时会重算两份结果，核对项目配置、材料、前一基线、补丁、用例和候选摘要。任何不一致均须重新审核。
6. 记录接受结果的 `baseline_id`。用 `localizer prompt verify project.yaml --expect <baseline_id>` 核对指定版本。退出码 0 表示成功，1 表示检查、评测或基线核对未通过，2 表示输入或操作被拒绝。

## 保护和恢复

- 工作台只处理项目内独立的常规文件，单份上限 8 MiB。模板或背景使用 Markdown 或纯文本，术语表使用 YAML 或 JSON，规则使用 YAML。禁止链接、源资源目录、凭据文件和封存目录。工作台不写项目配置、TM 或游戏资源。不会发布制品，也不能改变质量门。
- 重复指令、可移至术语表或规则的约束、重复协议均会给出提示。冲突映射、无效规则、重复 YAML 键和明显的凭据或运行日志会阻止提案。沿用整库术语保护，禁止替换人工定稿或绕过数量保护。文本检查无法识别所有无标记秘密或转述的答案，请人工复核。
- 模板所在目录下的 `.localizer/prompt-workbench/<项目摘要>/` 保存决策和备份。每次接受先保存变更文件的原始字节和旧基线，再逐文件原子替换。普通失败会回滚。备份和补丁可能包含私有项目材料，应保留在本机。
- 如果进程中断留下 `pending.json`，先确认没有操作正在执行。保留现场，按提案编号核对 `backup-<proposal_id>-*` 及接受记录。在备份完整且确认文件未被其他人编辑后，恢复相关原件和原有 `baseline.json`，把本次未完成的记录及标记移到隔离目录。若已有完整新版本和一致的接受记录，可保留新版本并隔离标记。再执行 `inspect` 和 `verify`。首次接受前项目应为 `unlocked`。无法确定时保留标记，避免覆盖其他编辑。
- 发布清单保留原有的 `prompt_revision`，新增 `prompt_bundle` 和 `prompt_baseline`。只有 `locked` 表示当前材料与接受记录一致。`drift` 表示材料或协议有变化，`invalid` 或 `missing` 表示记录损坏或丢失。基线是可追溯证据，发布仍由现有 QualityGate 决定。正在安装或中断的材料不能用于新运行。

# 性能、兼容性与历史回归验证

## 第三轮 · 审查恢复、运行快照与面板状态

本轮对照 `db01f54`，程序和测试截至 `fb3b713`。沿用下方的生产目录口径，按 Git 跟踪文件的实际换行符统计，包含注释、空行、测试夹具和静态资源。

| 范围 | 最初 e5f8607 | 上轮 db01f54 | 本轮 | 本轮净变化 |
| --- | ---: | ---: | ---: | ---: |
| Python 生产代码 | 20,295 | 18,314 | 18,426 | +112 |
| Web 静态文件 | 3,858 | 3,996 | 3,939 | −57 |
| 全部 src | 24,153 | 22,310 | 22,365 | +55 |
| tests | 18,169 | 20,414 | 21,160 | +746 |
| benchmarks/*.py | 0 | 358 | 434 | +76 |
| 三项合计 | 42,322 | 43,082 | 43,959 | +877 |

本轮新增长度主要来自审查恢复及保护校验。审查和存储增加 210 行，共享视图与路由减少 101 行，前端及静态资源装配减少 54 行。生产目录累计减少 1,788 行（7.40%）。保留功能与原有测试，未达到减半目标。

### 恢复边界

- [存储适配器](../src/localizer/adapters/storage/_review_journal.py)按工作区与日志路径区分待处理批次。审查提交、同源统一与选择性撤销在同一笔 SQLite 事务中写入译文、受影响的源文历史及恢复记录，沿用原有 metadata 表。草稿、跳过和待议在工作区单独保存临时记录，无须创建 TM。
- [协调器](../src/localizer/web/review_coordinator.py)在启动与下次写入前检查未完成批次。跨进程文件锁覆盖恢复、日志追加、进度保存和清理，原有进程内锁继续与任务入队共用。锁文件可留在磁盘上，进程退出即释放锁。日志追加期间不持有 SQLite 写事务。
- [恢复逻辑](../src/localizer/web/review.py)严格核对当月分片中的完整事件。已登记项只更新对应运行的进度，未登记项整批核对当前行和历史再还原，已经还原的行可重复处理。提交、撤销保持原光标，标记把光标移到最后一条已登记的目标。只有进度保存成功才正常清除恢复记录。
- SQLite 与 JSONL 仍是独立存储，崩溃后到恢复前其他读取者可能看到中间状态。重启遇到外部改动、证据损坏、重复决策或半行 JSON 会保留待处理记录并报冲突。需先保全数据库、日志及工作区，再人工核对。有效 JSON 仅缺末尾换行时，下次追加会补齐行界。该机制针对同路径下的协调面板写入，未覆盖外部工具改库、目录迁移、术语文件替换或磁盘损坏。

### 复现与测试输出

[强制退出测试](../tests/test_review_restart.py)使用全新子进程和 `os._exit`。提交三条译文时遍历 0 至 3 条日志已落盘，整批撤销时遍历 0 至 1 条，另测恢复中再次中断、外部只改元数据、第二进程等待活跃写者。相同 4 个测试方法的 9 个场景在上轮均失败，本轮全部通过。[补充测试](../tests/test_review_pending.py)覆盖工作区隔离、损坏的恢复记录、草稿光标、重复启动和源文归档覆盖。[日志测试](../tests/test_review_log.py)覆盖译文中的 Unicode 行分隔符。

[前端状态测试](../tests/fixtures/dashboard-state.js)的 9 组用例在上轮全部失败，本轮全部通过。覆盖预检期间变更后复原、切换资源或审查对象、旧请求晚到、按钮并发、保存草稿期间继续编辑等。[静态资源测试](../tests/test_dashboard_assets.py)覆盖同尺寸同时间戳的修改、文件缺失、错误词表和切换语言时尚未处理的文本更新。缓存只保留最近一份编译结果，每次读取仍检查全部依赖的内容。

```text
PYTHONPATH=src python -X utf8 -m unittest discover -s tests
Pydantic 2.13.4   Ran 896 tests in 43.893s    OK (skipped=4)
Pydantic 1.10.27  Ran 896 tests in 43.528s    OK (skipped=4)
全部可选依赖       Ran 896 tests in 45.118s    OK (skipped=3)
```

三组 Linux 运行均退出 0，跳过 3 项 Windows 专用测试，前两组另跳过 1 项依赖 transformers 的测试。保留 878 个原测试入口，新增 18 个。独立安装 wheel 后，10 个静态文件与源目录逐字节一致。Chromium 158 验证 1440、768、390 像素下的预设、预检、启动和七个页签，另测同源预览、草稿保护与三坐标撤销。

临时差分脚本核对 1,254 个公开签名、19 组 CLI 帮助和 54 组本地 HTTP 响应。固定 `PYTHONHASHSEED=73` 时，2,522 组审查输出及 709 组历史和恢复结果一致。另测 400 次存储变更、2,400 次查询、3,308 组 Collector、1,512 组处理器、76 组 CLI 与任务投影、12 组退休和备份操作。以上样本均通过，不代表所有外部输入已穷举。文末两个既有过期版本请求仍返回 500。

### 离线测量

[面板基准](bench_dashboard.py)使用本地临时工程和实际文件。每项预热一次后取中位数。运行详情读取一份检查点，批次只保留最近 100 条事件，QA 只组装当前页。静态页计时含读取、编译、编码，不含网络。审查写入包含日志同步与进度保存。

| 路径 | 次数 | 上轮 | 本轮 | 本轮变化 |
| --- | ---: | ---: | ---: | ---: |
| 1 万词条、2 万批次事件的运行详情 | 5 | 74.756 ms | 43.720 ms | 1.71× |
| 2.5 万 QA 记录取首页 200 条 | 5 | 29.206 ms | 18.183 ms | 1.61× |
| 面板静态页热请求 | 51 | 1.633 ms | 0.718 ms | 2.27× |
| 一次提交 100 条人工审查 | 11 | 13.225 ms | 11.553 ms | 1.14× |
| 一次提交 1 条人工审查 | 11 | 0.987 ms | 1.437 ms | 增加 0.450 ms |

3 个空运行的列表读取从 1,097.824 ms 降至 0.135 ms，主要省去 POSIX 下确认可选文件缺失后的等待。Windows 保留重试。另用 Chromium 测量 2,000 个不同状态节点及其 title 的中英往返，两批各 9 次热切换的中位数从 102.40 ms 降至 6.25 ms。未请求真实模型服务，以上数据无法推算联网翻译的整体加速比。

复测已有大样本，两个场景分别与各自基线输出的 SHA-256 一致。

| 场景 | 对照 | 对照耗时 | 本轮 | 加速 |
| --- | --- | ---: | ---: | ---: |
| Gettext 预览，200 条文本和 2,000 条术语，全部命中 TM，3 次中位数 | e5f8607 | 9,676.016 ms | 36.611 ms | 264.29× |
| 审查历史 1,000 次独立操作取前 20 条，5 次中位数 | 3d1d1e7 | 3,858.921 ms | 20.486 ms | 188.37× |

在已安装项目依赖的 Linux 环境中从仓库根目录运行，使用独立工作树选择对照版本。面板基准从相应版本的测试目录加载工程夹具。

```bash
git worktree add --detach ../localizer-start e5f8607
git worktree add --detach ../localizer-first 3d1d1e7
git worktree add --detach ../localizer-second db01f54
for tree in ../localizer-second .
do
  PYTHONPATH="$tree/src:$tree" python benchmarks/bench_dashboard.py
done
for tree in ../localizer-start .
do
  PYTHONPATH="$tree/src" python benchmarks/bench_preview.py --repeats 3
done
for tree in ../localizer-first .
do
  PYTHONPATH="$tree/src" python benchmarks/bench_history.py --audits 1000
done
node tests/fixtures/dashboard-state.js src/localizer/web/static
PYTHONPATH=src python -X utf8 -m unittest discover -s tests
```

## 第二轮 · 任务编排、审查与存储

本轮基线为 `3d1d1e7`，沿用第一轮的行数口径和本地环境。完整的第一轮数据在下方。

| 改动所涉及的生产文件（含拆出的新文件） | 第一轮 | 第二轮 | 净变化 |
| --- | ---: | ---: | ---: |
| 任务、批次、运行器、环境和服务端入口 | 3,994 | 3,583 | −411 |
| 审查、撤销、索引、历史、日志和状态 | 3,255 | 2,679 | −576 |
| SQLite 翻译记忆和数据库结构 | 1,175 | 1,081 | −94 |
| 上述 18 个文件 | 8,424 | 7,343 | −1,081 |
| 全部 src | 23,391 | 22,310 | −1,081 |
| tests | 19,493 | 20,414 | +921 |
| benchmarks/*.py | 272 | 358 | +86 |

生产代码相对最初的 `e5f8607` 减少 1,843 行（7.63%）。未达到减半目标。

### 运行边界与失败处理

- [任务队列](../src/localizer/web/_task_queue.py)管理排队、执行、终态写入和清理。构建与重建持有运行目录，发布只写回执。恢复时先验证检查点，再独占目录并复核原快照。拒收任务会还原原文件；终态落盘失败时内存显示失败，保留磁盘检查点。临时环境变量覆盖期间会阻塞其他依赖进程环境的 Web 预检或运行。临时配置中的空字符会在所有平台触发 ValueError 并恢复先前的环境，避免 Windows 静默接受截断值。
- [运行器](../src/localizer/application/project_runner.py)为每次执行建立独立状态，工作线程处理独立资源，协调线程按原顺序收集结果。[批次编排](../src/localizer/application/batch_orchestrator.py)区分计费、重试、缩批和质量检查。
- [项目历史](../src/localizer/web/review_recovery.py)在完整事件流上判断最新状态，先筛选分页，再批量获取当前译文。一次请求内，每个关联运行的索引最多解析一次。
- [SQLite 写入](../src/localizer/adapters/storage/sqlite_tm.py)在事务内读取原值、检查保护条件并回读新值。提交与撤回共用日志失败处理。已写入的决策保留，未登记的记录只有在当前完整行仍与本次写入一致时才可整批回滚。日志不可读或他人已经更新时报告冲突。SQLite 与月度 JSONL 仍是独立存储，不能保证进程被强制终止时跨文件原子提交。

### 复测与结果

使用临时目录、真实 SQLite 数据库、每条一项的独立审查操作、同一运行，首页取 20 项。下表为预热后 5 次中位数。两种规模的前后返回值 SHA-256 分别相同。

| 审查操作 | 第一轮 | 第二轮 | 提速 | 数据库打开次数和索引读取次数（各自） |
| ---: | ---: | ---: | ---: | ---: |
| 400 | 758.63 ms | 8.23 ms | 92.17× | 400 → 1 |
| 1,000 | 3,973.71 ms | 24.68 ms | 161.01× | 1,000 → 1 |

另测 2,000 条正式记录，7 次中位数。插入 28.58 → 24.71 ms，异源替换并归档 67.31 → 54.20 ms，过期退休 60.58 → 42.72 ms。大型全命中预览 36.19 → 35.88 ms，输出哈希保持不变。术语候选索引有首次加载成本，2,003 条术语的单条高亮首次查询约 2.65 → 6.72 ms，预热后约 1.86 → 0.48 ms。均为本地合成负载。

```bash
git worktree add --detach ../localizer-round1 3d1d1e7
for tree in ../localizer-round1/src src
do
  PYTHONPATH="$tree" python benchmarks/bench_history.py --audits 400
  PYTHONPATH="$tree" python benchmarks/bench_history.py --audits 1000
  PYTHONPATH="$tree" python benchmarks/bench_preview.py --repeats 7
done
PYTHONPATH=src python -X utf8 -m unittest discover -s tests
```

| 本地环境 | 第一轮 | 第二轮 |
| --- | --- | --- |
| Pydantic 2.13.4 | 843 项，跳过 4 | Ran 878 tests in 44.289s · OK (skipped=4) |
| Pydantic 1.10.27 | 843 项，跳过 4 | Ran 878 tests in 45.142s · OK (skipped=4) |
| 全部可选依赖 | 843 项，跳过 3 | Ran 878 tests in 45.092s · OK (skipped=3) |

保留 843 个已有测试入口，新增 35 个。原有“服务端必须重新校验”测试从匹配源码文本改为实际调用校验器并检查拒写和日志。新增 [任务](../tests/test_task_boundaries.py)、[运行器](../tests/test_runner_boundaries.py)、[批次](../tests/test_batch_boundaries.py)、[审查](../tests/test_review_boundaries.py)、[撤销](../tests/test_recovery_boundaries.py) 和 [存储](../tests/test_storage_boundaries.py) 边界测试。

临时差分脚本比对 1,254 个公开签名、19 组 CLI、54 组 HTTP，均一致。2,000 组批次轨迹、12,000 次检查点操作、400 次存储变更与 2,400 次查询、709 组历史和恢复用例结果一致。两版使用相同的 Python 哈希种子时，2,522 组审查输出逐字节一致。多条人工译文不一致时，旧版和新版的分组摘要都可能随进程哈希种子选择不同的示例译文。160 组任务差分里，8 组差异仅来自执行器拒收后的快照清理。两个过期审查版本请求仍按原约定返回 HTTP 500，详见文末。

## 第一轮 · 性能与历史修复

基线为 `e5f8607`，对照的程序和测试为 `73fb641`。下列数据来自同一台 Linux 主机，使用 Python 3.12.16 和 Node 24.24.0，输入全部为合成数据。计时使用 `perf_counter`，倍数取两版耗时中位数之比。

## 离线性能

| 执行路径 | 样本 | 次数 | 基线 | 修改后 | 倍数 |
| --- | --- | ---: | ---: | ---: | ---: |
| Gettext 文件预览 | 200 条文本，2,000 条术语，全命中 | 3 | 9,731.51 ms | 35.12 ms | 277.09× |
| Gettext 文件预览 | 20 条文本，40 条术语，全命中 | 9 | 6.64 ms | 5.72 ms | 1.16× |
| 构建术语索引并检查译文 | 100 条文本，1,000 条术语 | 5 | 2,351.02 ms | 6.79 ms | 346.04× |
| 审查页术语聚类查询 | 20,000 条术语，5,000 组，术语已载入 | 5 | 2,968.40 ms | 26.35 ms | 112.64× |
| 翻译规划 | 2,000 条已审记录，256 个新键，1 种源文 | 5 | 1,528.46 ms | 10.94 ms | 139.73× |
| 同上 | 10 种源文 | 5 | 162.86 ms | 10.68 ms | 15.25× |
| 同上 | 2,000 种源文 | 5 | 11.33 ms | 10.49 ms | 1.08× |

- 预览包含扫描、解析、翻译记忆查询、质量检查、文件渲染和报告写入。建库和生成输入在计时前完成。预览脚本禁止模型请求。大型样本输出的 SHA-256 在两版中均为 `6e73e0aab35a639cae4ef4a478fbab40ee4670098147d0a8dc978b220071932d`。
- 术语索引筛选候选项后，继续用原匹配器判断词界、作用域、变体和违规。审查页按源词分组，仍检查目标和作用域。两项基准的输出哈希前后一致。
- 翻译规划在当前表和历史表查已审核译文，比较有序索引两端以识别分歧。每轮核对全部译文和来源分类。单一重复源文样本的 SQLite 文件从 1,130,496 B 增至 1,437,696 B。新增索引在可写打开时建立，旧库只读打开时不会迁移。
- 这些结果仅描述表中负载。小型项目收益有限，真实模型服务、网络等待和远程发布均未计时。

## 复测

在分支根目录使用两个源码目录和同一套依赖。基准只在临时目录生成资源和数据库。

```bash
python -m pip install -e .
git worktree add --detach ../localizer-base e5f8607
for tree in ../localizer-base/src src
do
  PYTHONPATH="$tree" python benchmarks/bench_preview.py
  PYTHONPATH="$tree" python benchmarks/bench_preview.py --terms 40 --units 20 --repeats 9
  PYTHONPATH="$tree" python benchmarks/bench_rules.py --repeat 5
  PYTHONPATH="$tree" python benchmarks/bench_review.py --repeat 5
  PYTHONPATH="$tree" python benchmarks/bench_tm.py
done
python -X utf8 -m unittest discover -s tests
```

## 代码规模

用 `git ls-files -z src | xargs -0 wc -l` 统计已跟踪文件的换行符，含注释、空行和静态资源。测试含 fixtures，基准只计 Python 脚本。

| 范围 | 基线 | 修改后 | 变化 |
| --- | ---: | ---: | ---: |
| Python 生产代码 | 20,295 | 19,395 | −900 |
| Web 静态文件 | 3,858 | 3,996 | +138 |
| 整个 src | 24,153 | 23,391 | −762 |
| tests | 18,169 | 19,493 | +1,324 |
| benchmarks/*.py | 0 | 272 | +272 |
| src、tests 和基准脚本 | 42,322 | 43,156 | +834 |

生产目录缩减 3.15%，未达到减半目标。原有 800 项测试全部保留。额外测试与基准使合计行数增长 1.97%。

## 验证记录

三套环境均执行上面的完整 unittest 命令。Pydantic 1 通过 `python -m pip install -e . "pydantic>=1.10,<2"` 一次解析版本。单独把 Pydantic 降为 1.x 会使已安装的 Typer 0.29.3 缺少依赖，基线在该组合出现 10 项失败。两个 CI 工作流现使用同一次依赖解析。

| 本地环境 | 基线输出 | 分支输出 |
| --- | --- | --- |
| Pydantic 2.13.4 / Typer 0.29.3 | Ran 800 tests in 37.635s · OK (skipped=4) | Ran 843 tests in 42.766s · OK (skipped=4) |
| Pydantic 1.10.27 / Typer 0.28.0 | Ran 800 tests in 37.492s · OK (skipped=4) | Ran 843 tests in 43.219s · OK (skipped=4) |
| 全部可选依赖，Pydantic 2.14.4 | Ran 800 tests in 38.947s · OK (skipped=3) | Ran 843 tests in 43.699s · OK (skipped=3) |

三项仅适用于 Windows 文件共享语义。未安装 transformers 时另跳过一项本地快照诊断。全量套件用时与单独业务路径基准分开统计。

- 比较两个版本的公开函数、类和方法签名，含继承方法，共 1,254 项，未发现差异。19 组 CLI 帮助输出及退出码、54 组本地 HTTP 状态码与 JSON 响应一致。覆盖常规读取、缺失资源及写入校验，成功写入由端到端与属性测试另验。
- Chromium 158 在 1,440、768 和 390 像素宽度验证中英文切换、预设保存、预检失效与重跑、创建任务、七个运行标签页及历史导航。服务使用临时工程和本地模拟翻译器。未调用真实模型或发布到远端。
- 审查代码重构期间，测试曾复现自定义分组禁止写入时仍写入 5 条，以及并发确认后旧快照携带新修订号。保留公开分组过滤路径并提前读取日志版本后，[4 项投影测试](../tests/test_review_projection.py) 全部通过。

## 历史修复与属性

审计 `git log e5f8607 --no-merges --grep='^fix'` 的 27 条提交。通过有界枚举、固定种子随机样本和状态序列覆盖同类输入。验证失败路径时使用隔离目录中的修复前模块或针对单一判断的回退。CI 属性离线读取工作流，未执行真实发布。初次导入前的历史仅能根据已有回归用例补充。

| 历史提交 | 可执行的约束 |
| --- | --- |
| 3ad1686、4b70316 | [不同顺序的分支回切保持精确命中，人工退休项不再出现](../tests/test_history_tm_properties.py) |
| 37a8896、fe5e272、752600b、4eceaee | [预览与退休范围一致，前像冲突整批回滚，兼容旧输入](../tests/test_history_tm_properties.py) |
| 35df873、3aefbaa | [重建晋升复用项，存在人工分歧时拒绝批量覆盖](../tests/test_history_tm_properties.py) |
| 8e66a22、31cc7aa、8ed428f、c2df6b4 | [发布证据只累计实际参与的执行，保留单轮指标](../tests/test_history_release_properties.py) |
| 69b5284、e5f8607 | [轮换策略与面板一致，仅指定镜像的在线传输错误可回退](../tests/test_history_release_properties.py) |
| 8d2aaf2、e0c4576 | [重启后发布回执优先，审查依赖失效时拒绝提供残缺页面](../tests/test_history_ui_properties.py) |
| 6f5b0ce、8df4c7a、225aa14、71627f2、ef006eb、8eeb7a4、4f11002 | [语言切换、脏输入、重复提交、动态标识、可访问性文本](../tests/fixtures/dashboard-properties.js) |
| f8725da、a591de6、f3a2afb、1f64bf7 | [打包、扫描、运行环境及发布前置任务的成功条件](../tests/test_history_workflow_properties.py) |

补充验证覆盖初始导入中的 [P0、重试、占位符和发布边界](../tests/test_history_core_properties.py)、[规则与术语索引等价性](../tests/test_rules_properties.py) 和 [256 组翻译记忆一致性输入](../tests/test_reviewed_index.py)。

## 仍存在的兼容性问题

在临时工程使用过期的 `expected_log_revision` 调用 `/api/review/unify-majorities` 和 `/api/review/glossary-exclude`，基线和分支均返回 HTTP 500。两处触发的 `LogRevisionMismatch` 未导入，实际抛出 `NameError`。两版均未新增审查日志。将其改为 409 会改变现有错误响应，本次保留原行为。

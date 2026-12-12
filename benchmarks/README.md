# 性能、兼容性与历史回归验证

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

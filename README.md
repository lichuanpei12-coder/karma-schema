# karma-schema · 中文三元组抽取开发基线

## InstructIE 中文整段抽取

`--task instructie` 读取[清洗后的输入](data/instructie_zh/documents.json)，按给定主题载入[官方规则快照](data/instructie_zh/schema.json)。826 篇包含 3,641 条人工三元组，开发集 166 篇、留出集 660 篇。原始 1,002 篇中，155 篇含表外关系，另有 21 篇人工标注为空，均整篇剔除。推理只读取输入和主题规则；人工答案仅用于离线评分。每篇按整段处理，不要求给三元组指定源句。数据来源、ID 和清洗规则见[实施计划](docs/InstructIE中文Schema抽取实施计划.md)。

另有[事件、生物、人物、地理地区四主题子集](data/instructie_zh/subsets/four_topics_80_each/README.md)，按清洗集顺序每个主题取前 80 篇，共 320 篇。

配置现有模型 API 后，在仓库根目录执行。下面用开发侧的一篇示例分别生成基线和运行修订。每次运行选择新的空输出目录。

本机已验证的 ModelArts 模型为 `deepseek-v4.1-flash-1017`，可在下面前两条命令中追加 `--model deepseek-v4.1-flash-1017`。此次试跑对 `api.modelarts-maas.com` 使用直连。若使用同一网络环境，可在当前 PowerShell 会话执行 `$env:NO_PROXY = "$env:NO_PROXY,api.modelarts-maas.com"`。开发样本 `instructie-zh-0` 的 9 个阶段调用成功，基线与最终结果均为 TP=1、FP=1、FN=2。模型将嵌套地名抽成一个客体，人工标注给出两层“位于”。这项记录用于核验运行与评分链路，全量效果需单独测量。

```shell
python main.py --task instructie --stage baseline --subset dev --doc-ids instructie-zh-0 --output-dir output/ie-base
python main.py --task instructie --stage revise --baseline output/ie-base/baseline.json --output-dir output/ie-revision
python evaluate_instructie.py --manifest output/ie-revision/_run_manifest.json
```

整轮执行可使用 `--stage full`。以 `--subset dev` 或 `--subset holdout` 选择对应样本；省略子集和 ID 时处理全部输入。修订从基线恢复整段原文、候选、规则和三元组。每篇结果及请求记录在运行目录的 `documents/`；`scores.json` 包含各阶段、各主题的文档级精确匹配 micro-P/R/F1，以及哪些编辑挽回或损失了正确事实。接口错误会在运行清单标出对应文档和阶段。只有完整成功的运行可评分。[完整 Prompt](karma/agents/instructie/InstructIE_完整Prompt.md)

InstructIE 每次请求都会在控制台显示文档 ID、该篇内的调用序号和阶段名。请求返回时显示调用耗时及输入、输出 token 数，失败时也显示已用时间。每篇的 `audit.calls` 同步保存 `elapsed`（秒）；它包括请求重试期间的等待。

当前基线每篇调用两次模型。候选初抽（`entities`）返回一层 JSON 字符串数组，例如 `["青石站","南城区"]`，无候选时返回 `[]`。随后关系抽取（`extract`）直接使用原文和该名单。修订轮在文本对比后结合差异复核候选（`revise_entities`）。上面的九阶段实测记录来自移除基线复核前的版本。

在 InstructIE 模式，两种接口遇到密钥或权限错误（401、403）、模型或接口不存在（404）时，控制台立即报错并结束整次运行。服务以 400 或 422 明确报告密钥无效或模型不存在时也会停止。网络中断、限流（429）和服务端临时故障（5xx）会持续重试，按 Ctrl+C 可中止。模型已返回文本但候选格式不合要求时，该篇记为失败，原始回复保存在审计中。

### 续跑、反馈对照与评分

中断后对原命令追加 `--resume` 并使用同一输出目录。程序核对原文、所选 ID、模型、规则、阈值、代码和 Prompt，修订轮还核对基线摘要。已完成的样本直接复用；若完整流程已写入该篇初抽，恢复时沿用其候选和三元组。续跑支持本版本生成的检查点。历史冻结的 `baseline.json` 可以直接作为新修订的输入。

同一份开发集冻结基线可以运行两组修订。A 组复核候选，B 组直接使用基线候选，并复用 A 组已经产生的重建和 Compare 诊断。两组使用相同的模型、基线文件和选中 ID。以下命令假定已有开发集基线 `output/ie-base/baseline.json`，实际运行时可在模型调用命令追加同一个 `--model` 参数。

```shell
python main.py --task instructie --stage revise --subset dev --baseline output/ie-base/baseline.json --output-dir output/review-a
python main.py --task instructie --stage revise --subset dev --baseline output/ie-base/baseline.json --reuse-compare output/review-a/_run_manifest.json --skip-revise-entities --output-dir output/review-b
python evaluate_instructie.py --manifest output/review-a/_run_manifest.json --dump-errors
python evaluate_instructie.py --manifest output/review-b/_run_manifest.json --dump-errors
```

`scores.json` 的 `stage_deltas` 同时报告找回、误增、误删和清理的数量，以及严格 micro-F1 的差值。`baseline_to_final` 直接比较每篇两端的事实集合。`rejected_empty_replace` 计数被拒绝的空替换提议；`candidate_and_edit_seconds` 是每篇候选复核与三步编辑的模型调用耗时之和，可用于 A/B 比较。开发集可另存 `error_cases.json` 查看逐篇 FP、FN 和编辑。第一轮 Prompt 改进单独执行 `--stage baseline`，在相同 ID 上比较基线分数；留出集用于配置冻结后的评测。

## 默认开放抽取模式

本仓库以 KARMA 的开放抽取版本为起点。省略任务参数或指定 `--task open` 时使用原有流程。保留文件、旧版来源及逐文件省略项见[迁移清单](docs/迁移清单.md)。

KARMA 从原文中抽取「主体、关系、客体」三元组。默认输入是 BenchIE 中文时间地点回归集，共 **80 句、353 个 Gold 事实簇**。完整数据集共 300 句、991 个事实簇。先生成第一轮基线，再复用基线做第二轮反馈，最后用 Gold 对照评分。

v1125 和 v1126 的六次全量运行可在本地复核。[阶段进展与精确率优化计划](outputs/analysis_v1126_benchie_300/KARMA阶段进展与精确率优化计划.md) · [原始分卷与分数复算](https://github.com/lichuanpei12-coder/KARMA/tree/6a6837508e705ed51ee6a6090209d78e26521ae1/outputs/analysis_v1126_benchie_300/原始运行分卷/README.md)

## 项目结构

| 位置 | 用途 |
| --- | --- |
| `main.py`、`run_baseline.sh`、`run_revision.sh` | 命令行入口，以及基线与反馈的运行脚本。 |
| `karma/core/` | 流程调度、基线与运行清单保存、源句分组、反馈操作应用。入口见 [pipeline.py](karma/core/pipeline.py)。 |
| `karma/agents/` | 实体抽取与审校、关系抽取、拆分、重建、对比及 Add／Replace／Remove 等 Agent。查看 [Prompt 总览](karma/agents/Prompt总览.md) 和 [中文 Prompt 左右对照](outputs/prompt_comparison_benchie_zh/BenchIE中文Prompt修改前后对照.html)。 |
| `data/benchie-main/11.13 input/` | `benchie_zh_time_place_80.json` 提供默认的 80 句，`benchie_zh_karma_input.json` 提供完整的 300 句。评估按原始 `doc_id` 对齐 `benchie_zh_gold_clusters.json`。见 [数据说明](<data/benchie-main/11.13 input/README.md>)。 |
| `evaluate_benchie.py`、`evaluation_common.py` | 读取运行清单和 Gold，计算中文精确分和宽松分。 |
| `outputs/`、`tests/` | 前者存放运行结果及已有分析材料，后者包含离线测试。 |

## 快速运行

从本仓库的 [main 分支](https://github.com/lichuanpei12-coder/karma-schema/tree/main) 下载代码。Windows 上在项目根目录打开 Git Bash。使用已有 Python 环境安装依赖，并设置当前终端的模型 API Key。

```bash
python -m pip install -r requirements.txt
export KARMA_API_KEY="替换为你的模型 API Key"
bash run_baseline.sh
bash run_revision.sh
```

当前 `main.py` 的 `API_MODE=0` 使用 Chat Completions。默认服务地址和模型在 [main.py](main.py) 中定义。使用其他兼容服务时，设置与密钥匹配的 `KARMA_BASE_URL` 和 `KARMA_MODEL`。评估读取本地文件，可以单独运行。

用反馈脚本打印的「本次优化结果保存到」目录替换下方示例路径：

```bash
python evaluate_benchie.py "outputs/revisions/实际运行编号/1_1_benchie_zh_time_place_80"
```

- 基线脚本默认跑全部 **80 句**。要跑完整 300 句，把 [run_baseline.sh](run_baseline.sh) 中的输入文件名改成 `benchie_zh_karma_input.json`，保持 `SAMPLE_LIMIT=0`。脚本把成功生成的 `baseline.json` 路径写入 `outputs/current_baselines.txt`，反馈脚本从这里读取。
- 对比第二轮 Prompt 时，保留同一份 `baseline.json`，每次单独运行反馈并使用新的输出目录。对照得分时使用相同的样本、模型配置和 Gold 版本。
- 要选择特定样本，用 `python main.py --stage baseline --doc-ids benchie-zh-034 benchie-zh-247 --output-dir outputs/demo_baseline`。随后用 `python main.py --stage revise --baseline outputs/demo_baseline/baseline.json --output-dir outputs/demo_revision` 复用它。两个输出目录应为空或尚未创建。

## 完整流程

```mermaid
flowchart TD
    A[BenchIE 中文源句] --> B[预处理与实体、关系抽取]
    B --> C[冲突处理与集成筛选]
    C --> D[第一轮基线 baseline]
    D --> E[反馈输入 after_split，默认复用基线]
    E --> F[按源句重建文本并与原文对比]
    F --> G[实体审校与 Add、Replace、Remove 反馈]
    G --> H[冲突处理与集成筛选]
    H --> I[最终结果 final]
    D --> J[BenchIE 评分]
    E --> J
    I --> J
    K[人工标注 Gold] --> J
```

1. **生成基线**。预处理得到实际抽取文本，实体 Agent 提供候选对象，关系 Agent 按源句抽取三元组。第一轮经过冲突处理和集成筛选后写入 `baseline.json`，同时保存候选实体、源句和运行配置。默认直接使用预处理后的原文做抽取。
2. **复用基线做反馈**。默认跳过独立拆分 Agent，直接用基线三元组按源句重建文本并与原文比较。复现实验时，可在 `python main.py` 命令中添加 `--enable-triple-splitting`，让独立拆分先于重建运行。差异辅助实体审校和关系反馈。Add 补漏，Replace 修正已有表达，Remove 清理重复。三个 Agent 均在本次回复中直接完成所发现问题的新增、替换、拆分或删除。下一阶段读取已应用的结果继续独立检查。程序检验并应用操作，然后进行冲突处理和集成筛选，得到 `final`。
3. **用 Gold 评分**。Gold 只在这个环节读取。每个事实簇表示一项参考事实，簇内可以有多种三元组写法。评估按 `doc_id` 匹配本次样本，报告 `baseline`、`after_split`、`final` 三个检查点的 Precision、Recall 和 F1。用基线目录单独跑评估时只报告 `baseline`。

评分有两个口径。`benchie_exact` 按主体、关系、客体精确命中，重复命中同一事实簇的次数单列。`han_overlap_lenient` 允许部分重合，三个对应字段都要有重合，再在预测和事实簇之间做一对一匹配。先看两套分数在三个检查点的变化，再回到逐句记录判断具体的补漏、误删或字段边界变化。

## 跑完优先看什么

下表中的 `details/` 和 `benchie_evaluation/` 是本次基线或反馈的输出目录下的子目录。文件名里的 `N` 对应运行清单的 `source_index`，从 0 开始。定位样本时先按 `doc_id` 找到 `source_index`。

| 想确认什么 | 看哪个文件 | 重点看哪里 |
| --- | --- | --- |
| 跑完了吗，跑了哪些样本 | `details/_run_manifest.json` | `complete`、`documents[].doc_id`、`source_index`。反馈运行中的 `baseline_sha256` 可用来核对是否复用了同一份基线。 |
| 哪一阶段提升，哪里还有漏抽 | `benchie_evaluation/eval_benchie.json` | 先看 `stages` 下三阶段的 P／R／F1，再按 `samples[].doc_id` 查看预测命中、未命中和未覆盖的事实簇。 |
| 某个三元组在哪一步变了 | `details/_dump_docN_revision_result.json` | 顺着 `baseline` → `after_split` → `after_add` → `after_replace` → `after_revision` → `after_conflict_resolution` → `final` 查。`after_revision` 已应用反馈操作，`final` 是再经过冲突处理和集成筛选的结果。 |
| 拆分或反馈为何改了、为何没改 | `details/_dump_docN_splitting.json`、`details/_dump_docN_feedback_*.json` | 默认跳过时，拆分记录的 `audit.mode` 为 `skipped`，`after_split` 与基线相同。启用拆分或查看反馈时，对照输入、模型提议、程序接受和拒绝的操作、实际输出。发现某条修改只出现在提议中时，继续看该阶段的应用状态。 |
| 差异报告是否真的来自三元组问题 | `details/_dump_docN_feedback.json` | 对照源文 `text_a`、重建文 `text_b` 和 `diff`。默认逐句模式还会写出对应的 `_generation_*.json`、`_comparison_*.json`，便于定位单句。 |
| 实体边界或第一轮抽取哪里有问题 | `details/_dump_docN_r0_entity_audit.json`、`details/_dump_docN_r0_relationship_audit.json`、`details/_dump_docN_r1_entity_audit.json` | 前两个来自基线运行，第三个来自反馈运行。用于核对候选实体、源句归属和错误是否已在第一轮出现。 |

`baseline.json` 适合复用第一轮结果，`knowledge_graph_*.json` 适合查看本次累积的图谱。批量运行时，输出目录根部的 `all_relationships_*.csv` 和 `intermediate_results_*.json` 对应最后一篇；逐样本核对以清单和 `details/` 为准。

## 验证与来源

在项目根目录运行 `python -m unittest discover -s tests` 可以做离线检查。模型实际抽取用上面的运行命令。

代码许可见 [LICENSE](LICENSE)。研究引用及中文标注的来源和整理记录见 [KARMA 论文](https://arxiv.org/abs/2502.06472) 和 [BenchIE 数据说明](<data/benchie-main/11.13 input/README.md>)。

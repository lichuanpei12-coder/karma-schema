# HacRED `dev.json` 清洗与 300 篇分块数据集

本目录由 [prepare_dev.py](prepare_dev.py) 从原始 [../dev.json](../dev.json) 与 [../metadata/schema.json](../metadata/schema.json) 生成，原始 `data/HacRED/` 文件未作任何修改。

## 清洗规则与结果统计

详细剔除记录、文件校验和与关系统计见 [manifest.json](manifest.json)。

- **原始规模**：1,500 篇文档、11,273 条原始三元组、26 个关系（统一归入主题 `"通用"`）
- **整篇剔除（共 74 篇）**：
  - `h == t` 自环错标：**5 篇**（`id=3099, 1395, 11015, 6176, 12294`）
  - `h != t` 同名异类自连（`head == tail`，如同名电影改编自同名小说）：**69 篇**
  - 表外关系 / 空标注 / 无法对齐原文：**0 篇**
- **清洗保留**：**1,426 篇文档**、**10,264 条去重三元组**（文档内因同字面不同实体编号产生的重复三元组已去重 40 条），覆盖全部 **26/26** 个关系。
- **编号安全**：每篇保留原始 `source_id`，`doc_id` 统一为 `hacred-dev-{source_id}`，与 `gold.jsonl` 按 `doc_id` 精确对齐，互不影响。

## 300 篇分块清单

每个子目录均独立包含 `documents.json`、`gold.jsonl`、`schema.json`、`splits.json` 和 `manifest.json`，可直接作为独立小数据集运行。

| 子集目录 | 清洗后序号范围 | 文档数 | 三元组数 | 覆盖关系数 | 缺失关系 |
| --- | --- | ---: | ---: | ---: | --- |
| [parts/dev_part_01](parts/dev_part_01/manifest.json) | 1 – 300 | 300 | 2,335 | 26 / 26 | 无 |
| [parts/dev_part_02](parts/dev_part_02/manifest.json) | 301 – 600 | 300 | 1,900 | 25 / 26 | 改编自 |
| [parts/dev_part_03](parts/dev_part_03/manifest.json) | 601 – 900 | 300 | 2,166 | 26 / 26 | 无 |
| [parts/dev_part_04](parts/dev_part_04/manifest.json) | 901 – 1200 | 300 | 2,098 | 26 / 26 | 无 |
| [parts/dev_part_05](parts/dev_part_05/manifest.json) | 1201 – 1426 | 226 | 1,765 | 24 / 26 | 改编自、法人 |
| **全量清洗版** | 1 – 1426 | **1,426** | **10,264** | **26 / 26** | 无 |

## 运行与评分命令示例

以第一批 300 篇（`dev_part_01`，覆盖全部 26 个关系）为例，在仓库根目录执行：

```shell
# 1. 只跑第一轮基线（建议先加 --limit 5 冒烟确认）
python main.py --task instructie --stage baseline \
  --input data/HacRED/prepared_dev/parts/dev_part_01/documents.json \
  --schema data/HacRED/prepared_dev/parts/dev_part_01/schema.json \
  --output-dir output/hacred_dev_part01_base

# 2. 基于冻结基线跑第二轮反馈修订
python main.py --task instructie --stage revise \
  --baseline output/hacred_dev_part01_base/baseline.json \
  --output-dir output/hacred_dev_part01_rev

# 3. 离线评估（包含严格分、四角度评估与阶段得失归因）
python evaluate_instructie.py \
  --manifest output/hacred_dev_part01_rev/_run_manifest.json \
  --gold data/HacRED/prepared_dev/parts/dev_part_01/gold.jsonl
```

> 提示：若中途中断，可直接在原命令后追加 `--resume` 使用同一输出目录续跑；暂勿对 HacRED 传 `--dump-errors`（当前 `evaluate_instructie.py` 的该开关仅校验 InstructIE 的 `splits.json`）。

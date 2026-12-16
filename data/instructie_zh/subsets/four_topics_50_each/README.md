# InstructIE 四主题 50 篇子集

从 [826 篇非空 gold 清洗集](../../manifest.json) 按当前 7 主题 350 篇评估名单导出，覆盖 人物、事件、生物、地理地区 共 4 个主题、每主题 50 篇（合计 200 篇）。所有记录沿用原文档 ID、人工标注和开发集／留出集归属。

| 主题 | 样本 | 人工三元组 | 开发集 | 留出集 |
|---|---:|---:|---:|---:|
| 人物 | 50 | 271 | 8 | 42 |
| 事件 | 50 | 215 | 10 | 40 |
| 生物 | 50 | 316 | 9 | 41 |
| 地理地区 | 50 | 228 | 11 | 39 |
| 合计 | 200 | 1030 | 38 | 162 |

```shell
python main.py --task instructie --stage full --input data/instructie_zh/subsets/four_topics_50_each/documents.json --schema data/instructie_zh/subsets/four_topics_50_each/schema.json --output-dir output/four_topics_50_each
python evaluate_instructie.py --manifest output/four_topics_50_each/_run_manifest.json --gold data/instructie_zh/subsets/four_topics_50_each/gold.jsonl
```

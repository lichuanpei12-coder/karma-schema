# InstructIE 四主题子集

从 [826 篇非空 gold 清洗集](../../manifest.json) 的 [documents.json](../../documents.json) 按原文件顺序，在事件、生物、人物、地理地区四个主题中各取前 80 篇。所有记录沿用原文档 ID、原文顺序、人工标注和开发集／留出集归属。“地理”对应官方主题“地理地区”。

| 主题 | 样本 | 人工三元组 | 开发集 | 留出集 |
|---|---:|---:|---:|---:|
| 事件 | 80 | 357 | 14 | 66 |
| 生物 | 80 | 478 | 15 | 65 |
| 人物 | 80 | 444 | 15 | 65 |
| 地理地区 | 80 | 355 | 16 | 64 |
| 合计 | 320 | 1634 | 60 | 260 |

在仓库根目录指定本子集的输入和 schema，即可运行全套子集。仅需开发样本时，在抽取命令中追加 `--subset dev --splits data/instructie_zh/subsets/four_topics_80_each/splits.json`。

```shell
python main.py --task instructie --stage full --input data/instructie_zh/subsets/four_topics_80_each/documents.json --schema data/instructie_zh/subsets/four_topics_80_each/schema.json --output-dir output/four-topics-80-each
python evaluate_instructie.py --manifest output/four-topics-80-each/_run_manifest.json --gold data/instructie_zh/subsets/four_topics_80_each/gold.jsonl
```

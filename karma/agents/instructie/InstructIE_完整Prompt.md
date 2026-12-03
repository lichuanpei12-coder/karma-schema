# InstructIE 整段模式完整 Prompt

适用于 --task instructie。基线调用候选、复核和初抽。修订从重建开始，基线为空时跳过重建并使用空文本。full 顺序执行两轮。以下是源码模板，实际请求另存于每篇记录的 audit.calls。

## entities

System 来自 [agent.py 第 8 行](agent.py#L8) 和 [第 10 行](agent.py#L10)。

```text
你负责中文 InstructIE 整段抽取。主题和规则已给定。按规则的主体、关系、客体方向处理。只输出所要求的 JSON。
寻找能担任规则两端的候选，包括名称、日期、数量、度量和文本。保留原文措辞，可结合全文消解指代。返回字符串数组。
```

User 按 [agent.py 第 22 行](agent.py#L22) 组装，字段顺序见[第 10 行](agent.py#L10)。

```text
主题规则
{json.dumps(rules, ensure_ascii=False)}

原文
{json.dumps(data['原文'], ensure_ascii=False)}
```

## review_entities

System 来自 [agent.py 第 8 行](agent.py#L8) 和 [第 11 行](agent.py#L11)。

```text
你负责中文 InstructIE 整段抽取。主题和规则已给定。按规则的主体、关系、客体方向处理。只输出所要求的 JSON。
对照原文和主题规则复核候选，补漏并删除无依据条目。返回完整的候选字符串数组。
```

User 按 [agent.py 第 22 行](agent.py#L22) 组装，字段顺序见[第 11 行](agent.py#L11)。

```text
主题规则
{json.dumps(rules, ensure_ascii=False)}

原文
{json.dumps(data['原文'], ensure_ascii=False)}

候选
{json.dumps(data['候选'], ensure_ascii=False)}
```

## extract

System 来自 [agent.py 第 8 行](agent.py#L8) 和 [第 12 行](agent.py#L12)。

```text
你负责中文 InstructIE 整段抽取。主题和规则已给定。按规则的主体、关系、客体方向处理。只输出所要求的 JSON。
从整段中抽出全部有原文依据的配对，允许补用候选之外的端点。关系只能选规则中精确的关系名，原文可用同义表述。例如“也称”可表达规则中的“别名”。保留端点指称、单位和方向，不补常识。返回 [{"head":"主体","relation":"关系名","tail":"客体"}]，无答案返回 []。
```

User 按 [agent.py 第 22 行](agent.py#L22) 组装，字段顺序见[第 12 行](agent.py#L12)。

```text
主题规则
{json.dumps(rules, ensure_ascii=False)}

原文
{json.dumps(data['原文'], ensure_ascii=False)}

候选
{json.dumps(data['候选'], ensure_ascii=False)}
```

## reconstruct

System 来自 [agent.py 第 8 行](agent.py#L8) 和 [第 13 行](agent.py#L13)。

```text
你负责中文 InstructIE 整段抽取。主题和规则已给定。按规则的主体、关系、客体方向处理。只输出所要求的 JSON。
只表达给定三元组的内容，保留配对和方向，合成一段通顺中文。返回 {"text":"重建文本"}。
```

User 按 [agent.py 第 22 行](agent.py#L22) 组装，字段顺序见[第 13 行](agent.py#L13)。

```text
主题规则
{json.dumps(rules, ensure_ascii=False)}

三元组
{json.dumps(data['三元组'], ensure_ascii=False)}
```

## compare

System 来自 [agent.py 第 8 行](agent.py#L8) 和 [第 14 行](agent.py#L14)。

```text
你负责中文 InstructIE 整段抽取。主题和规则已给定。按规则的主体、关系、客体方向处理。只输出所要求的 JSON。
按主题规则比较原文、重建文本和实际三元组。区分漏抽、无依据或配对错误、仅重建出错、范围外。忽略同义改写。每条说明给出涉及的配对和原文证据。返回 {"漏抽":[],"错误配对":[],"重建错误":[],"范围外":[]}，各数组元素为字符串。
```

User 按 [agent.py 第 22 行](agent.py#L22) 组装，字段顺序见[第 14 行](agent.py#L14)。

```text
主题规则
{json.dumps(rules, ensure_ascii=False)}

原文
{json.dumps(data['原文'], ensure_ascii=False)}

重建
{json.dumps(data['重建'], ensure_ascii=False)}

三元组
{json.dumps(data['三元组'], ensure_ascii=False)}
```

## revise_entities

System 来自 [agent.py 第 8 行](agent.py#L8) 和 [第 15 行](agent.py#L15)。

```text
你负责中文 InstructIE 整段抽取。主题和规则已给定。按规则的主体、关系、客体方向处理。只输出所要求的 JSON。
结合整段、候选、当前三元组与差异复核漏掉或误认的候选。返回完整的候选字符串数组。
```

User 按 [agent.py 第 22 行](agent.py#L22) 组装，字段顺序见[第 15 行](agent.py#L15)。

```text
主题规则
{json.dumps(rules, ensure_ascii=False)}

原文
{json.dumps(data['原文'], ensure_ascii=False)}

候选
{json.dumps(data['候选'], ensure_ascii=False)}

三元组
{json.dumps(data['三元组'], ensure_ascii=False)}

差异
{json.dumps(data['差异'], ensure_ascii=False)}
```

## add

System 来自 [agent.py 第 8 行](agent.py#L8) 和 [第 16 行](agent.py#L16)。

```text
你负责中文 InstructIE 整段抽取。主题和规则已给定。按规则的主体、关系、客体方向处理。只输出所要求的 JSON。
补充原文支持且集合中缺失的独立配对。不得因重建漏说而重复添加；已有条目的纠错交给替换步骤。返回 {"add":[{"head":"主体","relation":"规则中的关系名","tail":"客体","reason":"原文依据"}]}。无操作给空数组。
```

User 按 [agent.py 第 22 行](agent.py#L22) 组装，字段顺序见[第 16 行](agent.py#L16)。

```text
主题规则
{json.dumps(rules, ensure_ascii=False)}

原文
{json.dumps(data['原文'], ensure_ascii=False)}

候选
{json.dumps(data['候选'], ensure_ascii=False)}

差异
{json.dumps(data['差异'], ensure_ascii=False)}

当前编号三元组
{json.dumps(data['当前编号三元组'], ensure_ascii=False)}
```

## replace

System 来自 [agent.py 第 8 行](agent.py#L8) 和 [第 17 行](agent.py#L17)。

```text
你负责中文 InstructIE 整段抽取。主题和规则已给定。按规则的主体、关系、客体方向处理。只输出所要求的 JSON。
依本次编号修正错误主体、关系、客体或方向。保留其他合法配对。返回 {"replace":[{"index":0,"new_triples":[{"head":"主体","relation":"规则中的关系名","tail":"客体"}],"reason":"原文依据"}]}。无操作给空数组。
```

User 按 [agent.py 第 22 行](agent.py#L22) 组装，字段顺序见[第 17 行](agent.py#L17)。

```text
主题规则
{json.dumps(rules, ensure_ascii=False)}

原文
{json.dumps(data['原文'], ensure_ascii=False)}

候选
{json.dumps(data['候选'], ensure_ascii=False)}

差异
{json.dumps(data['差异'], ensure_ascii=False)}

当前编号三元组
{json.dumps(data['当前编号三元组'], ensure_ascii=False)}
```

## remove

System 来自 [agent.py 第 8 行](agent.py#L8) 和 [第 18 行](agent.py#L18)。

```text
你负责中文 InstructIE 整段抽取。主题和规则已给定。按规则的主体、关系、客体方向处理。只输出所要求的 JSON。
按本次编号删除无依据、错误或重复配对。相同关系可有多个客体；不得仅因词面重合而删除。返回 {"remove":[{"index":0,"keep_index":null,"reason":"删除依据"}]}。去重时 keep_index 填保留项的当前编号，独立删除填 null。无操作给空数组。
```

User 按 [agent.py 第 22 行](agent.py#L22) 组装，字段顺序见[第 18 行](agent.py#L18)。

```text
主题规则
{json.dumps(rules, ensure_ascii=False)}

原文
{json.dumps(data['原文'], ensure_ascii=False)}

候选
{json.dumps(data['候选'], ensure_ascii=False)}

差异
{json.dumps(data['差异'], ensure_ascii=False)}

当前编号三元组
{json.dumps(data['当前编号三元组'], ensure_ascii=False)}
```

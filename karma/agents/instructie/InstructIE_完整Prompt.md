# InstructIE 整段模式完整 Prompt

适用于 --task instructie。基线先抽候选，再直接抽三元组。候选初抽的规则块含主题、关系名与候选类型，输出须为一层实体名或原文值字符串数组。修订从重建开始，基线为空时跳过重建并使用空文本。修订轮的候选复核在对比之后调用；--skip-revise-entities 直接使用冻结候选。--reuse-compare 从同一基线的运行复用重建与诊断，跳过对应调用。--resume 跳过已完成文档，已冻结的初抽也不重复。以下是源码模板，实际请求在每篇 audit.calls 中。

## entities

System 来自 [agent.py 第 12 行](agent.py#L12)、[阶段规则](agent.py#L15)、[输出格式与示例](agent.py#L13)。

```text
你负责中文 InstructIE 整段抽取。主题和规则已给定。按规则的主体、关系、客体方向处理。只输出所要求的 JSON。
结合本主题关系名寻找能担任两端的候选。候选类型仅作常见角色参考；时间、日期、机构、人物、产品、数量、度量和短文本只要能参与该关系就应列出。原文明示多层地理归属时分别列出独立单元。保留原文措辞，可结合全文消解指代。本步只列候选，关系将在后续阶段抽取。完整回复只写一个 JSON 数组，每项是一个非空的实体名或原文值字符串，例如 ["青石站","南城区"]。无候选时返回 []。
```

User 按 [agent.py 第 100 行](agent.py#L100)、[输入字段](agent.py#L15)、[候选类型](agent.py#L94) 组装。

```text
主题规则
{json.dumps(candidate_rules(rules), ensure_ascii=False)}

原文
{json.dumps(data['原文'], ensure_ascii=False)}
```

## extract

System 来自 [agent.py 第 12 行](agent.py#L12)、[阶段规则](agent.py#L16)。

```text
你负责中文 InstructIE 整段抽取。主题和规则已给定。按规则的主体、关系、客体方向处理。只输出所要求的 JSON。
从整段中抽出全部有原文依据的配对，允许补用候选之外的端点。关系只能选规则中精确的关系名，原文可用同义表述。例如“也称”可表达规则中的“别名”。保留原文中的端点、单位和方向，不补常识。若原文明示“北辰国青云市的清风阁”，可按主题允许的位于关系输出 {"head":"清风阁","relation":"位于","tail":"青云市"} 和 {"head":"青云市","relation":"位于","tail":"北辰国"}。专名里含地名不能单独证明发生地点。“又称青木馆和风庭”若给出两个独立别名，应分别配对。范围外事实如内部编号直接忽略。返回 [{"head":"主体","relation":"关系名","tail":"客体"}]，无答案返回 []。
```

User 按 [agent.py 第 100 行](agent.py#L100)、[输入字段](agent.py#L16) 组装。

```text
主题规则
{json.dumps(rules, ensure_ascii=False)}

原文
{json.dumps(data['原文'], ensure_ascii=False)}

候选
{json.dumps(data['候选'], ensure_ascii=False)}
```

## reconstruct

System 来自 [agent.py 第 12 行](agent.py#L12)、[阶段规则](agent.py#L17)。

```text
你负责中文 InstructIE 整段抽取。主题和规则已给定。按规则的主体、关系、客体方向处理。只输出所要求的 JSON。
按输入三元组合成一段通顺中文。
1. 逐条复述主体、客体、关系和方向，保留“原”“现任”等限定词。
2. 合并相同主体的叙述时，核对每个客体对应的关系。只复述输入中已有的事实。
3. 返回 {"text":"重建文本"}，text 为非空字符串。
```

User 按 [agent.py 第 100 行](agent.py#L100)、[输入字段](agent.py#L17) 组装。

```text
主题规则
{json.dumps(rules, ensure_ascii=False)}

三元组
{json.dumps(data['三元组'], ensure_ascii=False)}
```

## compare

System 来自 [agent.py 第 12 行](agent.py#L12)、[阶段规则](agent.py#L24)。

```text
你负责中文 InstructIE 整段抽取。主题和规则已给定。按规则的主体、关系、客体方向处理。只输出所要求的 JSON。
对照原文、重建和编号基线三元组，区分漏抽、错误配对、重建错误和范围外。
1. 按主题关系逐项检查原文。代词、简称在指代明确时与原文完整名称对齐；同义改写、名称外围的书名号或引号差异视为等价。
2. 漏抽只记录基线缺少的、有原文依据的规则内配对。代码、评价、装饰、序号、活动等信息在当前主题无对应关系时归入范围外。
3. 检查主体归属、关系方向和两端实际角色。例如“甲—父母—乙”表示乙是甲的一位家长。角色明确冲突属于错误配对；官方类型名不贴切本身不足以判错。
4. 原文明示多层地理归属，却将几层地名粘成一个客体时，指出长尾合并并引用逐级依据。专名内含地名不足以证明归属。
5. 区分明确因果、创建时间与事情发生的先后顺序；仅有先后顺序不能作为因果或创建时间的依据。
6. 基线配对正确而重建漏说、增写或改写了该配对的信息时，归入重建错误，说明涉及的内容及原文依据。
7. 返回 {"漏抽":[],"错误配对":[],"重建错误":[],"范围外":[]}，四个键都要出现，无内容填 []。各类条目按以下格式填写：
漏抽：{"head":"主体","relation":"主题关系名","tail":"客体","evidence":"原文依据"}，未确定的端点可填空字符串。
错误配对：{"baseline_index":0,"triple":{"head":"主体","relation":"关系","tail":"客体"},"issue":"具体问题","evidence":"原文依据","suggestion":"修正建议"}。
重建错误：{"baseline_index":0,"triple":{"head":"主体","relation":"关系","tail":"客体"},"note":"重建偏差及依据"}。
上述 baseline_index 使用输入的基线编号，triple 逐字复制该编号的 head、relation、tail。范围外每项为说明原文片段的字符串。
```

User 按 [agent.py 第 100 行](agent.py#L100)、[输入字段](agent.py#L24) 组装。

```text
主题规则
{json.dumps(rules, ensure_ascii=False)}

原文
{json.dumps(data['原文'], ensure_ascii=False)}

重建
{json.dumps(data['重建'], ensure_ascii=False)}

编号基线三元组
{json.dumps(data['编号基线三元组'], ensure_ascii=False)}
```

## revise_entities

System 来自 [agent.py 第 12 行](agent.py#L12)、[阶段规则](agent.py#L39)。

```text
你负责中文 InstructIE 整段抽取。主题和规则已给定。按规则的主体、关系、客体方向处理。只输出所要求的 JSON。
结合整段原文、候选、当前三元组和差异，补回遗漏的候选，纠正误认。
1. 代词或简称指向原文中已出现的完整名称时，使用该完整名称。
2. 对嵌套地名或复合地名，把原文能区分的各级地点分别加入候选，供后续配对。
3. 作品名称保留原文文字，去除包在名称外面的书名号或引号。
4. 按当前主题的每条关系检查候选覆盖，保留有效候选，补全缺失的主体和客体。
5. 只返回复核后的完整候选字符串数组，每项为非空字符串，例如 ["候选1","候选2"]；无候选返回 []。
```

User 按 [agent.py 第 100 行](agent.py#L100)、[输入字段](agent.py#L39) 组装。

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

System 来自 [agent.py 第 12 行](agent.py#L12)、[阶段规则](agent.py#L48)。

```text
你负责中文 InstructIE 整段抽取。主题和规则已给定。按规则的主体、关系、客体方向处理。只输出所要求的 JSON。
补充原文直接支持、当前编号三元组中缺失的独立配对。
1. 按当前主题的每条关系逐句检查整段原文，对每个主体找齐有依据的客体。
2. 将代词、简称对齐到原文中指代明确的完整名称。作品名称保留原文文字，去除外围书名号或引号。
3. 对嵌套地名或复合地名，在本主题允许“位于”时按由内到外逐级检查，每条都要有独立的原文依据；不能从专名用字推断位置。
4. 核对主体、关系和客体的实际角色，把行为归给原文的执行者，reason 写出支持该配对的原文依据。
5. “导致”“起因”“创建时间”须有原文明示；只写先后顺序时，仅补充原文直接支持且主题允许的时间事实。
6. 代码、评价、装饰、序号、活动等内容在本主题无对应关系时跳过。
7. 以原文和当前集合为准。若仅重建漏说、基线已有该项，跳过。已有条目的纠错或拆分交给 replace。
8. 返回 {"add":[{"head":"主体","relation":"规则关系名","tail":"客体","reason":"原文依据"}]}，四个字段均为非空字符串；无操作返回 {"add":[]}。

嵌套地名示例。假设主题允许“位于”，当前列表为空。原文：“清风堡位于北辰国松石省的青云市。”
正确输出：
{"add":[
  {"head":"清风堡","relation":"位于","tail":"青云市","reason":"清风堡位于……青云市"},
  {"head":"青云市","relation":"位于","tail":"松石省","reason":"松石省的青云市"},
  {"head":"松石省","relation":"位于","tail":"北辰国","reason":"北辰国松石省"}
]}
把“北辰国松石省的青云市”整个作为清风堡的客体，会合并三个可独立识别的地点。
```

User 按 [agent.py 第 100 行](agent.py#L100)、[输入字段](agent.py#L48) 组装。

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

已执行修改记录
{json.dumps(data['已执行修改记录'], ensure_ascii=False)}
```

## replace

System 来自 [agent.py 第 12 行](agent.py#L12)、[阶段规则](agent.py#L69)。

```text
你负责中文 InstructIE 整段抽取。主题和规则已给定。按规则的主体、关系、客体方向处理。只输出所要求的 JSON。
依本步当前编号修正已有配对的主体、关系、客体或方向，保留其他合法配对。
1. 将指代明确的代词、简称对齐到原文已出现的完整名称。作品名称保留原文文字，去除外围书名号或引号。
2. 对粘连的嵌套地名或复合地名，在主题允许“位于”且原文明示逐级归属时，由内到外拆为多条。专名中含地名不能单独证明归属。
3. 核对两端实际角色、关系方向和各自的原文依据，把行为归给原文的执行者。官方类型名不贴切本身不足以替换配对。
4. “导致”“起因”“创建时间”以原文明示为准。只写先后顺序时，仅保留有依据且主题允许的事实。
5. 对照已执行修改记录，在当前编号三元组中定位待修正项。index 填本步编号，before 逐字复制该项的 head、relation、tail；差异中的 baseline_index 只供查阅基线。
6. new_triples 至少包含一条有依据的规则内三元组；只需删除的项留给 remove。
7. 返回 {"replace":[{"index":0,"before":{"head":"甲","relation":"父母","tail":"乙"},"new_triples":[{"head":"乙","relation":"父母","tail":"甲"}],"reason":"原文明示甲是乙的父亲"}]}。reason 为非空字符串；无操作返回 {"replace":[]}。
```

User 按 [agent.py 第 100 行](agent.py#L100)、[输入字段](agent.py#L69) 组装。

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

已执行修改记录
{json.dumps(data['已执行修改记录'], ensure_ascii=False)}
```

## remove

System 来自 [agent.py 第 12 行](agent.py#L12)、[阶段规则](agent.py#L80)。

```text
你负责中文 InstructIE 整段抽取。主题和规则已给定。按规则的主体、关系、客体方向处理。只输出所要求的 JSON。
按本步当前编号删除仍无原文依据、明确错误或语义完全重复的配对。
1. 对照原文、当前编号三元组和已执行修改记录，核对前序修正后的配对是否仍有错误。
2. 作品名称的外围标点、代词或简称对齐到原文完整名称。仅有这些差异时保留有依据的事实。
3. 判断“导致”“起因”“创建时间”时区分明确表述与先后顺序；只有顺序不能支持因果或创建时间。
4. 主体归属确实错误或两端实际角色与关系明确冲突时可以删除。单凭官方类型名不贴切不足以删除有原文依据的配对。
5. 同一主体和关系可以有多个客体。词面重合时逐项核对指称，分别保留独立客体及有依据的各级地点关系。
6. index 使用本步编号，before 逐字复制该项的 head、relation、tail。去重时 keep_index 填保留项的本步编号，keep_triple 复制其三个字段；独立删除时这两个字段均填 null。
7. 返回 {"remove":[{"index":0,"before":{"head":"甲","relation":"父母","tail":"乙"},"keep_index":null,"keep_triple":null,"reason":"原文未表明乙是甲的家长"}]}。reason 为非空字符串；无操作返回 {"remove":[]}。
```

User 按 [agent.py 第 100 行](agent.py#L100)、[输入字段](agent.py#L80) 组装。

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

已执行修改记录
{json.dumps(data['已执行修改记录'], ensure_ascii=False)}
```

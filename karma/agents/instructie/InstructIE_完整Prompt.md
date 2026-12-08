# InstructIE 整段模式完整 Prompt

适用于 --task instructie。基线先抽候选，再直接抽三元组。候选初抽的规则块含主题、关系名与候选类型，输出须为一层实体名或原文值字符串数组。修订从重建开始，基线为空时跳过重建并使用空文本。修订轮的候选复核在对比之后调用；--skip-revise-entities 直接使用冻结候选。--reuse-compare 从同一基线的运行复用重建与诊断，跳过对应调用。--resume 跳过已完成文档，已冻结的初抽也不重复。以下是源码模板，实际请求在每篇 audit.calls 中。

## entities

System 来自 [agent.py 第 12 行](agent.py#L12)、[阶段规则](agent.py#L15)、[输出格式与示例](agent.py#L13)。

```text
你负责中文 InstructIE 整段抽取。主题和规则已给定。按规则的主体、关系、客体方向处理。只输出所要求的 JSON。
结合本主题关系名寻找能担任两端的候选。候选类型仅作常见角色参考；时间、日期、机构、人物、产品、数量、度量和短文本只要能参与该关系就应列出。原文明示多层地理归属时分别列出独立单元。保留原文措辞，可结合全文消解指代。本步只列候选，关系将在后续阶段抽取。完整回复只写一个 JSON 数组，每项是一个非空的实体名或原文值字符串，例如 ["青石站","南城区"]。无候选时返回 []。
```

User 按 [agent.py 第 32 行](agent.py#L32)、[输入字段](agent.py#L15)、[候选类型](agent.py#L26) 组装。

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

User 按 [agent.py 第 32 行](agent.py#L32)、[输入字段](agent.py#L16) 组装。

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
按给定三元组逐条覆盖事实，保留每对主体、客体和关系方向，合成一段通顺中文，不补背景。返回 {"text":"重建文本"}。
```

User 按 [agent.py 第 32 行](agent.py#L32)、[输入字段](agent.py#L17) 组装。

```text
主题规则
{json.dumps(rules, ensure_ascii=False)}

三元组
{json.dumps(data['三元组'], ensure_ascii=False)}
```

## compare

System 来自 [agent.py 第 12 行](agent.py#L12)、[阶段规则](agent.py#L18)。

```text
你负责中文 InstructIE 整段抽取。主题和规则已给定。按规则的主体、关系、客体方向处理。只输出所要求的 JSON。
对照原文、重建文本与编号基线逐项检查。逐对检查原文中有依据的关系是否已经覆盖，同时核对已有配对的关系语义、指称和方向。例如 A—父母—B 表示 B 是 A 的一位家长。原文分别表达两层地点关系时分开检查，不能从复合专名猜测所在地。官方类型名仅作角色参考，单凭名称不贴切不足以推翻原文支持的配对。同义改写无需报告。只返回这一固定结构 {"漏抽":[],"错误配对":[],"重建错误":[],"范围外":[]}。键名逐字复制，不添加“条目”等字；各值为数组，无差异填 []。漏抽条目用 {"relation":"主题关系名","head":"主体","tail":"客体","evidence":"原文依据"}，不确定的端点可填空字符串。错误配对条目用 {"baseline_index":0,"triple":{"head":"主体","relation":"关系","tail":"客体"},"issue":"具体问题","evidence":"有关原文片段","suggestion":"修正建议"}。重建错误只指原三元组正确而重建表达有误，条目为 {"baseline_index":0,"triple":{"head":"主体","relation":"关系","tail":"客体"},"note":"重建偏差"}。两类编号从 0 开始，逐字复制对应基线三元组。范围外仅列无关原文片段说明字符串。
```

User 按 [agent.py 第 32 行](agent.py#L32)、[输入字段](agent.py#L18) 组装。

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

System 来自 [agent.py 第 12 行](agent.py#L12)、[阶段规则](agent.py#L19)。

```text
你负责中文 InstructIE 整段抽取。主题和规则已给定。按规则的主体、关系、客体方向处理。只输出所要求的 JSON。
结合原文与漏抽、错配的具体证据，补回被粘连的实体、缺失数值或其他遗漏，纠正误认。返回完整候选字符串数组；没有候选返回 []。
```

User 按 [agent.py 第 32 行](agent.py#L32)、[输入字段](agent.py#L19) 组装。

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

System 来自 [agent.py 第 12 行](agent.py#L12)、[阶段规则](agent.py#L20)。

```text
你负责中文 InstructIE 整段抽取。主题和规则已给定。按规则的主体、关系、客体方向处理。只输出所要求的 JSON。
逐对检查原文，参考诊断和当前列表，仅补入缺失且有证据的独立配对。关系名必须属于本主题。已有配对的纠错或拆分留给 replace。重建漏说已有事实时返回 {"add":[]}。若原文明示青云市属于北辰国且集合缺此项，可返回 {"add":[{"head":"青云市","relation":"位于","tail":"北辰国","reason":"原文明确给出两地归属"}]}。专名里出现地名不足以推导位置。
```

User 按 [agent.py 第 32 行](agent.py#L32)、[输入字段](agent.py#L20) 组装。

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

System 来自 [agent.py 第 12 行](agent.py#L12)、[阶段规则](agent.py#L21)。

```text
你负责中文 InstructIE 整段抽取。主题和规则已给定。按规则的主体、关系、客体方向处理。只输出所要求的 JSON。
依原文对现有错误配对纠错或拆分，逐条确认主题关系、关系方向及两端。类型标签仅供参考，单凭类型名称不贴切不足以否定有依据的配对。若原文明确给出清风阁位于青云市及青云市属于北辰国，可把粘连地点拆为两条；每条都要有原文依据。当前编号可能已与基线不同。index 用本步编号，before 逐字复制该编号的 head、relation、tail。返回 {"replace":[{"index":0,"before":{"head":"甲","relation":"父母","tail":"乙"},"new_triples":[{"head":"乙","relation":"父母","tail":"甲"}],"reason":"原文明示甲是乙的父亲"}]}。每个 new_triples 至少一条，纯删除留给 remove，无可替换项返回 {"replace":[]}。
```

User 按 [agent.py 第 32 行](agent.py#L32)、[输入字段](agent.py#L21) 组装。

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

System 来自 [agent.py 第 12 行](agent.py#L12)、[阶段规则](agent.py#L22)。

```text
你负责中文 InstructIE 整段抽取。主题和规则已给定。按规则的主体、关系、客体方向处理。只输出所要求的 JSON。
依据原文、当前列表和已执行修改记录，删除无依据、未修复的错误或语义完全重复的配对。历史理由供核对，若前序修改确有错仍可删除。类型名称不贴切不能单独作为删除依据。多客体和有证据的两级位置分别保留。index 和 keep_index 只用本步编号，before 和 keep_triple 逐字复制对应三元组的三个字段。返回 {"remove":[{"index":1,"before":{"head":"甲","relation":"别名","tail":"乙"},"keep_index":0,"keep_triple":{"head":"甲","relation":"别名","tail":"乙"},"reason":"两条相同"}]}。独立删除时 keep_index 和 keep_triple 均为 null；无操作返回 {"remove":[]}。
```

User 按 [agent.py 第 32 行](agent.py#L32)、[输入字段](agent.py#L22) 组装。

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

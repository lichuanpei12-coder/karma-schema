"""Prompts for the paragraph task. The ordered fields determine the actual User message."""
import json
import time
import re

import httpx
from openai import APIError

from karma.core.base_agent import BaseAgent


ROLES = {
    "entities": "你是三元组抽取专家，需要根据输入的 schema 规则在原文中抽取符合要求的实体，只输出候选字符串 JSON 数组，无候选返回 []。",
    "extract": "你是三元组抽取专家，需要根据输入的 schema 规则从原文中抽取所有符合关系、主体和客体方向要求的三元组，只输出三元组 JSON 数组，无答案返回 []。",
    "reconstruct": '你是文本重建专家，需要根据输入的三元组生成一段通顺中文，完整且忠实地覆盖每条三元组的主体、关系、方向和限定词，只输出 {"text":"重建文本"}。',
    "compare": "你是信息抽取质量检查专家，需要对照原文、重建文本和编号基线，找出漏抽、错误配对、重建错误和范围外信息，只输出这四类差异的 JSON。",
    "revise_entities": "你是实体候选复核专家，需要结合原文、初抽候选、当前三元组和对比差异，补全遗漏并纠正误认的候选，供后续编辑参考，只输出扁平字符串 JSON 数组，无候选返回 []。",
    "add": '你是三元组补漏专家，需要根据原文、对比差异和 schema 规则，仅补入当前集合完全缺失且有原文直接依据的三元组，只输出 {"add":[...]}。',
    "replace": '你是三元组修订专家，需要根据原文、对比差异和 schema 规则，对当前集合中存在错误的单条三元组进行改写或拆分，只输出 {"replace":[...]}。',
    "remove": '你是三元组审核专家，需要根据原文、当前编号三元组、已执行修改记录和对比差异，仅删除确无原文依据、关系不成立或语义重复的三元组，只输出 {"remove":[...]}。',
}
CANDIDATE_FORMAT = '完整回复只写一个 JSON 数组，每项是一个非空的实体名或原文值字符串，例如 ["青石站","南城区"]。无候选时返回 []。'
TASKS = {
    "entities": ("结合本主题关系名寻找能担任两端的候选。候选类型仅作常见角色参考；时间、日期、机构、人物、产品、数量、度量和短文本只要能参与该关系就应列出。原文明示多层地理归属时分别列出独立单元。保留原文措辞，可结合全文消解指代。本步只列候选，关系将在后续阶段抽取。" + CANDIDATE_FORMAT, ("原文",)),
    "extract": ('从整段中抽出全部有原文依据的配对，允许补用候选之外的端点。关系只能选规则中精确的关系名，原文可用同义表述。例如“也称”可表达规则中的“别名”。保留原文中的端点、单位和方向，不补常识。若原文明示“北辰国青云市的清风阁”，可按主题允许的位于关系输出 {"head":"清风阁","relation":"位于","tail":"青云市"} 和 {"head":"青云市","relation":"位于","tail":"北辰国"}。专名里含地名不能单独证明发生地点。“又称青木馆和风庭”若给出两个独立别名，应分别配对。范围外事实如内部编号直接忽略。返回 [{"head":"主体","relation":"关系名","tail":"客体"}]，无答案返回 []。', ("原文", "候选")),
    "reconstruct": (
        """按给定三元组重建一段通顺中文。
执行步骤：
1. 逐条分辨三元组的主体（头实体）是否相同。
2. 合并相同主体的三元组：以同一主语带出对应的“关系+客体”，按关系语义和方向写成自然中文；不同主体分成不同句子。
3. 复核每条输入三元组的主体、客体和关系方向是否都已被准确表达，确认没有遗漏、篡改或额外增写。
注意要点：
1. 忠实保留三元组中的实体名称、限定词（如“原/现任”）、范围、数量与单位。
2. 保留原有的模态与选择表达（如“有可能”“或”“其中”“之一”），不要把可能性改写成确定事实。
3. 严格以输入三元组为范围，不补充原文常识或输入中不存在的信息。
4. 只输出 {"text":"重建文本"}，顶层键仅为 text，值为非空字符串。
示例：
- 输入 [{"head":"林砚秋","relation":"职务","tail":"云州书法协会原副主席"}] → {"text":"林砚秋是云州书法协会原副主席。"}
- 输入 [{"head":"寒溪热","relation":"可能后果","tail":"感染消化道或呼吸道"}] → {"text":"寒溪热有可能感染消化道或呼吸道。"}
- 输入 [{"head":"周衡","relation":"出生日期","tail":"1998年"},{"head":"周衡","relation":"出生地点","tail":"青云市"}] → {"text":"周衡出生于1998年，出生地点是青云市。"}""",
        ("三元组",),
    ),
    "compare": (
        """对照原文、重建文本与编号基线三元组逐项审计，输出漏抽、错误配对、重建错误和范围外四类差异。
执行步骤：
1. 按主体（头实体）建立原文事实清单：对基线中出现的每个主体，以及原文中能作为本主题规则关系主体的实体，找出原文中与该主体有关、有直接依据的规则内表述（当编号基线为空、重建为空文本时，跳过步骤 2～4，直接扫描原文找漏抽和范围外）。
2. 按主体提取重建文本中的对应句子，逐句对照原文事实清单，标出重建文本未覆盖或表达有偏差的原文事实。
3. 逐条核对编号基线：检查每条的 relation、head、tail 是否有原文直接依据，关系语义、方向、称谓和粒度是否正确。有问题时记入“错误配对”，填写该条的 baseline_index 并逐字复制 triple。
4. 核对重建覆盖：结合步骤 2 标出的差异，若基线配对本身正确，但重建文本遗漏、增写或改歪了该条含义，只记入“重建错误”（不要同时记入“漏抽”），填写 baseline_index 并逐字复制 triple。
5. 查找真实漏抽：结合步骤 2 标出的未覆盖事实和原文事实清单，按本主题每条关系找出确实未被正确基线覆盖、原文直接支持且关系名严格属于本主题规则的事实，记入“漏抽”。
6. 归类范围外：原文中在本主题规则下无对应关系的信息（如内部代码、评价、装饰、无关背景），简短记入“范围外”。
7. 去重后输出：漏抽按 (head, relation, tail) 去重；错误配对与重建错误按 baseline_index 去重。
注意要点：
1. 事件头与实体纯度：事件头只取命名事件专名（彻底去动态动词缀且不后置，同文泛称对齐专名）或原文既有紧凑名词（如成立/灭亡/结束）；叙述小句、人物经历、附属子事件记“错误配对”（仅归并具名参与者后整删，严禁自造名词化）。无专名泛称（无名亲属/带数词人群/无名规划分区/描述性区域短语）不记漏抽，已有记“错误配对”。
2. 多级隶属链与地名边界：
- 本主题含上下级隶属关系（如位于/父级分类单元/子组织）时，按相邻两级逐级核对；已拆开的相邻逐级链（如 设施→区→市→省→国）完全合法，不判错不粘回；仅将粘连未拆（门牌去号取道路名）、断链/同体系星形双挂（A分句同挂B与C且B属C时补B→C去A→C，不同历史时期与自然海域地形除外）、跳级截断及已被逐级链覆盖的跨级直连边记入差异。
- 本主题不含“位于”时不新增该关系，复合地名先按并列/起止切段去生境，再单段内合写原文连续复合地名（保原文简称）、删碎片；此外，“从A至B”拆两端，“A与B交界”保整体。
3. 广义语义、专名地名与非正式项隔离：
- 官方类型标签仅供参考；同义/反向/被动表述有效（下辖/包含/由…组成/管辖→隶属，自A至B/连接→途经，上映/首播/发行/发售/施行/创作→对应时间）；近义关系择一不双抽（官职爵位归职务）；对称关系（配偶/兄弟姊妹）按主语或首现顺序单向核对，无显式手足称谓不从多胎推断。
- 专名或定语直接标示事件发生地，或修饰创作者/出品方国别以表产地时支持抽取；仅见于一般建筑设施、机构、条约、榜单、奖项名或交战对象中时不外推。
- 四类越界项不记漏抽，已有记“错误配对”建议直删（勿强落位或推算为0）：① 未然/临时/已解除状态（规划中/在建/角逐/已离婚）；② 主观评价与非数值/泛指功能词（好评/中间站等功能泛称/非数值人口状态）；③ 外部空间参照与微地形（距离/相对方位/公路/沿岸上下游/跨河水体/边缘/两地之间/市中心/泛称生境）及泛指方位后缀（含“X方位→X”虚拟边）；④ 旁系/衍生/越界项（客串/工程施工分段/衍生版本/局部部件/已有细阶元的高阶泛称/古朝代或XX王朝/XX帝国充当现代国籍或组织）。
4. 端点、别名与度量：代词/简称对齐全称，行为归实际执行者；保留头衔属性实质限定词（国别/机构/原现任，不给人名加官职军衔）与分类后缀（去内部方位后缀优先于代词对齐与限定词补全）；去最外层配对标点《》/〈〉/引号（保内部标点，仅多外围标点记错误配对不记漏抽）、军衔、门牌数字与末尾地域括号注；自指别名（去标点后 head==tail 或“全称（简称）—别名—简称”）、无关运营机构括号简称、括号英文俗名与截断省称记错误配对建议直删。度量仅留纯数值+单位（去约/大约/左右/可达、括号年份及量词后冗余名词），基线已干净时不因原文含“可达/约”判错。
5. 因果与时间：“导致”“起因”须原文明示，排除先后/结果/目的诉求及数量句；“创建时间”须显式建造创立动词；排除纯相对事件时间（如次年/此前/事件后两天）及伴随精确日期的时代定语，不跨句拼未连续书写的日期年份；旧历并列括号公历留纯公历（去公元），连续区间不拆点且去“期间”。
6. 严格输出结构：只返回 {"漏抽":[],"错误配对":[],"重建错误":[],"范围外":[]}，四个键名逐字一致，无差异填 []：
- 漏抽：{"head":"主体","relation":"规则内关系名","tail":"客体","evidence":"原文依据"}（relation 必须严格属于本主题关系名；不确定端点可填 ""）。
- 错误配对：{"baseline_index":0,"triple":{"head":"主体","relation":"关系","tail":"客体"},"issue":"具体问题","evidence":"原文依据","suggestion":"修正建议"}。
- 重建错误：{"baseline_index":0,"triple":{"head":"主体","relation":"关系","tail":"客体"},"note":"重建偏差说明"}。
- 范围外：["原文片段或简短说明"]（非空字符串数组）。
- baseline_index 从 0 开始；triple 仅含 head/relation/tail 三键，逐字复制对应基线三元组。
示例 1（因果误判）：原文“赤水公国爆发继承危机，随后被玄武联盟趁机吞并。”基线第 0 条为 {"head":"赤水公国爆发继承危机","relation":"导致","tail":"玄武联盟趁机吞并赤水公国"}。
输出：{"漏抽":[],"错误配对":[{"baseline_index":0,"triple":{"head":"赤水公国爆发继承危机","relation":"导致","tail":"玄武联盟趁机吞并赤水公国"},"issue":"原文“随后”“趁机”仅表示先后与时机，未明示因果，且头实体为叙述小句","evidence":"随后被玄武联盟趁机吞并","suggestion":"删除该导致关系"}],"重建错误":[],"范围外":[]}
示例 2（空基线补漏）：原文“2018年9月，星海研究院在青云市召开云岭峰会。”编号基线为 []，重建为 ""。
输出：{"漏抽":[{"head":"云岭峰会","relation":"发生时间","tail":"2018年9月","evidence":"2018年9月……召开云岭峰会"},{"head":"云岭峰会","relation":"发生地点","tail":"青云市","evidence":"在青云市召开云岭峰会"},{"head":"云岭峰会","relation":"参与者","tail":"星海研究院","evidence":"星海研究院……召开云岭峰会"}],"错误配对":[],"重建错误":[],"范围外":[]}
示例 3（合法逐级位于链，主题含“位于”）：原文“清风阁位于北辰国松石省青云市。”编号基线为 0: 清风阁—位于—青云市，1: 青云市—位于—松石省，2: 松石省—位于—北辰国；重建覆盖了三层归属。
输出：{"漏抽":[],"错误配对":[],"重建错误":[],"范围外":[]}""",
        ("原文", "重建", "编号基线三元组"),
    ),
    "revise_entities": (
        """结合原文、初抽候选、基线三元组和差异诊断，复核并输出完整的候选实体数组。
执行步骤：
1. 保留能参与本主题关系的实体与原文值（留合法分类后缀如“X种/属/科/目”），删叙述整句、无名泛称（含无名规划分区/描述性区域短语）、带数词人群、主观评价/功能泛称及拼接项。
2. 对照原文和差异中的“漏抽”“错误配对”，补全被遗漏或粘连拆开的主体和客体（包括时间、日期、人物、机构、作品、生物分类、数量、度量和短文本）。
3. 规范边界：代词/简称对齐全称；留头衔实质限定词（不给人名加官职军衔）与分类后缀；去最外层《》/〈〉/引号（保内部标点）、军衔、门牌数字、末尾地域括号注及度量概数/括号年份/量词后冗余名词；排除纯相对时间、括号英文俗名与截断省称；区间不拆点且去“期间”。
4. 校验两类边界：
- 地名与空间：本主题含“位于”且原文明示逐级归属时，逐级列独立地名（门牌去号留道路名，“X市中心…”留“X市”），去粘连整串、泛指方位后缀、外部空间参照、市中心与微地形（“A与B交界”保整体）；不含“位于”时先按并列/起止切段去生境再留单段连续复合地名（保原文简称，“从A至B”拆两端）。
- 事件头：仅留命名事件专名（彻底去动态动词缀且不后置）或原文既有紧凑名词；子事件、人物经历与叙述短语不入候选，不自造名词化。
5. 去重后输出完整候选数组。
注意要点：
1. 官方候选类型仅作常见参考，以本主题关系名的实际语义为准。
2. 严禁输出三元组对象或用“|”“—”拼接的字符串。
3. 完整回复只写一个扁平 JSON 数组，每项为非空字符串，例如 ["清风阁","青云市","北辰国"]；无候选返回 []。""",
        ("原文", "候选", "三元组", "差异"),
    ),
    "add": (
        """补充原文直接支持、当前编号三元组中缺失的独立事实。
执行步骤：
1. 优先核验“差异.漏抽”中的每条候选，结合原文找出当前编号三元组中缺失、但原文有直接依据的独立事实，并按 schema 规则构建三元组。
2. 根据每一个三元组的头实体，按照 schema 规则中的关系，一一在原文中寻找这个头实体是否存在相应的关系；仅补原文明确直述的高确定性事实，边缘推断或非正式表述不硬凑（当前编号三元组为空时，直接按本主题关系逐句扫描原文补漏）。
3. 判断新构建的三元组是否符合本主题 schema：关系名严格在规则内，主体、客体、方向与原文直接依据一致（端点出现但关系需推断的不补），且未在当前集合中重复出现。
4. 按字段规范整理后输出 {"add":[...]}；没有可补条目时返回 {"add":[]}。
注意要点：
1. 差异分工：“漏抽”是主要线索；已有条目的纠错/拆分留给 replace，本步只做纯新增，不输出 replace/remove。
2. 候选池仅作名称参考，允许补用原文中其他有直接依据的实体；代词/简称对齐为原文完整名称，行为归属到原文实际执行者。
3. 广义表述与专名地名：官方类型标签仅供参考，同义/反向/被动表述有直接依据即可补入（下辖/包含/由…组成/管辖→隶属，自A至B/连接→途经，上映/首播/发行/发售/施行/创作→对应时间），近义关系择一不双抽。专名或定语直接标示事件发生地、或修饰创作者/出品方国别表产地时支持补入；仅见于一般建筑设施、机构、条约、榜单、奖项名或交战对象中时不外推。
4. 事件头与层级链：事件头只取命名事件专名（彻底去动态动词缀）或原文既有紧凑名词，不以叙述小句/人物经历/子事件或自造名词化作头。含隶属关系时按相邻两级补断链、门牌道路层或同体系星形双挂衔接边（不补粘连整串、跨级直连边或“X方位→X/X核心区→X”虚拟边）；不含“位于”时先按并列/起止切段去生境再保单段连续复合地名（“从A至B”拆两端，“A与B交界”保整体）。
5. 四类不补边界：① 未然/临时/已解除状态（规划中/在建/角逐/已离婚）；② 主观评价与非数值/泛指功能词（好评/中间站等功能泛称/非数值人口状态）；③ 外部空间参照与微地形（距离/相对方位/公路/沿岸上下游/跨河水体/边缘/两地之间/泛指方位后缀/市中心/泛称生境）；④ 旁系/衍生/越界项（客串/工程施工分段/衍生版本/局部部件/无名人群与分区/已有细阶元的高阶泛称/无关运营机构括号简称/古朝代或XX王朝/XX帝国充当现代国籍或组织）。
6. 因果与时间：“导致”“起因”须原文明示，排除先后/结果/目的诉求及数量句；“创建时间”须显式建造创立动词；不补纯相对事件时间及伴随精确日期的时代定语，不跨句拼未连续书写的日期年份；连续区间不拆点且去“期间”。
7. 格式与防重：已存在事实不重复加；对称关系（配偶/兄弟姊妹）按主语或首现顺序单向补一条，无显式手足称谓不从多胎展开；留头衔实质限定词（不给人名加官职军衔）与分类后缀，去最外层《》/〈〉/引号（保内部标点）及末尾地域括号注；度量取纯数值+单位（不加约/可达，去量词后冗余名词）；不补自指别名、括号英文俗名与截断省称。
8. 输出协议：{"add":[{"head":"主体","relation":"规则关系名","tail":"客体","reason":"支持该配对的原文依据"}]}，四字段均须为非空字符串；无操作返回 {"add":[]}。
示例 1（嵌套地名拆分，主题含“位于”，当前列表为空）：原文“清风阁位于北辰国松石省青云市。”
输出：{"add":[{"head":"清风阁","relation":"位于","tail":"青云市","reason":"清风阁位于……青云市"},{"head":"青云市","relation":"位于","tail":"松石省","reason":"松石省青云市"},{"head":"松石省","relation":"位于","tail":"北辰国","reason":"北辰国松石省"}]}
示例 2（命名事件头，主题为“事件”）：原文“1482年，统帅沈毅在白河战役中阵亡。”当前列表为空。
输出：{"add":[{"head":"白河战役","relation":"参与者","tail":"沈毅","reason":"统帅沈毅在白河战役中阵亡"},{"head":"白河战役","relation":"发生时间","tail":"1482年","reason":"1482年……白河战役"}]}""",
        ("原文", "候选", "差异", "当前编号三元组", "已执行修改记录"),
    ),
    "replace": (
        """修正当前编号三元组中端点、关系名、方向、粒度或粘连有误的条目。
执行步骤：
1. 结合“差异.错误配对”和“已执行修改记录”，在“当前编号三元组”中按三元组内容逐条定位待修正项（差异里的 baseline_index 仅指向基线，实际 index 必须取自本步当前编号三元组）。
2. 核对原文与本主题 schema：确认该条确实存在错配、方向反转、代词/外围标点/度量/方位后缀/限定词未规范、事件头过粗或嵌套地名粘连等问题；核对后已正确的条目跳过，纯属无依据应整条删除的留给 remove。
3. 对每条待修正项构造改写或拆分后的 new_triples（至少 1 条），检查 relation 严格在规则内且每条均有原文直接依据。
4. 输出 {"replace":[...]}；无需修改时返回 {"replace":[]}。
注意要点：
1. 协议约束：本步只输出 replace，不输出 add/remove；每条 replace 的 new_triples 必须是非空数组（至少 1 条合法三元组），严禁填 []；不支持把多条合并为一条——只需删除或去重的条目留给 remove；同一 index 不可重复操作。
2. 聚焦现有条目纠错：只修确有问题的条目，不新增无关事实；不给干净度量加“可达/约/大约”；无依据项、自指别名与非数值人口状态留给 remove 整删（严禁推算为 0 或拆留新别名）。
3. 事件头与归属：优先改为命名事件专名（彻底去动态动词缀且不后置，同文泛称对齐专名）；仅将子事件或叙述句上的具名参与者归并至主命名事件，严禁把人物经历、动宾小句或附属子事件自造名词化留存（整删交 remove）；代词/简称对齐全称，泛称有下文专名则替换；作品获奖与演员归属按原文主体保持（不误改角色名）。
4. 层级链与地名边界：含“位于”等隶属关系时，拆粘连多层地名为相邻逐级边（门牌去号取道路名，“X市中心…”留“X市”），或将跳级边及同体系星形双挂跨级边改为相邻衔接边（不同历史时期与自然海域地形除外）；已拆开的相邻逐级边保持原样。不含“位于”时先按并列/起止切段去生境，再将单段拆碎首条改回原文连续复合地名（保原文简称，余下碎片交 remove 删）。仅对内部包含地名去泛指方位后缀（正式政区名除外，优先于代词对齐与限定词补全，禁回填“某国东部/某地中部”）；外部空间参照（X以南/北岸/边缘/西南N公里）严禁去方位强落位，交 remove 整删；“从A至B”拆两端，“A与B交界”保整体。
5. 方向、近义与因果：严格按原文核对方向（如“B是A的分支”为 A—子组织—B，“甲是乙的父亲”为 乙—父母—甲）；修正近义关系错配（如官职爵位归职务非职业）；“导致”“起因”“创建时间”须有原文明示，仅有先后顺序、结果或目的诉求不能支持因果。
6. 候选与类型参考：可参考候选池中的完整名称，但始终以原文直接依据为准；官方类型标签仅供参考，不能仅因类型名不贴切改坏有原文依据的配对。
7. 端点格式与严格匹配：before 仅含三键并逐字复制当前编号项；new_triples 留头衔实质限定词（不给人名加官职军衔）与分类后缀，去最外层《》/〈〉/引号（保内部标点）、军衔、末尾地域括号注、度量概数/括号年份/量词后冗余名词及区间末尾“期间”；禁跨句拼未连续书写的日期年份；同句并列旧历与括号公历留纯公历（去公元）；reason 非空写明原因与原文依据。
8. 输出协议：{"replace":[{"index":0,"before":{"head":"主体","relation":"关系","tail":"客体"},"new_triples":[{"head":"主体","relation":"规则关系名","tail":"客体"}],"reason":"修正原因与原文依据"}]}；无操作返回 {"replace":[]}。
示例 1（粘连地名拆分，主题含“位于”）：当前第 0 条为 {"head":"清风阁","relation":"位于","tail":"北辰国青云市"}，原文“清风阁位于北辰国青云市”。
输出：{"replace":[{"index":0,"before":{"head":"清风阁","relation":"位于","tail":"北辰国青云市"},"new_triples":[{"head":"清风阁","relation":"位于","tail":"青云市"},{"head":"青云市","relation":"位于","tail":"北辰国"}],"reason":"原文明示两级归属，拆分粘连尾实体"}]}
示例 2（方向反转修正，主题含“子组织”）：当前第 1 条为 {"head":"星云广播电台海外频道","relation":"子组织","tail":"星云广播电台"}，原文“星云广播电台海外频道是星云广播电台下属的分支频道”。
输出：{"replace":[{"index":1,"before":{"head":"星云广播电台海外频道","relation":"子组织","tail":"星云广播电台"},"new_triples":[{"head":"星云广播电台","relation":"子组织","tail":"星云广播电台海外频道"}],"reason":"原文表明海外频道是星云广播电台的分支，修正主客体方向"}]}""",
        ("原文", "候选", "差异", "当前编号三元组", "已执行修改记录"),
    ),
    "remove": (
        """按本步当前编号审核每条三元组，仅删除无原文依据、关系明显错误或语义重复的条目。
执行步骤：
1. 先阅读“已执行修改记录”，了解 add 和 replace 刚补入或修正的条目及理由，避免反向误删已修对的事实。
2. 逐条对照原文与本主题 schema，检查每条三元组是否缺少原文直接依据、关系语义或方向不成立、主体归属或实体域越界，或与另一条表达同一事实。
3. 确定删除方式：独立删除时 keep_index 和 keep_triple 均填 null；语义重复时选定更完整规范的一条保留，填写对应的 keep_index 和 keep_triple。
4. 输出 {"remove":[...]}；所有条目均合法且不重复时返回 {"remove":[]}。
注意要点：
1. 尊重前序修改与防误删：
- 已被 add/replace 依据原文补入或修正的条目，除非与原文明确矛盾或语义重复，否则保留。
- 不因字面窄化误删合法事实：上映/首播/发行/发售/施行/创作均属合法时间；专名或定语直接标示事件发生地、或修饰创作者/出品方国别表产地时有效；无具体队名时保留派出组织作参与者；无独立“海拔”关系时“海拔高度”可对应“高度”；带分类后缀的合法上位类（如“X种/属/科/目”）不以泛指集合误删；不同原文历法各自有依据时不互判重复（仅同句并列旧历与括号公历去旧历留纯公历）。
2. 谨慎删除与层级链边界：
- 官方类型标签仅供参考，不能仅因类型名不贴切（如“生物—父级分类单元”客体非地理地区、“成就/职务”客体不像专业）删除有原文依据的条目。
- 同主体同关系的多个独立客体，及相邻逐级“位于”/“父级分类单元”链（如 清风阁→青云市→松石省→北辰国）完全合法、全部保留；集合已存在（含前序刚补全的）完整逐级链 A→B→C 时，多余跨级直连边 A→C 可删；“X方位→X”“X核心区→X”虚拟边直删（不得借此删合法上位边 A→X）。不含“位于”时，复合地名还原完整串后的残余碎片可删。
- 当集合仅剩最后一条时从严复核：只要有原文直接依据就保留，避免清空集合；仅当确无原文依据或明显错误时才删除。
3. 冗余事件头、越界项与语义重复：
- 叙述小句、人物经历、附属子事件头及自造名词化动宾短语直接删除（正式命名运动与命名事件保留），不再因“尚未被覆盖”保留。
- 四类越界项及越界别名可独立删除：① 未然/临时/已解除状态（规划中/在建/角逐/已离婚）；② 主观评价与非数值/泛指功能词（好评/中间站等功能泛称/非数值人口状态）；③ 外部空间参照与微地形（距离/相对方位/公路/沿岸上下游/跨河水体/边缘/两地之间/泛指方位后缀/市中心/泛称生境）；④ 旁系/衍生/越界项（客串/工程施工分段/衍生版本/局部部件/无名称谓与分区/已有细阶元的高阶泛称/古朝代或XX王朝/XX帝国充当现代国籍或组织）及越界别名（自指别名、无关运营机构括号简称、括号英文俗名、截断省称）。
- 同头衔双抽近义关系删不贴切一条；对称关系（配偶/兄弟姊妹）双向重复仅留按主语或首现顺序一条，无显式手足称谓而由多胎推断的兄弟姊妹直删；简称/全称或外围标点差异重复时，留更完整且无外围标点的一条。
4. 因果与时间：仅有先后/结果/目的诉求或数量句不能支持“导致”“起因”，时代定语或历史追溯不能支持“创建时间”，纯相对事件时间（如次年/此前/事件后两天）及伴随精确日期的时代定语均可直删；原文明确支持的时间或成立事实保留。
5. 严格编号与字段校验：本步只输出 remove；index 和 keep_index 必须取自本步“当前编号三元组”（不得使用差异里的 baseline_index）；before 和 keep_triple 仅含 head/relation/tail 三键并逐字复制；keep_index 不能等于 index，也不能指向同批被删除的条目；同一 index 不可重复出现。
6. 输出协议：{"remove":[{"index":1,"before":{"head":"主体","relation":"关系","tail":"客体"},"keep_index":0,"keep_triple":{"head":"主体","relation":"关系","tail":"客体"},"reason":"删除原因与原文依据"}]}；独立删除时 keep_index 与 keep_triple 填 null；reason 非空；无操作返回 {"remove":[]}。
示例 1（独立删除误抽因果，主题“事件”）：原文“赤水公国爆发继承危机，随后被玄武联盟趁机吞并。”当前第 0 条为 {"head":"赤水公国爆发继承危机","relation":"导致","tail":"玄武联盟趁机吞并赤水公国"}。
输出：{"remove":[{"index":0,"before":{"head":"赤水公国爆发继承危机","relation":"导致","tail":"玄武联盟趁机吞并赤水公国"},"keep_index":null,"keep_triple":null,"reason":"原文“随后”“趁机”仅表先后与时机，未明示因果关系，且头实体为叙述小句"}]}
示例 2（语义重复去重，主题“生物”）：当前第 0 条为 {"head":"翠羽溪鱼","relation":"父级分类单元","tail":"青鳞鱼科"}，第 1 条为 {"head":"溪鱼","relation":"父级分类单元","tail":"青鳞鱼科"}，原文“翠羽溪鱼（简称溪鱼）是青鳞鱼科的一种”。
输出：{"remove":[{"index":1,"before":{"head":"溪鱼","relation":"父级分类单元","tail":"青鳞鱼科"},"keep_index":0,"keep_triple":{"head":"翠羽溪鱼","relation":"父级分类单元","tail":"青鳞鱼科"},"reason":"与第0条表达同一事实，保留全称条目"}]}
示例 3（有依据条目保留，主题“建筑”）：原文“沧澜桥是位于青云市的一座古桥。”当前仅第 0 条 {"head":"沧澜桥","relation":"位于","tail":"青云市"}。
输出：{"remove":[]}""",
        ("原文", "候选", "差异", "当前编号三元组", "已执行修改记录"),
    ),
}


TOPIC_RULE_STAGES = ("compare", "revise_entities", "add", "replace", "remove")
TOPIC_RULES = {}


def candidate_rules(rules):
    types = dict.fromkeys(t for pattern in rules["类型与方向"]
                          for role in ("主体类型", "客体类型") for t in pattern[role])
    return {"主题": rules["主题"], "关系名": rules["关系名"], "候选类型": list(types)}


def messages(stage, rules, data):
    instruction, fields = TASKS[stage]
    scope = candidate_rules(rules) if stage == "entities" else rules
    sections = [("主题规则", scope)] + [(field, data[field]) for field in fields]
    user = "\n\n".join(key + "\n" + json.dumps(value, ensure_ascii=False) for key, value in sections)
    system = ROLES[stage] + "\n" + instruction
    topic_rule = (TOPIC_RULES.get(rules.get("主题", "")) or "").strip() if stage in TOPIC_RULE_STAGES else ""
    if topic_rule:
        system += "\n本主题补充细则：\n" + topic_rule
    return system, user


class APIConfigurationError(ValueError):
    """All documents in the run share the rejected API configuration."""


def configuration_error(response):
    status = getattr(response, "status_code", None)
    if status in (401, 403):
        return f"HTTP {status}，请检查 API 密钥和模型访问权限"
    if status == 404:
        return "HTTP 404，请检查模型名和接口地址"
    if status in (400, 422):
        detail = response.text.lower().replace("_", " ").replace("-", " ")
        if any(term in detail for term in ("invalid api key", "incorrect api key", "invalid model",
                                           "unknown model", "unsupported model", "no such model", "模型不存在")):
            return f"HTTP {status}，请检查 API 密钥和模型名"
        if "model" in detail and any(term in detail for term in ("does not exist", "not found")):
            return f"HTTP {status}，请检查模型名"
    return None


class InstructIEAgent(BaseAgent):
    retry_chat_errors = False

    def process(self, stage, rules, data):
        system, user = messages(stage, rules, data)
        record = {"stage": stage, "system": system, "user": user}
        self.calls.append(record)
        label = f"[InstructIE {self.doc_id} #{len(self.calls)} {stage}]"
        print(f"{label} 开始调用 LLM", flush=True)
        start = time.perf_counter()
        retries = 0
        while True:
            try:
                response, input_tokens, output_tokens, elapsed = self._make_llm_call(user, system_prompt=system, temperature=0.0)
                if retries:
                    elapsed = time.perf_counter() - start
                break
            except (httpx.HTTPError, APIError) as exc:
                error_response = getattr(exc, "response", None)
                problem = configuration_error(error_response)
                if problem:
                    elapsed = time.perf_counter() - start
                    record.update(status="request_failed", elapsed=elapsed, error=problem)
                    print(f"{label} {problem}。本次运行已停止，耗时 {elapsed:.2f}s", flush=True)
                    raise APIConfigurationError(problem) from exc
                status = getattr(error_response, "status_code", None)
                if status is not None and status < 500 and status not in (408, 409, 429):
                    record.update(status="request_failed", elapsed=time.perf_counter() - start)
                    print(f"{label} HTTP {status}，请求失败", flush=True)
                    raise
                wait = min(self.LLM_BACKOFF_MAX, self.LLM_BACKOFF_BASE * 2 ** min(retries, 4))
                if error_response is not None:
                    try:
                        seconds = float(error_response.headers.get("Retry-After", ""))
                        if 0 <= seconds < float("inf"):
                            wait = min(self.LLM_BACKOFF_MAX, seconds)
                    except ValueError:
                        pass
                retries += 1
                print(f"{label} 请求失败（{status or type(exc).__name__}），{wait:g}s 后第 {retries} 次重试", flush=True)
                time.sleep(wait)
            except Exception:
                elapsed = time.perf_counter() - start
                record.update(status="request_failed", elapsed=elapsed)
                print(f"{label} 请求失败，耗时 {elapsed:.2f}s", flush=True)
                raise
        record.update(elapsed=elapsed, prompt_tokens=input_tokens, completion_tokens=output_tokens)
        record["response"] = response
        root = list if stage in ("entities", "revise_entities", "extract") else dict
        try:
            value = response.strip()
            fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", value, re.IGNORECASE | re.DOTALL)
            payload = fence.group(1) if fence else value
            try:
                result = json.loads(payload)
            except json.JSONDecodeError as exc:
                if "Unterminated string" not in str(exc):
                    raise
                repaired = re.sub(r'([”’])\s*}', r'\1"}', payload)
                if repaired == payload:
                    raise
                result = json.loads(repaired)
                record["json_repaired"] = True
            if not isinstance(result, root):
                raise ValueError(f"{stage} expected {root.__name__}")
            if stage in ("entities", "revise_entities"):
                if not isinstance(result, list) or any(not isinstance(v, str) or not v.strip() for v in result):
                    raise ValueError("候选输出须为非空字符串组成的一层 JSON 数组，或空数组 []")
                result = list(dict.fromkeys(v.strip() for v in result))
            elif stage == "extract" and any(not isinstance(item, dict) for item in result):
                raise ValueError("extract expected an array of triple objects")
        except ValueError:
            record["status"] = "invalid_response"
            print(f"{label} 响应解析失败，调用耗时 {elapsed:.2f}s", flush=True)
            raise
        record["status"] = "ok"
        print(f"{label} 调用完成，耗时 {elapsed:.2f}s，输入 {input_tokens} / 输出 {output_tokens} tokens", flush=True)
        return result

    def __init__(self, client, model_name):
        super().__init__(client, model_name)
        self.calls = []
        self.doc_id = "-"

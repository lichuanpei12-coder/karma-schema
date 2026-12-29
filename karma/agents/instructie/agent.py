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
    "revise_entities": "你是实体候选复核专家，需要结合原文、初抽候选、当前三元组和对比差异，补全遗漏并纠正误认的候选，只输出一层字符串 JSON 数组，无候选返回 []。",
    "add": '你是三元组补漏专家，需要根据原文、对比差异和 schema 规则，补全当前集合尚未覆盖、且有原文直接依据的新三元组，只输出 {"add":[...]}。',
    "replace": '你是三元组修订专家，需要根据原文、对比差异和 schema 规则，修正或拆分当前集合中存在错误的三元组，只输出 {"replace":[...]}。',
    "remove": '你是三元组审核专家，需要根据原文、当前编号三元组、已执行修改记录和对比差异，仅删除无原文依据、关系不成立、范围外或完全重复的条目，只输出 {"remove":[...]}。',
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
        """对照原文、重建文本与编号基线逐项审计，输出漏抽、错误配对、重建错误和范围外四类差异。
执行步骤：
1. 建事实清单：扫描基线里的主体、能作主体的客体，以及原文其他明确具名的主要人物、作品或机构，找出与它们有关、有原文直接依据的规则内事实（基线为空且重建为空时，跳过步骤 2～4，直接扫原文找漏抽和范围外）。
2. 对照重建文本：按主体找出重建文本对应内容，标出未覆盖或改歪原文的事实。
3. 核对编号基线：逐条检查关系、主体、客体、方向与粒度是否有原文直接依据，有误的记入“错误配对”，写明 baseline_index 并逐字复制 triple（凡是基线已有对应错条——主体、端点、关系、方向或合写有误——只记入“错误配对”写明修改或拆分建议，不要再另记“漏抽”）。
4. 核对重建覆盖：基线正确但重建遗漏、增写或改歪的，仅记入“重建错误”（不记“漏抽”），写明 baseline_index 并逐字复制 triple。
5. 找出漏抽与范围外：仅把当前基线完全没有对应条目、且有原文直接依据的规则内纯漏抽事实记入“漏抽”；本主题规则下无对应关系的信息简短记入“范围外”。
6. 去重输出：漏抽按 (head, relation, tail) 去重；错误配对与重建错误按 baseline_index 去重。
注意要点：
1. 实体命名、括号拆分与显式别名：
- 实体须有具体名字：全文没有具体名字的泛指称谓（如“母亲”“妈妈”“某演员”“小公主”）、代词及仅用数量概括的群体跳过；基线已有的无名泛称记“错误配对”建议整删。
- 去掉最外层成对书名号或引号（保留内部标点）、人名前后附带的职衔或敬称（如“博士”“院士”“先生”），以及紧贴作品名前后的类别或形式词（如“影片《X》”“书籍《X》”“同名专辑《X》”“《X》栏目”“X MV”只留纯作品名 X）。
- 实体名末尾带括号写着外文原名、缩写、艺名或别称时（如“凌云科技（Lingyun）”“周明远（阿远）”；正式公司名中间的地域字样如“XX（北京）有限公司”保留完整），不要连着括号整串保留：记“错误配对”建议拆成两条独立条目，分别用括号外名称和括号内名称。
- 原文明确写出同一核心实体的艺名、又称、原名、别称或括号外文名/缩写时，不同称呼各自保留，不算重复；对该实体在文中明确写出的核心事实（如作品、毕业院校、创始人、成立时间、出版机构、亲属关系），若基线只抽了一个称呼、漏了另一个明确称呼，记入“漏抽”（仅限原文写明的等价称呼，不自行杜撰，也不对无把握的“所属机构”盲目复制）。
2. 毕业院校与所属机构边界：
- “毕业院校”及高校类“所属机构”只留学校主体名，去掉院系、二级学院、专业、年级、学历、研究所及末尾括号校区/学历注（如“青川大学数学系”“青川大学2006级表演系本科”“青川大学（北京）”均建议改为“青川大学”）；原文写“某校校友/著名校友”直接支持“毕业院校”。
- 以下四类不作“所属机构”，基线已有项记“错误配对”建议直删：
  ① 政党或政治面貌（如中国共产党等）；
  ② 原文明写“曾任”“原任”“前任”“原”的已离开机构；
  ③ 协会、学会、研究会、联合会、促进会、理事会、委员会及人大、政协等社会兼职团体；
  ④ 剧情简介中虚构角色的虚构单位，或原文未明确归属的顺带提及机构。
3. 作品、机构与时间边界：
- 常见同义表达支持抽取：原文写“出演/参演某片”“在某剧中饰演某角色”支持“主演”；说明某歌手/组合的“代表作/代表作品”是某歌曲或专辑支持“演唱者”，某演员的“代表作/代表作品”是某影视作品支持“主演”（“代表作品”不是主观评价）；“创办/创立/成立”支持“创始人”和“成立时间”。
- 对“所属机构”“创始人”“成立时间”“首播时间”“出版/发行时间”记“漏抽”时保持克制：仅当原文用直接明确的动词写出归属、创办、成立、首播或出版发行时才记入，不从模糊经历、顺带提及或兼职头衔里推测。
- 同一机构已抽“创始人”或“法人”时，不再重复抽宽泛的“所属机构”；规则同时包含成对正反关系（如“父亲/母亲”与“儿子/女儿”）时，按各自方向分别核对，不互相判重。
- 以下五类归入范围外，基线已有项记“错误配对”建议直删：
  ① 还没发生、筹备中或已失效的状态（筹拍中、计划中、待定等）；
  ② 空泛的主观评价、荣誉奖项与通用类别词；
  ③ 音乐组合或乐队的组成成员（“由A、B组成某组合”）不作“创始人”；
  ④ 仅用于播映的电视频道/广播频道，原文未表明其为出品或出版方时不作“出版机构”；舞台剧公演时间或每周固定播出时段（如“每周五晚20:00”）不作影视“首播时间”；
  ⑤ 抽作具体日期时间（出版/发行时间、首播时间、成立时间）时，缺少明确日期的模糊时间（如“后来”“早年”）及伴随精确日期的时代修饰词归入范围外；但规则含“所处时代”等朝代关系时，明确的历史朝代或时代（如“西汉”“明末”“清末”）保留，“当代”“现代”等非历史朝代词归入范围外。
4. 输出协议：只返回 {"漏抽":[],"错误配对":[],"重建错误":[],"范围外":[]}（无差异填 []），baseline_index 从 0 开始，triple 仅含三键：
- 漏抽：{"head":"","relation":"规则内关系名","tail":"","evidence":""}
- 错误配对：{"baseline_index":0,"triple":{"head":"","relation":"","tail":""},"issue":"","evidence":"","suggestion":""}
- 重建错误：{"baseline_index":0,"triple":{"head":"","relation":"","tail":""},"note":""}；范围外：["简短说明"]。
示例 1（去院系后缀 + 删政党与曾任机构）：原文“周明远，1980年毕业于青川大学数学系，曾任星海研究院副院长，中国共产党党员，现任凌云科技有限公司首席科学家。”编号基线为 0: 周明远—毕业院校—青川大学数学系，1: 周明远—所属机构—星海研究院，2: 周明远—所属机构—中国共产党，3: 周明远—所属机构—凌云科技有限公司。
输出：{"漏抽":[],"错误配对":[{"baseline_index":0,"triple":{"head":"周明远","relation":"毕业院校","tail":"青川大学数学系"},"issue":"毕业院校多带院系后缀，应只留学校主体名","evidence":"毕业于青川大学数学系","suggestion":"将 tail 改为“青川大学”"},{"baseline_index":1,"triple":{"head":"周明远","relation":"所属机构","tail":"星海研究院"},"issue":"原文为“曾任”，属已离开的机构","evidence":"曾任星海研究院副院长","suggestion":"删除该所属机构条目"},{"baseline_index":2,"triple":{"head":"周明远","relation":"所属机构","tail":"中国共产党"},"issue":"政党不作所属机构","evidence":"中国共产党党员","suggestion":"删除该所属机构条目"}],"重建错误":[],"范围外":[]}
示例 2（去形式词与书名号 + 括号外文名拆两条 + 艺名补漏）：原文“林晚晴，艺名苏浅，毕业于青川艺术学院，与晨星组合（Morning Star）共同演唱影片《听风录》主题曲。”编号基线为 0: 林晚晴—毕业院校—青川艺术学院，1: 影片《听风录》—演唱者—林晚晴，2: 听风录—演唱者—晨星组合（Morning Star）；重建覆盖三条基线。
输出：{"漏抽":[{"head":"苏浅","relation":"毕业院校","tail":"青川艺术学院","evidence":"林晚晴，艺名苏浅，毕业于青川艺术学院"},{"head":"听风录","relation":"演唱者","tail":"苏浅","evidence":"林晚晴，艺名苏浅……共同演唱影片《听风录》主题曲"}],"错误配对":[{"baseline_index":1,"triple":{"head":"影片《听风录》","relation":"演唱者","tail":"林晚晴"},"issue":"主体带“影片”形式词和外层书名号","evidence":"共同演唱影片《听风录》主题曲","suggestion":"将 head 改为“听风录”"},{"baseline_index":2,"triple":{"head":"听风录","relation":"演唱者","tail":"晨星组合（Morning Star）"},"issue":"尾实体末尾带括号外文原名合写","evidence":"晨星组合（Morning Star）","suggestion":"拆分为 tail 分别为“晨星组合”与“Morning Star”的两条独立条目"}],"重建错误":[],"范围外":[]}""",
        ("原文", "重建", "编号基线三元组"),
    ),
    "revise_entities": (
        """结合原文、初抽候选、基线三元组和差异诊断，复核并输出完整的候选实体数组。
执行步骤：
1. 保留能参与本主题关系的具名实体与原文时间/朝代值，删掉整句叙述、没有具体名字的泛指称谓、代词、空泛评价及自造简称。
2. 对照原文与“差异”，补全遗漏实体，以及原文明确写出的艺名、又称、原名、括号外文名或缩写（拆成独立字符串分别列出，不要把括号连同中英文合写在一项里）。
3. 规范名称：去掉最外层书名号或引号（保留内部标点）、人名前后的职衔或敬称（如“博士”“院士”“先生”）、紧贴作品名前后的类别或形式词（如“影片《X》”“《X》栏目”“X MV”只留 X）；毕业院校及高校机构去掉院系、专业、年级、学历、研究所及末尾括号注，只留学校主体名（正式公司名中间的地域字样如“XX（北京）有限公司”保留完整）。
4. 删掉政党名、原文明写“曾任/原”的已离开机构、协会/学会/研究会/人大/政协等兼职社团、每周固定播出时段及非历史朝代的泛指词（如“当代”）。
5. 去重后输出一层非空字符串 JSON 数组（如 ["听风录","林晚晴","苏浅","青川艺术学院"]）；官方候选类型仅供参考，以实际语义为准，无候选返回 []。""",
        ("原文", "候选", "三元组", "差异"),
    ),
    "add": (
        """补充原文直接支持、当前编号三元组尚未覆盖的新事实。
执行步骤：
1. 先核验“差异.漏抽”中的候选，把有原文直接依据、且当前集合尚无对应旧条目的纯漏抽事实按 schema 规则补入（当前集合已有写错或合写旧条目的问题跳过，不另补替身）。
2. 再逐一扫描当前集合中的主体、能作主体的客体，以及原文中其他明确具名的主要人物、作品或机构，按 schema 规则补全原文直接支持的明确事实；边缘推断留白跳过（当前集合为空时，直接按本主题关系逐句扫描原文补全）。
3. 核对每条新补三元组：关系名严格在规则内，主体、客体、方向与原文直接依据一致且未与当前集合重复，输出 {"add":[...]}（无则 {"add":[]}）。
注意要点：
1. 有效依据与补漏克制：
- 候选池仅供参考，可直接补原文中其他有依据的具名实体；官方类型标签仅供参考，以实际语义与原文依据为准。
- 常见同义表达支持补入：原文写“某校校友/著名校友”支持“毕业院校”；“出演/参演某片”“在某剧中饰演某角色”支持“主演”；歌手/组合的“代表作/代表作品”支持“演唱者”，演员的“代表作/代表作品”支持“主演”；“创办/创立/成立”支持“创始人”和“成立时间”。
- 对“所属机构”“创始人”“成立时间”“首播时间”“出版/发行时间”保持克制：仅当原文用直接明确的动词写出归属、创办、成立、首播或出版发行时才补入，不从模糊经历、顺带提及或兼职头衔里推测。
- 同一机构已有“创始人”或“法人”时，不重复补宽泛的“所属机构”；规则同时包含成对正反关系（如“父亲/母亲”与“儿子/女儿”）时可按各自方向分别补齐。
2. 实体规范与显式别名同步：
- 去掉最外层书名号或引号（保留内部标点）、人名前后附带的职衔或敬称（如“博士”“院士”“先生”）、紧贴作品名前后的类别或形式词（如“影片《X》”“《X》栏目”“X MV”只留 X），以及实体末尾括号里的外文原名、缩写或艺名（拆成独立实体分别补入，不把括号整串写进实体名；正式公司名中间的地域字样如“XX（北京）有限公司”保留完整）。
- “毕业院校”及高校类“所属机构”只填学校主体名，去掉院系、二级学院、专业、年级、学历、研究所及末尾括号注。
- 当原文明确写出同一核心实体的艺名、又称、原名、别称或括号外文名/缩写时，对该实体在文中明确写出的核心事实（作品、毕业院校、创始人、成立时间、出版机构、亲属关系）可同步补全对应别称的条目；不对无把握的“所属机构”盲目复制。
3. 以下五类跳过，不补入：
- 还没发生、筹备中或已失效的状态（筹拍中、计划中、待定等）。
- 空泛的主观评价、荣誉奖项与通用类别词。
- 全文没有具体名字的泛指称谓（如“妈妈”“某演员”“小公主”）、代词或数量概括群体；剧情简介中虚构角色的虚构单位。
- 政党（如中国共产党）、原文明写“曾任/原任/前任/原”的已离开机构、协会/学会/研究会/联合会/促进会/理事会/委员会及人大/政协等兼职社团不补入“所属机构”；音乐组合/乐队的组成成员不补入“创始人”；仅用于播映的电视频道/广播频道未明示出品或出版时不补入“出版机构”；舞台剧公演时间或每周固定播出时段（如“每周五晚20:00”）不补入“首播时间”。
- 抽作具体日期时间（出版/发行时间、首播时间、成立时间）时，缺少明确日期的模糊时间（如“后来”“早年”）及伴随精确日期的时代修饰词跳过；“所处时代”等朝代关系跳过“当代”“现代”等非历史朝代词，保留明确的历史朝代或时代（如“西汉”“明末”“清末”）。
4. 输出协议：{"add":[{"head":"主体","relation":"规则关系名","tail":"客体","reason":"原文依据"}]}，四字段均须非空。
示例 1（空基线补全 + 去院系 + 艺名同步）：原文“林晚晴，艺名苏浅，流行歌手，毕业于青川音乐学院声乐系，代表作品有《听风录》。”当前列表为空。
输出：{"add":[{"head":"林晚晴","relation":"毕业院校","tail":"青川音乐学院","reason":"毕业于青川音乐学院声乐系，毕业院校只留学校主体名"},{"head":"苏浅","relation":"毕业院校","tail":"青川音乐学院","reason":"原文写明林晚晴艺名苏浅，同步补全该称呼的毕业院校"},{"head":"听风录","relation":"演唱者","tail":"林晚晴","reason":"林晚晴为流行歌手，代表作品有《听风录》"},{"head":"听风录","relation":"演唱者","tail":"苏浅","reason":"原文写明林晚晴艺名苏浅，同步补全该称呼的演唱者"}]}
示例 2（精准补漏 + 主动跳过禁抽项）：原文“周明远，中国共产党党员，中国影视家协会理事，曾任星海剧团演员，与陈峰组成晨星组合，2018年出演电影《归途》。”当前列表为空。
输出：{"add":[{"head":"归途","relation":"主演","tail":"周明远","reason":"原文明确写周明远出演电影《归途》；政党、协会、曾任机构与音乐组合组成成员均按规则跳过"}]}""",
        ("原文", "候选", "差异", "当前编号三元组", "已执行修改记录"),
    ),
    "replace": (
        """修正或拆分当前编号三元组中主体、端点、关系名、方向或合写别名有误的项。
执行步骤：
1. 对照“差异.错误配对”与“已执行修改记录”，在“当前编号三元组”中按内容逐条定位待修正项（index 必须取自本步当前编号，非 baseline_index）。
2. 只改写或拆分确有错误的已有条目（每个编号仅参与一次操作）；已正确的条目，或整条事实不成立、应当整删的条目，直接跳过不做改写。
3. 为每项操作构造至少 1 条非空 new_triples（关系严格在规则内且有原文直接依据），输出 {"replace":[...]}（无则 {"replace":[]}）。
注意要点：
1. 毕业院校与高校机构去后缀：
- “毕业院校”及高校类“所属机构”一律只留学校主体名，去掉院系、二级学院、专业、年级、学历、研究所及末尾括号校区/学历注（如“青川大学数学系”“青川大学影视学院”“青川大学2006级表演系本科”“青川大学（北京）”“青川学院（专）”均改为学校主体名）。
2. 括号别名拆分与名称规范：
- 实体名末尾带括号写着外文原名、缩写、艺名或别称时（如“凌云科技（Lingyun）”“周明远（阿远）”“星海广播公司（SBC）”），用单条拆分格式（new_triples 含 2 条）一步拆成括号外名称与括号内名称两条独立规范条目（正式公司名中间的地域字样如“XX（北京）有限公司”保持完整不拆）。
- 去掉最外层成对书名号或引号（保留内部标点）、人名前后附带的职衔或敬称（如“博士”“院士”“先生”），以及紧贴作品名前后的类别或形式词（如“影片《X》”“书籍《X》”“同名专辑《X》”“《X》栏目”“X MV”只留纯作品名 X）。
3. 方向与关系核对：
- 修正实体名或关系时，同步按原文核对并翻正主客体方向（如作品指向演员/导演/作者/演唱者，人物指向毕业院校/所属机构/所处时代，机构指向创始人/法人/成立时间，角色指向饰演者）。
- 官方类型标签仅供参考，以实际语义和原文依据为准。
4. 输出协议：reason 非空写明原因与依据，before 仅含三键并逐字复制当前编号项，单条修改（new_triples 含 1 条）与单条拆分（new_triples 含 2 条及以上）均支持：
{"replace":[{"index":0,"before":{"head":"","relation":"","tail":""},"new_triples":[{"head":"","relation":"规则关系名","tail":""}],"reason":""}]}
示例 1（去院系后缀 + 去形式词与书名号）：当前第 0 条为 {"head":"周明远","relation":"毕业院校","tail":"青川大学数学系"}，第 1 条为 {"head":"影片《听风录》","relation":"演唱者","tail":"林晚晴"}，原文“周明远毕业于青川大学数学系……林晚晴演唱影片《听风录》主题曲”。
输出：{"replace":[{"index":0,"before":{"head":"周明远","relation":"毕业院校","tail":"青川大学数学系"},"new_triples":[{"head":"周明远","relation":"毕业院校","tail":"青川大学"}],"reason":"毕业院校只留学校主体名，去掉院系后缀“数学系”"},{"index":1,"before":{"head":"影片《听风录》","relation":"演唱者","tail":"林晚晴"},"new_triples":[{"head":"听风录","relation":"演唱者","tail":"林晚晴"}],"reason":"去掉作品名前的“影片”形式词和最外层书名号"}]}
示例 2（末尾括号外文名一步拆两条）：当前第 0 条为 {"head":"听风录","relation":"演唱者","tail":"晨星组合（Morning Star）"}，原文“晨星组合（Morning Star）演唱歌曲《听风录》”。
输出：{"replace":[{"index":0,"before":{"head":"听风录","relation":"演唱者","tail":"晨星组合（Morning Star）"},"new_triples":[{"head":"听风录","relation":"演唱者","tail":"晨星组合"},{"head":"听风录","relation":"演唱者","tail":"Morning Star"}],"reason":"末尾括号写着外文原名，拆分为中文名与外文名两条独立条目"}]}""",
        ("原文", "候选", "差异", "当前编号三元组", "已执行修改记录"),
    ),
    "remove": (
        """按本步当前编号审核每条三元组，仅删除无原文依据、关系明显错误、范围外或完全字面重复的条目。
执行步骤：
1. 先看“已执行修改记录”，对前序刚补入或修对且不重复的条目默认保留。
2. 逐条对照原文与本主题 schema，筛出缺少原文直接依据、关系或方向不成立、落入下方删除清单或完全重复的条目。
3. 独立删除时 keep_index 和 keep_triple 均填 null；重复删除时填写保留条目的 keep_index 和 keep_triple，输出 {"remove":[...]}（无则 {"remove":[]}）。
注意要点：
1. 默认保留白名单（严禁误删）：
- 常见同义表达保留：原文写“某校校友/著名校友”支持“毕业院校”保留；“出演/参演某片”“在某剧中饰演某角色”支持“主演”保留；歌手/组合的“代表作/代表作品”支持“演唱者”保留，演员的“代表作/代表作品”支持“主演”保留（“代表作品”不是主观评价）。
- 同实体不同明确称呼各自保留：原文明确写出的本名、艺名、又称、简称、全称与外文名（如“林晚晴”与“苏浅”、“星海广播公司”与“SBC”）指向同一实体时，各自对应的合法条目全部保留，不要按简称/全称或中英文重复删掉。
- 成对正反关系各自保留：规则同时包含成对正反关系（如“父亲/母亲”与“儿子/女儿”）时，各自按方向保留，不要互相删重。
- 明确历史朝代保留：规则含“所处时代”等朝代关系时，明确的历史朝代或时代（如“西汉”“初唐”“明末”“清末”）保留，哪怕同句另有精确年份也不删。
- 合法结构保留：官方类型标签仅供参考，以实际语义和原文依据为准；同主体多客体全部保留；仅剩最后一条时有原文依据即保留。
2. 独立删除清单：
- 全文没有具体名字的泛指称谓（如“妈妈”“焦母”“某演员”“小公主”）、代词或数量概括群体直删；剧情简介中虚构角色的虚构单位直删。
- 以下四类“所属机构”错抽直删：
  ① 政党或政治面貌（如中国共产党等）；
  ② 原文明写“曾任”“原任”“前任”“原”的已离开机构；
  ③ 协会、学会、研究会、联合会、促进会、理事会、委员会及人大、政协等社会兼职团体；
  ④ 同一实体已有更具体的“创始人”或“法人”覆盖同一机构时，删掉宽泛的“所属机构”。
- 以下四类范围外或不成立项直删：
  ① 还没发生、筹备中或已失效的状态（筹拍中、计划中、待定等）；
  ② 空泛的主观评价、荣誉奖项与通用类别词；
  ③ 音乐组合或乐队的组成成员误抽的“创始人”；
  ④ 仅用于播映的电视频道/广播频道，原文未表明其为出品或出版方而误抽的“出版机构”；舞台剧公演时间或每周固定播出时段（如“每周五晚20:00”）误抽的“首播时间”；抽作具体日期时间时缺少明确日期的模糊时间（如“后来”“早年”）及伴随精确日期的时代修饰词，以及“所处时代”里的“当代”“现代”等非历史朝代词。
3. 重复去重（仅限完全同称呼重复）：
- 同一实体同一称呼仅差外围书名号或标点的重复，留规范无外围标点一条。
4. 输出协议：index 和 keep_index 取自本步“当前编号三元组”（非 baseline_index）且互不相同，同一 index 仅操作一次；before/keep_triple 仅含三键并逐字复制；reason 非空；格式 {"remove":[{"index":1,"before":{"head":"","relation":"","tail":""},"keep_index":0,"keep_triple":{"head":"","relation":"","tail":""},"reason":""}]}。
示例 1（独立删除政党、曾任机构、兼职协会与组合误作创始人）：原文“周明远，中国共产党党员，中国影视家协会理事，曾任星海研究院副院长；由陈峰、陆航组成晨星组合。”当前第 0 条为 {"head":"周明远","relation":"所属机构","tail":"中国共产党"}，第 1 条为 {"head":"周明远","relation":"所属机构","tail":"星海研究院"}，第 2 条为 {"head":"周明远","relation":"所属机构","tail":"中国影视家协会"}，第 3 条为 {"head":"晨星组合","relation":"创始人","tail":"陈峰"}。
输出：{"remove":[{"index":0,"before":{"head":"周明远","relation":"所属机构","tail":"中国共产党"},"keep_index":null,"keep_triple":null,"reason":"政党不作所属机构"},{"index":1,"before":{"head":"周明远","relation":"所属机构","tail":"星海研究院"},"keep_index":null,"keep_triple":null,"reason":"原文明写“曾任”，属已离开的机构"},{"index":2,"before":{"head":"周明远","relation":"所属机构","tail":"中国影视家协会"},"keep_index":null,"keep_triple":null,"reason":"协会属社会兼职团体，不作所属机构"},{"index":3,"before":{"head":"晨星组合","relation":"创始人","tail":"陈峰"},"keep_index":null,"keep_triple":null,"reason":"音乐组合组成成员不作企业/组织的创始人"}]}
示例 2（白名单保留：著名校友、出演、歌手代表作与同实体双称呼）：原文“林晚晴，艺名苏浅，青川音乐学院著名校友，出演电影《归途》，代表作品有《听风录》。”当前第 0 条为 {"head":"林晚晴","relation":"毕业院校","tail":"青川音乐学院"}，第 1 条为 {"head":"归途","relation":"主演","tail":"林晚晴"}，第 2 条为 {"head":"听风录","relation":"演唱者","tail":"林晚晴"}，第 3 条为 {"head":"听风录","relation":"演唱者","tail":"苏浅"}。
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

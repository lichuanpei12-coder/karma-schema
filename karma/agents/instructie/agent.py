"""Prompts for the paragraph task. The ordered fields determine the actual User message."""
import json
import time
import re

import httpx
from openai import APIError

from karma.core.base_agent import BaseAgent


COMMON = "你负责中文 InstructIE 整段抽取。主题和规则已给定。按规则的主体、关系、客体方向处理。只输出所要求的 JSON。"
CANDIDATE_FORMAT = '完整回复只写一个 JSON 数组，每项是一个非空的实体名或原文值字符串，例如 ["青石站","南城区"]。无候选时返回 []。'
TASKS = {
    "entities": ("结合本主题关系名寻找能担任两端的候选。候选类型仅作常见角色参考；时间、日期、机构、人物、产品、数量、度量和短文本只要能参与该关系就应列出。原文明示多层地理归属时分别列出独立单元。保留原文措辞，可结合全文消解指代。本步只列候选，关系将在后续阶段抽取。" + CANDIDATE_FORMAT, ("原文",)),
    "extract": ('从整段中抽出全部有原文依据的配对，允许补用候选之外的端点。关系只能选规则中精确的关系名，原文可用同义表述。例如“也称”可表达规则中的“别名”。保留原文中的端点、单位和方向，不补常识。若原文明示“北辰国青云市的清风阁”，可按主题允许的位于关系输出 {"head":"清风阁","relation":"位于","tail":"青云市"} 和 {"head":"青云市","relation":"位于","tail":"北辰国"}。专名里含地名不能单独证明发生地点。“又称青木馆和风庭”若给出两个独立别名，应分别配对。范围外事实如内部编号直接忽略。返回 [{"head":"主体","relation":"关系名","tail":"客体"}]，无答案返回 []。', ("原文", "候选")),
    "reconstruct": ('按给定三元组逐条覆盖事实，保留每对主体、客体和关系方向，合成一段通顺中文，不补背景。返回 {"text":"重建文本"}。', ('三元组',)),
    "compare": ('对照原文、重建文本与编号基线逐项检查。逐对检查原文中有依据的关系是否已经覆盖，同时核对已有配对的关系语义、指称和方向。例如 A—父母—B 表示 B 是 A 的一位家长。原文分别表达两层地点关系时分开检查，不能从复合专名猜测所在地。官方类型名仅作角色参考，单凭名称不贴切不足以推翻原文支持的配对。同义改写无需报告。只返回这一固定结构 {"漏抽":[],"错误配对":[],"重建错误":[],"范围外":[]}。键名逐字复制，不添加“条目”等字；各值为数组，无差异填 []。漏抽条目用 {"relation":"主题关系名","head":"主体","tail":"客体","evidence":"原文依据"}，不确定的端点可填空字符串。错误配对条目用 {"baseline_index":0,"triple":{"head":"主体","relation":"关系","tail":"客体"},"issue":"具体问题","evidence":"有关原文片段","suggestion":"修正建议"}。重建错误只指原三元组正确而重建表达有误，条目为 {"baseline_index":0,"triple":{"head":"主体","relation":"关系","tail":"客体"},"note":"重建偏差"}。两类编号从 0 开始，逐字复制对应基线三元组。范围外仅列无关原文片段说明字符串。', ('原文', '重建', '编号基线三元组')),
    "revise_entities": ('结合原文与漏抽、错配的具体证据，补回被粘连的实体、缺失数值或其他遗漏，纠正误认。返回完整候选字符串数组；没有候选返回 []。', ('原文', '候选', '三元组', '差异')),
    "add": ('逐对检查原文，参考诊断和当前列表，仅补入缺失且有证据的独立配对。关系名必须属于本主题。已有配对的纠错或拆分留给 replace。重建漏说已有事实时返回 {"add":[]}。若原文明示青云市属于北辰国且集合缺此项，可返回 {"add":[{"head":"青云市","relation":"位于","tail":"北辰国","reason":"原文明确给出两地归属"}]}。专名里出现地名不足以推导位置。', ('原文', '候选', '差异', '当前编号三元组', '已执行修改记录')),
    "replace": ('依原文对现有错误配对纠错或拆分，逐条确认主题关系、关系方向及两端。类型标签仅供参考，单凭类型名称不贴切不足以否定有依据的配对。若原文明确给出清风阁位于青云市及青云市属于北辰国，可把粘连地点拆为两条；每条都要有原文依据。当前编号可能已与基线不同。index 用本步编号，before 逐字复制该编号的 head、relation、tail。返回 {"replace":[{"index":0,"before":{"head":"甲","relation":"父母","tail":"乙"},"new_triples":[{"head":"乙","relation":"父母","tail":"甲"}],"reason":"原文明示甲是乙的父亲"}]}。每个 new_triples 至少一条，纯删除留给 remove，无可替换项返回 {"replace":[]}。', ('原文', '候选', '差异', '当前编号三元组', '已执行修改记录')),
    "remove": ('依据原文、当前列表和已执行修改记录，删除无依据、未修复的错误或语义完全重复的配对。历史理由供核对，若前序修改确有错仍可删除。类型名称不贴切不能单独作为删除依据。多客体和有证据的两级位置分别保留。index 和 keep_index 只用本步编号，before 和 keep_triple 逐字复制对应三元组的三个字段。返回 {"remove":[{"index":1,"before":{"head":"甲","relation":"别名","tail":"乙"},"keep_index":0,"keep_triple":{"head":"甲","relation":"别名","tail":"乙"},"reason":"两条相同"}]}。独立删除时 keep_index 和 keep_triple 均为 null；无操作返回 {"remove":[]}。', ('原文', '候选', '差异', '当前编号三元组', '已执行修改记录')),
}


def candidate_rules(rules):
    types = dict.fromkeys(t for pattern in rules["类型与方向"]
                          for role in ("主体类型", "客体类型") for t in pattern[role])
    return {"主题": rules["主题"], "关系名": rules["关系名"], "候选类型": list(types)}


def messages(stage, rules, data):
    instruction, fields = TASKS[stage]
    scope = candidate_rules(rules) if stage == "entities" else rules
    sections = [("主题规则", scope)] + [(field, data[field]) for field in fields]
    user = "\n\n".join(key + "\n" + json.dumps(value, ensure_ascii=False) for key, value in sections)
    return COMMON + "\n" + instruction, user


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
            result = json.loads(fence.group(1) if fence else value)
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

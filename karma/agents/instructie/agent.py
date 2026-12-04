"""Prompts for the paragraph task. The ordered fields determine the actual User message."""
import json
import time

import httpx
from openai import APIError

from karma.agents.extraction_support import parse_json_container
from karma.core.base_agent import BaseAgent


COMMON = "你负责中文 InstructIE 整段抽取。主题和规则已给定。按规则的主体、关系、客体方向处理。只输出所要求的 JSON。"
CANDIDATE_FORMAT = '完整回复只写一个 JSON 数组，每项是一个非空的实体名或原文值字符串，例如 ["青石站","南城区"]。无候选时返回 []。'
TASKS = {
    "entities": ("寻找能担任规则两端的候选，包括名称、日期、数量、度量和文本。保留原文措辞，可结合全文消解指代。本步只列候选，关系将在后续阶段抽取。" + CANDIDATE_FORMAT, ("原文",)),
    "extract": ('从整段中抽出全部有原文依据的配对，允许补用候选之外的端点。关系只能选规则中精确的关系名，原文可用同义表述。例如“也称”可表达规则中的“别名”。保留端点指称、单位和方向，不补常识。返回 [{"head":"主体","relation":"关系名","tail":"客体"}]，无答案返回 []。', ("原文", "候选")),
    "reconstruct": ('只表达给定三元组的内容，保留配对和方向，合成一段通顺中文。返回 {"text":"重建文本"}。', ("三元组",)),
    "compare": ('按主题规则比较原文、重建文本和实际三元组。区分漏抽、无依据或配对错误、仅重建出错、范围外。忽略同义改写。每条说明给出涉及的配对和原文证据。只返回含以下四个字段的 JSON 对象，四个字段都必须出现。每个字段的值是字符串数组，该类没有差异时填 []。全部为空时返回 {"漏抽":[],"错误配对":[],"重建错误":[],"范围外":[]}。', ("原文", "重建", "三元组")),
    "revise_entities": ("结合整段、候选、当前三元组与差异复核漏掉或误认的候选。返回完整的候选字符串数组。", ("原文", "候选", "三元组", "差异")),
    "add": ('补充原文支持且集合中缺失的独立配对。不得因重建漏说而重复添加；已有条目的纠错交给替换步骤。返回 {"add":[{"head":"主体","relation":"规则中的关系名","tail":"客体","reason":"原文依据"}]}。无操作给空数组。', ("原文", "候选", "差异", "当前编号三元组")),
    "replace": ('依本次编号修正错误主体、关系、客体或方向。保留其他合法配对。返回 {"replace":[{"index":0,"new_triples":[{"head":"主体","relation":"规则中的关系名","tail":"客体"}],"reason":"原文依据"}]}。无操作给空数组。', ("原文", "候选", "差异", "当前编号三元组")),
    "remove": ('按本次编号删除无依据、错误或重复配对。相同关系可有多个客体；不得仅因词面重合而删除。返回 {"remove":[{"index":0,"keep_index":null,"reason":"删除依据"}]}。去重时 keep_index 填保留项的当前编号，独立删除填 null。无操作给空数组。', ("原文", "候选", "差异", "当前编号三元组")),
}


def candidate_rules(rules):
    types = dict.fromkeys(t for pattern in rules["类型与方向"]
                          for role in ("主体类型", "客体类型") for t in pattern[role])
    return {"主题": rules["主题"], "候选类型": list(types)}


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
                retries += 1
                wait = self.LLM_BACKOFF_MAX
                status = getattr(error_response, "status_code", None)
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
            if stage == "entities":
                result = json.loads(response)
                if not isinstance(result, list) or any(not isinstance(v, str) or not v.strip() for v in result):
                    raise ValueError("候选输出须为非空字符串组成的一层 JSON 数组，或空数组 []")
                result = list(dict.fromkeys(v.strip() for v in result))
            else:
                result = parse_json_container(response, root)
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

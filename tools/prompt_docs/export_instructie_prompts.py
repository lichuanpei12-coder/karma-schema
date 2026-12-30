"""Export the actual stage templates for the paragraph route without regenerating open-task docs."""
import ast
import hashlib
import inspect
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from karma.agents.instructie import agent

DOC = "karma/agents/instructie/InstructIE_完整Prompt.md"
INDEX_LINE = "InstructIE 整段模式由独立入口选择。修订时对照编号基线生成诊断，编辑步骤传递已执行修改记录；候选复核支持单独跳过。[InstructIE 完整 Prompt](instructie/InstructIE_完整Prompt.md)。以下路线说明适用于默认的开放抽取模式。"


def export():
    code = Path(agent.__file__)
    nodes = ast.parse(code.read_text(encoding="utf-8")).body
    roles_table = next(n.value for n in nodes if isinstance(n, ast.Assign) and n.targets[0].id == "ROLES")
    role_lines = {key.value: value.lineno for key, value in zip(roles_table.keys, roles_table.values)}
    table = next(n.value for n in nodes if isinstance(n, ast.Assign) and n.targets[0].id == "TASKS")
    lines = {key.value: value.lineno for key, value in zip(table.keys, table.values)}
    topic_stages_line = next(n.lineno for n in nodes if isinstance(n, ast.Assign) and n.targets[0].id == "TOPIC_RULE_STAGES")
    topic_rules_node = next(n for n in nodes if isinstance(n, ast.Assign) and n.targets[0].id == "TOPIC_RULES")
    topic_rules_line = topic_rules_node.lineno
    topic_entry_lines = {}
    if isinstance(topic_rules_node.value, ast.Dict):
        for key, value in zip(topic_rules_node.value.keys, topic_rules_node.value.values):
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                topic_entry_lines[key.value] = value.lineno
    assembly = inspect.getsourcelines(agent.messages)[1]
    scope_line = inspect.getsourcelines(agent.candidate_rules)[1]
    format_line = next(n.lineno for n in nodes if isinstance(n, ast.Assign) and n.targets[0].id == "CANDIDATE_FORMAT")
    active_topic_rules = {k: v.strip() for k, v in agent.TOPIC_RULES.items() if (v or "").strip()}
    topic_note = (
        f"反馈五阶段（{'、'.join(agent.TOPIC_RULE_STAGES)}）按 rules['主题'] 条件拼接 TOPIC_RULES 补充细则"
        + ("（当前已配置主题：" + "、".join(active_topic_rules) + "，详见文末条件说明）。"
           if active_topic_rules else "（当前 TOPIC_RULES 为空，运行时暂不追加）。")
    )
    doc = ["# InstructIE 整段模式完整 Prompt", "",
           "适用于 --task instructie。基线先抽候选，再直接抽三元组。候选初抽的规则块含主题、关系名与候选类型，输出须为一层实体名或原文值字符串数组。修订从重建开始，基线为空时跳过重建并使用空文本。compare 输出完整四类差异并记入 audit.differences；传给 revise_entities、add、replace、remove 的 data['差异'] 仅保留 漏抽 与 错误配对。修订轮的候选复核在对比之后调用；--skip-revise-entities 直接使用冻结候选。--reuse-compare 从同一基线的运行复用重建与诊断，跳过对应调用。--resume 跳过已完成文档，已冻结的初抽也不重复。--max-rounds N（默认 1）启用整批多轮反馈大循环，在 round_1..round_N/ 下保存逐轮独立审计快照与 next_baseline.json，顶层输出 _rounds_summary.json；开发集传 --gold（配合 --min-gain，默认 0.01）时，全量严格 P 与全量严格 F1 满足一项涨幅 > 阈值且另一项 > 0 才继续下一轮，不传 --gold 时按固定轮数执行。" + topic_note + "以下是源码模板，实际请求在每篇 audit.calls 中。", ""]
    records = []
    for stage, (instruction, fields) in agent.TASKS.items():
        system = agent.ROLES[stage] + "\n" + instruction
        candidate = stage == "entities"
        has_topic_hook = stage in agent.TOPIC_RULE_STAGES
        scope = "candidate_rules(rules)" if candidate else "rules"
        user = "\n\n".join(k + "\n" + "{json.dumps(" + expr + ", ensure_ascii=False)}"
                           for k, expr in [("主题规则", scope)] + [(f, f"data[{f!r}]") for f in fields])
        records.append({"stage": stage, "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]})
        sources = f"[agent.py 第 {role_lines[stage]} 行（角色）](agent.py#L{role_lines[stage]})、[第 {lines[stage]} 行（阶段规则）](agent.py#L{lines[stage]})"
        user_sources = f"[agent.py 第 {assembly} 行](agent.py#L{assembly})、[输入字段](agent.py#L{lines[stage]})"
        if candidate:
            sources += f"、[输出格式与示例](agent.py#L{format_line})"
            user_sources += f"、[候选类型](agent.py#L{scope_line})"
        if has_topic_hook:
            sources += f"；条件追加主题细则见 [TOPIC_RULES](agent.py#L{topic_rules_line}) 与 [messages()](agent.py#L{assembly})"
        doc.extend([f"## {stage}", "", f"System 来自 {sources}。", "",
                    "```text", system, "```", "", f"User 按 {user_sources} 组装。", "",
                    "```text", user, "```", ""])
    doc.extend([
        "## 条件说明：按主题动态拼接 TOPIC_RULES",
        "",
        f"适用于 [TOPIC_RULE_STAGES](agent.py#L{topic_stages_line})（{'、'.join(agent.TOPIC_RULE_STAGES)}），拼接逻辑见 [messages()](agent.py#L{assembly})，规则表见 [TOPIC_RULES](agent.py#L{topic_rules_line})。当对应主题存在非空规则时，追加到该阶段 System 末尾：",
        "",
        "```text",
        "本主题补充细则：",
        '{TOPIC_RULES[rules["主题"]]}',
        "```",
        "",
    ])
    if active_topic_rules:
        for topic, text in active_topic_rules.items():
            tline = topic_entry_lines.get(topic, topic_rules_line)
            doc.extend([
                f"### 主题：{topic}",
                "",
                f"固定补充细则来自 [agent.py 第 {tline} 行](agent.py#L{tline})。",
                "",
                "```text",
                text,
                "```",
                "",
            ])
    else:
        doc.extend(["当前源码中 `TOPIC_RULES = {}`（未配置主题细则），因此当前运行时不向任何阶段追加该段。", ""])
    (ROOT / DOC).write_text("\n".join(doc), encoding="utf-8")
    code.with_name("Prompt完整模板.json").write_text(
        json.dumps(
            {
                "historical_run": False,
                "topic_rule_stages": list(agent.TOPIC_RULE_STAGES),
                "topic_rules": active_topic_rules,
                "stages": records,
            },
            ensure_ascii=False,
            indent=2,
        ) + "\n",
        encoding="utf-8",
    )
    return hashlib.sha256(code.read_bytes()).hexdigest()


if __name__ == "__main__":
    digest = export()
    path = Path(__file__).with_name("全Agent导出与行号核验.json")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if DOC not in manifest["documents"]:
        manifest["documents"].append(DOC)
    manifest["source_files"]["karma/agents/instructie/agent.py"] = digest
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    index = ROOT / "karma/agents/Prompt总览.md"
    text = index.read_text(encoding="utf-8")
    if INDEX_LINE not in text:
        index.write_text(text.replace("## 当前运行的prompt是否唯一", INDEX_LINE + "\n\n## 当前运行的prompt是否唯一"), encoding="utf-8")

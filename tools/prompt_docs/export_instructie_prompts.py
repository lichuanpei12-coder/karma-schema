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
    assembly = inspect.getsourcelines(agent.messages)[1]
    scope_line = inspect.getsourcelines(agent.candidate_rules)[1]
    format_line = next(n.lineno for n in nodes if isinstance(n, ast.Assign) and n.targets[0].id == "CANDIDATE_FORMAT")
    doc = ["# InstructIE 整段模式完整 Prompt", "",
           "适用于 --task instructie。基线先抽候选，再直接抽三元组。候选初抽的规则块含主题、关系名与候选类型，输出须为一层实体名或原文值字符串数组。修订从重建开始，基线为空时跳过重建并使用空文本。修订轮的候选复核在对比之后调用；--skip-revise-entities 直接使用冻结候选。--reuse-compare 从同一基线的运行复用重建与诊断，跳过对应调用。--resume 跳过已完成文档，已冻结的初抽也不重复。以下是源码模板，实际请求在每篇 audit.calls 中。", ""]
    records = []
    for stage, (instruction, fields) in agent.TASKS.items():
        system = agent.ROLES[stage] + "\n" + instruction
        candidate = stage == "entities"
        scope = "candidate_rules(rules)" if candidate else "rules"
        user = "\n\n".join(k + "\n" + "{json.dumps(" + expr + ", ensure_ascii=False)}"
                           for k, expr in [("主题规则", scope)] + [(f, f"data[{f!r}]") for f in fields])
        records.append({"stage": stage, "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]})
        sources = f"[agent.py 第 {role_lines[stage]} 行（角色）](agent.py#L{role_lines[stage]})、[第 {lines[stage]} 行（阶段规则）](agent.py#L{lines[stage]})"
        user_sources = f"[agent.py 第 {assembly} 行](agent.py#L{assembly})、[输入字段](agent.py#L{lines[stage]})"
        if candidate:
            sources += f"、[输出格式与示例](agent.py#L{format_line})"
            user_sources += f"、[候选类型](agent.py#L{scope_line})"
        doc.extend([f"## {stage}", "", f"System 来自 {sources}。", "",
                    "```text", system, "```", "", f"User 按 {user_sources} 组装。", "",
                    "```text", user, "```", ""])
    (ROOT / DOC).write_text("\n".join(doc), encoding="utf-8")
    code.with_name("Prompt完整模板.json").write_text(json.dumps({"historical_run": False, "stages": records}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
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

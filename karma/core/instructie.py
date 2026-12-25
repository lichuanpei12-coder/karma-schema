"""InstructIE pipeline. Each document is a single extraction and editing unit."""
import errno
import hashlib
import json
import math
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile

from filelock import FileLock

from karma.agents.feedback_operations import apply_operations, validate_reply
from karma.agents.instructie import agent as prompt_module
from karma.core.data_structures import KnowledgeTriple
from karma.core.run_artifacts import fingerprint, select_documents, write_json
from karma.core.triple_scores import FIXED_TRIPLE_SCORE


DATA = Path(__file__).resolve().parents[2] / "data" / "instructie_zh"
FIELDS = ("head", "relation", "tail")
DIFFERENCES = ("漏抽", "错误配对", "重建错误", "范围外")
EDIT_DIFFERENCES = ("漏抽", "错误配对")
OUTER_BOOK_MARKS = (("《", "》"), ("〈", "〉"))


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def rules_for(schema, topic):
    key = "建筑结构" if topic == "建筑" else topic
    if key not in schema:
        raise ValueError(f"Unknown InstructIE topic: {topic}")
    signatures, labels = schema[key]
    patterns = []
    for signature in signatures:
        head, relation, tail = signature.split("_")
        patterns.append({"主体类型": head.split("/"), "关系": relation, "客体类型": tail.split("/")})
    if {p["关系"] for p in patterns} != set(labels):
        raise ValueError(f"Inconsistent schema for {key}")
    return {"主题": topic, "规则名称": key, "关系名": labels, "类型与方向": patterns}


def documents_from(source):
    payload = read_json(source)
    if payload.get("format") != "instructie_documents" or payload.get("version") != 1:
        raise ValueError("Expected InstructIE documents.json, version 1")
    documents = payload["documents"]
    seen = set()
    for doc in documents:
        for field in ("doc_id", "text", "cate"):
            if not isinstance(doc.get(field), str) or not doc[field].strip():
                raise ValueError(f"Missing document {field}")
        if doc["doc_id"] in seen:
            raise ValueError(f"Duplicate document: {doc['doc_id']}")
        seen.add(doc["doc_id"])
    return documents


def strings(value):
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError("Expected an array of non-empty strings")
    return list(dict.fromkeys(value))


def paragraph_triple(item, stage, labels):
    if not isinstance(item, dict) or any(not isinstance(item.get(k), str) or not item[k].strip() for k in FIELDS):
        raise ValueError("Expected non-empty head, relation and tail")
    fact = {k: item[k].strip() for k in FIELDS}
    if fact["relation"] not in labels:
        raise ValueError(f"Relation outside topic schema: {fact['relation']}")
    return KnowledgeTriple(**fact, source=stage, confidence=FIXED_TRIPLE_SCORE,
                           clarity=FIXED_TRIPLE_SCORE, relevance=FIXED_TRIPLE_SCORE)


def facts(triples, *, unique=False):
    rows = [{k: getattr(t, k) for k in FIELDS} for t in triples]
    if unique:
        return [dict(zip(FIELDS, key)) for key in dict.fromkeys(tuple(row.values()) for row in rows)]
    return rows


def align_source_whitespace(value, source_text):
    """Restore exact source-text whitespace (e.g. NBSP) when value matches uniquely modulo horizontal whitespace."""
    if not source_text or value in source_text:
        return value
    parts = value.split()
    if len(parts) < 2:
        return value
    pattern = r"[^\S\r\n]+".join(re.escape(part) for part in parts)
    matches = list(dict.fromkeys(m.group(0) for m in re.finditer(pattern, source_text)))
    return matches[0] if len(matches) == 1 else value


def align_facts_whitespace(rows, source_text, *, unique=False):
    aligned = [
        {**row, "head": align_source_whitespace(row["head"], source_text),
         "tail": align_source_whitespace(row["tail"], source_text)}
        for row in rows
    ]
    if unique:
        return [dict(zip(FIELDS, key)) for key in dict.fromkeys(tuple(r[k] for k in FIELDS) for r in aligned)]
    return aligned


def strip_outer_book_marks(value):
    """Strip a single outermost pair of 《...》 or 〈...〉 marks, preserving internal marks."""
    text = value.strip()
    for open_ch, close_ch in OUTER_BOOK_MARKS:
        if (
            len(text) >= 3
            and text.startswith(open_ch)
            and text.endswith(close_ch)
            and open_ch not in text[1:-1]
            and close_ch not in text[1:-1]
        ):
            inner = text[1:-1].strip()
            if inner:
                return inner
    return value


def finalize_facts(rows, source_text):
    """Deterministic final cleanup: strip outer book marks, restore source whitespace, drop self-aliases, dedup."""
    cleaned = []
    for row in rows:
        head = align_source_whitespace(strip_outer_book_marks(row["head"]), source_text)
        tail = align_source_whitespace(strip_outer_book_marks(row["tail"]), source_text)
        relation = row["relation"]
        if relation == "别名" and head == tail:
            continue
        cleaned.append({"head": head, "relation": relation, "tail": tail})
    return [dict(zip(FIELDS, key)) for key in dict.fromkeys(tuple(r[k] for k in FIELDS) for r in cleaned)]


def initial(doc, agent, rules, audit):
    text = {"原文": doc["text"]}
    candidates = strings(agent.process("entities", rules, text))
    response = agent.process("extract", rules, {**text, "候选": candidates})
    accepted, rejected = [], []
    for item in response:
        try:
            accepted.append(paragraph_triple(item, "extract", rules["关系名"]))
        except ValueError as exc:
            rejected.append({"item": item, "reason": str(exc)})
    audit["initial_rejections"] = rejected
    return {"doc_id": doc["doc_id"], "cate": doc["cate"], "text": doc["text"], "candidates": candidates,
            "initial": facts(accepted), "baseline": facts(accepted, unique=True), "initial_rejections": rejected}


def validate_diff(diff, prior, labels):
    if not isinstance(diff, dict) or set(diff) != set(DIFFERENCES):
        raise ValueError("Missing or unknown difference categories")
    strings(diff["范围外"])
    for kind in DIFFERENCES[:3]:
        if not isinstance(diff[kind], list):
            raise ValueError(f"{kind}: expected array")
        for entry in diff[kind]:
            required = {"漏抽": ("relation", "evidence"), "错误配对": ("issue", "evidence", "suggestion"),
                        "重建错误": ("note",)}[kind]
            if not isinstance(entry, dict) or any(not isinstance(entry.get(k), str) or not entry[k].strip() for k in required):
                raise ValueError(f"{kind}: missing diagnosis fields")
            if kind == "漏抽":
                if entry["relation"] not in labels or any(not isinstance(entry.get(k, ""), str) for k in ("head", "tail")):
                    raise ValueError("Invalid missing relation or endpoint")
            else:
                index = entry.get("baseline_index")
                if type(index) is not int or not 0 <= index < len(prior) or entry.get("triple") != prior[index]:
                    raise ValueError("Diagnosis does not match indexed baseline triple")


def comparison_data(doc, rebuilt):
    return {"原文": doc["text"], "重建": rebuilt,
            "编号基线三元组": [dict(baseline_index=i, **t) for i, t in enumerate(doc["baseline"])]}


def load_comparisons(path, docs, topics, agent, baseline_hash):
    manifest = read_json(path)
    if not manifest.get("complete") or not baseline_hash or manifest.get("baseline_sha256") != baseline_hash:
        raise ValueError("Comparison replay requires a complete run on the same frozen baseline")
    if any(manifest["config"][k] != getattr(agent, k2) for k, k2 in (("model", "model_name"), ("api_mode", "api_mode"))):
        raise ValueError("Comparison replay model or API differs")
    rows = {r["doc_id"]: r for r in manifest["documents"]}
    cache = {}
    for doc in docs:
        row = rows.get(doc["doc_id"])
        if not row or row["status"] != "ok":
            raise ValueError(f"Missing successful comparison for {doc['doc_id']}")
        saved = read_json(Path(path).parent / row["file"])
        if any(saved[k] != doc[k] for k in ("doc_id", "cate", "text")) or saved["stages"]["baseline"] != doc["baseline"]:
            raise ValueError("Comparison input mismatch")
        audit = saved["audit"]
        rules = topics[doc["cate"]]
        system, user = prompt_module.messages("compare", rules, comparison_data(doc, audit["reconstruction"]))
        calls = [c for c in audit["calls"] if c["stage"] == "compare" and c["status"] == "ok"]
        if len(calls) != 1 or (calls[0]["system"], calls[0]["user"]) != (system, user):
            raise ValueError("Comparison replay requires the original matching Compare request")
        validate_diff(audit["differences"], doc["baseline"], rules["关系名"])
        cache[doc["doc_id"]] = (audit["reconstruction"], audit["differences"])
    return cache


def revise(doc, agent, rules, stages, audit, skip_review=False, comparison=None):
    prior = doc["baseline"]
    if comparison is None:
        rebuilt = ""
        if prior:
            rebuilt = agent.process("reconstruct", rules, {"三元组": prior})["text"]
            if not isinstance(rebuilt, str) or not rebuilt.strip():
                raise ValueError("Missing reconstruction")
        diff = agent.process("compare", rules, comparison_data(doc, rebuilt))
    else:
        rebuilt, diff = comparison
        audit["comparison_replayed"] = True
    if isinstance(diff, dict) and set(diff).issubset(DIFFERENCES):
        diff = {key: diff.get(key, []) for key in DIFFERENCES}
    validate_diff(diff, prior, rules["关系名"])
    audit.update(reconstruction=rebuilt, differences=diff)
    edit_diff = {key: diff[key] for key in EDIT_DIFFERENCES}
    candidates = doc["candidates"]
    if not skip_review:
        candidates = strings(agent.process("revise_entities", rules, {"原文": doc["text"], "三元组": prior,
                                                                      "差异": edit_diff, "候选": candidates}))
    audit["reviewed_entities"] = candidates
    history = []
    current = [paragraph_triple(t, "baseline", rules["关系名"]) for t in prior]
    for stage in ("add", "replace", "remove"):
        numbered = [dict(index=i, **t) for i, t in enumerate(facts(current))]
        context = {"原文": doc["text"], "差异": edit_diff, "候选": candidates, "当前编号三元组": numbered,
                   "已执行修改记录": history}
        reply = agent.process(stage, rules, context)
        if set(reply) != {stage}:
            extra = set(reply) - {stage}
            if stage == "replace" and extra == {"remove"}:
                audit.setdefault("ignored_keys", []).append(
                    {"stage": stage, "keys": sorted(extra), "reason": "remove is applied in its own stage"})
                reply = {stage: reply.get(stage, [])}
            else:
                raise ValueError(f"Expected only {stage} operations")
        validate_reply(reply, stage, current, [])
        current, changes = apply_operations(stage, current, reply, rules["关系名"], make_triple=paragraph_triple, verify_targets=True)
        history.append({"stage": stage, "status": changes["status"], "accepted": [
            ({"operation": a["operation"],
              "before_triples": [{k: t[k] for k in FIELDS} for t in a["before_triples"]],
              "after": [{k: t[k] for k in FIELDS} for t in a["after"]], "reason": a["item"]["reason"]}
             if a.get("before_triples") else
             {"operation": a["operation"], "before": {k: a["before"][k] for k in FIELDS} if a["before"] else None,
              "after": [{k: t[k] for k in FIELDS} for t in a["after"]], "reason": a["item"]["reason"]})
            for a in changes["accepted"]], "rejected": changes["rejected"]})
        audit[stage] = changes
        stages["after_" + stage] = facts(current)
    stages["final"] = finalize_facts(facts(current, unique=True), doc["text"])


def save_package(path, package):
    """Publish a complete immutable package without replacing an existing file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    content = {**package, "sha256": fingerprint(package)}
    with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        name = temp.name
    try:
        Path(name).write_text(json.dumps(content, ensure_ascii=False), encoding="utf-8")
        with FileLock(str(path) + ".lock", timeout=0):
            if path.exists():
                raise FileExistsError(path)
            try:
                os.link(name, path)
            except OSError as exc:
                if exc.errno not in (errno.EPERM, errno.EACCES, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP):
                    raise
                Path(name).replace(path)
    finally:
        Path(name).unlink(missing_ok=True)
    return content["sha256"]


def run(agent, *, source, output, stage="full", baseline=None, schema_path=None, doc_ids=None, limit=None,
        threshold=None, resume=False, skip_review=False, compare_manifest=None):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    with FileLock(str(output / ".run.lock"), timeout=0):
        return _run(agent, source, output, stage, baseline, schema_path, doc_ids, limit,
                    threshold, resume, skip_review, compare_manifest)


def _run(agent, source, output, stage, baseline, schema_path, doc_ids, limit,
         threshold, resume, skip_review, compare_manifest):
    if stage not in {"baseline", "revise", "full"}:
        raise ValueError("Unknown InstructIE stage")
    output = Path(output)
    baseline = Path(baseline) if baseline else output / "baseline.json"
    baseline_hash = None
    if stage == "revise":
        package = read_json(baseline)
        baseline_hash = package.pop("sha256", None)
        if package.get("format") != "instructie_baseline_v1" or fingerprint(package) != baseline_hash:
            raise ValueError("Invalid InstructIE baseline or checksum")
        schema = package["schema"]
        if schema_path and schema != read_json(schema_path):
            raise ValueError("Schema differs from frozen baseline")
        if threshold is not None and threshold != package["integration_threshold"]:
            raise ValueError("Integration threshold differs from frozen baseline")
        threshold = package["integration_threshold"]
        docs = package["documents"]
    else:
        if baseline.exists() and not resume:
            raise FileExistsError(f"Baseline already exists: {baseline}")
        schema = read_json(schema_path or DATA / "schema.json")
        docs = documents_from(source)
    threshold = 0 if threshold is None else threshold
    if not math.isfinite(threshold) or not 0 <= threshold <= 1:
        raise ValueError("Integration threshold must be between 0 and 1")
    docs = select_documents(docs, doc_ids, limit)
    topics = {topic: rules_for(schema, topic) for topic in {d["cate"] for d in docs}}
    if (compare_manifest and stage != "revise") or (skip_review and stage == "baseline"):
        raise ValueError("Comparison replay requires revise; skipping entity review requires feedback")
    cache = load_comparisons(compare_manifest, docs, topics, agent, baseline_hash) if compare_manifest else {}
    output.mkdir(parents=True, exist_ok=True)
    manifest_path = output / "_run_manifest.json"
    if not resume and any(p.name != ".run.lock" for p in output.iterdir()):
        raise FileExistsError("Choose an empty InstructIE output directory or use --resume")
    config = {"task": "instructie", "unit": "document", "model": agent.model_name, "api_mode": agent.api_mode,
              "schema_hash": fingerprint(schema), "prompt_hash": hashlib.sha256(Path(prompt_module.__file__).read_bytes()).hexdigest(),
              "pipeline_hash": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              "integration_threshold": threshold, "skip_revise_entities": skip_review,
              "comparison_sha256": fingerprint(cache) if compare_manifest else None}
    run_info = {"format": "instructie_run_v1", "stage": stage, "complete": False, "config": config,
                "baseline_sha256": baseline_hash, "selected_ids": [d["doc_id"] for d in docs], "documents": []}
    run_info["has_initial"] = stage != "revise" or all("initial" in d for d in docs)
    run_info["input_sha256"] = fingerprint([(d["doc_id"], d["cate"], d["text"]) for d in docs])
    run_info["baseline_path"] = str(baseline.resolve())
    if resume:
        previous = read_json(manifest_path)
        match = ["format", "stage", "config", "selected_ids", "input_sha256"]
        match.append("baseline_sha256" if stage == "revise" else "baseline_path")
        if any(previous.get(k) != run_info[k] for k in match):
            raise ValueError("Resume inputs, baseline or configuration differ from original run")
    write_json(manifest_path, run_info)
    frozen = []
    for i, doc in enumerate(docs):
        file = f"documents/{i}.json"
        row = {"doc_id": doc["doc_id"], "cate": doc["cate"], "file": file}
        result = {"doc_id": doc["doc_id"], "cate": doc["cate"], "text": doc["text"], "stages": {}, "audit": {}}
        agent.calls = []
        agent.doc_id = doc["doc_id"]
        checkpoint = output / file
        if resume and checkpoint.exists():
            result = read_json(checkpoint)
            if any(result.get(k) != doc[k] for k in ("doc_id", "cate", "text")):
                raise ValueError(f"Checkpoint identity mismatch: {file}")
            if result["status"] == "ok":
                if stage != "revise":
                    frozen.append(result["baseline_record"])
                row["status"] = "ok"
                run_info["documents"].append(row)
                continue
            result["audit"] = {"calls": result.get("initial_calls", [])}
            agent.calls = list(result["audit"]["calls"])
        try:
            rules = topics[doc["cate"]]
            if stage != "revise":
                if "baseline_record" in result:
                    doc = result["baseline_record"]
                else:
                    doc = initial(doc, agent, rules, result["audit"])
                if threshold > FIXED_TRIPLE_SCORE:
                    doc["baseline"] = []
                result.update(baseline_record=doc, initial_calls=list(agent.calls), status="initial_complete")
                write_json(checkpoint, result)
                frozen.append(doc)
            if "initial_rejections" in doc:
                result["audit"]["initial_rejections"] = doc["initial_rejections"]
            if "initial" in doc:
                result["stages"]["initial"] = doc["initial"]
            result["stages"]["baseline"] = doc["baseline"]
            if stage != "baseline":
                revise(doc, agent, rules, result["stages"], result["audit"], skip_review, cache.get(doc["doc_id"]))
                if threshold > FIXED_TRIPLE_SCORE:
                    result["stages"]["final"] = []
            row["status"] = "ok"
        except Exception as exc:
            row.update(status="failed", error=f"{type(exc).__name__}: {exc}",
                       failed_stage=agent.calls[-1]["stage"] if agent.calls else "setup")
            if isinstance(exc, prompt_module.APIConfigurationError):
                run_info["error"] = str(exc)
        result["audit"]["calls"] = agent.calls
        result["status"] = row["status"]
        write_json(output / file, result)
        run_info["documents"].append(row)
        write_json(manifest_path, run_info)
        if "error" in run_info:
            return run_info
    run_info["complete"] = all(r["status"] == "ok" for r in run_info["documents"])
    if stage != "revise" and run_info["complete"]:
        package = {"format": "instructie_baseline_v1", "config": config, "schema": schema,
                   "integration_threshold": threshold, "documents": frozen}
        if resume and baseline.exists():
            expected = fingerprint(package)
            if read_json(baseline) != {**package, "sha256": expected}:
                raise ValueError("Existing baseline does not match resumed documents")
            run_info["baseline_sha256"] = expected
        else:
            run_info["baseline_sha256"] = save_package(baseline, package)
    write_json(manifest_path, run_info)
    return run_info

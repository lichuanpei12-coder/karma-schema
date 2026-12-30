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


def _triple_key_set(rows):
    return {tuple(row[k].strip() for k in FIELDS) for row in rows}


def should_continue_feedback(prev_metrics, curr_metrics, min_gain=0.01):
    """Continue when either full-strict P or F1 gains > min_gain and the other gains > 0."""
    delta_p = curr_metrics["precision"] - prev_metrics["precision"]
    delta_f1 = curr_metrics["f1"] - prev_metrics["f1"]
    eps = 1e-12
    return (
        (delta_p > min_gain + eps and delta_f1 > eps)
        or (delta_f1 > min_gain + eps and delta_p > eps)
    )


def _round_triple_changes(round_dir, manifest):
    prev_total = curr_total = added = removed = changed_docs = 0
    for row in manifest["documents"]:
        saved = read_json(Path(round_dir) / row["file"])
        prev_set = _triple_key_set(saved["stages"]["baseline"])
        curr_set = _triple_key_set(saved["stages"]["final"])
        prev_total += len(prev_set)
        curr_total += len(curr_set)
        added += len(curr_set - prev_set)
        removed += len(prev_set - curr_set)
        if curr_set != prev_set:
            changed_docs += 1
    change_rate = (added + removed) / prev_total if prev_total else (1.0 if curr_total else 0.0)
    return {
        "prev_total": prev_total,
        "curr_total": curr_total,
        "added": added,
        "removed": removed,
        "changed_docs": changed_docs,
        "total_docs": len(manifest["documents"]),
        "change_rate": change_rate,
    }


def _build_next_round_package(round_dir, manifest, source_baseline_path, round_idx):
    source_pkg = read_json(source_baseline_path)
    next_docs = []
    for row in manifest["documents"]:
        saved = read_json(Path(round_dir) / row["file"])
        doc_entry = {
            "doc_id": saved["doc_id"],
            "cate": saved["cate"],
            "text": saved["text"],
            "candidates": saved["audit"]["reviewed_entities"],
            "baseline": saved["stages"]["final"],
        }
        if "initial" in saved["stages"]:
            doc_entry["initial"] = saved["stages"]["initial"]
        if "initial_rejections" in saved["audit"]:
            doc_entry["initial_rejections"] = saved["audit"]["initial_rejections"]
        next_docs.append(doc_entry)
    return {
        "format": "instructie_baseline_v1",
        "config": manifest["config"],
        "schema": source_pkg["schema"],
        "integration_threshold": source_pkg["integration_threshold"],
        "source_round": round_idx,
        "source_manifest_sha256": fingerprint(manifest),
        "documents": next_docs,
    }


def _publish_or_verify_package(path, package, *, resume=False):
    if resume and path.exists():
        expected = fingerprint(package)
        if read_json(path) != {**package, "sha256": expected}:
            raise ValueError(f"Existing next-round baseline does not match resumed round: {path}")
        return expected
    return save_package(path, package)


def _validate_gold_file(gold_file):
    seen = set()
    with Path(gold_file).open(encoding="utf-8-sig") as stream:
        for row in map(json.loads, stream):
            doc_id = row.get("doc_id")
            if not isinstance(doc_id, str) or not doc_id.strip():
                raise ValueError("Invalid gold row: missing doc_id")
            if doc_id in seen:
                raise ValueError("Duplicate gold ID: " + doc_id)
            seen.add(doc_id)
            triples = row.get("triples")
            if not isinstance(triples, list):
                raise ValueError(f"Invalid gold triples for {doc_id}")
            for item in triples:
                if not isinstance(item, dict) or any(not isinstance(item.get(k), str) or not item[k].strip() for k in FIELDS):
                    raise ValueError(f"Invalid gold triple for {doc_id}")
    return seen


def _score_round(manifest_path, gold_path):
    import evaluate_instructie

    report = evaluate_instructie.score(manifest_path, gold_path)
    write_json(Path(manifest_path).with_name("scores.json"), report)
    return report


def run(agent, *, source, output, stage="full", baseline=None, schema_path=None, doc_ids=None, limit=None,
        threshold=None, resume=False, skip_review=False, compare_manifest=None,
        max_rounds=1, gold_path=None, min_gain=0.01):
    if type(max_rounds) is not int or max_rounds < 1:
        raise ValueError("max_rounds must be a positive integer")
    if not math.isfinite(min_gain) or min_gain < 0:
        raise ValueError("min_gain must be a non-negative finite number")
    if max_rounds > 1:
        return run_rounds(
            agent, source=source, output=output, stage=stage, baseline=baseline, schema_path=schema_path,
            doc_ids=doc_ids, limit=limit, threshold=threshold, resume=resume, skip_review=skip_review,
            compare_manifest=compare_manifest, max_rounds=max_rounds, gold_path=gold_path, min_gain=min_gain,
        )
    if gold_path is not None:
        raise ValueError("gold_path early stopping requires max_rounds > 1")
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    with FileLock(str(output / ".run.lock"), timeout=0):
        return _run(agent, source, output, stage, baseline, schema_path, doc_ids, limit,
                    threshold, resume, skip_review, compare_manifest)


def run_rounds(agent, *, source, output, stage="revise", baseline=None, schema_path=None, doc_ids=None, limit=None,
               threshold=None, resume=False, skip_review=False, compare_manifest=None,
               max_rounds=3, gold_path=None, min_gain=0.01):
    """Run batch-level multi-round feedback with independent per-round snapshots and optional score gating."""
    if type(max_rounds) is not int or max_rounds < 1:
        raise ValueError("max_rounds must be a positive integer")
    if stage not in {"full", "revise"}:
        raise ValueError("Multi-round feedback requires stage 'revise' or 'full'")
    if not math.isfinite(min_gain) or min_gain < 0:
        raise ValueError("min_gain must be a non-negative finite number")
    gold_file = Path(gold_path) if gold_path else None
    if gold_file is not None:
        if not gold_file.exists():
            raise FileNotFoundError(f"Gold file not found: {gold_file}")
        _validate_gold_file(gold_file)
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    with FileLock(str(output / ".run.lock"), timeout=0):
        return _run_rounds(
            agent, source, output, stage, baseline, schema_path, doc_ids, limit,
            threshold, resume, skip_review, compare_manifest, max_rounds, gold_file, min_gain,
        )


def _run_rounds(agent, source, output, stage, baseline, schema_path, doc_ids, limit,
                threshold, resume, skip_review, compare_manifest, max_rounds, gold_file, min_gain):
    summary_path = output / "_rounds_summary.json"
    if not resume and any(p.name != ".run.lock" for p in output.iterdir()):
        raise FileExistsError("Choose an empty InstructIE output directory or use --resume")

    gold_sha256 = hashlib.sha256(gold_file.read_bytes()).hexdigest() if gold_file is not None else None
    round1_baseline = Path(baseline) if baseline else output / "round_1" / "baseline.json"
    if stage == "revise":
        pkg = read_json(round1_baseline)
        initial_baseline_sha256 = pkg.get("sha256")
        initial_baseline_path = str(round1_baseline.resolve())
    else:
        initial_baseline_sha256 = None
        initial_baseline_path = str(round1_baseline.resolve())

    summary_config = {
        "task": "instructie",
        "model": agent.model_name,
        "api_mode": agent.api_mode,
        "prompt_hash": hashlib.sha256(Path(prompt_module.__file__).read_bytes()).hexdigest(),
        "pipeline_hash": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "skip_revise_entities": skip_review,
        "max_rounds": max_rounds,
        "min_gain": min_gain,
        "gold_sha256": gold_sha256,
    }
    summary = {
        "format": "instructie_rounds_v1",
        "complete": False,
        "stage": stage,
        "max_rounds": max_rounds,
        "min_gain": min_gain,
        "gold_path": str(gold_file.resolve()) if gold_file is not None else None,
        "gold_sha256": gold_sha256,
        "initial_baseline_sha256": initial_baseline_sha256,
        "initial_baseline_path": initial_baseline_path,
        "config": summary_config,
        "selected_ids": None,
        "completed_rounds": 0,
        "stopped_reason": None,
        "best_round": None,
        "rounds": [],
    }
    if resume:
        if not summary_path.exists():
            raise ValueError("Cannot resume multi-round run without _rounds_summary.json")
        previous = read_json(summary_path)
        match_keys = ["format", "stage", "max_rounds", "min_gain", "gold_sha256", "config"]
        match_keys.append("initial_baseline_sha256" if stage == "revise" else "initial_baseline_path")
        if any(previous.get(k) != summary[k] for k in match_keys):
            raise ValueError("Resume inputs, baseline or configuration differ from original multi-round run")
    else:
        write_json(summary_path, summary)

    current_baseline = round1_baseline
    best_round = None
    best_key = None

    for round_idx in range(1, max_rounds + 1):
        round_dir = output / f"round_{round_idx}"
        round_stage = stage if round_idx == 1 else "revise"
        round_resume = resume and (round_dir / "_run_manifest.json").exists()
        print(f"[InstructIE Round {round_idx}/{max_rounds}] 开始执行（dir={round_dir.name}）")
        round_info = run(
            agent,
            source=source if round_idx == 1 else None,
            output=round_dir,
            stage=round_stage,
            baseline=current_baseline,
            schema_path=schema_path if round_idx == 1 else None,
            doc_ids=doc_ids if round_idx == 1 else None,
            limit=limit if round_idx == 1 else None,
            threshold=threshold if round_idx == 1 else None,
            resume=round_resume,
            skip_review=skip_review,
            compare_manifest=compare_manifest if round_idx == 1 else None,
        )
        if summary["selected_ids"] is None:
            summary["selected_ids"] = round_info["selected_ids"]
        if round_idx == 1 and summary["initial_baseline_sha256"] is None:
            summary["initial_baseline_sha256"] = round_info.get("baseline_sha256")

        round_record = {
            "round": round_idx,
            "dir": round_dir.name,
            "manifest": f"{round_dir.name}/_run_manifest.json",
            "next_baseline": None,
            "scores_file": None,
            "complete": round_info["complete"],
        }
        if not round_info["complete"]:
            round_record["continue_to_next"] = False
            round_record["decision_reason"] = "round_incomplete"
            if "error" in round_info:
                summary["error"] = round_info["error"]
            summary["rounds"].append(round_record)
            summary["stopped_reason"] = "round_incomplete"
            summary["complete"] = False
            write_json(summary_path, summary)
            return summary

        round_record["triple_changes"] = _round_triple_changes(round_dir, round_info)
        next_pkg_path = round_dir / "next_baseline.json"
        next_pkg = _build_next_round_package(round_dir, round_info, current_baseline, round_idx)
        _publish_or_verify_package(next_pkg_path, next_pkg, resume=round_resume)
        round_record["next_baseline"] = f"{round_dir.name}/next_baseline.json"

        continue_next = round_idx < max_rounds
        decision_reason = "continue_fixed_rounds" if continue_next else "reached_max_rounds"

        if gold_file is not None:
            report = _score_round(round_dir / "_run_manifest.json", gold_file)
            round_record["scores_file"] = f"{round_dir.name}/scores.json"
            before_m = report["stages"]["baseline"]
            after_m = report["stages"]["final"]
            delta_p = after_m["precision"] - before_m["precision"]
            delta_f1 = after_m["f1"] - before_m["f1"]
            round_record["full_strict_before"] = before_m
            round_record["full_strict_after"] = after_m
            round_record["delta_full_strict_p"] = delta_p
            round_record["delta_full_strict_f1"] = delta_f1
            round_record["four_angles_final"] = {
                angle: values["final"]["micro"] for angle, values in report["four_angles"].items()
            }
            score_key = (after_m["f1"], after_m["precision"])
            if best_key is None or score_key > best_key:
                best_key = score_key
                best_round = round_idx
            gain_ok = should_continue_feedback(before_m, after_m, min_gain=min_gain)
            if not gain_ok:
                continue_next = False
                decision_reason = "gain_below_threshold"
            elif round_idx < max_rounds:
                continue_next = True
                decision_reason = "gain_met"
            else:
                continue_next = False
                decision_reason = "reached_max_rounds"
            print(
                f"[InstructIE Round {round_idx}/{max_rounds}] 完成："
                f"全量严格 P={after_m['precision']*100:.2f}% (Δ{delta_p*100:+.2f}pp), "
                f"F1={after_m['f1']*100:.2f}% (Δ{delta_f1*100:+.2f}pp) -> {decision_reason}"
            )
        else:
            chg = round_record["triple_changes"]
            print(
                f"[InstructIE Round {round_idx}/{max_rounds}] 完成："
                f"变更文档 {chg['changed_docs']}/{chg['total_docs']}，三元组变动率 {chg['change_rate']*100:.2f}% -> {decision_reason}"
            )

        round_record["continue_to_next"] = continue_next
        round_record["decision_reason"] = decision_reason
        summary["rounds"].append(round_record)
        summary["completed_rounds"] = round_idx
        summary["best_round"] = best_round
        if not continue_next:
            summary["stopped_reason"] = decision_reason
            summary["complete"] = True
            write_json(summary_path, summary)
            return summary
        write_json(summary_path, summary)
        current_baseline = next_pkg_path

    summary["stopped_reason"] = "reached_max_rounds"
    summary["complete"] = True
    write_json(summary_path, summary)
    return summary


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

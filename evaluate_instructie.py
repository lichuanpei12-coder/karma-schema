"""Score directed document-level SPO sets, keeping extraction and feedback stages distinct."""
import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path

import evaluation_common as lexical_eval
from karma.core.instructie import DATA, FIELDS, read_json
from karma.core.run_artifacts import write_json


def _ordered_fact_dicts(items):
    """Deduplicate validated triples while preserving order for four-angle lexical scoring."""
    seen = set()
    result = []
    for item in items:
        key = tuple(item[k].strip() for k in FIELDS)
        if key not in seen:
            seen.add(key)
            result.append(dict(zip(FIELDS, key)))
    return result


def _score_four_angles(samples, stages):
    """Evaluate all four angles (Full + Gold-head Scoped x Strict/Lenient) across stages."""
    result = {}
    for angle in lexical_eval.FOUR_ANGLES:
        stage_scores = {}
        for stage in stages:
            round_result, _ = lexical_eval.evaluate_round(samples, stage, angle)
            stage_scores[stage] = {
                "micro": round_result["micro"],
                "macro": round_result["macro"],
            }
        if "baseline" in stage_scores and "final" in stage_scores:
            stage_scores["delta_baseline_to_final"] = {
                avg: {
                    k: stage_scores["final"][avg][k] - stage_scores["baseline"][avg][k]
                    for k in ("precision", "recall", "f1")
                }
                for avg in ("micro", "macro")
            }
        result[angle] = stage_scores
    return result


def fact_set(items):
    if not isinstance(items, list):
        raise ValueError("Expected a list of triples")
    result = set()
    for item in items:
        if any(not isinstance(item.get(k), str) or not item[k].strip() for k in FIELDS):
            raise ValueError("Invalid triple in evaluation")
        result.add(tuple(item[k].strip() for k in FIELDS))
    return result


def metrics(count):
    tp, fp, fn = (count[key] for key in ("tp", "fp", "fn"))
    return {**count, "precision": tp / (tp + fp) if tp + fp else 0,
            "recall": tp / (tp + fn) if tp + fn else 0,
            "f1": 2 * tp / (2 * tp + fp + fn) if 2 * tp + fp + fn else 0}


def edit_sets(before, after, target):
    added, removed = after - before, before - after
    return {"added_tp": sorted(added & target), "added_fp": sorted(added - target),
            "removed_tp": sorted(removed & target), "removed_fp": sorted(removed - target)}


def score(manifest_path, gold_path, *, dump_errors=False):
    manifest_path = Path(manifest_path)
    manifest = read_json(manifest_path)
    if manifest.get("format") != "instructie_run_v1" or not manifest["complete"]:
        raise ValueError("Scoring requires a complete InstructIE run. See document errors in the manifest.")
    selected = manifest["selected_ids"]
    if dump_errors and not set(selected).issubset(read_json(DATA/"splits.json")["dev"]):
        raise ValueError("--dump-errors requires exclusively development documents")
    records = manifest["documents"]
    if not selected or len(set(selected)) != len(selected) or [r["doc_id"] for r in records] != selected:
        raise ValueError("Duplicate, missing or misordered run documents")
    gold = {}
    with Path(gold_path).open(encoding="utf-8-sig") as stream:
        for row in map(json.loads, stream):
            if row["doc_id"] in gold:
                raise ValueError("Duplicate gold ID: " + row["doc_id"])
            gold[row["doc_id"]] = fact_set(row["triples"])
    if set(selected) - gold.keys():
        raise ValueError("Missing gold for selected documents")
    totals = defaultdict(Counter)
    topics = defaultdict(lambda: defaultdict(Counter))
    edits = []
    errors = []
    deltas = defaultdict(Counter)
    empty_replacements = 0
    revision_seconds = {}
    stages = ["initial", "baseline"] if manifest.get("has_initial", True) else ["baseline"]
    if manifest["stage"] != "baseline":
        stages.extend(["after_add", "after_replace", "after_remove", "final"])
    lexical_samples = []
    topic_samples = defaultdict(list)
    for row in records:
        doc = read_json(manifest_path.parent / row["file"])
        key = doc["doc_id"]
        if key != row["doc_id"] or doc["cate"] != row["cate"] or doc["status"] != "ok" or row["status"] != "ok":
            raise ValueError("Invalid or mismatched document artifact")
        target = gold[key]
        if manifest["stage"] != "baseline":
            revision_seconds[key] = sum(call.get("elapsed", 0) for call in doc["audit"].get("calls", [])
                                        if call["stage"] in ("revise_entities", "add", "replace", "remove"))
        base = fact_set(doc["stages"]["baseline"])
        empty_replacements += sum(r.get("item", {}).get("new_triples") == []
                                  for r in doc["audit"].get("replace", {}).get("rejected", []))
        previous = set()
        stage_triples = {}
        for stage in stages:
            raw = doc["stages"][stage]
            pred = fact_set(raw)
            stage_triples[stage] = _ordered_fact_dicts(raw)
            counts = dict(documents=1, tp=len(target & pred), fp=len(pred - target), fn=len(target - pred),
                          duplicates=len(raw) - len(pred), empty_gold=int(not target),
                          empty_gold_with_predictions=int(not target and bool(pred)))
            totals[stage].update(counts)
            topics[doc["cate"]][stage].update(counts)
            if stage not in ("initial", "baseline"):
                changes = edit_sets(previous, pred, target)
                deltas[stage].update({k: len(v) for k, v in changes.items()})
                if pred != previous:
                    edits.append({"doc_id": key, "stage": stage, **changes})
                if stage == "final":
                    endpoint = edit_sets(base, pred, target)
                    deltas["baseline_to_final"].update({k: len(v) for k, v in endpoint.items()})
            if dump_errors and stage in ("baseline", "final"):
                errors.append({"doc_id": key, "cate": doc["cate"], "stage": stage,
                               "fp": sorted(pred-target), "fn": sorted(target-pred)})
            previous = pred
        sample = {"doc_id": key, "gold_key": key,
                  "gold": [dict(zip(FIELDS, item)) for item in sorted(target)],
                  "rounds": stage_triples}
        lexical_samples.append(sample)
        topic_samples[doc["cate"]].append(sample)
    for name, counts in deltas.items():
        stop = "final" if name == "baseline_to_final" else name
        start = "baseline" if name == "baseline_to_final" else stages[stages.index(stop)-1]
        old, new = metrics(totals[start]), metrics(totals[stop])
        counts.update({"delta_"+k: new[k]-old[k] for k in ("tp", "fp", "fn", "f1")})
    if dump_errors:
        write_json(manifest_path.with_name("error_cases.json"), {"cases": errors, "edits": edits})
    four_angles = _score_four_angles(lexical_samples, stages)
    topics_four_angles = {cate: _score_four_angles(group, stages) for cate, group in topic_samples.items()}
    return {"scored_documents": len(selected), "available_gold_documents": len(gold),
            "baseline_sha256": manifest["baseline_sha256"], "config": manifest["config"],
            "stages": {s: metrics(c) for s, c in totals.items()},
            "topics": {t: {s: metrics(c) for s, c in group.items()} for t, group in topics.items()},
            "four_angles": four_angles,
            "topics_four_angles": topics_four_angles,
            "edits": edits, "stage_deltas": dict(deltas), "rejected_empty_replace": empty_replacements,
            "candidate_and_edit_seconds": revision_seconds}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--gold", type=Path, default=DATA / "gold.jsonl")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--dump-errors", action="store_true", help="Write error_cases.json for development IDs")
    parser.add_argument("--four-angles", action="store_true",
                        help="Print four-angle summary (strict/lenient x full/scoped) instead of strict-only stages")
    args = parser.parse_args()
    report = score(args.manifest, args.gold, dump_errors=args.dump_errors)
    write_json(args.output or args.manifest.with_name("scores.json"), report)
    if args.four_angles:
        summary = {
            angle: {stage: values["micro"] for stage, values in stages_map.items() if stage != "delta_baseline_to_final"}
            for angle, stages_map in report["four_angles"].items()
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(report["stages"], ensure_ascii=False, indent=2))

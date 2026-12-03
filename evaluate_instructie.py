"""Score directed document-level SPO sets, keeping extraction and feedback stages distinct."""
import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path

from karma.core.instructie import DATA, FIELDS, read_json
from karma.core.run_artifacts import write_json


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


def score(manifest_path, gold_path):
    manifest_path = Path(manifest_path)
    manifest = read_json(manifest_path)
    if manifest.get("format") != "instructie_run_v1" or not manifest["complete"]:
        raise ValueError("Scoring requires a complete InstructIE run. See document errors in the manifest.")
    selected = manifest["selected_ids"]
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
    stages = ["initial", "baseline"]
    if manifest["stage"] != "baseline":
        stages.extend(["after_add", "after_replace", "after_remove", "final"])
    for row in records:
        doc = read_json(manifest_path.parent / row["file"])
        key = doc["doc_id"]
        if key != row["doc_id"] or doc["cate"] != row["cate"] or doc["status"] != "ok" or row["status"] != "ok":
            raise ValueError("Invalid or mismatched document artifact")
        target = gold[key]
        previous = set()
        for stage in stages:
            raw = doc["stages"][stage]
            pred = fact_set(raw)
            counts = dict(documents=1, tp=len(target & pred), fp=len(pred - target), fn=len(target - pred),
                          duplicates=len(raw) - len(pred), empty_gold=int(not target),
                          empty_gold_with_predictions=int(not target and bool(pred)))
            totals[stage].update(counts)
            topics[doc["cate"]][stage].update(counts)
            if stage not in ("initial", "baseline") and pred != previous:
                added, removed = pred - previous, previous - pred
                edits.append({"doc_id": key, "stage": stage, "added_tp": sorted(added & target),
                              "added_fp": sorted(added - target), "removed_tp": sorted(removed & target),
                              "removed_fp": sorted(removed - target)})
            previous = pred
    return {"scored_documents": len(selected), "available_gold_documents": len(gold),
            "baseline_sha256": manifest["baseline_sha256"], "config": manifest["config"],
            "stages": {s: metrics(c) for s, c in totals.items()},
            "topics": {t: {s: metrics(c) for s, c in group.items()} for t, group in topics.items()},
            "edits": edits}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--gold", type=Path, default=DATA / "gold.jsonl")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = score(args.manifest, args.gold)
    write_json(args.output or args.manifest.with_name("scores.json"), report)
    print(json.dumps(report["stages"], ensure_ascii=False, indent=2))

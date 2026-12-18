"""Offline strict/lenient triple evaluation. Standard library only; no model calls.

Protocol lexical-one-to-one-v1:
strict = whitespace-normalized, case-sensitive field equality;
lenient = multiset overlap in corresponding fields, with Han character counting
when present (lexical-one-to-one-han-v2) and whitespace tokens otherwise.
Lenient candidates require positive overlap in ALL three fields. Assignment
maximizes the sum of pair F1; final P/R aggregate pair P/R, NOT pair F1.
"""

import argparse
import csv
import hashlib
import json
import math
import re
import sys
import tempfile
from collections import Counter, defaultdict, deque
from pathlib import Path
from urllib.parse import quote

from lexical_tokens import HAN_RE, overlap_tokens


FIELDS = ("head", "relation", "tail")
BASE_MODES = ("strict", "lenient")
SCOPED_MODES = ("scoped_strict", "scoped_lenient")
FOUR_ANGLES = ("strict", "lenient", "scoped_strict", "scoped_lenient")
PROTOCOL = "lexical-one-to-one-v1"
HAN_PROTOCOL = "lexical-one-to-one-han-v2"


def parse_mode(mode):
    if mode in BASE_MODES:
        return mode, False
    if mode in SCOPED_MODES:
        return mode[len("scoped_"):], True
    raise ValueError("Unknown metric: " + str(mode))


def normalize(text, mode):
    base_mode, _ = parse_mode(mode)
    text = " ".join(text.split())
    return text.lower() if base_mode == "lenient" else text


def gold_head_scope(gold, mode):
    """Build the pre-matching Gold head scope for a document."""
    base_mode, _ = parse_mode(mode)
    if base_mode == "strict":
        heads = {normalize(g["head"], "strict") for g in gold}
        heads.discard("")
        return heads
    return [set(overlap_tokens(g["head"])) for g in gold if overlap_tokens(g["head"])]


def head_in_gold_scope(triple, scope_data, mode):
    """Check whether a prediction's head falls inside the document's Gold head scope."""
    base_mode, _ = parse_mode(mode)
    if base_mode == "strict":
        head = normalize(triple["head"], "strict")
        return bool(head and head in scope_data)
    tokens = set(overlap_tokens(triple["head"]))
    return bool(tokens and any(tokens & gold_tokens for gold_tokens in scope_data))


def partition_by_gold_scope(gold, pred, mode):
    """Partition indexed predictions into (in_scope, out_of_scope) before matching."""
    scope_data = gold_head_scope(gold, mode)
    in_scope, out_of_scope = [], []
    for index, triple in enumerate(pred):
        if head_in_gold_scope(triple, scope_data, mode):
            in_scope.append((index, triple))
        else:
            out_of_scope.append((index, triple))
    return in_scope, out_of_scope


def triple_key(triple, mode):
    return tuple(normalize(triple[field], mode) for field in FIELDS)


def harmonic(p, r):
    return 2 * p * r / (p + r) if p + r else 0.0


def pair_details(gold, pred, mode):
    """Return score plus auditable token counts; missing sides are empty tokens."""
    base_mode, _ = parse_mode(mode)
    tokenize = overlap_tokens if base_mode == "lenient" else str.split
    details = {}
    for field in FIELDS:
        g = Counter(tokenize(gold[field])) if gold else Counter()
        p = Counter(tokenize(pred[field])) if pred else Counter()
        common = g & p
        details[field] = {
            "gold_count": sum(g.values()), "pred_count": sum(p.values()),
            "overlap_count": sum(common.values()),
            "overlap_words": dict(sorted(common.items())),
            "gold_missing_words": dict(sorted((g - p).items())),
            "pred_extra_words": dict(sorted((p - g).items())),
        }
    eligible = bool(gold and pred and all(details[f]["overlap_count"] for f in FIELDS))
    exact = bool(eligible and triple_key(gold, "strict") == triple_key(pred, "strict"))
    if base_mode == "strict":
        eligible = exact
        precision = recall = float(exact)
    elif eligible:
        overlap = sum(details[f]["overlap_count"] for f in FIELDS)
        precision = overlap / sum(details[f]["pred_count"] for f in FIELDS)
        recall = overlap / sum(details[f]["gold_count"] for f in FIELDS)
    else:
        precision = recall = 0.0
    return {"eligible": eligible, "exact": exact, "precision": precision,
            "recall": recall, "f1": harmonic(precision, recall), "fields": details}


def maximum_weight_pairs(weights):
    """Rectangular Hungarian assignment, returning only positive-weight edges.

    Nonnegative scores allow extending any partial matching with zero edges.
    Rows/columns are visited in index order, with first-wins ties: deterministic
    for identical input. This maximizes SUM(pair F1), not match count or final F1.
    """
    if not weights:
        return []
    width = len(weights[0])
    if any(len(row) != width for row in weights):
        raise ValueError("Assignment matrix must be rectangular")
    if not width:
        return []
    if any(not math.isfinite(x) or x < 0 for row in weights for x in row):
        raise ValueError("Assignment weights must be finite and nonnegative")
    transposed = len(weights) > width
    matrix = list(zip(*weights)) if transposed else weights
    n, m = len(matrix), len(matrix[0])  # n <= m
    u, v = [0.0] * (n + 1), [0.0] * (m + 1)
    owner, previous = [0] * (m + 1), [0] * (m + 1)
    for i in range(1, n + 1):
        owner[0] = i
        j0 = 0
        minimum = [float("inf")] * (m + 1)
        used = [False] * (m + 1)
        while True:
            used[j0] = True
            i0, delta, j1 = owner[j0], float("inf"), 0
            for j in range(1, m + 1):
                if not used[j]:
                    cost = -matrix[i0 - 1][j - 1] - u[i0] - v[j]
                    if cost < minimum[j]:
                        minimum[j], previous[j] = cost, j0
                    if minimum[j] < delta:
                        delta, j1 = minimum[j], j
            for j in range(m + 1):
                if used[j]:
                    u[owner[j]] += delta
                    v[j] -= delta
                else:
                    minimum[j] -= delta
            j0 = j1
            if owner[j0] == 0:
                break
        while j0:
            j1 = previous[j0]
            owner[j0] = owner[j1]
            j0 = j1
    result = []
    for j in range(1, m + 1):
        if owner[j]:
            a, b = owner[j] - 1, j - 1
            gi, pi = (b, a) if transposed else (a, b)
            if weights[gi][pi] > 0:
                result.append((gi, pi))
    return sorted(result)


def select_pairs(gold, pred, mode):
    """Strict uses FIFO equality groups; lenient uses maximum weight assignment."""
    base_mode, _ = parse_mode(mode)
    if base_mode == "strict":
        buckets = defaultdict(deque)
        for gi, triple in enumerate(gold):
            key = triple_key(triple, base_mode)
            if all(key):
                buckets[key].append(gi)
        pairs = []
        for pi, triple in enumerate(pred):
            bucket = buckets.get(triple_key(triple, base_mode))
            if bucket:
                pairs.append((bucket.popleft(), pi))
        return sorted(pairs)
    weights = [[pair_details(g, p, base_mode)["f1"] for p in pred] for g in gold]
    return maximum_weight_pairs(weights)


def item_id(doc_id, round_label, side, index):
    prefix = "D" + quote(doc_id, safe="")
    return f"{prefix}-G{index}" if side == "gold" else f"{prefix}-{round_label}-P{index}"


def duplicate_groups(triples, mode):
    """Report equality groups without dropping ANY original rows."""
    base_mode, _ = parse_mode(mode)
    groups = defaultdict(list)
    for index, triple in enumerate(triples):
        key = triple_key(triple, base_mode)
        if base_mode == "lenient":
            key = tuple(tuple(sorted(Counter(overlap_tokens(text)).items())) for text in key)
        groups[key].append(index)
    return [indices for indices in groups.values() if len(indices) > 1]


def match_row(doc_id, round_label, mode, gold, pred, gi, pi, *, status_override=None):
    base_mode, _ = parse_mode(mode)
    g, p = gold[gi] if gi is not None else None, pred[pi] if pi is not None else None
    score = pair_details(g, p, base_mode)
    status = status_override or (
        "matched" if g is not None and p is not None else (
            "gold_unmatched" if g is not None else "pred_unmatched")
    )
    row = {
        "metric": mode, "doc": doc_id, "round": round_label,
        "status": status,
        "gold_id": item_id(doc_id, round_label, "gold", gi) if gi is not None else "",
        "pred_id": item_id(doc_id, round_label, "pred", pi) if pi is not None else "",
        "gold_index": gi if gi is not None else "", "pred_index": pi if pi is not None else "",
        "pair_precision": score["precision"], "pair_recall": score["recall"],
        "pair_f1": score["f1"], "exact_after_whitespace_cleanup": int(score["exact"]),
    }
    for field in FIELDS:
        for side, triple in (("gold", g), ("pred", p)):
            text = triple[field] if triple is not None else ""
            row[f"{side}_{field}"] = text
            row[f"{side}_{field}_normalized"] = normalize(text, base_mode)
        for name, value in score["fields"][field].items():
            row[f"{field}_{name}"] = (
                json.dumps(value, ensure_ascii=False, sort_keys=True) if isinstance(value, dict) else value
            )
    return row


CSV_FIELDS = list(match_row("", "R1", "strict", [], [{f: "" for f in FIELDS}], None, 0))
COMPACT_CSV_FIELDS = [
    "doc", "round", "metric", "type",
    "gold_head", "gold_relation", "gold_tail",
    "pred_head", "pred_relation", "pred_tail",
    "pair_precision", "pair_recall", "pair_f1",
]


def compact_row(row):
    return {key: row["status" if key == "type" else key] for key in COMPACT_CSV_FIELDS}


def validate_compact_rows(rows, reference_rows, report):
    """Check the exported projection against originals, then reconstruct scores.

    Original occurrence IDs stay internal; matching raw rows in order preserves
    their identities even when duplicate triples have identical visible text.
    """
    if len(rows) != len(reference_rows):
        raise ValueError("Compact CSV row count mismatch")
    restored = []
    for row, reference in zip(rows, reference_rows):
        expected = compact_row(reference)
        if set(row) != set(COMPACT_CSV_FIELDS):
            raise ValueError("Compact CSV columns mismatch")
        for key, value in expected.items():
            if key.startswith("pair_"):
                _check_number(row[key], value, key)
            elif row[key] != value:
                raise ValueError(f"Compact CSV content mismatch: {key}")
        restored.append({**reference, **{("status" if k == "type" else k): v
                                         for k, v in row.items()}})
    validate_rows(restored, report)


def summary(p_sum, r_sum, num_pred, num_gold, pairs, mode, *, total_pred=None, out_of_scope_pred=None):
    base_mode, scoped = parse_mode(mode)
    p = p_sum / num_pred if num_pred else 0.0
    r = r_sum / num_gold if num_gold else 0.0
    result = {"precision": p, "recall": r, "f1": harmonic(p, r),
              "precision_sum": p_sum, "recall_sum": r_sum,
              "num_pred": num_pred, "num_gold": num_gold,
              "selected_pairs": pairs, "unmatched_pred": num_pred - pairs,
              "unmatched_gold": num_gold - pairs}
    if base_mode == "strict":
        result.update(tp=pairs, fp=num_pred - pairs, fn=num_gold - pairs)
    if scoped:
        all_pred = total_pred if total_pred is not None else num_pred + (out_of_scope_pred or 0)
        oos = out_of_scope_pred if out_of_scope_pred is not None else all_pred - num_pred
        result.update(total_pred=all_pred, out_of_scope_pred=oos,
                      in_scope_ratio=num_pred / all_pred if all_pred else 0.0)
    return result


def evaluate_round(samples, round_label, mode):
    base_mode, scoped = parse_mode(mode)
    per_doc, rows = [], []
    for sample in samples:
        doc_id, gold = sample["doc_id"], sample["gold"]
        pred = sample["rounds"][round_label]
        if scoped:
            in_scope, out_of_scope = partition_by_gold_scope(gold, pred, base_mode)
            in_scope_triples = [triple for _, triple in in_scope]
            local_pairs = select_pairs(gold, in_scope_triples, base_mode)
            pairs = [(g, in_scope[lp][0]) for g, lp in local_pairs]
            used_g, used_p = {g for g, _ in pairs}, {p for _, p in pairs}
            selected_rows = [match_row(doc_id, round_label, mode, gold, pred, g, p) for g, p in pairs]
            rows.extend(selected_rows)
            rows.extend(match_row(doc_id, round_label, mode, gold, pred, g, None)
                        for g in range(len(gold)) if g not in used_g)
            rows.extend(match_row(doc_id, round_label, mode, gold, pred, None, orig_pi)
                        for orig_pi, _ in in_scope if orig_pi not in used_p)
            rows.extend(match_row(doc_id, round_label, mode, gold, pred, None, orig_pi,
                                  status_override="pred_out_of_scope")
                        for orig_pi, _ in out_of_scope)
            result = summary(math.fsum(r["pair_precision"] for r in selected_rows),
                             math.fsum(r["pair_recall"] for r in selected_rows),
                             len(in_scope), len(gold), len(pairs), mode,
                             total_pred=len(pred), out_of_scope_pred=len(out_of_scope))
        else:
            pairs = select_pairs(gold, pred, base_mode)
            used_g, used_p = {g for g, _ in pairs}, {p for _, p in pairs}
            selected_rows = [match_row(doc_id, round_label, mode, gold, pred, g, p) for g, p in pairs]
            rows.extend(selected_rows)
            rows.extend(match_row(doc_id, round_label, mode, gold, pred, g, None)
                        for g in range(len(gold)) if g not in used_g)
            rows.extend(match_row(doc_id, round_label, mode, gold, pred, None, p)
                        for p in range(len(pred)) if p not in used_p)
            result = summary(math.fsum(r["pair_precision"] for r in selected_rows),
                             math.fsum(r["pair_recall"] for r in selected_rows),
                             len(pred), len(gold), len(pairs), mode)
        result.update(doc=doc_id, gold_key=sample["gold_key"],
                      gold_duplicate_groups=duplicate_groups(gold, base_mode),
                      pred_duplicate_groups=duplicate_groups(pred, base_mode))
        per_doc.append(result)
    if scoped:
        micro = summary(math.fsum(d["precision_sum"] for d in per_doc),
                        math.fsum(d["recall_sum"] for d in per_doc),
                        sum(d["num_pred"] for d in per_doc), sum(d["num_gold"] for d in per_doc),
                        sum(d["selected_pairs"] for d in per_doc), mode,
                        total_pred=sum(d["total_pred"] for d in per_doc),
                        out_of_scope_pred=sum(d["out_of_scope_pred"] for d in per_doc))
    else:
        micro = summary(math.fsum(d["precision_sum"] for d in per_doc),
                        math.fsum(d["recall_sum"] for d in per_doc),
                        sum(d["num_pred"] for d in per_doc), sum(d["num_gold"] for d in per_doc),
                        sum(d["selected_pairs"] for d in per_doc), mode)
    macro_p = math.fsum(d["precision"] for d in per_doc) / len(per_doc) if per_doc else 0.0
    macro_r = math.fsum(d["recall"] for d in per_doc) / len(per_doc) if per_doc else 0.0
    return {"micro": micro, "macro": {"precision": macro_p, "recall": macro_r,
                                       "f1": harmonic(macro_p, macro_r)},
            "per_doc": per_doc}, rows


def evaluate_samples(samples, modes, input_info):
    if not samples:
        raise ValueError("No documents to evaluate")
    for mode in modes:
        parse_mode(mode)
    rounds = list(samples[0]["rounds"])
    report = {
        "protocol": PROTOCOL, "input": input_info,
        "rules": {
            "strict": "Whitespace cleanup only; case, punctuation and word order retained; binary equality in all fields.",
            "lenient": "lower().split(); per-field Counter intersection; all three fields need positive overlap; no score threshold.",
            "assignment": "Strict: maximum equality-pair count. Lenient: maximum SUM of pair F1, deterministic index-order ties.",
            "aggregation": "micro P=sum(pair P)/all predictions; R=sum(pair R)/all gold; F1=harmonic(P,R). Unmatched contributes zero.",
            "macro": "Mean per-document P and R, then harmonic mean (legacy convention); NOT mean document/pair F1.",
            "empty": "Zero denominators produce zero; empty-field triples never match but remain in denominators.",
            "duplicates": "Preserve all entries; report equality groups; one-to-one matching penalizes excess predictions.",
            "language": "Whitespace tokenization, designed for English. No stemming, stopword removal, synonyms or language-specific rules.",
            "interpretation": "Lenient scores measure lexical overlap, not whole-triple factual correctness; not the official CaRB protocol.",
        },
        "document_ids": [s["doc_id"] for s in samples], "metrics": {},
    }
    if any(parse_mode(m)[1] for m in modes):
        report["rules"]["scoped"] = (
            "Pre-matching Gold-head scope filter (Scheme A): keep predictions whose head matches any Gold head "
            "in the same document (scoped_strict: exact normalized head; scoped_lenient: positive token overlap "
            "with any Gold head). Out-of-scope predictions are audited as pred_out_of_scope and excluded from the "
            "scoped precision denominator; in-scope errors remain penalized as FP, and recall is invariant to full mode."
        )
    if any(parse_mode(m)[0] == "lenient" for m in modes) and any(
        HAN_RE.search(triple[field])
        for sample in samples
        for triples in (sample["gold"], *sample["rounds"].values())
        for triple in triples
        for field in FIELDS
    ):
        report["protocol"] = HAN_PROTOCOL
        report["rules"]["lenient"] = (
            "Per-field multiset overlap on Han characters and lowercased non-Han whitespace tokens; "
            "all three fields need positive overlap; no score threshold."
        )
        report["rules"]["language"] = (
            "Each Han character is one token. Other text is split on whitespace and Han boundaries."
        )
    rows = []
    for mode in modes:
        mode_results = {}
        for round_label in rounds:
            mode_results[round_label], new_rows = evaluate_round(samples, round_label, mode)
            rows.extend(new_rows)
        if "R1" in rounds and "R2" in rounds:
            for averaging in ("micro", "macro"):
                mode_results["delta_" + averaging] = {
                    key: mode_results["R2"][averaging][key] - mode_results["R1"][averaging][key]
                    for key in ("precision", "recall", "f1")
                }
        report["metrics"][mode] = mode_results
    return report, rows


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"Duplicate JSON key: {key}")
        value[key] = item
    return value


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_object)


def validate_triples(value, location):
    if not isinstance(value, list):
        raise ValueError(f"{location}: expected a triple list")
    triples = []
    for index, triple in enumerate(value):
        if not isinstance(triple, dict) or any(not isinstance(triple.get(f), str) for f in FIELDS):
            raise ValueError(f"{location}[{index}]: head/relation/tail must all be strings")
        triples.append({f: triple[f] for f in FIELDS})
    return triples


def load_gold(source):
    source = Path(source)
    if source.is_dir():
        files = list(source.glob("*.json"))
        files.sort(key=lambda p: (0, int(p.stem)) if p.stem.isdigit() else (1, p.stem))
        gold = {p.stem: validate_triples(read_json(p), str(p)) for p in files}
    else:
        value = read_json(source)
        if isinstance(value, list):
            value = {"0": value}
        if not isinstance(value, dict):
            raise ValueError("Gold JSON must be a triple list or a mapping of document IDs to lists")
        gold = {key: validate_triples(triples, f"{source}:{key}") for key, triples in value.items()}
    if not gold:
        raise ValueError("Gold source contains no documents")
    return gold


def load_inputs(result_dir, gold_source, allow_legacy_prefix=False, comparison="baseline-final",
                *, gold_loader=load_gold):
    """Read manifest by ID or validated legacy 2i/2i+1 files, never silently skip."""
    if comparison not in ("baseline-final", "baseline-split", "split-final", "all"):
        raise ValueError("Unknown checkpoint comparison: " + comparison)
    result_dir, gold_source = Path(result_dir).resolve(), Path(gold_source).resolve()
    if not result_dir.is_dir():
        raise ValueError(f"Result directory does not exist: {result_dir}")
    gold_by_id = gold_loader(gold_source)
    if (result_dir / "details" / "_run_manifest.json").is_file():
        result_dir = result_dir / "details"
    manifest_path = result_dir / "_run_manifest.json"
    samples, warnings = [], []
    info = {"result_dir": str(result_dir), "gold_source": str(gold_source)}
    if manifest_path.exists():
        manifest = read_json(manifest_path)
        if (not isinstance(manifest, dict) or manifest.get("format") != "karma_run"
                or type(manifest.get("version")) is not int or manifest["version"] != 1
                or manifest.get("complete") is not True
                or manifest.get("stage") not in ("baseline", "revise", "full")):
            raise ValueError("Run manifest is incomplete or unsupported")
        documents = manifest.get("documents")
        if not isinstance(documents, list) or not documents:
            raise ValueError("Run manifest contains no completed documents")
        round_keys = ["1"] if manifest["stage"] == "baseline" else ["1", "2"]
        seen_ids, seen_indices, seen_gold = set(), set(), set()
        for doc in documents:
            if not isinstance(doc, dict):
                raise ValueError("Run manifest document must be an object")
            doc_id, index = doc.get("doc_id"), doc.get("source_index")
            if not isinstance(doc_id, str) or not doc_id or doc_id in seen_ids:
                raise ValueError("Run document IDs must be nonempty and unique")
            if type(index) is not int or index < 0 or index in seen_indices:
                raise ValueError("Run source indices must be nonnegative and unique")
            seen_ids.add(doc_id)
            seen_indices.add(index)
            key = doc_id
            if key not in gold_by_id and gold_source.is_dir():
                key = str(index)
            if key not in gold_by_id:
                raise ValueError(f"Gold missing for document {doc_id!r} (source_index={index})")
            if key in seen_gold:
                raise ValueError(f"Multiple documents resolve to the same Gold key: {key}")
            seen_gold.add(key)
            rounds = doc.get("rounds")
            if not isinstance(rounds, dict) or set(rounds) != set(round_keys):
                raise ValueError(f"Missing/extra rounds for document {doc_id}")
            selected_rounds = {"R" + r: validate_triples(rounds[r], f"{doc_id}:R{r}") for r in round_keys}
            if comparison != "baseline-final" and not (comparison == "all" and "2" not in rounds):
                stages = doc.get("stages", {})
                if "2" not in rounds or not isinstance(stages, dict) or "after_split" not in stages:
                    raise ValueError(f"Split checkpoint missing for document {doc_id}")
                split = validate_triples(stages["after_split"], f"{doc_id}:after_split")
                # Keep the existing evaluator/CSV schema; input metadata labels the slots.
                if comparison == "baseline-split":
                    selected_rounds["R2"] = split
                elif comparison == "split-final":
                    selected_rounds["R1"] = split
                else:
                    selected_rounds = {"R1": selected_rounds["R1"], "after_split": split,
                                       "R2": selected_rounds["R2"]}
            samples.append({
                "doc_id": doc_id, "gold_key": key, "gold": gold_by_id[key],
                "rounds": selected_rounds,
            })
        info.update(layout="manifest", stage=manifest["stage"],
                    baseline_sha256=manifest.get("baseline_sha256"), manifest_path=str(manifest_path))
    else:
        if comparison != "baseline-final":
            raise ValueError("Split checkpoint comparisons require a run manifest")
        numbered = {}
        for path in result_dir.glob("*.json"):
            match = re.fullmatch(r"(\d+)_.+\.json", path.name)
            if match:
                index = int(match.group(1))
                if index in numbered:
                    raise ValueError(f"Duplicate legacy extraction index: {index}")
                numbered[index] = path
        if not numbered:
            raise ValueError("No run manifest or legacy NNN_timestamp.json files found")
        if sorted(numbered) != list(range(len(numbered))):
            raise ValueError("Legacy file indices must be contiguous from zero; cannot infer missing files")
        if len(numbered) % 2:
            raise ValueError("Legacy input must contain both R1 and R2 for every document")
        num_docs = len(numbered) // 2
        if num_docs > len(gold_by_id):
            raise ValueError("More legacy prediction documents than Gold documents")
        if num_docs != len(gold_by_id) and not allow_legacy_prefix:
            raise ValueError(
                "Legacy prediction/Gold counts differ. Supply matching Gold, or use "
                "--allow-legacy-prefix only if predictions are the first N Gold documents."
            )
        warnings.append("Legacy alignment assumes files 2i/2i+1 correspond to Gold in its recorded order; IDs cannot be verified.")
        if num_docs < len(gold_by_id):
            warnings.append(f"Explicit legacy prefix: using first {num_docs} of {len(gold_by_id)} Gold documents.")
        for i, (key, gold) in enumerate(list(gold_by_id.items())[:num_docs]):
            samples.append({"doc_id": key, "gold_key": key, "gold": gold, "rounds": {
                "R1": validate_triples(read_json(numbered[2 * i]), str(numbered[2 * i])),
                "R2": validate_triples(read_json(numbered[2 * i + 1]), str(numbered[2 * i + 1])),
            }})
        info.update(layout="legacy_two_rounds", stage="legacy")
    selected_keys = {s["gold_key"] for s in samples}
    info["comparison"] = comparison
    info["round_stages"] = {
        "R1": "after_split" if comparison == "split-final" else "baseline",
        "R2": "after_split" if comparison == "baseline-split" else "final",
    }
    if comparison == "all":
        info["round_stages"] = {"R1": "baseline"}
        if manifest["stage"] != "baseline":
            info["round_stages"].update(after_split="after_split", R2="final")
    info["unused_gold_ids"] = [key for key in gold_by_id if key not in selected_keys]
    info["warnings"] = warnings
    encoded = json.dumps(samples, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")
    info["aligned_triples_sha256"] = hashlib.sha256(encoded).hexdigest()
    return samples, info


def _check_number(actual, expected, name):
    # Tolerance is only for serialized floating-point verification, never matching.
    if not math.isclose(float(actual), float(expected), rel_tol=1e-12, abs_tol=1e-12):
        raise ValueError(f"CSV/report mismatch for {name}: {actual} != {expected}")


def validate_rows(rows, report):
    """Check one-to-one IDs, token evidence, all denominators and score sums."""
    groups = defaultdict(list)
    for row in rows:
        groups[(row["metric"], row["round"], row["doc"])].append(row)
    allowed = set()
    for mode, mode_results in report["metrics"].items():
        base_mode, scoped = parse_mode(mode)
        for round_label, result in mode_results.items():
            if round_label not in ("R1", "R2"):
                continue
            round_p, round_r, round_pairs = [], [], 0
            round_np = round_ng = round_total_pred = round_oos = 0
            for doc in result["per_doc"]:
                key = (mode, round_label, doc["doc"])
                allowed.add(key)
                doc_rows = groups[key]
                gold_ids, pred_ids, p_scores, r_scores = [], [], [], []
                doc_gold, in_scope_preds, oos_preds = [], [], []
                matched = 0
                expected_sides = {"matched": (True, True), "gold_unmatched": (True, False),
                                  "pred_unmatched": (False, True)}
                if scoped:
                    expected_sides["pred_out_of_scope"] = (False, True)
                for row in doc_rows:
                    status = row["status"]
                    has_g, has_p = bool(row["gold_id"]), bool(row["pred_id"])
                    if status not in expected_sides or (has_g, has_p) != expected_sides[status]:
                        raise ValueError(f"Invalid CSV status/IDs: {key}")
                    for side, present, ids in (("gold", has_g, gold_ids), ("pred", has_p, pred_ids)):
                        if present:
                            expected_id = item_id(doc["doc"], round_label, side, int(row[side + "_index"]))
                            if row[side + "_id"] != expected_id:
                                raise ValueError(f"CSV ID/index mismatch: {key}")
                            ids.append(row[side + "_id"])
                    g = {f: row["gold_" + f] for f in FIELDS} if has_g else None
                    p = {f: row["pred_" + f] for f in FIELDS} if has_p else None
                    if g is not None:
                        doc_gold.append(g)
                    if p is not None:
                        if status == "pred_out_of_scope":
                            oos_preds.append(p)
                        else:
                            in_scope_preds.append(p)
                    score = pair_details(g, p, base_mode)
                    if status == "matched":
                        if not score["eligible"]:
                            raise ValueError(f"Ineligible CSV pair selected: {key}")
                        matched += 1
                    for name in ("precision", "recall", "f1"):
                        _check_number(row["pair_" + name], score[name], name)
                    _check_number(row["exact_after_whitespace_cleanup"], int(score["exact"]), "exact")
                    for field in FIELDS:
                        for side, triple in (("gold", g), ("pred", p)):
                            expected = normalize(triple[field], base_mode) if triple is not None else ""
                            if row[f"{side}_{field}_normalized"] != expected:
                                raise ValueError(f"CSV normalization mismatch: {key}")
                        for name, expected in score["fields"][field].items():
                            actual = row[f"{field}_{name}"]
                            if isinstance(expected, dict):
                                if json.loads(actual) != expected:
                                    raise ValueError(f"CSV token evidence mismatch: {key}")
                            else:
                                _check_number(actual, expected, name)
                    p_scores.append(float(row["pair_precision"]))
                    r_scores.append(float(row["pair_recall"]))
                expected_pred_total = doc["total_pred"] if scoped else doc["num_pred"]
                for side, ids, count in (("gold", gold_ids, doc["num_gold"]),
                                         ("pred", pred_ids, expected_pred_total)):
                    expected_ids = {item_id(doc["doc"], round_label, side, i) for i in range(count)}
                    if len(ids) != len(set(ids)) or set(ids) != expected_ids:
                        raise ValueError(f"CSV missing/repeated {side} IDs: {key}")
                if scoped:
                    scope_data = gold_head_scope(doc_gold, base_mode)
                    if any(not head_in_gold_scope(p, scope_data, base_mode) for p in in_scope_preds):
                        raise ValueError(f"Out-of-scope prediction marked in-scope: {key}")
                    if any(head_in_gold_scope(p, scope_data, base_mode) for p in oos_preds):
                        raise ValueError(f"In-scope prediction marked pred_out_of_scope: {key}")
                    reconstructed = summary(math.fsum(p_scores), math.fsum(r_scores), len(in_scope_preds),
                                            len(gold_ids), matched, mode,
                                            total_pred=len(pred_ids), out_of_scope_pred=len(oos_preds))
                else:
                    reconstructed = summary(math.fsum(p_scores), math.fsum(r_scores), len(pred_ids),
                                            len(gold_ids), matched, mode)
                for name, value in reconstructed.items():
                    _check_number(doc[name], value, f"{key}:{name}")
                round_p.append(reconstructed["precision_sum"])
                round_r.append(reconstructed["recall_sum"])
                round_pairs += matched
                round_np += reconstructed["num_pred"]
                round_ng += len(gold_ids)
                if scoped:
                    round_total_pred += reconstructed["total_pred"]
                    round_oos += reconstructed["out_of_scope_pred"]
            if scoped:
                reconstructed = summary(math.fsum(round_p), math.fsum(round_r), round_np, round_ng,
                                        round_pairs, mode, total_pred=round_total_pred, out_of_scope_pred=round_oos)
            else:
                reconstructed = summary(math.fsum(round_p), math.fsum(round_r), round_np, round_ng, round_pairs, mode)
            for name, value in reconstructed.items():
                _check_number(result["micro"][name], value, f"{mode}/{round_label}:{name}")
            count = len(result["per_doc"])
            macro_p = math.fsum(d["precision"] for d in result["per_doc"]) / count if count else 0.0
            macro_r = math.fsum(d["recall"] for d in result["per_doc"]) / count if count else 0.0
            for name, value in {"precision": macro_p, "recall": macro_r,
                                "f1": harmonic(macro_p, macro_r)}.items():
                _check_number(result["macro"][name], value, f"{mode}/{round_label}/macro:{name}")
        if "R1" in mode_results and "R2" in mode_results:
            for averaging in ("micro", "macro"):
                for name in ("precision", "recall", "f1"):
                    delta = mode_results["R2"][averaging][name] - mode_results["R1"][averaging][name]
                    _check_number(mode_results["delta_" + averaging][name], delta,
                                  f"{mode}/delta_{averaging}:{name}")
    if set(groups) - allowed:
        raise ValueError("CSV contains unexpected metric/round/document groups")


def save_outputs(report, rows, output_dir, label, detailed_csv=False):
    """Validate memory rows AND reopen the staged CSV before publishing outputs."""
    validate_rows(rows, report)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    csv_path = output_dir / f"match_{label}.csv"
    json_path = output_dir / f"eval_{label}.json"
    temporary_csv = temporary_json = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", newline="", encoding="utf-8-sig",
                                         dir=output_dir, suffix=".csv.tmp", delete=False) as fp:
            temporary_csv = Path(fp.name)
            writer = csv.DictWriter(fp, fieldnames=CSV_FIELDS if detailed_csv else COMPACT_CSV_FIELDS)
            writer.writeheader()
            writer.writerows(rows if detailed_csv else (compact_row(row) for row in rows))
        with temporary_csv.open(newline="", encoding="utf-8-sig") as fp:
            loaded_rows = list(csv.DictReader(fp))
            if detailed_csv:
                validate_rows(loaded_rows, report)
            else:
                validate_compact_rows(loaded_rows, rows, report)
        report["csv_verified"] = True
        report["csv_layout"] = "detailed" if detailed_csv else "compact"
        report["csv_file"] = csv_path.name
        report["csv_sha256"] = hashlib.sha256(temporary_csv.read_bytes()).hexdigest()
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=output_dir,
                                         suffix=".json.tmp", delete=False) as fp:
            temporary_json = Path(fp.name)
            json.dump(report, fp, ensure_ascii=False, indent=2, allow_nan=False)
            fp.write("\n")
        temporary_csv.replace(csv_path)
        temporary_json.replace(json_path)
    finally:
        for path in (temporary_csv, temporary_json):
            if path is not None and path.exists():
                path.unlink()
    return json_path, csv_path


def run_cli(mode, argv=None):
    parser = argparse.ArgumentParser(description=f"Offline {mode} one-to-one triple evaluation; no model or similarity threshold.")
    parser.add_argument("result_dir", type=Path, help="Run output/details directory or legacy two-round result directory")
    parser.add_argument("gold_source", type=Path, help="Gold directory, document-ID JSON mapping, or one triple-list JSON")
    parser.add_argument("--output-dir", type=Path, help="Defaults to RESULT_DIR/lexical_evaluation")
    parser.add_argument("--detailed-csv", action="store_true",
                        help="Export IDs, normalized text and token evidence; default CSV has 13 columns")
    parser.add_argument("--allow-legacy-prefix", action="store_true",
                        help="Explicitly evaluate the first N Gold documents when a legacy run contains only a prefix")
    parser.add_argument("--comparison", choices=("baseline-final", "baseline-split", "split-final"),
                        default="baseline-final", help="Checkpoints to compare; R1/R2 slots are labelled in report input metadata")
    if mode == "lenient":
        parser.add_argument("--compare-strict", action="store_true", help="Evaluate both modes and save ONE comparison CSV/JSON")
    if mode in ("strict", "lenient"):
        parser.add_argument("--four-angles", action="store_true",
                            help="Evaluate all 4 angles (strict, lenient, scoped_strict, scoped_lenient) together")
    if mode == "four_angles":
        parser.add_argument("--metrics", choices=("four_angles", "scoped", "scoped_strict", "scoped_lenient"),
                            default="four_angles", help="Metric set to run (default: all 4 angles)")
    args = parser.parse_args(argv)
    if mode == "four_angles":
        metric_choice = args.metrics
        if metric_choice == "four_angles":
            modes, label = list(FOUR_ANGLES), "four_angles"
        elif metric_choice == "scoped":
            modes, label = list(SCOPED_MODES), "scoped"
        else:
            modes, label = [metric_choice], metric_choice
    elif getattr(args, "four_angles", False):
        modes, label = list(FOUR_ANGLES), "four_angles"
    elif getattr(args, "compare_strict", False):
        modes, label = ["strict", "lenient"], "comparison"
    else:
        modes, label = [mode], mode
    try:
        samples, info = load_inputs(args.result_dir, args.gold_source, args.allow_legacy_prefix, args.comparison)
        for warning in info["warnings"]:
            print("[input] " + warning, file=sys.stderr)
        report, rows = evaluate_samples(samples, modes, info)
        out_dir = args.output_dir or args.result_dir / "lexical_evaluation"
        if args.output_dir is None and args.comparison != "baseline-final":
            out_dir = out_dir / args.comparison
        json_path, csv_path = save_outputs(report, rows, out_dir, label, args.detailed_csv)
        print(f"Checkpoints: {info['round_stages']}")
        for metric, results in report["metrics"].items():
            for round_label in ("R1", "R2"):
                if round_label in results:
                    s = results[round_label]["micro"]
                    extra = (f" oos={s['out_of_scope_pred']}/{s['total_pred']}"
                             if "out_of_scope_pred" in s else "")
                    print(f"{metric:14s} {round_label}: P={s['precision']:.6f} R={s['recall']:.6f} F1={s['f1']:.6f} "
                          f"pairs={s['selected_pairs']} pred={s['num_pred']} gold={s['num_gold']}{extra}")
            if "delta_micro" in results:
                print(f"{metric:14s} R2-R1: {results['delta_micro']}")
        print(f"JSON: {json_path.resolve()}\nCSV (verified): {csv_path.resolve()}")
    except (ValueError, OSError, csv.Error) as exc:
        print(f"Evaluation error: {exc}", file=sys.stderr)
        return 1
    return 0

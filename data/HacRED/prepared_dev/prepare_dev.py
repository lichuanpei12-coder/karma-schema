"""Clean HacRED dev.json into the project's schema-IE format and split into 300-doc parts."""
import argparse
import hashlib
import json
import re
from collections import Counter
from pathlib import Path

TOPIC_NAME = "通用"
UNICODE_LINE_SEPS = ("\u2028", "\u2029")


def build_schema(raw_schema_path: Path, topic: str = TOPIC_NAME) -> dict:
    raw = json.loads(raw_schema_path.read_text(encoding="utf-8"))
    signatures = []
    labels = []
    for item in raw:
        rel = item["r"].strip()
        if "_" in rel:
            raise ValueError(f"Relation contains underscore: {rel!r}")
        h_types = [t.strip() for t in item["h_types"] if t.strip()]
        t_types = [t.strip() for t in item["t_types"] if t.strip()]
        if any("_" in t for t in h_types + t_types):
            raise ValueError(f"Entity type contains underscore in {item!r}")
        signatures.append(f"{'/'.join(h_types)}_{rel}_{'/'.join(t_types)}")
        labels.append(rel)
    return {topic: [signatures, labels]}


def recover_entity_in_text(name: str, text: str):
    """If name is missing only horizontal spaces compared to text, return the unique source span."""
    cleaned = name.strip()
    if cleaned in text:
        return cleaned, False
    compact = re.sub(r"\s+", "", cleaned)
    if not compact:
        return None, False
    pattern = r"\s*".join(re.escape(ch) for ch in compact)
    matches = list(dict.fromkeys(m.group(0) for m in re.finditer(pattern, text)))
    if len(matches) == 1:
        return matches[0], True
    return None, False


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def write_jsonl(path: Path, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")


def prepare_dev(
    dev_path: Path,
    raw_schema_path: Path,
    output_dir: Path,
    *,
    chunk_size: int = 300,
    split_prefix: str = "dev",
    topic: str = TOPIC_NAME,
) -> dict:
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")

    raw_bytes = dev_path.read_bytes()
    schema_bytes = raw_schema_path.read_bytes()
    schema = build_schema(raw_schema_path, topic=topic)
    allowed_relations = set(schema[topic][1])

    documents = []
    gold = []
    seen_ids = set()
    seen_texts = set()

    source_docs = 0
    source_triples = 0
    kept_raw_triples = 0
    deduplicated_triples = 0
    normalized_line_sep_docs = []
    repaired_entities = []
    excluded_self_loop = []
    excluded_same_name_diff_id = []
    excluded_out_of_schema = []
    excluded_unaligned = []
    excluded_empty = []
    rel_counts = Counter()

    with dev_path.open(encoding="utf-8") as stream:
        for line in stream:
            if not line.strip():
                continue
            row = json.loads(line)
            source_docs += 1
            source_id = row["id"]
            doc_id = f"hacred-{split_prefix}-{source_id}"
            if doc_id in seen_ids:
                raise ValueError(f"Duplicate document ID: {doc_id}")
            seen_ids.add(doc_id)

            text = row["text"]
            if not isinstance(text, str) or not text.strip():
                raise ValueError(f"Empty text for {doc_id}")
            if any(ch in text for ch in UNICODE_LINE_SEPS):
                for ch in UNICODE_LINE_SEPS:
                    text = text.replace(ch, "")
                normalized_line_sep_docs.append(doc_id)

            verts = row["vertex_char"]
            labels = row["labels_char"]
            source_triples += len(labels)

            if not labels:
                excluded_empty.append({"doc_id": doc_id, "source_id": source_id})
                continue

            self_loops = []
            same_name_pairs = []
            out_of_schema = []
            unaligned = []
            doc_repairs = []
            raw_facts = []

            for lb in labels:
                h_idx, t_idx, rel = lb["h"], lb["t"], lb["r"].strip()
                if rel not in allowed_relations:
                    out_of_schema.append(lb)
                    continue
                if not (0 <= h_idx < len(verts) and 0 <= t_idx < len(verts)):
                    raise ValueError(f"Entity index out of range in {doc_id}: {lb}")

                h_raw = verts[h_idx][0]["name"].strip()
                t_raw = verts[t_idx][0]["name"].strip()

                if h_idx == t_idx:
                    self_loops.append({"head": h_raw, "relation": rel, "tail": t_raw})
                    continue

                h_val, h_fixed = recover_entity_in_text(h_raw, text)
                t_val, t_fixed = recover_entity_in_text(t_raw, text)
                if h_val is None or t_val is None:
                    unaligned.append({"head": h_raw, "relation": rel, "tail": t_raw})
                    continue

                if h_val == t_val:
                    same_name_pairs.append({
                        "head": h_val,
                        "head_type": verts[h_idx][0]["type"],
                        "relation": rel,
                        "tail": t_val,
                        "tail_type": verts[t_idx][0]["type"],
                    })
                    continue

                if h_fixed:
                    doc_repairs.append({"doc_id": doc_id, "role": "head", "before": h_raw, "after": h_val})
                if t_fixed:
                    doc_repairs.append({"doc_id": doc_id, "role": "tail", "before": t_raw, "after": t_val})

                raw_facts.append({"head": h_val, "relation": rel, "tail": t_val})

            if out_of_schema:
                excluded_out_of_schema.append({"doc_id": doc_id, "source_id": source_id, "triples": out_of_schema})
                continue
            if self_loops:
                excluded_self_loop.append({"doc_id": doc_id, "source_id": source_id, "triples": self_loops})
                continue
            if same_name_pairs:
                excluded_same_name_diff_id.append({"doc_id": doc_id, "source_id": source_id, "triples": same_name_pairs})
                continue
            if unaligned:
                excluded_unaligned.append({"doc_id": doc_id, "source_id": source_id, "triples": unaligned})
                continue

            if text in seen_texts:
                raise ValueError(f"Duplicate text detected in {doc_id}")
            seen_texts.add(text)

            repaired_entities.extend(doc_repairs)
            kept_raw_triples += len(raw_facts)

            unique_facts = []
            seen_spo = set()
            for fact in raw_facts:
                key = (fact["head"], fact["relation"], fact["tail"])
                if key in seen_spo:
                    deduplicated_triples += 1
                    continue
                seen_spo.add(key)
                unique_facts.append(fact)
                rel_counts[fact["relation"]] += 1

            documents.append({"doc_id": doc_id, "source_id": source_id, "cate": topic, "text": text})
            gold.append({"doc_id": doc_id, "triples": unique_facts})

    output_dir.mkdir(parents=True, exist_ok=True)
    write_json(output_dir / "schema.json", schema)
    write_json(output_dir / "documents.json", {"format": "instructie_documents", "version": 1, "documents": documents})
    write_jsonl(output_dir / "gold.jsonl", gold)
    write_json(output_dir / "splits.json", {"dev": [d["doc_id"] for d in documents], "holdout": []})

    parts_dir = output_dir / "parts"
    parts_summary = []
    for part_idx, start in enumerate(range(0, len(documents), chunk_size), 1):
        part_name = f"{split_prefix}_part_{part_idx:02d}"
        part_dir = parts_dir / part_name
        part_docs = documents[start : start + chunk_size]
        part_gold = gold[start : start + chunk_size]
        part_rels = Counter(t["relation"] for item in part_gold for t in item["triples"])
        part_triples = sum(len(item["triples"]) for item in part_gold)

        write_json(part_dir / "schema.json", schema)
        write_json(part_dir / "documents.json", {"format": "instructie_documents", "version": 1, "documents": part_docs})
        write_jsonl(part_dir / "gold.jsonl", part_gold)
        write_json(part_dir / "splits.json", {"dev": [d["doc_id"] for d in part_docs], "holdout": []})

        part_info = {
            "name": part_name,
            "path": f"parts/{part_name}",
            "range_1based": [start + 1, start + len(part_docs)],
            "documents": len(part_docs),
            "triples": part_triples,
            "covered_relations": len(part_rels),
            "total_schema_relations": len(allowed_relations),
            "missing_relations": sorted(allowed_relations - set(part_rels)),
            "first_doc_id": part_docs[0]["doc_id"],
            "last_doc_id": part_docs[-1]["doc_id"],
            "relation_counts": dict(sorted(part_rels.items(), key=lambda kv: (-kv[1], kv[0]))),
        }
        write_json(part_dir / "manifest.json", part_info)
        parts_summary.append(part_info)

    kept_triples = sum(len(item["triples"]) for item in gold)
    manifest = {
        "source": "HacRED",
        "source_file": dev_path.name,
        "source_sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "raw_schema_sha256": hashlib.sha256(schema_bytes).hexdigest(),
        "topic_name": topic,
        "chunk_size": chunk_size,
        "cleaning_rules": [
            "Read JSONL line-by-line by newline and strip Unicode line separators (\\u2028/\\u2029) from text",
            "Exclude entire document if any gold triple is a self-loop (h == t)",
            "Exclude entire document if any gold triple has identical head and tail surface strings (h != t and head == tail)",
            "Recover whitespace-stripped English entity names uniquely against source text; exclude entire document if unaligned",
            "Deduplicate identical (head, relation, tail) triples within each kept document while preserving order",
        ],
        "source_documents": source_docs,
        "source_triples": source_triples,
        "excluded_documents": source_docs - len(documents),
        "excluded_self_loop_documents": len(excluded_self_loop),
        "excluded_same_name_self_relation_documents": len(excluded_same_name_diff_id),
        "excluded_out_of_schema_documents": len(excluded_out_of_schema),
        "excluded_unaligned_documents": len(excluded_unaligned),
        "excluded_empty_documents": len(excluded_empty),
        "normalized_line_sep_documents": normalized_line_sep_docs,
        "repaired_whitespace_entities": repaired_entities,
        "kept_documents": len(documents),
        "kept_raw_triples_before_dedup": kept_raw_triples,
        "deduplicated_within_doc_triples": deduplicated_triples,
        "kept_triples": kept_triples,
        "kept_empty_gold": sum(not item["triples"] for item in gold),
        "covered_relations": len(rel_counts),
        "total_schema_relations": len(allowed_relations),
        "relation_counts": dict(sorted(rel_counts.items(), key=lambda kv: (-kv[1], kv[0]))),
        "parts": [
            {k: v for k, v in p.items() if k != "relation_counts"}
            for p in parts_summary
        ],
        "excluded_details": {
            "self_loop_h_eq_t": excluded_self_loop,
            "same_name_h_ne_t": excluded_same_name_diff_id,
            "out_of_schema": excluded_out_of_schema,
            "unaligned": excluded_unaligned,
            "empty": excluded_empty,
        },
    }
    write_json(output_dir / "manifest.json", manifest)
    return manifest


def main() -> None:
    here = Path(__file__).resolve().parent
    default_root = here.parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=default_root / "dev.json")
    parser.add_argument("--raw-schema", type=Path, default=default_root / "metadata" / "schema.json")
    parser.add_argument("--output-dir", type=Path, default=here)
    parser.add_argument("--chunk-size", type=int, default=300)
    args = parser.parse_args()
    manifest = prepare_dev(args.input, args.raw_schema, args.output_dir, chunk_size=args.chunk_size)
    print(json.dumps({
        "source_documents": manifest["source_documents"],
        "kept_documents": manifest["kept_documents"],
        "excluded_self_loop_documents": manifest["excluded_self_loop_documents"],
        "excluded_same_name_self_relation_documents": manifest["excluded_same_name_self_relation_documents"],
        "kept_triples": manifest["kept_triples"],
        "deduplicated_within_doc_triples": manifest["deduplicated_within_doc_triples"],
        "parts": manifest["parts"],
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

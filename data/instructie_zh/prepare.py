"""Build the paragraph-level Chinese subset from the official test JSONL and schema."""
import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path


def prepare(test_path, schema_path, output_dir):
    raw = test_path.read_bytes()
    schema_bytes = schema_path.read_bytes()
    schema = json.loads(schema_bytes)
    documents, gold = [], []
    seen_ids = set()
    by_topic = Counter()
    total_triples = excluded_labels = empty_documents = 0
    for line in raw.decode("utf-8-sig").split("\n"):
        if not line.strip():
            continue
        row = json.loads(line)
        source_id, topic, text, facts = (row[k] for k in ("id", "cate", "input", "relation"))
        doc_id = f"instructie-zh-{source_id}"
        if doc_id in seen_ids or not isinstance(text, str) or not text.strip() or not isinstance(facts, list):
            raise ValueError(f"Invalid record or duplicate ID: {doc_id}")
        seen_ids.add(doc_id)
        schema_key = "建筑结构" if topic == "建筑" else topic
        allowed = schema[schema_key][1]
        if not facts:
            empty_documents += 1
            continue
        outside = sum(fact["relation"] not in allowed for fact in facts)
        total_triples += len(facts)
        excluded_labels += outside
        if outside:
            continue
        documents.append({"doc_id": doc_id, "source_id": source_id, "cate": topic, "text": text})
        gold.append({"doc_id": doc_id, "triples": facts})
        by_topic[topic] += 1

    kept_triples = sum(len(item["triples"]) for item in gold)
    manifest = {
        "source": "zjunlp/InstructIE",
        "source_file": "test_zh.json",
        "source_sha256": hashlib.sha256(raw).hexdigest(),
        "schema_sha256": hashlib.sha256(schema_bytes).hexdigest(),
        "topic_aliases": {"建筑": "建筑结构"},
        "filter": "keep a document iff it has at least one gold triple and every gold relation is in the exact official topic label list",
        "input_unit": "one complete original input per document",
        "source_documents": len(seen_ids),
        "source_triples": total_triples,
        "excluded_documents": len(seen_ids) - len(documents),
        "excluded_empty_gold_documents": empty_documents,
        "excluded_out_of_schema_documents": len(seen_ids) - len(documents) - empty_documents,
        "excluded_triples": total_triples - kept_triples,
        "out_of_schema_triples": excluded_labels,
        "kept_documents": len(documents),
        "kept_triples": kept_triples,
        "kept_empty_gold": sum(not item["triples"] for item in gold),
        "kept_documents_by_topic": dict(sorted(by_topic.items())),
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "schema.json").write_bytes(schema_bytes)
    for name, value in [
        ("documents.json", {"format": "instructie_documents", "version": 1, "documents": documents}),
        ("manifest.json", manifest),
    ]:
        (output_dir / name).write_bytes((json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode())
    with (output_dir / "gold.jsonl").open("w", encoding="utf-8", newline="\n") as stream:
        for item in gold:
            stream.write(json.dumps(item, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("test_jsonl", type=Path)
    parser.add_argument("schema_json", type=Path)
    parser.add_argument("output_dir", type=Path)
    args = parser.parse_args()
    prepare(args.test_jsonl, args.schema_json, args.output_dir)

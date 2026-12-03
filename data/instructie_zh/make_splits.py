"""Freeze a topic-stratified split, keeping identical texts together and reviewed samples in dev."""
import hashlib
import json
from collections import defaultdict
from pathlib import Path


def make_splits(documents, gold):
    reviewed = {0, 1, 2, 7, 9, 10, 35, 37, 40, 44, 64, 87, 90, 100, 103, 510}
    dev_texts = {d["text"] for d in documents if d["source_id"] in reviewed}
    strata = defaultdict(list)
    for d in documents:
        strata[d["cate"], bool(gold[d["doc_id"]])].append(d)
    for _, rows in sorted(strata.items()):
        target = round(len(rows) / 5)
        for d in sorted(rows, key=lambda r: hashlib.sha256(("instructie-v1:" + r["text"]).encode()).digest()):
            if sum(row["text"] in dev_texts for row in rows) >= target:
                break
            dev_texts.add(d["text"])
    return {"dev": [d["doc_id"] for d in documents if d["text"] in dev_texts],
            "holdout": [d["doc_id"] for d in documents if d["text"] not in dev_texts]}


if __name__ == "__main__":
    folder = Path(__file__).resolve().parent
    docs = json.loads((folder / "documents.json").read_bytes())["documents"]
    with (folder / "gold.jsonl").open(encoding="utf-8") as stream:
        gold = {item["doc_id"]: item["triples"] for item in map(json.loads, stream)}
    (folder / "splits.json").write_bytes((json.dumps(make_splits(docs, gold), indent=2) + "\n").encode())

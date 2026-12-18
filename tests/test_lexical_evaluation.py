"""Offline protocol, assignment, input-alignment and CSV regression tests."""
import copy
import csv
import itertools
import json
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import evaluation_common as ev


def triple(head="vehicle", relation="has", tail="identity"):
    return dict(head=head, relation=relation, tail=tail)


def sample(gold, pred, doc="sample", r2=None):
    rounds = {"R1": pred}
    if r2 is not None:
        rounds["R2"] = r2
    return dict(doc_id=doc, gold_key=doc, gold=gold, rounds=rounds)


class ScoringTests(unittest.TestCase):
    def test_strict_whitespace_only(self):
        g = triple("the vehicle")
        self.assertEqual(ev.pair_details(g, triple(" the\tvehicle\n"), "strict")["f1"], 1)
        for text in ("The vehicle", "the vehicle,", "vehicle the", "vehicle"):
            self.assertEqual(ev.pair_details(g, triple(text), "strict")["f1"], 0)

    def test_repeated_words_use_minimum_counts(self):
        score = ev.pair_details(triple("car car car"), triple("car car"), "lenient")
        self.assertEqual(score["fields"]["head"]["overlap_words"], {"car": 2})
        self.assertEqual(score["fields"]["head"]["gold_missing_words"], {"car": 1})
        self.assertEqual(score["precision"], 1)
        self.assertEqual(score["recall"], 4 / 5)

    def test_each_corresponding_field_requires_overlap(self):
        for field in ev.FIELDS:
            p = triple()
            p[field] = "unrelated"
            self.assertFalse(ev.pair_details(triple(), p, "lenient")["eligible"])
        p = triple("identity", "has", "vehicle")
        self.assertEqual(ev.pair_details(triple(), p, "lenient")["f1"], 0)

    def test_lowercase_and_word_order(self):
        g, p = triple("The Vehicle"), triple("vehicle the")
        self.assertEqual(ev.pair_details(g, p, "lenient")["f1"], 1)
        self.assertEqual(ev.pair_details(triple(tail="10 MW"), triple(tail="10 mW"), "lenient")["f1"], 1)

    def test_no_word_deletion_stemming_or_synonyms(self):
        g = triple("the car", "may not have", "10 MW")
        p = triple("car", "have", "10 MW")
        score = ev.pair_details(g, p, "lenient")
        self.assertEqual(score["precision"], 1)
        self.assertEqual(score["recall"], 4 / 7)
        self.assertEqual(score["fields"]["relation"]["gold_missing_words"], {"may": 1, "not": 1})
        for word in ("cars", "automobile", "car,"):
            self.assertFalse(ev.pair_details(triple("car"), triple(word), "lenient")["eligible"])

    def test_empty_fields_never_match(self):
        for mode in ("strict", "lenient"):
            for field in ev.FIELDS:
                t = triple()
                t[field] = "  "
                self.assertEqual(ev.select_pairs([t], [t], mode), [])

    def test_duplicate_triples_preserved_and_excess_penalized(self):
        for mode in ("strict", "lenient"):
            result, rows = ev.evaluate_round([sample([triple()] * 2, [triple()] * 3)], "R1", mode)
            self.assertEqual(result["micro"]["selected_pairs"], 2)
            self.assertEqual(result["micro"]["precision"], 2 / 3)
            self.assertEqual(result["micro"]["recall"], 1)
            self.assertEqual(result["per_doc"][0]["gold_duplicate_groups"], [[0, 1]])
            self.assertEqual(len(rows), 3)

    def test_aggregate_pair_precision_recall_not_pair_f1(self):
        gold = [triple("a", "b", "c"), triple("d e", "f g", "h i")]
        pred = [triple("a", "b", "c"), triple("d", "f", "h")]
        result, rows = ev.evaluate_round([sample(gold, pred)], "R1", "lenient")
        self.assertEqual(result["micro"]["precision"], 1)
        self.assertEqual(result["micro"]["recall"], .75)
        self.assertAlmostEqual(result["micro"]["f1"], 6 / 7)
        self.assertNotAlmostEqual(result["micro"]["f1"], sum(r["pair_f1"] for r in rows) / 2)

    def test_empty_sides_and_documents(self):
        for mode in ("strict", "lenient"):
            for gold, pred in (([], []), ([triple()], []), ([], [triple()])):
                report, rows = ev.evaluate_samples([sample(gold, pred)], [mode], {})
                self.assertEqual(report["metrics"][mode]["R1"]["micro"]["f1"], 0)
                ev.validate_rows(rows, report)

    def test_macro_and_round_deltas(self):
        samples = [sample([triple()], [triple()], "a", []),
                   sample([triple()] * 3, [], "b", [triple()] * 3)]
        report, rows = ev.evaluate_samples(samples, ["strict"], {})
        r = report["metrics"]["strict"]
        self.assertEqual(r["R1"]["micro"]["recall"], .25)
        self.assertEqual(r["R1"]["macro"]["recall"], .5)
        self.assertEqual(r["delta_micro"]["recall"], .5)
        ev.validate_rows(rows, report)


class AssignmentTests(unittest.TestCase):
    def test_global_assignment_beats_greedy(self):
        self.assertEqual(ev.maximum_weight_pairs([[.9, .8], [.85, .1]]), [(0, 1), (1, 0)])

    def test_rectangular_zeros_and_ties(self):
        self.assertEqual(ev.maximum_weight_pairs([[0, 0]]), [])
        self.assertEqual(ev.maximum_weight_pairs([[.1], [.9], [.2]]), [(1, 0)])
        self.assertEqual(ev.maximum_weight_pairs([[.1, .9, .2]]), [(0, 1)])
        self.assertEqual(ev.maximum_weight_pairs([[1, 1], [1, 1]]), [(0, 0), (1, 1)])
        self.assertEqual(ev.maximum_weight_pairs([[], []]), [])
        for bad in ([[1], [1, 2]], [[], [1]], [[-1]], [[float("nan")]], [[float("inf")]]):
            with self.assertRaises(ValueError):
                ev.maximum_weight_pairs(bad)

    def test_against_exhaustive_assignment(self):
        rng = random.Random(1107)
        for n in range(1, 5):
            for m in range(1, 5):
                for _ in range(20):
                    w = [[rng.randrange(10) / 9 for _ in range(m)] for _ in range(n)]
                    pairs = ev.maximum_weight_pairs(w)
                    self.assertEqual(len(pairs), len({g for g, _ in pairs}))
                    self.assertEqual(len(pairs), len({p for _, p in pairs}))
                    if n <= m:
                        optimal = max(sum(w[i][j] for i, j in enumerate(perm))
                                      for perm in itertools.permutations(range(m), n))
                    else:
                        optimal = max(sum(w[i][j] for j, i in enumerate(perm))
                                      for perm in itertools.permutations(range(n), m))
                    self.assertAlmostEqual(sum(w[g][p] for g, p in pairs), optimal)
                    self.assertEqual(pairs, ev.maximum_weight_pairs(w))


class InputAndExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="lexical_test_", dir=ROOT / "tests")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.results = self.root / "results"
        self.results.mkdir()
        self.gold = self.root / "gold.json"
        self.write(self.gold, {"doc": [triple()]})

    def write(self, path, value):
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

    def manifest(self, stage="baseline", documents=None):
        if documents is None:
            rounds = {"1": [triple()]}
            if stage != "baseline":
                rounds["2"] = []
            documents = [dict(doc_id="doc", source_index=0, rounds=rounds)]
        value = dict(format="karma_run", version=1, stage=stage, complete=True, documents=documents)
        self.write(self.results / "_run_manifest.json", value)
        return value

    def test_manifest_rounds_and_empty_prediction(self):
        for stage in ("baseline", "revise", "full"):
            self.manifest(stage)
            samples, info = ev.load_inputs(self.results, self.gold)
            self.assertEqual(list(samples[0]["rounds"]), ["R1"] if stage == "baseline" else ["R1", "R2"])
            self.assertEqual(info["stage"], stage)
            self.assertEqual(len(info["aligned_triples_sha256"]), 64)

    def test_manifest_uses_ids_with_reordered_subset(self):
        self.write(self.gold, {"other": [], "doc": [triple()], "first": [triple("first")]})
        docs = [dict(doc_id="first", source_index=9, rounds={"1": []}),
                dict(doc_id="doc", source_index=2, rounds={"1": []})]
        self.manifest(documents=docs)
        samples, info = ev.load_inputs(self.results, self.gold)
        self.assertEqual(samples[0]["gold"][0]["head"], "first")
        self.assertEqual(info["unused_gold_ids"], ["other"])

    def test_split_checkpoints_preserve_default_and_label_comparisons(self):
        base, split, final = [triple('base')], [triple('split')], [triple('final')]
        doc = dict(doc_id='doc', source_index=0, rounds={'1': base, '2': final},
                   stages={'after_split': split})
        self.manifest('revise', [doc])
        for comparison, expected in [('baseline-final', (base, final)),
                                     ('baseline-split', (base, split)),
                                     ('split-final', (split, final))]:
            samples, info = ev.load_inputs(self.results, self.gold, comparison=comparison)
            self.assertEqual(samples[0]['rounds'], dict(zip(('R1', 'R2'), expected)))
            self.assertEqual(info['comparison'], comparison)
            self.assertEqual(info['round_stages']['R1'], 'after_split' if comparison == 'split-final' else 'baseline')
        self.manifest('revise')
        with self.assertRaisesRegex(ValueError, 'Split checkpoint missing'):
            ev.load_inputs(self.results, self.gold, comparison='baseline-split')
        with self.assertRaisesRegex(ValueError, 'Unknown checkpoint'):
            ev.load_inputs(self.results, self.gold, comparison='wrong')

    def test_split_checkpoint_cli_uses_separate_output_directory(self):
        self.manifest('revise', [dict(doc_id='doc', source_index=0,
                                     rounds={'1': [], '2': []}, stages={'after_split': [triple()]})])
        args = [str(self.results), str(self.gold), '--compare-strict']
        self.assertEqual(ev.run_cli('lenient', args), 0)
        original_path = self.results / 'lexical_evaluation/eval_comparison.json'
        original = original_path.read_bytes()
        self.assertEqual(ev.run_cli('lenient', args + ['--comparison', 'baseline-split']), 0)
        report = ev.read_json(self.results / 'lexical_evaluation/baseline-split/eval_comparison.json')
        self.assertTrue(report['csv_verified'])
        self.assertEqual(report['input']['round_stages']['R2'], 'after_split')
        self.assertEqual(report['metrics']['strict']['R2']['micro']['f1'], 1)
        self.assertEqual(original_path.read_bytes(), original)

    def test_numeric_gold_directory_fallback_and_details(self):
        gold_dir = self.root / "gold"
        gold_dir.mkdir()
        self.write(gold_dir / "0.json", [triple()])
        self.manifest()
        details = self.results / "details"
        details.mkdir()
        (self.results / "_run_manifest.json").rename(details / "_run_manifest.json")
        samples, _ = ev.load_inputs(self.results, gold_dir)
        self.assertEqual(samples[0]["gold_key"], "0")

    def test_bad_manifests_rejected(self):
        original = self.manifest()
        variants = []
        for name, value in (("complete", False), ("version", True), ("stage", "unknown")):
            changed = copy.deepcopy(original)
            changed[name] = value
            variants.append(changed)
        for rounds in ({}, {"1": [], "2": []}, {"1": [{"head": "x"}]}):
            changed = copy.deepcopy(original)
            changed["documents"][0]["rounds"] = rounds
            variants.append(changed)
        changed = copy.deepcopy(original)
        changed["documents"] *= 2
        variants.append(changed)
        changed = copy.deepcopy(original)
        changed["documents"][0]["doc_id"] = "missing"
        variants.append(changed)
        for changed in variants:
            self.write(self.results / "_run_manifest.json", changed)
            with self.assertRaises(ValueError):
                ev.load_inputs(self.results, self.gold)

    def test_duplicate_json_keys_rejected(self):
        self.gold.write_text('{"doc": [], "doc": []}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Duplicate JSON"):
            ev.load_gold(self.gold)

    def test_gold_alignment_collision_rejected(self):
        gold_dir = self.root / "gold"
        gold_dir.mkdir()
        self.write(gold_dir / "0.json", [triple()])
        docs = [dict(doc_id="0", source_index=1, rounds={"1": []}),
                dict(doc_id="fallback", source_index=0, rounds={"1": []})]
        self.manifest(documents=docs)
        with self.assertRaisesRegex(ValueError, "same Gold key"):
            ev.load_inputs(self.results, gold_dir)

    def test_legacy_prefix_requires_explicit_flag(self):
        self.write(self.results / "000_123456.json", [triple()])
        self.write(self.results / "001_123457.json", [])
        self.write(self.results / "eval_summary.json", {})
        samples, info = ev.load_inputs(self.results, self.gold)
        self.assertEqual(len(samples), 1)
        self.assertTrue(info["warnings"])
        self.write(self.gold, {"doc": [triple()], "other": []})
        with self.assertRaisesRegex(ValueError, "counts differ"):
            ev.load_inputs(self.results, self.gold)
        samples, info = ev.load_inputs(self.results, self.gold, True)
        self.assertEqual(info["unused_gold_ids"], ["other"])

    def test_legacy_missing_duplicate_and_odd_files_rejected(self):
        first = self.results / "000_123456.json"
        second = self.results / "002_123457.json"
        self.write(first, [])
        with self.assertRaisesRegex(ValueError, "both R1 and R2"):
            ev.load_inputs(self.results, self.gold)
        self.write(second, [])
        with self.assertRaisesRegex(ValueError, "contiguous"):
            ev.load_inputs(self.results, self.gold)
        second.rename(self.results / "000_999999.json")
        with self.assertRaisesRegex(ValueError, "Duplicate legacy"):
            ev.load_inputs(self.results, self.gold)

    def test_csv_roundtrip_unicode_commas_newlines(self):
        g = triple('the "car",\n汽车', "may not have", "10 MW")
        p = triple('the "car",\n汽车', "have", "10 mW")
        samples = [sample([g, g], [p], "doc /中文", [g, p]), sample([], [], "empty", [])]
        report, rows = ev.evaluate_samples(samples, ["strict", "lenient"], {})
        for detailed in (False, True):
            json_path, csv_path = ev.save_outputs(report, rows, self.root, "comparison", detailed)
            saved = ev.read_json(json_path)
            self.assertTrue(saved["csv_verified"])
            self.assertEqual(saved["csv_layout"], "detailed" if detailed else "compact")
            with csv_path.open(encoding="utf-8-sig", newline="") as fp:
                loaded = list(csv.DictReader(fp))
            self.assertEqual(rows[0]["gold_head"], loaded[0]["gold_head"])
            if detailed:
                ev.validate_rows(loaded, saved)
            else:
                self.assertEqual(list(loaded[0]), ev.COMPACT_CSV_FIELDS)
                self.assertEqual(len(loaded[0]), 13)
                ev.validate_compact_rows(loaded, rows, saved)

    def test_compact_csv_corruption_and_empty_export(self):
        report, rows = ev.evaluate_samples([sample([triple()] * 2, [triple()])], ["lenient"], {})
        compact = [ev.compact_row(r) for r in rows]
        for field, value in (("gold_head", "changed"), ("type", "pred_unmatched"),
                             ("pair_f1", .5)):
            bad = copy.deepcopy(compact)
            bad[0][field] = value
            with self.assertRaises(ValueError):
                ev.validate_compact_rows(bad, rows, report)
        with self.assertRaises(ValueError):
            ev.validate_compact_rows(compact[:-1], rows, report)
        report, rows = ev.evaluate_samples([sample([], [])], ["strict"], {})
        _, csv_path = ev.save_outputs(report, rows, self.root, "strict")
        with csv_path.open(encoding="utf-8-sig", newline="") as fp:
            reader = csv.DictReader(fp)
            self.assertEqual(reader.fieldnames, ev.COMPACT_CSV_FIELDS)
            self.assertEqual(list(reader), [])

    def test_csv_corruption_detected(self):
        report, rows = ev.evaluate_samples([sample([triple()] * 2, [triple()])], ["lenient"], {})
        changes = [("pair_precision", .3), ("head_overlap_words", "{}"),
                   ("gold_id", "bad"), ("gold_head_normalized", "bad")]
        for field, value in changes:
            bad = copy.deepcopy(rows)
            bad[0][field] = value
            with self.assertRaises(ValueError):
                ev.validate_rows(bad, report)
        with self.assertRaises(ValueError):
            ev.validate_rows(rows + [rows[0]], report)
        with self.assertRaises(ValueError):
            ev.validate_rows(rows[:-1], report)

    def test_cli_both_entrypoints_and_comparison(self):
        self.manifest("revise")
        for script, flags, label in (("evaluate_strict.py", [], "strict"),
                                     ("evaluate_lenient.py", [], "lenient"),
                                     ("evaluate_lenient.py", ["--compare-strict"], "comparison"),
                                     ("evaluate_lenient.py", ["--compare-strict", "--detailed-csv"], "comparison")):
            out = self.root / label
            process = subprocess.run([sys.executable, str(ROOT / script), str(self.results), str(self.gold),
                                      "--output-dir", str(out), *flags], capture_output=True, text=True)
            self.assertEqual(process.returncode, 0, process.stderr)
            self.assertTrue((out / f"match_{label}.csv").exists())
            with (out / f"match_{label}.csv").open(encoding="utf-8-sig", newline="") as fp:
                columns = csv.DictReader(fp).fieldnames
                self.assertEqual(columns, ev.CSV_FIELDS if "--detailed-csv" in flags else ev.COMPACT_CSV_FIELDS)
        bad = subprocess.run([sys.executable, str(ROOT / "evaluate_strict.py"),
                              str(self.root / "missing"), str(self.gold)], capture_output=True, text=True)
        self.assertEqual(bad.returncode, 1)
        self.assertIn("Evaluation error", bad.stderr)

    def test_scoped_cli_four_angles_and_variants(self):
        self.write(self.gold, {"doc": [triple("三室户寺", "位于", "宇治市")]})
        self.manifest("revise", [dict(
            doc_id="doc", source_index=0,
            rounds={
                "1": [
                    triple("三室户寺", "位于", "宇治市"),
                    triple("三室户寺", "别名", "明星山"),
                    triple("宇治市", "位于", "京都府"),
                ],
                "2": [
                    triple("三室户寺", "位于", "宇治市"),
                    triple("宇治市", "位于", "京都府"),
                ],
            },
        )])
        for script, flags, label in (
            ("evaluate_scoped.py", [], "four_angles"),
            ("evaluate_scoped.py", ["--metrics", "scoped"], "scoped"),
            ("evaluate_scoped.py", ["--metrics", "scoped_strict", "--detailed-csv"], "scoped_strict"),
            ("evaluate_lenient.py", ["--four-angles"], "four_angles"),
        ):
            out = self.root / (label + "_" + script.replace(".py", ""))
            process = subprocess.run(
                [sys.executable, str(ROOT / script), str(self.results), str(self.gold),
                 "--output-dir", str(out), *flags],
                capture_output=True, text=True,
            )
            self.assertEqual(process.returncode, 0, process.stderr)
            report = ev.read_json(out / f"eval_{label}.json")
            self.assertTrue(report["csv_verified"])
            if label == "four_angles":
                self.assertEqual(list(report["metrics"]), list(ev.FOUR_ANGLES))
                self.assertAlmostEqual(report["metrics"]["scoped_strict"]["R1"]["micro"]["precision"], 0.5)
                self.assertAlmostEqual(report["metrics"]["scoped_strict"]["R2"]["micro"]["precision"], 1.0)
                self.assertEqual(report["metrics"]["scoped_strict"]["R1"]["micro"]["out_of_scope_pred"], 1)


class ScopedEvaluationTests(unittest.TestCase):
    def test_scoped_strict_and_lenient_keep_in_scope_errors_and_preserve_recall(self):
        gold = [
            triple("三室户寺", "位于", "宇治市"),
            triple("唐昭宗李晔", "职务", "皇帝"),
        ]
        pred = [
            triple("三室户寺", "位于", "宇治市"),        # TP
            triple("三室户寺", "别名", "明星山"),        # in-scope FP (same Gold head!)
            triple("唐昭宗", "职务", "皇帝"),            # OOS under strict, in-scope lenient match
            triple("无关实体", "位于", "东京"),          # OOS under both strict and lenient
            triple("  ", "位于", "宇治市"),              # empty head -> OOS
        ]
        samples = [sample(gold, pred, "d1"), sample([], [triple("闲杂", "关系", "值")], "d2")]
        report, rows = ev.evaluate_samples(samples, list(ev.FOUR_ANGLES), {})
        ev.validate_rows(rows, report)

        m = {k: report["metrics"][k]["R1"]["micro"] for k in ev.FOUR_ANGLES}
        # Mathematical invariants: Recall identical, Precision >= full
        self.assertAlmostEqual(m["scoped_strict"]["recall"], m["strict"]["recall"])
        self.assertAlmostEqual(m["scoped_lenient"]["recall"], m["lenient"]["recall"])
        self.assertGreaterEqual(m["scoped_strict"]["precision"], m["strict"]["precision"])
        self.assertGreaterEqual(m["scoped_lenient"]["precision"], m["lenient"]["precision"])

        # Strict: d1 has 2 in-scope preds (1 TP + 1 FP) and 3 OOS; d2 has 0 in-scope and 1 OOS
        self.assertEqual(m["scoped_strict"]["tp"], 1)
        self.assertEqual(m["scoped_strict"]["fp"], 1)
        self.assertEqual(m["scoped_strict"]["out_of_scope_pred"], 4)
        self.assertEqual(m["scoped_strict"]["total_pred"], 6)
        self.assertAlmostEqual(m["scoped_strict"]["precision"], 0.5)

        # Lenient: d1 has 3 in-scope preds (including 唐昭宗 overlapping 唐昭宗李晔) and 2 OOS; d2 has 1 OOS
        self.assertEqual(m["scoped_lenient"]["num_pred"], 3)
        self.assertEqual(m["scoped_lenient"]["out_of_scope_pred"], 3)
        self.assertEqual(m["scoped_lenient"]["selected_pairs"], m["lenient"]["selected_pairs"])

    def test_scoped_csv_roundtrip_and_tamper_detection(self):
        gold = [triple("三室户寺", "位于", "宇治市")]
        pred = [triple("三室户寺", "别名", "明星山"), triple("宇治市", "位于", "京都府")]
        report, rows = ev.evaluate_samples([sample(gold, pred, "doc")], ["scoped_strict", "scoped_lenient"], {})
        ev.validate_rows(rows, report)

        # Flipping pred_out_of_scope <-> pred_unmatched must be caught by validate_rows
        bad = copy.deepcopy(rows)
        for row in bad:
            if row["metric"] == "scoped_strict" and row["status"] == "pred_out_of_scope":
                row["status"] = "pred_unmatched"
                break
        with self.assertRaisesRegex(ValueError, "Out-of-scope prediction marked in-scope"):
            ev.validate_rows(bad, report)

        bad2 = copy.deepcopy(rows)
        for row in bad2:
            if row["metric"] == "scoped_strict" and row["status"] == "pred_unmatched":
                row["status"] = "pred_out_of_scope"
                break
        with self.assertRaisesRegex(ValueError, "In-scope prediction marked pred_out_of_scope"):
            ev.validate_rows(bad2, report)


if __name__ == "__main__":
    unittest.main()

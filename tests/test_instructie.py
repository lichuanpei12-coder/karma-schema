import json
from contextlib import redirect_stdout
from io import StringIO
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from openai import APIStatusError, RateLimitError

import evaluate_instructie
import main
from karma.agents.instructie import agent as instructie_agent
from karma.agents.instructie.agent import InstructIEAgent, ROLES, TASKS, TOPIC_RULE_STAGES, messages
from karma.core.instructie import (
    DATA,
    DIFFERENCES,
    align_facts_whitespace,
    align_source_whitespace,
    documents_from,
    finalize_facts,
    read_json,
    rules_for,
    run,
    save_package,
    should_continue_feedback,
    strip_outer_book_marks,
)


FACT = {"head": "甲站", "relation": "位于", "tail": "乙区"}
OPENED = {"head": "甲站", "relation": "开通时间", "tail": "周一"}
WRONG = dict(OPENED, tail="周二")
EXTRA = dict(FACT, head="乙区")
TEXT = "甲站位于乙区。\n该站于周一开通。"


class ParagraphTaskTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "documents.json"
        self.source.write_text(json.dumps({"format": "instructie_documents", "version": 1, "documents": [
            {"doc_id": "a", "cate": "运输", "text": TEXT},
            {"doc_id": "b", "cate": "建筑", "text": "没有目标事实。"},
        ]}, ensure_ascii=False), encoding="utf-8")
        self.agent = InstructIEAgent(None, "offline")
        self.requests = []

    def respond(self, user, *, system_prompt, **kwargs):
        stage = next(stage for stage, (instruction, _) in TASKS.items() if system_prompt.endswith(instruction))
        chunks = dict(part.split("\n", 1) for part in user.split("\n\n"))
        data = {k: json.loads(v) for k, v in chunks.items()}
        self.requests.append((stage, data))
        if "原文" in data and data["主题规则"]["主题"] == "运输":
            self.assertEqual(data["原文"], TEXT)
        empty = data["主题规则"]["主题"] == "建筑"
        if stage in ("entities", "revise_entities"):
            value = [] if empty else ["甲站", "乙区", "周一"]
        elif stage == "extract":
            value = [] if empty else [FACT, EXTRA, dict(FACT, relation="提到了")]
        elif stage == "reconstruct":
            self.assertEqual(set(data), {"主题规则", "三元组"})
            value = {"text": "重建。"}
        elif stage == "compare":
            value = {k: [] for k in DIFFERENCES}
        elif empty:
            value = {stage: []}
        elif stage == "add":
            value = {"add": [dict(WRONG, reason="补录"), dict(FACT, relation="表外", reason="应拒绝")]}
        elif stage == "replace":
            value = {"replace": [{"index": 2, "before": WRONG, "new_triples": [OPENED], "reason": "修订日期"}]}
        else:
            value = {"remove": [{"index": 1, "before": EXTRA, "keep_index": None, "reason": "缺乏依据"}]}
        return json.dumps(value, ensure_ascii=False), 0, 0, 0

    def test_full_and_frozen_replay(self):
        gold = self.root / "gold.jsonl"
        gold.write_text('\n'.join(json.dumps({"doc_id": key, "triples": target}) for key, target in
                                  [("a", [FACT, OPENED]), ("b", [])]), encoding="utf-8")
        with patch.object(InstructIEAgent, "_make_llm_call", self.respond):
            info = run(self.agent, source=self.source, output=self.root/"full")
            self.assertTrue(info["complete"], info)
            package = self.root/"full"/"baseline.json"
            before = package.read_bytes()
            self.source.unlink()
            self.requests.clear()
            replay = run(self.agent, source=self.source, output=self.root/"rev", stage="revise", baseline=package)
        self.assertTrue(replay["complete"], replay)
        self.assertEqual(before, package.read_bytes())
        self.assertEqual(info["baseline_sha256"], replay["baseline_sha256"])
        self.assertFalse(any(s in ("extract", "entities") for s, _ in self.requests))
        for mode in ("full", "rev"):
            result = read_json(self.root/mode/"documents/0.json")
            self.assertEqual(result["stages"]["final"], [FACT, OPENED])
            self.assertEqual(len(result["audit"]["initial_rejections"]), 1)
            self.assertEqual(result["audit"]["add"]["status"], "partial")
            self.assertNotIn("source_sentence_ids", json.dumps(result))
            empty = read_json(self.root/mode/"documents/1.json")
            self.assertEqual(empty["audit"]["reconstruction"], "")
            self.assertIn("add", empty["audit"])
            report = evaluate_instructie.score(self.root/mode/"_run_manifest.json", gold)
            self.assertEqual(report["stages"]["final"]["f1"], 1)
            self.assertEqual(report["stages"]["final"]["empty_gold"], 1)
            self.assertEqual(report["stages"]["after_add"]["fp"], 2)
        wrong_schema = self.root / "schema.json"
        wrong_schema.write_text("{}")
        with self.assertRaisesRegex(ValueError, "Schema differs"):
            run(self.agent, source=None, output=self.root/"bad", stage="revise", baseline=package, schema_path=wrong_schema)

    def test_failure_does_not_score_as_empty(self):
        with patch.object(self.agent, "_make_llm_call", return_value=("broken", 0, 0, 0)):
            info = run(self.agent, source=self.source, output=self.root/"bad", limit=1)
        self.assertFalse(info["complete"])
        self.assertEqual(info["documents"][0]["failed_stage"], "entities")
        with self.assertRaisesRegex(ValueError, "complete"):
            evaluate_instructie.score(self.root/"bad/_run_manifest.json", None)

    def test_call_timing_in_console_and_audit(self):
        console = StringIO()
        replies = [("[]", 75, 4, 1.25), ("broken", 82, 2, 0.5)]
        with redirect_stdout(console), patch.object(self.agent, "_make_llm_call", side_effect=replies):
            info = run(self.agent, source=self.source, output=self.root/"parse", limit=1)
        self.assertFalse(info["complete"])
        calls = read_json(self.root/"parse/documents/0.json")["audit"]["calls"]
        self.assertEqual([(c["status"], c["elapsed"]) for c in calls],
                         [("ok", 1.25), ("invalid_response", 0.5)])
        self.assertEqual((calls[0]["prompt_tokens"], calls[0]["completion_tokens"]), (75, 4))
        self.assertIn("[InstructIE a #1 entities] 开始调用 LLM", console.getvalue())
        self.assertIn("耗时 1.25s，输入 75 / 输出 4", console.getvalue())
        self.assertIn("响应解析失败，调用耗时 0.50s", console.getvalue())
        with redirect_stdout(console), patch.object(self.agent, "_make_llm_call", side_effect=RuntimeError("offline")), patch(
                "karma.agents.instructie.agent.time") as clock:
            clock.perf_counter.side_effect = [10, 12.5]
            info = run(self.agent, source=self.source, output=self.root/"provider", limit=1)
        self.assertFalse(info["complete"])
        failed = read_json(self.root/"provider/documents/0.json")["audit"]["calls"][0]
        self.assertEqual((failed["status"], failed["elapsed"]), ("request_failed", 2.5))
        self.assertIn("请求失败，耗时 2.50s", console.getvalue())

    def test_candidate_output_contract(self):
        rules = rules_for(read_json(DATA/"schema.json"), "运输")
        data = {"原文": TEXT}
        for raw in ('{"位于":["甲站"]}', '[["甲站","位于","乙区"]]', '[{"head":"甲站"}]',
                    '[" "]', '[1]', '候选如下：["甲站"]'):
            with self.subTest(raw=raw), patch.object(
                    self.agent, "_make_llm_call", return_value=(raw, 1, 1, 0.1)) as request:
                with self.assertRaises(ValueError):
                    self.agent.process("entities", rules, data)
                request.assert_called_once()
                self.assertEqual(self.agent.calls[-1]["status"], "invalid_response")
        for raw, expected in [('[]', []), ('["甲站","乙区"]', ["甲站", "乙区"]),
                              ('```json\n["甲站"]\n```', ["甲站"])]:
            with patch.object(self.agent, "_make_llm_call", return_value=(raw, 1, 1, 0.1)) as request:
                self.assertEqual(self.agent.process("entities", rules, data), expected)
                request.assert_called_once()
                scope = json.loads(request.call_args.args[0].split("\n\n")[0].split("\n", 1)[1])
                self.assertEqual(set(scope), {"主题", "关系名", "候选类型"})

    def test_api_errors_retry_same_request_until_success_or_interrupt(self):
        rules = rules_for(read_json(DATA/"schema.json"), "运输")
        response = httpx.Response(429, request=httpx.Request("POST", "https://offline.invalid"))
        chat_error = httpx.HTTPStatusError("rate limited", request=response.request, response=response)
        sdk_error = RateLimitError("rate limited", response=response, body=None)
        for error in (chat_error, sdk_error):
            with self.subTest(error=type(error)), patch.object(self.agent, "_make_llm_call",
                    side_effect=[error] * 10 + [("[]", 1, 1, 0.1)]) as request, patch("time.sleep") as sleep:
                self.assertEqual(self.agent.process("entities", rules, {"原文": TEXT}), [])
                self.assertEqual(request.call_args_list, [request.call_args] * 11)
                self.assertEqual(sleep.call_count, 10)
        with patch.object(self.agent, "_make_llm_call", side_effect=chat_error), patch("time.sleep", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.agent.process("entities", rules, {"原文": TEXT})

    def test_credentials_and_model_errors_stop_entire_cli_run(self):
        for status, code in [(401, "invalid_api_key"), (403, "access_denied"), (404, "not_found"),
                             (400, "model_not_found"), (422, "invalid_model")]:
            response = httpx.Response(status, request=httpx.Request("POST", "https://offline.invalid"),
                                      json={"error": {"code": code}})
            errors = [httpx.HTTPStatusError(code, request=response.request, response=response),
                      APIStatusError(code, response=response, body=response.json())]
            for error in errors:
                output = self.root / f"{status}-{type(error).__name__}"
                console = StringIO()
                with self.subTest(status=status, error=type(error)), redirect_stdout(console), patch.object(
                        InstructIEAgent, "_make_llm_call", side_effect=error) as request, patch(
                        "time.sleep", side_effect=AssertionError("Unexpected retry")) as sleep, patch("sys.argv", [
                            "main.py", "--task", "instructie", "--input", str(self.source), "--api-key", "offline",
                            "--model", "offline", "--output-dir", str(output)]):
                    self.assertEqual(main.main(), 1)
                    request.assert_called_once()
                    sleep.assert_not_called()
                    self.assertIn(f"HTTP {status}", console.getvalue())
                    manifest = read_json(output/"_run_manifest.json")
                    self.assertFalse(manifest["complete"])
                    self.assertEqual(len(manifest["selected_ids"]), 2)
                    self.assertEqual(len(manifest["documents"]), 1)
                    self.assertEqual(manifest["documents"][0]["failed_stage"], "entities")
                    self.assertEqual(read_json(output/"documents/0.json")["audit"]["calls"][0]["status"], "request_failed")

    def test_empty_baseline_can_gain_a_fact_without_sentence_ids(self):
        def respond(user, *, system_prompt, **options):
            if system_prompt.endswith(TASKS["extract"][0]):
                return "[]", 0, 0, 0
            if system_prompt.endswith(TASKS["add"][0]):
                return json.dumps({"add": [dict(FACT, reason="段内位于关系")]}), 0, 0, 0
            if system_prompt.endswith(TASKS["replace"][0]):
                return json.dumps({"replace": [{"index": 0, "new_triples": [dict(FACT, relation="表外")],
                                                "reason": "拒绝此替换"}]}), 0, 0, 0
            if system_prompt.endswith(TASKS["remove"][0]):
                return '{"remove":[]}', 0, 0, 0
            return self.respond(user, system_prompt=system_prompt, **options)
        with patch.object(self.agent, "_make_llm_call", side_effect=respond):
            info = run(self.agent, source=self.source, output=self.root/"recover", limit=1)
        self.assertTrue(info["complete"], info)
        doc = read_json(self.root/"recover/documents/0.json")
        self.assertEqual(doc["stages"]["baseline"], [])
        self.assertEqual(doc["stages"]["final"], [FACT])
        self.assertEqual(doc["audit"]["replace"]["status"], "rejected_batch")

    def test_cli_and_document_boundaries(self):
        with patch.object(InstructIEAgent, "_make_llm_call", self.respond), patch("sys.argv", [
            "main.py", "--task", "instructie", "--stage", "baseline", "--input", str(self.source),
            "--api-key", "offline", "--model", "offline", "--limit", "1", "--output-dir", str(self.root/"cli")
        ]):
            self.assertEqual(main.main(), 0)
        self.assertEqual([s for s, _ in self.requests], ["entities", "extract"])
        self.assertEqual(self.requests[-1][1]["候选"], ["甲站", "乙区", "周一"])
        self.assertEqual(self.requests[-1][1]["原文"], TEXT)

    def test_resume_keeps_frozen_initial_and_completed_documents(self):
        def interrupted(user, *, system_prompt, **kwargs):
            if self.agent.doc_id == "b" and system_prompt.endswith(TASKS["compare"][0]):
                raise KeyboardInterrupt
            return self.respond(user, system_prompt=system_prompt, **kwargs)
        out = self.root/"resume"
        with patch.object(self.agent, "_make_llm_call", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
            run(self.agent, source=self.source, output=out)
        self.requests.clear()
        with patch.object(self.agent, "_make_llm_call", side_effect=self.respond):
            info = run(self.agent, source=self.source, output=out, resume=True)
        self.assertTrue(info["complete"])
        self.assertEqual([row["doc_id"] for row in read_json(out/"baseline.json")["documents"]], ["a", "b"])
        self.assertFalse(any(stage in ("entities", "extract") for stage, _ in self.requests))
        self.assertTrue(all(data["主题规则"]["主题"] == "建筑" for _, data in self.requests))
        changed = read_json(self.source)
        changed["documents"][0]["text"] += "改"
        self.source.write_text(json.dumps(changed))
        with self.assertRaisesRegex(ValueError, "Resume"):
            run(self.agent, source=self.source, output=out, resume=True)

    def test_ablation_replays_comparison_and_stage_deltas(self):
        out = self.root/"control"
        with patch.object(self.agent, "_make_llm_call", side_effect=self.respond):
            run(self.agent, source=self.source, output=out, limit=1)
            self.requests.clear()
            other = self.root/"ablation"
            info = run(self.agent, source=None, output=other, stage="revise", baseline=out/"baseline.json",
                       compare_manifest=out/"_run_manifest.json", skip_review=True)
        self.assertTrue(info["complete"], info)
        self.assertEqual([s for s, _ in self.requests], ["add", "replace", "remove"])
        self.assertEqual(len(self.requests[-1][1]["已执行修改记录"]), 2)
        self.assertEqual(read_json(other/"documents/0.json")["audit"]["differences"],
                         read_json(out/"documents/0.json")["audit"]["differences"])
        gold = self.root/"gold.jsonl"
        gold.write_text(json.dumps({"doc_id": "a", "triples": [FACT, OPENED]}))
        result = evaluate_instructie.score(other/"_run_manifest.json", gold)
        self.assertEqual(result["stage_deltas"]["baseline_to_final"]["added_tp"], 1)
        self.assertEqual(result["stage_deltas"]["baseline_to_final"]["added_fp"], 0)
        self.assertEqual(result["stage_deltas"]["after_add"]["added_fp"], 1)
        self.assertEqual(list(result["four_angles"]), ["strict", "lenient", "scoped_strict", "scoped_lenient"])
        self.assertEqual(result["four_angles"]["scoped_strict"]["final"]["micro"]["recall"],
                         result["four_angles"]["strict"]["final"]["micro"]["recall"])
        self.assertEqual(result["four_angles"]["scoped_lenient"]["final"]["micro"]["recall"],
                         result["four_angles"]["lenient"]["final"]["micro"]["recall"])
        self.assertIn("运输", result["topics_four_angles"])

    def test_baseline_and_revision_can_resume_without_rerunning_successes(self):
        package = self.root/"base/baseline.json"
        for stage in ("baseline", "revise"):
            out = package.parent if stage == "baseline" else self.root/"revision"
            args = dict(source=self.source, output=out, stage=stage, baseline=package)
            def stop_second(user, *, system_prompt, **kwargs):
                if self.agent.doc_id == "b":
                    raise RuntimeError("simulated provider failure")
                return self.respond(user, system_prompt=system_prompt, **kwargs)
            with self.subTest(stage=stage), patch.object(self.agent, "_make_llm_call", side_effect=stop_second):
                self.assertFalse(run(self.agent, **args)["complete"])
            self.requests.clear()
            with patch.object(self.agent, "_make_llm_call", side_effect=self.respond):
                self.assertTrue(run(self.agent, **args, resume=True)["complete"])
            self.assertTrue(self.requests)
            self.assertTrue(all(data["主题规则"]["主题"] == "建筑" for _, data in self.requests))
            with patch.object(self.agent, "_make_llm_call", side_effect=AssertionError("already finished")) as model:
                self.assertTrue(run(self.agent, **args, resume=True)["complete"])
                model.assert_not_called()

    def test_indexed_diagnosis_rejects_content_at_wrong_index(self):
        from karma.core.instructie import validate_diff
        diff = {k: [] for k in DIFFERENCES}
        diff["重建错误"] = [{"baseline_index": 1, "triple": FACT, "note": "遗漏"}]
        with self.assertRaisesRegex(ValueError, "indexed baseline"):
            validate_diff(diff, [FACT, EXTRA], ["位于"])

    def test_save_package_fallback_never_overwrites(self):
        from karma.core.instructie import save_package
        path = self.root/"published.json"
        with patch("os.link", side_effect=PermissionError(13, "hard links disabled")):
            save_package(path, {"version": 1})
            with self.assertRaises(FileExistsError):
                save_package(path, {"version": 2})
        self.assertEqual(read_json(path)["version"], 1)

    def test_current_target_mismatch_is_not_applied(self):
        def wrong_target(user, *, system_prompt, **kwargs):
            if system_prompt.endswith(TASKS["remove"][0]):
                return json.dumps({"remove": [{"index": 1, "before": FACT, "keep_index": None,
                                                "reason": "编号已变化"}]}), 0, 0, 0
            return self.respond(user, system_prompt=system_prompt, **kwargs)
        out = self.root/"index"
        with patch.object(self.agent, "_make_llm_call", side_effect=wrong_target):
            run(self.agent, source=self.source, output=out, limit=1)
        audit = read_json(out/"documents/0.json")["audit"]
        self.assertEqual(audit["remove"]["status"], "rejected_batch")
        self.assertIn("current index", audit["remove"]["rejected"][0]["reason"])

    def test_shipped_data_and_splits(self):
        docs = documents_from(DATA/"documents.json")
        schema = read_json(DATA/"schema.json")
        split = read_json(DATA/"splits.json")
        with (DATA/"gold.jsonl").open(encoding="utf-8") as stream:
            gold = {r["doc_id"]: r["triples"] for r in map(json.loads, stream)}
        self.assertEqual(len(docs), 826)
        self.assertEqual(set(gold), {d["doc_id"] for d in docs})
        self.assertEqual(sum(map(len, gold.values())), 3641)
        self.assertTrue(all(gold.values()))
        self.assertEqual((len(split["dev"]), len(split["holdout"])), (166, 660))
        self.assertCountEqual(split["dev"] + split["holdout"], gold.keys())
        texts = {d["doc_id"]: d["text"] for d in docs}
        self.assertFalse({texts[k] for k in split["dev"]} & {texts[k] for k in split["holdout"]})
        for d in docs:
            labels = rules_for(schema, d["cate"])["关系名"]
            self.assertTrue(all(t["relation"] in labels for t in gold[d["doc_id"]]))

    def test_compare_fills_missing_keys_but_rejects_unknown_keys(self):
        def missing_keys(user, *, system_prompt, **kwargs):
            if system_prompt.endswith(TASKS["compare"][0]):
                return json.dumps({"漏抽": []}), 0, 0, 0
            return self.respond(user, system_prompt=system_prompt, **kwargs)
        out = self.root / "cmp-missing"
        with patch.object(self.agent, "_make_llm_call", side_effect=missing_keys):
            info = run(self.agent, source=self.source, output=out, limit=1)
        self.assertTrue(info["complete"], info)
        diff = read_json(out / "documents/0.json")["audit"]["differences"]
        self.assertEqual(diff, {k: [] for k in DIFFERENCES})

        def unknown_key(user, *, system_prompt, **kwargs):
            if system_prompt.endswith(TASKS["compare"][0]):
                return json.dumps({"遗漏": []}), 0, 0, 0
            return self.respond(user, system_prompt=system_prompt, **kwargs)
        bad = self.root / "cmp-unknown"
        with patch.object(self.agent, "_make_llm_call", side_effect=unknown_key):
            info = run(self.agent, source=self.source, output=bad, limit=1)
        self.assertFalse(info["complete"])
        self.assertEqual(info["documents"][0]["failed_stage"], "compare")

    def test_replace_ignores_extra_remove_key_and_audits_it(self):
        def replace_with_remove(user, *, system_prompt, **kwargs):
            if system_prompt.endswith(TASKS["replace"][0]):
                return json.dumps({
                    "replace": [{"index": 2, "before": WRONG, "new_triples": [OPENED], "reason": "修订日期"}],
                    "remove": [{"index": 1, "before": EXTRA, "keep_index": None, "reason": "应在下步执行"}],
                }, ensure_ascii=False), 0, 0, 0
            return self.respond(user, system_prompt=system_prompt, **kwargs)
        out = self.root / "rep-extra"
        with patch.object(self.agent, "_make_llm_call", side_effect=replace_with_remove):
            info = run(self.agent, source=self.source, output=out, limit=1)
        self.assertTrue(info["complete"], info)
        doc = read_json(out / "documents/0.json")
        self.assertEqual(doc["stages"]["final"], [FACT, OPENED])
        self.assertEqual(doc["audit"]["ignored_keys"], [
            {"stage": "replace", "keys": ["remove"], "reason": "remove is applied in its own stage"}
        ])

    def test_chinese_quote_unterminated_string_json_repair(self):
        rules = rules_for(read_json(DATA / "schema.json"), "运输")
        broken = '{"text":"甲站位于乙区。”}'
        with patch.object(self.agent, "_make_llm_call", return_value=(broken, 10, 5, 0.1)):
            result = self.agent.process("reconstruct", rules, {"三元组": [FACT]})
        self.assertEqual(result, {"text": "甲站位于乙区。”"})
        self.assertTrue(self.agent.calls[-1].get("json_repaired"))

    def test_build_http_client_and_fifty_each_subsets(self):
        console = StringIO()
        with redirect_stdout(console), patch.dict("os.environ", {"KARMA_SSL_VERIFY": "0", "KARMA_PROXY": ""}):
            client = main.build_http_client()
            try:
                self.assertEqual(client.timeout.read, 600.0)
                self.assertEqual(client.timeout.connect, 30.0)
            finally:
                client.close()
        self.assertIn("KARMA_SSL_VERIFY=0", console.getvalue())

        for name, expected_count in [("four_topics_50_each", 200), ("three_topics_50_each", 150),
                                     ("seven_topics_50_each", 350)]:
            folder = DATA / "subsets" / name
            docs = documents_from(folder / "documents.json")
            split = read_json(folder / "splits.json")
            schema = read_json(folder / "schema.json")
            self.assertEqual(len(docs), expected_count)
            self.assertCountEqual(split["dev"] + split["holdout"], [d["doc_id"] for d in docs])
            for d in docs:
                rules_for(schema, d["cate"])

    def test_align_source_whitespace_and_revise_final(self):
        source = "其亲本为豹斑猪笼草（N.\u00a0burbidgeae）与N.\u00a0burbidgeae杂交，另一处为A\u00a0B与A\u3000B，跨行X\nY。"
        self.assertEqual(align_source_whitespace("N. burbidgeae", source), "N.\u00a0burbidgeae")
        self.assertEqual(align_source_whitespace("N.\u00a0burbidgeae", source), "N.\u00a0burbidgeae")
        self.assertEqual(align_source_whitespace("A B", source), "A B")
        self.assertEqual(align_source_whitespace("X Y", source), "X Y")
        self.assertEqual(align_source_whitespace("猪笼草", source), "猪笼草")

        rows = [
            {"head": "阿里猪笼草", "relation": "别名", "tail": "N. burbidgeae"},
            {"head": "阿里猪笼草", "relation": "别名", "tail": "N.\u00a0burbidgeae"},
        ]
        self.assertEqual(
            align_facts_whitespace(rows, source, unique=True),
            [{"head": "阿里猪笼草", "relation": "别名", "tail": "N.\u00a0burbidgeae"}],
        )

        # End-to-end revise() with frozen baseline holding ASCII space while source holds NBSP
        bio_text = "阿里猪笼草是豹斑猪笼草（N.\u00a0burbidgeae）的自然杂交种。"
        bio_baseline = [{"head": "豹斑猪笼草", "relation": "别名", "tail": "N. burbidgeae"}]
        baseline_file = self.root / "bio_baseline.json"
        save_package(baseline_file, {
            "format": "instructie_baseline_v1",
            "schema": read_json(DATA / "schema.json"),
            "integration_threshold": 0,
            "documents": [{
                "doc_id": "bio-770",
                "cate": "生物",
                "text": bio_text,
                "candidates": ["豹斑猪笼草", "N. burbidgeae"],
                "initial": bio_baseline,
                "baseline": bio_baseline,
                "initial_rejections": [],
            }],
        })

        def noop_revise(user, *, system_prompt, **kwargs):
            stage = next(s for s, (inst, _) in TASKS.items() if system_prompt.endswith(inst))
            if stage == "reconstruct":
                return json.dumps({"text": "豹斑猪笼草别名为N. burbidgeae。"}, ensure_ascii=False), 0, 0, 0
            if stage == "compare":
                return json.dumps({k: [] for k in DIFFERENCES}, ensure_ascii=False), 0, 0, 0
            if stage == "revise_entities":
                return json.dumps(["豹斑猪笼草", "N. burbidgeae"], ensure_ascii=False), 0, 0, 0
            return json.dumps({stage: []}, ensure_ascii=False), 0, 0, 0

        out = self.root / "bio-revise"
        with patch.object(self.agent, "_make_llm_call", side_effect=noop_revise):
            info = run(self.agent, source=None, baseline=baseline_file, output=out, stage="revise")
        self.assertTrue(info["complete"], info)
        doc = read_json(out / "documents/0.json")
        # Intermediate stage stays unmutated for LLM consistency; final restores source NBSP
        self.assertEqual(doc["stages"]["baseline"][0]["tail"], "N. burbidgeae")
        self.assertEqual(doc["stages"]["final"], [{"head": "豹斑猪笼草", "relation": "别名", "tail": "N.\u00a0burbidgeae"}])

    def test_messages_topic_rules_dynamic_injection(self):
        schema = read_json(DATA / "schema.json")
        bio_rules = rules_for(schema, "生物")
        geo_rules = rules_for(schema, "地理地区")
        dummy = {
            "原文": "测试原文",
            "候选": ["甲"],
            "三元组": [FACT],
            "重建": "测试重建",
            "编号基线三元组": [],
            "差异": {k: [] for k in DIFFERENCES},
            "当前编号三元组": [],
            "已执行修改记录": [],
        }
        # Default empty TOPIC_RULES produces exact base System prompt across all stages
        for stage, (instruction, _) in TASKS.items():
            system, _ = messages(stage, bio_rules, dummy)
            self.assertEqual(system, ROLES[stage] + "\n" + instruction)

        # Populated TOPIC_RULES only appends to feedback stages for matching topic
        with patch.dict(instructie_agent.TOPIC_RULES, {"生物": "1. 学名归入别名。", "建筑": "   "}, clear=True):
            for stage, (instruction, _) in TASKS.items():
                base = ROLES[stage] + "\n" + instruction
                bio_sys, _ = messages(stage, bio_rules, dummy)
                geo_sys, _ = messages(stage, geo_rules, dummy)
                arch_sys, _ = messages(stage, rules_for(schema, "建筑"), dummy)
                if stage in TOPIC_RULE_STAGES:
                    self.assertEqual(bio_sys, base + "\n本主题补充细则：\n1. 学名归入别名。")
                else:
                    self.assertEqual(bio_sys, base)
                self.assertEqual(geo_sys, base)
                self.assertEqual(arch_sys, base)

    def test_revise_filters_reconstruction_and_out_of_scope_diff_for_downstream(self):
        full_diff = {
            "漏抽": [{"head": "甲站", "relation": "开通时间", "tail": "周一", "evidence": "该站于周一开通"}],
            "错误配对": [{"baseline_index": 1, "triple": EXTRA, "issue": "主体有误", "evidence": "甲站位于乙区", "suggestion": "删除"}],
            "重建错误": [{"baseline_index": 0, "triple": FACT, "note": "重建措辞略简"}],
            "范围外": ["无关背景说明"],
        }
        seen_diffs = {}

        def respond_with_diff(user, *, system_prompt, **kwargs):
            stage = next(s for s, (inst, _) in TASKS.items() if system_prompt.endswith(inst))
            chunks = dict(part.split("\n", 1) for part in user.split("\n\n"))
            data = {k: json.loads(v) for k, v in chunks.items()}
            if stage in ("revise_entities", "add", "replace", "remove"):
                seen_diffs[stage] = data["差异"]
            if stage == "compare":
                return json.dumps(full_diff, ensure_ascii=False), 0, 0, 0
            return self.respond(user, system_prompt=system_prompt, **kwargs)

        out = self.root / "diff-filter"
        with patch.object(self.agent, "_make_llm_call", side_effect=respond_with_diff):
            info = run(self.agent, source=self.source, output=out, limit=1)
        self.assertTrue(info["complete"], info)
        saved = read_json(out / "documents/0.json")
        self.assertEqual(saved["audit"]["differences"], full_diff)
        expected_downstream = {"漏抽": full_diff["漏抽"], "错误配对": full_diff["错误配对"]}
        self.assertEqual(set(seen_diffs), {"revise_entities", "add", "replace", "remove"})
        for stage, payload in seen_diffs.items():
            self.assertEqual(payload, expected_downstream, stage)

        # Replay via --reuse-compare still validates full 4-key audit diff and filters downstream
        seen_diffs.clear()
        replay_out = self.root / "diff-filter-replay"
        with patch.object(self.agent, "_make_llm_call", side_effect=respond_with_diff):
            replay = run(
                self.agent,
                source=None,
                output=replay_out,
                stage="revise",
                baseline=out / "baseline.json",
                compare_manifest=out / "_run_manifest.json",
            )
        self.assertTrue(replay["complete"], replay)
        self.assertEqual(read_json(replay_out / "documents/0.json")["audit"]["differences"], full_diff)
        self.assertEqual(set(seen_diffs), {"revise_entities", "add", "replace", "remove"})
        for stage, payload in seen_diffs.items():
            self.assertEqual(payload, expected_downstream, stage)

    def test_strip_outer_book_marks_and_finalize_facts(self):
        # Outer single pair stripped; internal or multi-pair or quote marks preserved
        self.assertEqual(strip_outer_book_marks("《青石记》"), "青石记")
        self.assertEqual(strip_outer_book_marks("〈流云赋〉"), "流云赋")
        self.assertEqual(strip_outer_book_marks("登上《公告牌》百强榜第85位"), "登上《公告牌》百强榜第85位")
        self.assertEqual(strip_outer_book_marks("《甲》与《乙》"), "《甲》与《乙》")
        self.assertEqual(strip_outer_book_marks("“流云”纪念赛"), "“流云”纪念赛")
        self.assertEqual(strip_outer_book_marks("《》"), "《》")

        rows = [
            {"head": "《青石记》", "relation": "作者", "tail": "林砚"},
            {"head": "青石记", "relation": "作者", "tail": "林砚"},
            {"head": "《青石记》", "relation": "别名", "tail": "青石记"},
            {"head": "青石记", "relation": "成就", "tail": "登上《公告牌》百强榜第85位"},
            {"head": "《N. burbidgeae》", "relation": "别名", "tail": "豹斑种"},
        ]
        source = "林砚著《青石记》，学名《N.\u00a0burbidgeae》又称豹斑种。"
        self.assertEqual(
            finalize_facts(rows, source),
            [
                {"head": "青石记", "relation": "作者", "tail": "林砚"},
                {"head": "青石记", "relation": "成就", "tail": "登上《公告牌》百强榜第85位"},
                {"head": "N.\u00a0burbidgeae", "relation": "别名", "tail": "豹斑种"},
            ],
        )

        # End-to-end revise() keeps baseline unmutated and cleans outer book marks + self-alias in final
        work_text = "林砚执导了电影《青石记》，别名青石记，曾登上《风雅榜》前十。"
        work_baseline = [
            {"head": "《青石记》", "relation": "导演", "tail": "林砚"},
            {"head": "《青石记》", "relation": "别名", "tail": "青石记"},
            {"head": "《青石记》", "relation": "成就", "tail": "登上《风雅榜》前十"},
        ]
        baseline_file = self.root / "work_baseline.json"
        save_package(baseline_file, {
            "format": "instructie_baseline_v1",
            "schema": read_json(DATA / "schema.json"),
            "integration_threshold": 0,
            "documents": [{
                "doc_id": "work-1",
                "cate": "作品",
                "text": work_text,
                "candidates": ["《青石记》", "林砚"],
                "initial": work_baseline,
                "baseline": work_baseline,
                "initial_rejections": [],
            }],
        })

        def noop_revise(user, *, system_prompt, **kwargs):
            stage = next(s for s, (inst, _) in TASKS.items() if system_prompt.endswith(inst))
            if stage == "reconstruct":
                return json.dumps({"text": "《青石记》的导演是林砚。"}, ensure_ascii=False), 0, 0, 0
            if stage == "compare":
                return json.dumps({k: [] for k in DIFFERENCES}, ensure_ascii=False), 0, 0, 0
            if stage == "revise_entities":
                return json.dumps(["青石记", "林砚"], ensure_ascii=False), 0, 0, 0
            return json.dumps({stage: []}, ensure_ascii=False), 0, 0, 0

        out = self.root / "work-revise"
        with patch.object(self.agent, "_make_llm_call", side_effect=noop_revise):
            info = run(self.agent, source=None, baseline=baseline_file, output=out, stage="revise")
        self.assertTrue(info["complete"], info)
        doc = read_json(out / "documents/0.json")
        self.assertEqual(doc["stages"]["baseline"][0]["head"], "《青石记》")
        self.assertEqual(
            doc["stages"]["final"],
            [
                {"head": "青石记", "relation": "导演", "tail": "林砚"},
                {"head": "青石记", "relation": "成就", "tail": "登上《风雅榜》前十"},
            ],
        )

    def test_revise_supports_replace_n_to_1_merge_and_passes_history_to_remove(self):
        bio_text = "翠羽溪雀为北辰国松石岛特有种。"
        bio_baseline = [
            {"head": "翠羽溪雀", "relation": "分布", "tail": "北辰国"},
            {"head": "翠羽溪雀", "relation": "分布", "tail": "松石岛"},
        ]
        baseline_file = self.root / "bio_merge_baseline.json"
        save_package(baseline_file, {
            "format": "instructie_baseline_v1",
            "schema": read_json(DATA / "schema.json"),
            "integration_threshold": 0,
            "documents": [{
                "doc_id": "bio-merge-1",
                "cate": "生物",
                "text": bio_text,
                "candidates": ["翠羽溪雀", "北辰国", "松石岛"],
                "initial": bio_baseline,
                "baseline": bio_baseline,
                "initial_rejections": [],
            }],
        })
        seen_remove_user = []

        def merge_revise(user, *, system_prompt, **kwargs):
            stage = next(s for s, (inst, _) in TASKS.items() if system_prompt.endswith(inst))
            if stage == "reconstruct":
                return json.dumps({"text": "翠羽溪雀分布于北辰国和松石岛。"}, ensure_ascii=False), 0, 0, 0
            if stage == "compare":
                return json.dumps({
                    "漏抽": [],
                    "错误配对": [
                        {"baseline_index": 0, "triple": bio_baseline[0], "issue": "连续地名被拆碎",
                         "evidence": "北辰国松石岛", "suggestion": "与第1条合并为北辰国松石岛"},
                        {"baseline_index": 1, "triple": bio_baseline[1], "issue": "连续地名被拆碎",
                         "evidence": "北辰国松石岛", "suggestion": "与第0条合并为北辰国松石岛"},
                    ],
                    "重建错误": [],
                    "范围外": [],
                }, ensure_ascii=False), 0, 0, 0
            if stage == "revise_entities":
                return json.dumps(["翠羽溪雀", "北辰国松石岛"], ensure_ascii=False), 0, 0, 0
            if stage == "add":
                return json.dumps({"add": []}, ensure_ascii=False), 0, 0, 0
            if stage == "replace":
                return json.dumps({"replace": [{
                    "indices": [0, 1],
                    "before_triples": bio_baseline,
                    "new_triples": [{"head": "翠羽溪雀", "relation": "分布", "tail": "北辰国松石岛"}],
                    "reason": "原文为完整连续地名，一步合并两条拆碎分布",
                }]}, ensure_ascii=False), 0, 0, 0
            if stage == "remove":
                seen_remove_user.append(user)
                return json.dumps({"remove": []}, ensure_ascii=False), 0, 0, 0
            raise AssertionError(stage)

        out = self.root / "bio-merge-revise"
        with patch.object(self.agent, "_make_llm_call", side_effect=merge_revise):
            info = run(self.agent, source=None, baseline=baseline_file, output=out, stage="revise")
        self.assertTrue(info["complete"], info)
        doc = read_json(out / "documents/0.json")
        expected = [{"head": "翠羽溪雀", "relation": "分布", "tail": "北辰国松石岛"}]
        self.assertEqual(doc["stages"]["after_replace"], expected)
        self.assertEqual(doc["stages"]["final"], expected)
        self.assertEqual(doc["audit"]["replace"]["status"], "applied")
        self.assertEqual(len(seen_remove_user), 1)
        self.assertIn("before_triples", seen_remove_user[0])
        self.assertIn("北辰国松石岛", seen_remove_user[0])

    def test_should_continue_feedback_boundary_rules(self):
        base = {"precision": 0.70, "f1": 0.70}
        self.assertTrue(should_continue_feedback(base, {"precision": 0.715, "f1": 0.7001}))
        self.assertTrue(should_continue_feedback(base, {"precision": 0.7001, "f1": 0.715}))
        # Exact +1.00pp boundary or other metric <= 0 must stop
        self.assertFalse(should_continue_feedback(base, {"precision": 0.71, "f1": 0.705}))
        self.assertFalse(should_continue_feedback(base, {"precision": 0.705, "f1": 0.71}))
        self.assertFalse(should_continue_feedback(base, {"precision": 0.73, "f1": 0.70}))
        self.assertFalse(should_continue_feedback(base, {"precision": 0.73, "f1": 0.695}))
        self.assertFalse(should_continue_feedback(base, {"precision": 0.699, "f1": 0.75}))
        self.assertFalse(should_continue_feedback(base, {"precision": 0.709, "f1": 0.709}))
        self.assertTrue(should_continue_feedback(base, {"precision": 0.725, "f1": 0.701}, min_gain=0.02))
        self.assertFalse(should_continue_feedback(base, {"precision": 0.715, "f1": 0.701}, min_gain=0.02))

    def test_multi_round_score_gated_handoff_and_early_stop(self):
        third = {"head": "甲站", "relation": "途经", "tail": "丙街"}
        extra2 = {"head": "丙街", "relation": "位于", "tail": "乙区"}
        baseline_file = self.root / "mr_base.json"
        save_package(baseline_file, {
            "format": "instructie_baseline_v1",
            "schema": read_json(DATA / "schema.json"),
            "integration_threshold": 0,
            "documents": [{
                "doc_id": "a",
                "cate": "运输",
                "text": "甲站位于乙区，途经丙街，周一开通。",
                "candidates": ["甲站", "乙区"],
                "initial": [FACT, EXTRA, extra2],
                "baseline": [FACT, EXTRA, extra2],
                "initial_rejections": [],
            }],
        })
        gold = self.root / "mr_gold.jsonl"
        gold.write_text(json.dumps({"doc_id": "a", "triples": [FACT, OPENED, third]}, ensure_ascii=False), encoding="utf-8")

        round_calls = []

        def multi_respond(user, *, system_prompt, **kwargs):
            stage = next(s for s, (inst, _) in TASKS.items() if system_prompt.endswith(inst))
            chunks = dict(part.split("\n", 1) for part in user.split("\n\n"))
            data = {k: json.loads(v) for k, v in chunks.items()}
            round_calls.append((stage, data))
            if stage == "reconstruct":
                return json.dumps({"text": f"重建({len(data['三元组'])}条)"}, ensure_ascii=False), 0, 0, 0
            if stage == "compare":
                return json.dumps({k: [] for k in DIFFERENCES}, ensure_ascii=False), 0, 0, 0
            if stage == "revise_entities":
                base_triples = data["三元组"]
                if EXTRA in base_triples:
                    return json.dumps(["甲站", "乙区", "周一"], ensure_ascii=False), 0, 0, 0
                return json.dumps(["甲站", "乙区", "周一", "丙街"], ensure_ascii=False), 0, 0, 0
            if stage == "add":
                cur = [ {k: t[k] for k in ("head", "relation", "tail")} for t in data["当前编号三元组"] ]
                self.assertEqual(data["已执行修改记录"], [])
                if OPENED not in cur:
                    return json.dumps({"add": [dict(OPENED, reason="第1轮补开通时间")]}, ensure_ascii=False), 0, 0, 0
                if third not in cur:
                    return json.dumps({"add": [dict(third, reason="第2轮补途经")]}, ensure_ascii=False), 0, 0, 0
                return json.dumps({"add": []}, ensure_ascii=False), 0, 0, 0
            if stage == "replace":
                return json.dumps({"replace": []}, ensure_ascii=False), 0, 0, 0
            if stage == "remove":
                cur = data["当前编号三元组"]
                for row in cur:
                    triple = {k: row[k] for k in ("head", "relation", "tail")}
                    if triple == EXTRA:
                        return json.dumps({"remove": [{"index": row["index"], "before": EXTRA, "keep_index": None, "reason": "第1轮删错1"}]}, ensure_ascii=False), 0, 0, 0
                    if triple == extra2:
                        return json.dumps({"remove": [{"index": row["index"], "before": extra2, "keep_index": None, "reason": "第2轮删错2"}]}, ensure_ascii=False), 0, 0, 0
                return json.dumps({"remove": []}, ensure_ascii=False), 0, 0, 0
            raise AssertionError(stage)

        out = self.root / "mr_out"
        with patch.object(self.agent, "_make_llm_call", side_effect=multi_respond):
            summary = run(
                self.agent, source=None, output=out, stage="revise", baseline=baseline_file,
                max_rounds=5, gold_path=gold, min_gain=0.01,
            )
        self.assertTrue(summary["complete"], summary)
        self.assertEqual(summary["completed_rounds"], 3)
        self.assertEqual(summary["stopped_reason"], "gain_below_threshold")
        self.assertEqual(summary["best_round"], 2)
        self.assertFalse((out / "round_4").exists())
        self.assertEqual([r["decision_reason"] for r in summary["rounds"]], ["gain_met", "gain_met", "gain_below_threshold"])

        # Independent snapshots verified across rounds 1, 2, 3
        r1_doc = read_json(out / "round_1/documents/0.json")
        r2_doc = read_json(out / "round_2/documents/0.json")
        r3_doc = read_json(out / "round_3/documents/0.json")
        self.assertEqual(r1_doc["stages"]["final"], [FACT, extra2, OPENED])
        self.assertEqual(r2_doc["stages"]["baseline"], r1_doc["stages"]["final"])
        self.assertEqual(r2_doc["stages"]["final"], [FACT, OPENED, third])
        self.assertEqual(r3_doc["stages"]["baseline"], r2_doc["stages"]["final"])
        self.assertEqual(r3_doc["stages"]["final"], [FACT, OPENED, third])
        self.assertTrue((out / "round_1/scores.json").exists())
        self.assertTrue((out / "round_2/scores.json").exists())
        self.assertTrue((out / "round_3/scores.json").exists())

        # Verify Round 2 received Round 1's reviewed_entities as input candidates
        revise_entity_calls = [data for stage, data in round_calls if stage == "revise_entities"]
        self.assertEqual(len(revise_entity_calls), 3)
        self.assertEqual(revise_entity_calls[0]["候选"], ["甲站", "乙区"])
        self.assertEqual(revise_entity_calls[1]["候选"], ["甲站", "乙区", "周一"])
        self.assertEqual(revise_entity_calls[2]["候选"], ["甲站", "乙区", "周一", "丙街"])

    def test_multi_round_stops_on_regression_and_preserves_best_round(self):
        baseline_file = self.root / "reg_base.json"
        save_package(baseline_file, {
            "format": "instructie_baseline_v1",
            "schema": read_json(DATA / "schema.json"),
            "integration_threshold": 0,
            "documents": [{
                "doc_id": "a",
                "cate": "运输",
                "text": TEXT,
                "candidates": ["甲站", "乙区", "周一"],
                "initial": [FACT, EXTRA],
                "baseline": [FACT, EXTRA],
                "initial_rejections": [],
            }],
        })
        gold = self.root / "reg_gold.jsonl"
        gold.write_text(json.dumps({"doc_id": "a", "triples": [FACT, OPENED]}, ensure_ascii=False), encoding="utf-8")

        def regress_on_r2(user, *, system_prompt, **kwargs):
            stage = next(s for s, (inst, _) in TASKS.items() if system_prompt.endswith(inst))
            chunks = dict(part.split("\n", 1) for part in user.split("\n\n"))
            data = {k: json.loads(v) for k, v in chunks.items()}
            if stage == "reconstruct":
                return json.dumps({"text": "重建。"}, ensure_ascii=False), 0, 0, 0
            if stage == "compare":
                return json.dumps({k: [] for k in DIFFERENCES}, ensure_ascii=False), 0, 0, 0
            if stage == "revise_entities":
                return json.dumps(["甲站", "乙区", "周一"], ensure_ascii=False), 0, 0, 0
            if stage == "add":
                cur = [{k: t[k] for k in ("head", "relation", "tail")} for t in data["当前编号三元组"]]
                if OPENED not in cur:
                    return json.dumps({"add": [dict(OPENED, reason="第1轮补对")]}, ensure_ascii=False), 0, 0, 0
                return json.dumps({"add": [dict(EXTRA, reason="第2轮误补")]}, ensure_ascii=False), 0, 0, 0
            if stage == "remove":
                for row in data["当前编号三元组"]:
                    triple = {k: row[k] for k in ("head", "relation", "tail")}
                    if triple == EXTRA and len(data["当前编号三元组"]) == 3 and OPENED in [
                        {k: r[k] for k in ("head", "relation", "tail")} for r in data["当前编号三元组"]
                    ]:
                        # Only remove EXTRA during Round 1 (when EXTRA was already in baseline, i.e., index 1)
                        if row["index"] == 1:
                            return json.dumps({"remove": [{"index": 1, "before": EXTRA, "keep_index": None, "reason": "第1轮删错"}]}, ensure_ascii=False), 0, 0, 0
                return json.dumps({"remove": []}, ensure_ascii=False), 0, 0, 0
            return json.dumps({stage: []}, ensure_ascii=False), 0, 0, 0

        out = self.root / "reg_out"
        with patch.object(self.agent, "_make_llm_call", side_effect=regress_on_r2):
            summary = run(
                self.agent, source=None, output=out, stage="revise", baseline=baseline_file,
                max_rounds=4, gold_path=gold, min_gain=0.01,
            )
        self.assertTrue(summary["complete"])
        self.assertEqual(summary["completed_rounds"], 2)
        self.assertEqual(summary["stopped_reason"], "gain_below_threshold")
        self.assertEqual(summary["best_round"], 1)
        self.assertFalse((out / "round_3").exists())
        self.assertEqual(read_json(out / "round_1/documents/0.json")["stages"]["final"], [FACT, OPENED])

    def test_multi_round_fixed_without_gold_resume_and_cli_validation(self):
        # First create frozen baseline via single-round baseline stage
        base_dir = self.root / "base_only"
        with patch.object(self.agent, "_make_llm_call", self.respond):
            run(self.agent, source=self.source, output=base_dir, stage="baseline")
        package = base_dir / "baseline.json"

        # Fail doc "b" during Round 2 (doc "a" completes both rounds, doc "b" completes Round 1)
        seen_r2_fails = {"failed": False}
        round_doc_calls = []

        def fail_r2_doc_b(user, *, system_prompt, **kwargs):
            stage = next(s for s, (inst, _) in TASKS.items() if system_prompt.endswith(inst))
            round_doc_calls.append((self.agent.doc_id, stage))
            if (
                not seen_r2_fails["failed"]
                and self.agent.doc_id == "b"
                and stage == "compare"
                and sum(1 for d, s in round_doc_calls if d == "b" and s == "compare") == 2
            ):
                seen_r2_fails["failed"] = True
                raise RuntimeError("transient r2 failure")
            if stage in ("add", "replace", "remove"):
                return json.dumps({stage: []}, ensure_ascii=False), 0, 0, 0
            return self.respond(user, system_prompt=system_prompt, **kwargs)

        out = self.root / "mr_resume"
        with patch.object(self.agent, "_make_llm_call", side_effect=fail_r2_doc_b):
            first = run(self.agent, source=None, output=out, stage="revise", baseline=package, max_rounds=2)
        self.assertFalse(first["complete"])
        self.assertEqual(first["stopped_reason"], "round_incomplete")
        self.assertEqual(first["completed_rounds"], 1)

        # Resume must skip all of Round 1 and doc "a" in Round 2, running only doc "b" in Round 2
        resumed_calls = []

        def resume_respond(user, *, system_prompt, **kwargs):
            stage = next(s for s, (inst, _) in TASKS.items() if system_prompt.endswith(inst))
            resumed_calls.append((self.agent.doc_id, stage))
            if stage in ("add", "replace", "remove"):
                return json.dumps({stage: []}, ensure_ascii=False), 0, 0, 0
            return self.respond(user, system_prompt=system_prompt, **kwargs)

        with patch.object(self.agent, "_make_llm_call", side_effect=resume_respond):
            second = run(self.agent, source=None, output=out, stage="revise", baseline=package, max_rounds=2, resume=True)
        self.assertTrue(second["complete"], second)
        self.assertEqual(second["completed_rounds"], 2)
        self.assertEqual(second["stopped_reason"], "reached_max_rounds")
        self.assertIsNone(second["best_round"])
        self.assertFalse((out / "round_1/scores.json").exists())
        self.assertTrue(resumed_calls)
        self.assertTrue(all(doc_id == "b" for doc_id, _ in resumed_calls))

        # Re-resuming a completed multi-round run makes 0 LLM calls
        with patch.object(self.agent, "_make_llm_call", side_effect=AssertionError("already complete")) as model:
            third = run(self.agent, source=None, output=out, stage="revise", baseline=package, max_rounds=2, resume=True)
            self.assertTrue(third["complete"])
            model.assert_not_called()

        # CLI smoke test + argument validation
        cli_out = self.root / "mr_cli"
        with patch.object(InstructIEAgent, "_make_llm_call", side_effect=resume_respond), patch("sys.argv", [
            "main.py", "--task", "instructie", "--stage", "revise", "--baseline", str(package),
            "--max-rounds", "2", "--api-key", "offline", "--model", "offline", "--output-dir", str(cli_out),
        ]):
            self.assertEqual(main.main(), 0)
        self.assertTrue(read_json(cli_out / "_rounds_summary.json")["complete"])

        for bad_argv in [
            ["main.py", "--task", "instructie", "--stage", "baseline", "--max-rounds", "2", "--api-key", "x", "--model", "m"],
            ["main.py", "--task", "instructie", "--stage", "revise", "--baseline", str(package), "--gold", "g.jsonl", "--api-key", "x", "--model", "m"],
            ["main.py", "--task", "open", "--max-rounds", "2", "--api-key", "x", "--model", "m"],
        ]:
            with self.subTest(bad_argv=bad_argv), patch("sys.argv", bad_argv), self.assertRaises(SystemExit) as cm:
                main.main()
            self.assertEqual(cm.exception.code, 2)

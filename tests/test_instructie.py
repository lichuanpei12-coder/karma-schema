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
from karma.agents.instructie.agent import InstructIEAgent, TASKS
from karma.core.instructie import DATA, DIFFERENCES, documents_from, read_json, rules_for, run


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

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tools.workflow import closed_loop as m


class TableReadbackTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.task = self.root / 'task.json'
        self.done = self.root / 'done.json'
        self.policy = self.root / 'policy.json'
        self.write(self.task, {'record_id': 'rec-test', 'delivery_mode': 'formal'})
        self.write(self.done, {'drafts': ['fixture'], 'nas_parent_folder': r'\\server\share\draft'})
        self.write(self.policy, {'policy_id': 'fixture', 'table_write': {'initial_success_status': 'custom-first',
                                               'revision_status': 'custom-revised'}})
        for p in (patch.dict(os.environ, {'LARK_BASE_TOKEN': 'secret-token', 'LARK_TABLE_ID': 'tbl-test',
                                          'LARK_ACTOR': 'user'}),
                  patch.object(m, 'audit', return_value={'eligible': True}),
                  patch.object(m, 'lark_cli_executable', return_value='fake-lark'),
                  patch('tools.native_drafts.bgm_title', return_value='Track'),
                  patch.object(m.time, 'sleep')):
            self.enterContext(p)

    @staticmethod
    def write(path, obj):
        path.write_text(json.dumps(obj), encoding='utf-8')

    @staticmethod
    def response(value, rc=0):
        return subprocess.CompletedProcess([], rc, json.dumps(value), '')

    def cells(self, **changes):
        fields = {'草稿文件': r'\\server\share\draft', '任务状态': ['已完成'],
                  '成片状态': ['custom-first'], 'BGM名称': 'Track'}
        fields.update(changes)
        return {'ok': True, 'data': {'record_id_list': ['rec-test'], 'fields': list(fields),
                                    'data': [list(fields.values())], 'has_more': False}}

    def run_update(self, outputs):
        with patch.object(m.subprocess, 'run', side_effect=outputs) as run:
            result = m.table_update(self.task, self.done, self.policy)
        return result, run

    def test_failure_with_bom_saves_local_receipt_without_token(self):
        self.task.write_text(json.dumps({"record_id": "rec-fail", "task_id": "task-fail",
                                         "issue": "视觉匹配失败", "delivery_mode": "formal"}), encoding="utf-8-sig")
        self.done.write_text(json.dumps({"status": "ERROR", "failures": [
            {"phase": "visual", "message": "SHOT_MATCH_BLOCKED"}]}), encoding="utf-8-sig")
        with patch.dict(os.environ, {}, clear=True), patch.object(m.subprocess, "run") as run:
            result = m.failure_update(self.task, self.done, self.policy)
        run.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "LARK_BASE_TOKEN_MISSING")
        self.assertEqual((result["record_id"], result["task_id"]), ("rec-fail", "task-fail"))
        receipt = json.loads((self.root / "failure_notification_receipt.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["patch"]["任务状态"], ["生成失败"])
        self.assertIn("[自动化失败回执]", receipt["patch"]["问题反馈"])
        self.assertNotIn("草稿文件", receipt["patch"])

    def test_formal_failure_only_updates_status_and_feedback(self):
        self.write(self.done, {"status": "PARTIAL", "error": "timeout"})
        with patch.object(m.subprocess, "run", return_value=self.response({"ok": True})) as run:
            result = m.failure_update(self.task, self.done, self.policy)
        self.assertTrue(result["ok"])
        sent = json.loads(run.call_args.args[0][-1])["update_records"]["rec-test"]
        self.assertEqual(sent["任务状态"], ["生成失败"])
        self.assertEqual(set(sent), {"任务状态", "问题反馈"})

    def test_preview_failure_never_writes_business_table(self):
        self.write(self.done, {"status": "ERROR"})
        for mode in ("preview", None, "invalid"):
            with self.subTest(mode=mode), patch.object(m.subprocess, "run") as run:
                task = {"record_id": "preview"}
                if mode is not None:
                    task["delivery_mode"] = mode
                self.write(self.task, task)
                result = m.failure_update(self.task, self.done, self.policy)
                self.assertEqual(result["reason"], "PREVIEW_OR_INVALID_MODE_NO_WRITEBACK")
                run.assert_not_called()

    def test_full_success_verifies_all_requested_fields(self):
        result, run = self.run_update([self.response({'ok': True}), self.response(self.cells())])
        self.assertTrue(result['ok'])
        self.assertTrue(result['readback_verified'])
        self.assertEqual(run.call_count, 2)
        self.assertIn('+record-get', run.call_args.args[0])
        self.assertEqual(result['patch']['成片状态'], ['custom-first'])

    def test_ack_requires_matching_fields_on_readback(self):
        missing = self.cells()
        missing["data"]["fields"].pop()
        missing["data"]["data"][0].pop()
        for field, cells in (("BGM名称", missing), ("成片状态", self.cells(成片状态=["wrong"]))):
            with self.subTest(field=field):
                result, _ = self.run_update([self.response({"ok": True})] + [self.response(cells)] * 3)
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "TABLE_READBACK_MISMATCH")
                self.assertEqual(result["mismatched_fields"], [field])
                self.assertTrue(result["write_acknowledged"])

    def test_catalog_only_writes_an_unchanged_order_with_no_competing_link(self):
        task = {"record_id": "rec-test", "delivery_mode": "formal", "script": "原文",
                "voice": "女声", "bgm": "", "title": "订单", "material_dir": r"\\server\share\source",
                "catalog_draft": {"draft": "candidate", "edl": "cut.json"}}
        self.write(self.task, task)
        before = {"脚本文案": "原文", "视频标题": "订单", "配音名称": "女声", "BGM名称": None,
                  "分镜素材": task["material_dir"], "草稿文件": None, "任务状态": ["待完成"]}
        for field, replacement in (("脚本文案", "已更换"), ("草稿文件", "other-draft"), ("BGM名称", "新曲")):
            with self.subTest(field=field):
                value = self.cells(**{**before, field: replacement})
                result, run = self.run_update([self.response(value)])
                self.assertEqual(result["status"], "TABLE_ORDER_CHANGED")
                self.assertIn(field, result["mismatched_fields"])
                self.assertEqual(run.call_count, 1)
                self.assertIn("+record-get", run.call_args.args[0])
        result, run = self.run_update([self.response(self.cells(**before)),
                                       self.response({"ok": True}), self.response(self.cells())])
        self.assertTrue(result["readback_verified"])
        self.assertIn("+record-batch-update", run.call_args_list[1].args[0])

    def test_catalog_live_order_read_failure_does_not_write(self):
        self.write(self.task, {"record_id": "rec-test", "delivery_mode": "formal",
                               "catalog_draft": {"draft": "candidate", "edl": "cut.json"}})
        result, run = self.run_update([self.response({}, rc=1)])
        self.assertEqual(result["status"], "TABLE_ORDER_READ_FAILED")
        self.assertTrue(result["retryable"])
        self.assertEqual(run.call_count, 1)

    def test_scoped_reconciliation_checks_the_whole_order_and_only_writes_delivery_fields(self):
        task = dict(record_id="rec-test", category="zhipin", script="修改后", title="测试",
                    voice="样例", catalog_draft={"edl": "edit.json"}, delivery_mode="formal")
        self.write(self.task, task)
        self.write(self.done, dict(run_id="run1", drafts=["fixture"], nas_parent_folder="share"))
        source = dict(视频标题="测试", 配音名称="样例", 脚本文案="原文", 分镜素材="素材",
                      BGM名称=None, 草稿文件=None, 任务状态=["待完成"], 成片状态=None, 备注="不动")
        original = self.response(self.cells(**source))
        error, run = self.run_update([original])
        self.assertEqual(error["status"], "TABLE_ORDER_CHANGED")
        self.assertEqual(run.call_count, 1)
        proof = dict(record_id="rec-test", target_identity=error["target_identity"],
                     task_identity=error["task_identity"], run_id="run1", original=source,
                     authorization="case-1", fields=["脚本文案"], destination="share")
        path = self.root / "approved.json"
        self.enterContext(patch.dict(os.environ, {"JY_CATALOG_TABLE_APPROVAL": str(path)}))
        for key in ("target_identity", "record_id", "task_identity", "run_id", "destination", "authorization"):
            self.write(path, {"orders": {"rec-test": {**proof, key: ""}}})
            result, run = self.run_update([])
            self.assertFalse(result["ok"])
            self.assertEqual(run.call_count, 0)
        self.write(path, {"orders": {"rec-test": proof}})
        drift = self.response(self.cells(**{**source, "备注": "变化"}))
        for responses in ([drift], [original, drift]):
            result, run = self.run_update(responses)
            self.assertEqual(result["status"], "TABLE_APPROVAL_STALE")
            self.assertTrue(all("+record-get" in args.args[0] for args in run.call_args_list))
        success = self.response(self.cells(草稿文件="share"))
        result, run = self.run_update([original, original, self.response({"ok": True}), success])
        self.assertTrue(result["readback_verified"])
        self.assertEqual(set(result["patch"]), {"草稿文件", "任务状态", "成片状态"})
        self.assertIn("+record-batch-update", run.call_args_list[2].args[0])
        retry, run = self.run_update([success])
        self.assertTrue(retry["ok"])
        self.assertEqual(run.call_count, 1)
        self.assertIn("+record-get", run.call_args.args[0])

    def test_plain_catalog_draft_writes_and_verifies_prepared_music(self):
        edl, bgm = self.root / "cut.json", self.root / "music.json"
        self.write(edl, {"provenance": {"bgm_receipt": str(bgm)}})
        self.write(bgm, {"selected": {"title": "已选配乐"}})
        self.write(self.task, {"record_id": "rec-test", "delivery_mode": "formal",
                               "catalog_draft": {"draft": "candidate", "edl": str(edl)}})
        before = self.cells(**{"草稿文件": None, "任务状态": ["待完成"], "BGM名称": None})
        with patch("tools.native_drafts.bgm_title", return_value=None):
            result, _ = self.run_update([self.response(before), self.response({"ok": True}),
                                         self.response(self.cells(**{"BGM名称": "已选配乐"}))])
        self.assertTrue(result["readback_verified"])
        self.assertEqual(result["patch"]["BGM名称"], "已选配乐")

    def test_unc_link_must_match_label_and_destination(self):
        for path, target in ((r"\\nas\样品\a b", "nas/%E6%A0%B7%E5%93%81/a%20b"),
                             (r"\\server\share\draft", r"\\server\share\draft")):
            with self.subTest(path=path):
                for dest, expected in ((target, True), ("wrong", False)):
                    cell = f"[{path}](http://{dest})"
                    self.assertEqual(m._table_cell_matches("草稿文件", cell, path), expected)

    def test_failed_readback_resumes_only_read_without_rewriting(self):
        result, _ = self.run_update([self.response({'ok': True})] +
                                   [subprocess.TimeoutExpired(['secret-token'], 20)] * 3)
        self.assertEqual(result['status'], 'TABLE_READBACK_FAILED')
        self.assertEqual(result['resume_stage'], 'qc')
        self.assertEqual(result['phase'], 'delivery')
        result, run = self.run_update([self.response(self.cells())])
        self.assertTrue(result['ok'])
        self.assertEqual(run.call_count, 1)
        self.assertIn('+record-get', run.call_args.args[0])
        self.assertNotIn('secret-token', (self.root / 'table_update_receipt.json').read_text())

    def test_ack_failure_notification_then_read_only_recovery(self):
        candidate = self.done.read_bytes()
        self.run_update([self.response({'ok': True})] +
                        [subprocess.TimeoutExpired(['redacted'], 20)] * 3)
        self.write(self.done, {'status': 'PARTIAL', 'failures': [
            {'phase': 'closed_loop', 'type': 'delivery_or_table_gate', 'message': str({
                'reason': 'TABLE_UPDATE_FAILED', 'output': (self.root / 'table_update_receipt.json').read_text()})}]})
        with patch.object(m.subprocess, 'run') as run:
            deferred = m.failure_update(self.task, self.done, self.policy)
        self.assertFalse(deferred['ok'])
        self.assertEqual(deferred['reason'], 'DELIVERY_READBACK_PENDING')
        run.assert_not_called()
        self.done.write_bytes(candidate)
        recovered, run = self.run_update([self.response(self.cells())])
        self.assertTrue(recovered['ok'])
        self.assertEqual(run.call_count, 1)
        self.assertIn('+record-get', run.call_args.args[0])

    def test_interrupted_checkpoint_then_failure_write_invalidates_ack(self):
        candidate = self.done.read_bytes()
        self.run_update([self.response({'ok': True})] + [self.response({'ok': False})] * 3)
        receipt_path = self.root / 'table_update_receipt.json'
        receipt = json.loads(receipt_path.read_text())
        receipt.pop('status')
        self.write(receipt_path, receipt)
        self.write(self.done, {'status': 'ERROR', 'error': 'outer timeout',
                              'failures': [{'phase': 'preflight', 'type': 'error'}]})
        def interrupted_write(*args, **kwargs):
            saved = json.loads(receipt_path.read_text())
            self.assertFalse(saved['write_acknowledged'])
            raise subprocess.TimeoutExpired(['redacted'], 60)
        with patch.object(m.subprocess, 'run', side_effect=interrupted_write):
            m.failure_update(self.task, self.done, self.policy)
        self.done.write_bytes(candidate)
        result, run = self.run_update([self.response({'ok': True}), self.response(self.cells())])
        self.assertTrue(result['ok'])
        self.assertEqual(run.call_count, 2)
        self.assertIn('+record-batch-update', run.call_args_list[0].args[0])

    def test_real_failure_and_stale_ack_still_notify(self):
        self.run_update([self.response({'ok': True})] + [self.response({'ok': False})] * 3)
        receipt_path = self.root / 'table_update_receipt.json'
        original = receipt_path.read_bytes()
        for kind in ('real_failure', 'task_identity', 'target_identity', 'record_id',
                     'EVAL_DELIVERY_GATE', 'DISTRIBUTION_READBACK_DRIFT', 'PACKAGE_INCOMPLETE',
                     'changed_receipt', 'malformed_detail', 'malformed_receipt', 'top_level_error'):
            with self.subTest(kind=kind):
                receipt = json.loads(original)
                if kind in ('task_identity', 'target_identity', 'record_id'):
                    receipt[kind] = 'stale'
                detail = {'reason': 'TABLE_UPDATE_FAILED', 'table_update_receipt': dict(receipt)}
                failures = [{'phase': 'closed_loop', 'type': 'delivery_or_table_gate',
                             'detail': detail, 'message': str({
                                 'reason': 'TABLE_UPDATE_FAILED', 'output': original.decode()})}]
                if kind == 'real_failure':
                    failures.append({'phase': 'qc', 'type': 'visual'})
                elif kind in ('EVAL_DELIVERY_GATE', 'DISTRIBUTION_READBACK_DRIFT', 'PACKAGE_INCOMPLETE'):
                    detail['reason'] = kind
                elif kind == 'changed_receipt':
                    receipt['readback_attempts'] += 1
                elif kind == 'malformed_detail':
                    failures[0]['detail'] = None
                elif kind == 'malformed_receipt':
                    detail['table_update_receipt'] = None
                self.write(receipt_path, receipt)
                self.write(self.done, {'status': 'PARTIAL', 'failures': failures,
                                      'error': 'outer failure' if kind == 'top_level_error' else ''})
                with patch.object(m.subprocess, 'run', return_value=self.response({'ok': True})) as run:
                    result = m.failure_update(self.task, self.done, self.policy)
                self.assertTrue(result['ok'])
                self.assertEqual(run.call_count, 1)
                sent = json.loads(run.call_args.args[0][-1])
                self.assertEqual(sent['update_records']['rec-test']['任务状态'], ['生成失败'])

    def test_readback_delayed_until_second_read(self):
        result, run = self.run_update([self.response({'ok': True}), self.response(self.cells(**{'任务状态': ['制作中']})),
                                      self.response(self.cells())])
        self.assertTrue(result['ok'])
        self.assertEqual(run.call_count, 3)

    def test_previous_ack_is_not_reused_for_changed_input_or_target(self):
        self.run_update([self.response({'ok': True}), self.response(self.cells())])
        receipt_path = self.root / 'table_update_receipt.json'
        original = receipt_path.read_bytes()
        for key in ('patch', 'record_id', 'target_identity', 'task_identity'):
            with self.subTest(key=key):
                receipt = json.loads(original)
                receipt[key] = 'different'
                self.write(receipt_path, receipt)
                result, run = self.run_update([self.response({'ok': True}), self.response(self.cells())])
                self.assertTrue(result['ok'])
                self.assertIn('+record-batch-update', run.call_args_list[0].args[0])
        receipt_path.write_bytes(original)
        self.write(self.task, {'record_id': 'rec-test', 'script': 'changed input'})
        result, run = self.run_update([self.response({'ok': True}), self.response(self.cells())])
        self.assertTrue(result['ok'])
        self.assertEqual(run.call_count, 2)

    def test_wrong_record_and_duplicate_fields_rejected(self):
        for mutate in ('record', 'fields'):
            with self.subTest(mutate=mutate):
                cells = self.cells()
                if mutate == 'record':
                    cells['data']['record_id_list'] = ['other']
                else:
                    cells['data']['fields'][-1] = '任务状态'
                self.assertEqual(m._table_readback_cells(cells, 'rec-test'), {})

    def test_revision_and_packaged_default(self):
        self.write(self.task, {'record_id': 'rec-test', 'rev': True})
        result, _ = self.run_update([self.response({'ok': True}),
                                    self.response(self.cells(**{'成片状态': ['custom-revised']}))])
        self.assertTrue(result['ok'])
        defaults = json.loads(m.DEFAULT_POLICY.read_text(encoding='utf-8-sig'))
        self.assertEqual(defaults['table_write']['initial_success_status'], '一次成片')

    def test_failed_write_never_reads_or_persists_provider_echo(self):
        result, run = self.run_update([self.response({'ok': False, 'message': 'secret-token'}, 1)])
        self.assertFalse(result['ok'])
        self.assertEqual(run.call_count, 1)
        self.assertNotIn('secret-token', (self.root / 'table_update_receipt.json').read_text())


    def test_local_metadata_requires_explicit_original_and_same_music(self):
        from tools.acceptance import evaluation as pe
        source, music, receipt, edl, snapshot, profile = [self.root / key for key in
            ("source", "music", "receipt", "edl", "snapshot", "profile")]
        source.write_bytes(b"src")
        music.write_bytes(b"bound")
        task = dict(category="weipin", row=6, title="original-任务6", record_id="r", task_id="r",
                    catalog_draft={"edl":str(edl)}, bgm=str(source))
        cells = {"视频标题":"original", "BGM名称":None}
        self.write(receipt, dict(status="BGM_PREPARED", task_id="r", path=str(music),
                                selected=dict(path=str(source), selection_mode="explicit_path")))
        self.write(edl, dict(music=dict(file=str(music)), provenance=dict(bgm_receipt=str(receipt))))
        self.write(snapshot, dict(ok=True, data=dict(fields=list(cells), record_id_list=["r"],
                                                   data=[list(cells.values())])))
        proof = dict(metadata=pe.digest({k:v for k,v in task.items() if k!="catalog_draft"}),
                     receipt=pe.file_hash(receipt), music=pe.file_hash(music))
        self.write(profile, dict(snapshot=str(snapshot), sha256=pe.file_hash(snapshot), orders={"r":proof}))
        def conflicts(**delta):
            return m._catalog_order_conflict(dict(cells, **delta), task, "new")
        self.assertEqual(conflicts(), ["视频标题","BGM名称"])
        with patch.dict(os.environ, {"JY_CATALOG_ORDER_EVIDENCE":str(profile)}):
            self.assertEqual(conflicts(), [])
            for field in ("视频标题", "BGM名称", "草稿文件"):
                self.assertEqual(conflicts(**{field:"changed"}), [field])
            music.write_bytes(b"changed")
            self.assertEqual(conflicts(), ["BGM名称"])
            snapshot.write_text("{}", encoding="utf8")
            self.assertEqual(conflicts(), ["视频标题","BGM名称"])


if __name__ == '__main__':
    unittest.main()

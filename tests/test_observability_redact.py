import json
import unittest

from core.observability.redact import clean_message, redact, snapshot, summarize_fields, type_shape


class RedactLayersTest(unittest.TestCase):
    def test_global_redact_masks_secrets_emails_mobiles_and_query_params_without_breaking_ids_or_paths(self):
        line = (
            "POST studyservice-api.zhihuishu.com/gateway/t/v1/learning/saveDatabaseIntervalTimeV2 "
            "course=shared-1000011214 lessonId=12345678 Bearer abc.def.ghi "
            "email=u@example.com phone=13800138000 ?ticket=ST-999&courseId=42"
        )
        out = redact(line)
        self.assertIn("saveDatabaseIntervalTimeV2", out)
        self.assertIn("shared-1000011214", out)
        self.assertIn("lessonId=12345678", out)
        self.assertIn("courseId=42", out)
        self.assertNotIn("abc.def.ghi", out)
        self.assertNotIn("u@example.com", out)
        self.assertNotIn("13800138000", out)
        self.assertNotIn("ST-999", out)

    def test_clean_message_and_type_shape_match_strict_upstream_policy(self):
        self.assertEqual(clean_message("请完成安全验证 13800138000"), "请完成安全验证 ***")
        shape = type_shape({"code": -12, "message": "ok", "data": {"token": "secret-val"}, "success": False})
        self.assertEqual(shape, "code(int), message(str), data(dict: token(str)), success(bool)")
        self.assertNotIn("secret-val", shape)

    def test_snapshot_captures_nested_distinct_samples_and_empty_lists(self):
        raw = {
            "id": 999,
            "eid": "d0D6cRJGwAnp95Hel4+MoA==",
            "name": "<p>阅读材料：<b>现代国防</b></p>",
            "questionType": {"id": 9, "name": "阅读理解（选择）/完型填空"},
            "questionDatas": [],
            "listenData": None,
            "questionChildrens": [
                {"id": 1001, "eid": "c1-encrypted-token-value", "questionType": {"id": 1, "name": "单选题"},
                 "questionOptions": [{"id": 1, "content": "甲"}, {"id": 2, "content": "乙"}]},
                {"id": 1002, "eid": "c2-encrypted-token-value", "questionType": {"id": 1, "name": "单选题"},
                 "questionOptions": [{"id": 3, "content": "丙"}]},
                {"id": 1003, "eid": "c3-encrypted-token-value", "questionType": {"id": 2, "name": "多选题"},
                 "questionOptions": [{"id": 4, "content": "丁"}]},
            ],
            "cookie": "secret-cookie",
            "studentNo": "2026000123",
        }
        snap = snapshot(raw)
        self.assertEqual(snap["eid"], "str(len=24)")
        self.assertEqual(snap["name"], "阅读材料：现代国防")
        self.assertEqual(snap["questionDatas"], [])
        self.assertIsNone(snap["listenData"])
        self.assertEqual(snap["cookie"], "[hidden]")
        self.assertEqual(snap["studentNo"], "[hidden]")
        children = snap["questionChildrens"]
        self.assertEqual(children["_list"], 3)
        sample_types = [item["questionType"]["id"] for item in children["sample"]]
        self.assertEqual(sample_types, [1, 2])
        self.assertNotIn("d0D6cRJGwAnp95Hel4+MoA==", json.dumps(snap, ensure_ascii=False))

    def test_snapshot_handles_nested_json_string_circular_ref_and_1200_char_cap(self):
        huge = {"id": 1, "dataJson": '[{"SortOrder": 0, "Content": "<p>选项A</p>"}]'}
        for i in range(60):
            huge["field_%d" % i] = "值" * 80
        huge["self_ref"] = huge  # circular reference
        snap = snapshot(huge)
        encoded = json.dumps(snap, ensure_ascii=False, sort_keys=True)
        self.assertLessEqual(len(encoded), 1200)
        self.assertEqual(snap["dataJson"]["_list"], 1)

    def test_snapshot_handles_malformed_datajson_and_masks_non_whitelisted_long_numbers(self):
        raw = {"id": 1000011214, "extraNum": 13800138000, "dataJson": "{not-json"}
        snap = snapshot(raw)
        self.assertEqual(snap["id"], 1000011214)
        self.assertEqual(snap["extraNum"], "[num]")
        self.assertEqual(snap["dataJson"], "{not-json")

    def test_redact_masks_additional_sensitive_query_params_and_credentials(self):
        line = (
            "https://example.test/api?token=tok123&pwd=my_pwd&secretStr=abc%2Bdef"
            "&access_token=at999&password=pw1&courseId=101"
        )
        out = redact(line)
        self.assertIn("courseId=101", out)
        for secret in ("tok123", "my_pwd", "abc%2Bdef", "at999", "pw1"):
            self.assertNotIn(secret, out)

    def test_summarize_fields_and_type_shape_edge_cases(self):
        self.assertEqual(type_shape({}), "（空）")
        self.assertEqual(type_shape(["a", "b"]), "list")
        summary = summarize_fields(
            {"id": "q1", "phone": "13800138000", "token": "secret", "extra": "u@example.com"},
            keys=("id", "phone", "token"),
        )
        self.assertIn("id=q1", summary)
        self.assertNotIn("13800138000", summary)
        self.assertNotIn("secret", summary)
        self.assertIn("extra_keys=[extra]", summary)

    def test_snapshot_truncation_and_long_token_masking(self):
        raw = {
            "id": 42,
            "opaque": "ABCDEFGHIJKLMNOPQRSTUVWXYZ012345",
            "title": "<p>题干：&nbsp;第一题</p>",
            "nested": {"a": {"b": {"c": {"deep": 1}}}},
        }
        snap = snapshot(raw, max_depth=3)
        self.assertEqual(snap["id"], 42)
        self.assertEqual(snap["opaque"], "[token]")
        self.assertIn("题干：", snap["title"])
        self.assertEqual(snap["nested"]["a"]["b"]["c"], "{keys:1}")
        self.assertEqual(snapshot(raw, max_depth=2)["nested"]["a"]["b"], "{keys:1}")

    def test_signed_cdn_and_oss_urls_redacted_in_redact_and_snapshot(self):
        cdn_line = (
            "GET https://cdn.example.com/a.mp3?OSSAccessKeyId=LTAI5tKey&Expires=1700000000"
            "&Signature=SigVal123&auth_key=Auth999&sign=Sign888"
            "&X-Amz-Signature=AmzSig&X-Oss-Signature=OssSig&courseId=42"
        )
        redacted = redact(cdn_line)
        self.assertIn("courseId=42", redacted)
        self.assertIn("https://cdn.example.com/a.mp3", redacted)
        for secret in ("LTAI5tKey", "1700000000", "SigVal123", "Auth999", "Sign888", "AmzSig", "OssSig"):
            self.assertNotIn(secret, redacted)

        raw = {
            "id": 7,
            "fileUrl": "https://cdn.example.com/v.mp4?sign=short-sig&customParam=secret-val",
            "listenData": {
                "url": "http://oss.example.com/a.mp3?OSSAccessKeyId=LTAI5tKey&Signature=xyz123",
                "plainUrl": "https://example.com/plain.mp3",
            },
            "title": "请看附件 https://cdn.example.com/doc.pdf?auth_key=1700-0-0-deadbeef 详情",
        }
        snap_default = snapshot(raw)
        self.assertEqual(snap_default["fileUrl"], "https://cdn.example.com/v.mp4?[redacted]")
        self.assertNotIn("short-sig", json.dumps(snap_default, ensure_ascii=False))
        snap = snapshot(raw, max_text=120)
        self.assertEqual(snap["fileUrl"], "https://cdn.example.com/v.mp4?[redacted]")
        self.assertEqual(snap["listenData"]["url"], "http://oss.example.com/a.mp3?[redacted]")
        self.assertEqual(snap["listenData"]["plainUrl"], "https://example.com/plain.mp3")
        self.assertEqual(snap["title"], "请看附件 https://cdn.example.com/doc.pdf?[redacted] 详情")
        dumped = json.dumps(snap, ensure_ascii=False)
        for secret in ("short-sig", "secret-val", "LTAI5tKey", "xyz123", "1700-0-0-deadbeef"):
            self.assertNotIn(secret, dumped)

    def test_snapshot_is_idempotent_across_list_wrappers_more_keys_eid_and_markers(self):
        raw = {
            "id": 999,
            "eid": "d0D6cRJGwAnp95Hel4+MoA==",
            "questionType": {"id": 9, "name": "阅读理解"},
            "questionChildrens": [
                {"id": 1001, "eid": "c1-encrypted-token-value", "questionType": {"id": 1, "name": "单选题"}},
                {"id": 1002, "eid": "c2-encrypted-token-value", "questionType": {"id": 1, "name": "单选题"}},
                {"id": 1003, "eid": "c3-encrypted-token-value", "questionType": {"id": 2, "name": "多选题"}},
            ],
        }
        for i in range(25):
            raw["extra_field_%02d" % i] = i

        snap = snapshot(raw)
        self.assertEqual(snap["eid"], "str(len=24)")
        self.assertEqual(snap["questionChildrens"]["_list"], 3)
        self.assertIsInstance(snap["questionChildrens"]["sample"], list)
        self.assertGreater(snap["_more_keys"], 0)
        self.assertEqual(snapshot(snap), snap)

        # Tighter max_keys merges newly trimmed keys with existing _more_keys
        tighter = snapshot(snap, max_keys=5)
        self.assertEqual(tighter["_more_keys"], snap["_more_keys"] + 15)
        self.assertEqual(snapshot(tighter, max_keys=5), tighter)

        # Truncated and error marker payloads stay preserved and idempotent
        oversized = {("very_long_key_" + ("k" * 60) + "_%d" % i): "val" for i in range(10)}
        truncated = snapshot(oversized, max_chars=120)
        self.assertIn("_truncated", truncated)
        self.assertEqual(snapshot(truncated, max_chars=120), truncated)
        self.assertEqual(snapshot(truncated), truncated)

        redacted_truncated = snapshot({"_truncated": "Authorization: Bearer secret-tok"})
        self.assertIn("_truncated", redacted_truncated)
        self.assertNotIn("secret-tok", redacted_truncated["_truncated"])

        self.assertEqual(snapshot({"_snapshot_error": True}), {"_snapshot_error": True})

        # Spoofed _truncated payloads still undergo URL query and high-entropy token redaction
        self.assertEqual(
            snapshot({"_truncated": "https://cdn.example.com/v.mp4?customParam=secret-val"}),
            {"_truncated": "https://cdn.example.com/v.mp4?[redacted]"},
        )
        self.assertEqual(
            snapshot({"_truncated": "d0D6cRJGwAnp95Hel4+MoA=="}),
            {"_truncated": "[token]"},
        )
        # Nested _truncated / _snapshot_error markers are not root markers and obey depth limits
        self.assertEqual(
            snapshot({"nested": {"_truncated": "https://cdn.example.com/v.mp4?customParam=secret-val"}}),
            {"nested": {}},
        )
        self.assertEqual(snapshot({"nested": {"_snapshot_error": True}}), {"nested": {}})
        # Tighter max_items caps already-snapshotted _list sample arrays
        capped = snapshot(snap, max_items=1)
        self.assertEqual(capped["questionChildrens"]["_list"], 3)
        self.assertEqual(len(capped["questionChildrens"]["sample"]), 1)


class RedactionReviewGapsTest(unittest.TestCase):
    def test_prefixed_mobiles_are_hidden_in_plain_text(self):
        for text in ("电话 +8613800138000", "电话 86 13800138000", "8613800138000", "+86-13800138000"):
            with self.subTest(text=text):
                self.assertNotIn("13800138000", redact(text))
        self.assertIn("shared-1000011214", redact("course shared-1000011214"))

    def test_student_numbers_accounts_and_digit_string_ids_never_reach_a_snapshot(self):
        raw = {"stuNo": "2021123456", "tel": "+8613800138000", "userId": "20211234567",
               "userAccount": "s2021123456", "realName": "张三", "id_card": "x",
               "courseId": "1000011214", "name": "第 1 题", "score": "100"}
        snap = snapshot(raw)
        text = json.dumps(snap, ensure_ascii=False)
        for secret in ("2021123456", "13800138000", "20211234567", "张三"):
            self.assertNotIn(secret, text)
        self.assertEqual(snap["courseId"], "1000011214")
        self.assertEqual(snap["userId"], "[num]")
        self.assertEqual(snap["score"], "100")
        self.assertEqual(snapshot(snap), snap)

    def test_summarize_fields_gives_only_the_shape_of_eid(self):
        raw = {"id": 102, "eid": "e2-secret-eid-value-1234", "name": "题"}
        for line in (summarize_fields(raw, keys=("id", "eid")), summarize_fields(raw)):
            self.assertIn("eid=str(len=24)", line)
            self.assertNotIn("secret", line)

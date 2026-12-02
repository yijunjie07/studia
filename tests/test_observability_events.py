import logging
import unittest
from unittest.mock import Mock, patch

import requests

from ai.client import AIClient, AIError
from core.ai_config import AIConfig
from core.api_client import BaseAPIClient
from core.observability.events import record_paper_summary, record_upstream_failure
from mooc.exam_api import ExamAPI, ExamError, ExamServiceError


class EventsTest(unittest.TestCase):
    def test_record_upstream_failure_formats_type_only_payload_scrubbed_msg_and_trailing_elapsed_ms(self):
        log = logging.getLogger("test.events.upstream")
        with self.assertLogs("test.events.upstream", "WARNING") as cap:
            record_upstream_failure(
                log,
                platform="智慧树",
                method="POST",
                url="https://studyservice-api.zhihuishu.com/gateway/t/v1/learning/save?secret=1",
                status=200,
                biz_code=-12,
                message="请完成安全验证 13800138000",
                payload={"code": -12, "data": {"token": "abc1234567890"}},
                elapsed_ms=235,
                captcha=True,
                captcha_type="未知",
            )
        line = cap.output[0]
        self.assertIn("智慧树接口失败：POST studyservice-api.zhihuishu.com/gateway/t/v1/learning/save", line)
        self.assertNotIn("secret=1", line)
        self.assertIn("业务码 -12 · 提示：请完成安全验证 *** · 验证类型：未知", line)
        self.assertIn("响应字段：code(int), data(dict: token(str))", line)
        self.assertNotIn("abc1234567890", line)
        self.assertTrue(line.endswith("耗时 235ms"))

    def test_record_upstream_failure_preserves_captcha_field_name_and_swallows_errors(self):
        log = logging.getLogger("test.events.captcha")
        with self.assertLogs("test.events.captcha", "WARNING") as cap:
            record_upstream_failure(
                log,
                platform="智慧树",
                method="POST",
                url="https://studyservice-api.zhihuishu.com/gateway/t/v1/learning/save",
                status=200,
                biz_code=-12,
                message="",
                payload={"code": -12, "data": {"captchaType": "slide"}},
                captcha=True,
                captcha_type="captchaType=slide",
            )
        self.assertIn("验证类型：captchaType=slide", cap.output[0])

        broken_log = Mock()
        broken_log.log.side_effect = RuntimeError("logging failed")
        record_upstream_failure(
            broken_log,
            platform="MOOC",
            method="GET",
            url="https://example.test/api",
            status=500,
            elapsed_ms=10,
        )

    def test_record_paper_summary_logs_compact_metrics(self):
        log = logging.getLogger("test.events.paper")
        with self.assertLogs("test.events.paper", "INFO") as cap:
            record_paper_summary(
                log, platform="智慧树", course="军事理论", paper="期末考试",
                status="submitted", total=68, reused=10, ai_ok=56, ai_retries=2, guessed=0, elapsed_s=18.4,
            )
        line = cap.output[0]
        self.assertIn("军事理论", line)
        self.assertIn("期末考试", line)
        self.assertIn("submitted", line)
        self.assertIn("68 题", line)
        self.assertIn("记忆复用 10", line)
        self.assertIn("耗时 18.4s", line)


class ClientObservabilityEventsTest(unittest.TestCase):
    def test_ai_client_logs_provider_model_status_and_elapsed_without_api_key(self):
        api_key = "sk-very-secret-key-9876543210"
        for status in (500, 429, 401):
            with self.subTest(status=status):
                session = Mock()
                resp = Mock(status_code=status, headers={})
                resp.json.return_value = {"error": {"message": f"bad key {api_key}"}}
                session.post.return_value = resp
                config = AIConfig("https://api.deepseek.com/v1", "deepseek-chat", api_key, provider_name="deepseek")
                client = AIClient(config, session=session)
                with self.assertLogs("ai.client", "WARNING") as cap, self.assertRaises(AIError):
                    client.answer({"title": "测试题"})
                line = cap.output[0]
                self.assertIn("AI(deepseek/deepseek-chat)接口失败：POST api.deepseek.com/v1/chat/completions", line)
                self.assertIn(f"HTTP {status}", line)
                self.assertRegex(line, r"耗时 \d+ms$")
                self.assertNotIn(api_key, line)
                self.assertNotIn("bad key", line)

    def test_ai_client_logs_network_error_with_elapsed_without_api_key(self):
        api_key = "sk-very-secret-key-9876543210"
        session = Mock()
        session.post.side_effect = requests.Timeout(f"Bearer {api_key}")
        config = AIConfig("https://example.org/v1", "gpt-test", api_key)
        client = AIClient(config, session=session)
        with self.assertLogs("ai.client", "WARNING") as cap, self.assertRaises(AIError):
            client.answer({"title": "测试题"})
        line = cap.output[0]
        self.assertIn("AI(custom/gpt-test)接口失败：POST example.org/v1/chat/completions", line)
        self.assertIn("HTTP 无响应", line)
        self.assertIn("提示：Timeout", line)
        self.assertRegex(line, r"耗时 \d+ms$")
        self.assertNotIn(api_key, line)

    def test_exam_api_logs_elapsed_ms_on_http_500_and_nonzero_code(self):
        client = Mock(user_id="u1", default_base_url="https://example.test", access_token="tok-secret")
        session = Mock()
        session.headers = {}
        api = ExamAPI(client, session=session)

        session.request.return_value = Mock(status_code=500)
        with self.assertLogs("mooc.exam_api", "WARNING") as cap, self.assertRaises(ExamServiceError):
            api.request("GET", "/course/exam/paper?token=secret123")
        line_500 = cap.output[0]
        self.assertIn("MOOC接口失败：GET example.test/course/exam/paper", line_500)
        self.assertIn("HTTP 500", line_500)
        self.assertNotIn("secret123", line_500)
        self.assertRegex(line_500, r"耗时 \d+ms$")

        resp_biz = Mock(status_code=200)
        resp_biz.json.return_value = {"code": 500, "msg": "服务繁忙 13800138000", "data": {"secret": "val-secret"}}
        session.request.return_value = resp_biz
        with self.assertLogs("mooc.exam_api", "WARNING") as cap, self.assertRaises(ExamError):
            api.request("POST", "/course/exam/submit")
        line_biz = cap.output[0]
        self.assertIn("MOOC接口失败：POST example.test/course/exam/submit", line_biz)
        self.assertIn("业务码 500", line_biz)
        self.assertIn("提示：服务繁忙 ***", line_biz)
        self.assertIn("响应字段：code(int), msg(str), data(dict: secret(str))", line_biz)
        self.assertNotIn("val-secret", line_biz)
        self.assertRegex(line_biz, r"耗时 \d+ms$")

    def test_base_api_client_logs_elapsed_ms_on_http_500_and_nonzero_code(self):
        client = BaseAPIClient("https://example.test")
        try:
            resp_500 = Mock(status_code=500)
            with patch.object(client.session, "get", return_value=resp_500):
                with self.assertLogs("core.api_client", "ERROR") as cap:
                    self.assertIsNone(client.get("/course/cell/list?token=secret123"))
            line_500 = cap.output[0]
            self.assertIn("MOOC接口失败：GET example.test/course/cell/list", line_500)
            self.assertIn("HTTP 500", line_500)
            self.assertNotIn("secret123", line_500)
            self.assertRegex(line_500, r"耗时 \d+ms$")

            resp_biz = Mock(status_code=200)
            resp_biz.json.return_value = {"code": 500, "msg": "异常 13800138000", "data": {"token": "abc-secret"}}
            with patch.object(client.session, "post", return_value=resp_biz):
                with self.assertLogs("core.api_client", "ERROR") as cap:
                    self.assertIsNone(client.post("/course/cell/save"))
            line_biz = cap.output[0]
            self.assertIn("MOOC接口失败：POST example.test/course/cell/save", line_biz)
            self.assertIn("业务码 500", line_biz)
            self.assertIn("提示：异常 ***", line_biz)
            self.assertIn("响应字段：code(int), msg(str), data(dict: token(str))", line_biz)
            self.assertNotIn("abc-secret", line_biz)
            self.assertRegex(line_biz, r"耗时 \d+ms$")
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main()

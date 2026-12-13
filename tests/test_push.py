"""推送渠道回归：请求体、响应解析、未配置时的行为，全部离线。"""

from __future__ import annotations

import json
import unittest
from unittest import mock

from ui_support import ROOT  # noqa: F401  确保包路径已注入

from projects_core import reminders


class FakeResp:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self, _n=-1):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class TestPushChannels(unittest.TestCase):
    def _capture(self, kind, url, response):
        captured = {}

        def fake_urlopen(req, timeout=0):
            captured["url"] = req.full_url
            captured["body"] = req.data
            return FakeResp(response)

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            ok, err = reminders.send(kind, url, "### 测试", timeout=1)
        return ok, err, captured

    def test_wecom_payload(self):
        ok, err, cap = self._capture(
            "wecom", "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc",
            {"errcode": 0, "errmsg": "ok"})
        self.assertTrue(ok, err)
        body = json.loads(cap["body"])
        self.assertEqual(body["msgtype"], "markdown")
        self.assertIn("content", body["markdown"])

    def test_dingtalk_uses_text_key(self):
        ok, err, cap = self._capture(
            "dingtalk", "https://oapi.dingtalk.com/robot/send?access_token=x",
            {"errcode": 310000, "errmsg": "keywords not in content"})
        self.assertFalse(ok)
        self.assertIn("keywords", err)
        body = json.loads(cap["body"])
        self.assertIn("text", body["markdown"])

    def test_pushplus_token(self):
        ok, err, cap = self._capture("pushplus", "0123456789abcdef0123456789abcdef",
                                     {"code": 200, "msg": "ok"})
        self.assertTrue(ok, err)
        body = json.loads(cap["body"])
        self.assertEqual(cap["url"], "https://www.pushplus.plus/send")
        self.assertEqual(body["token"], "0123456789abcdef0123456789abcdef")
        self.assertEqual(body["template"], "markdown")

    def test_pushplus_error(self):
        ok, err, _ = self._capture("pushplus", "tok", {"code": 903, "msg": "token无效"})
        self.assertFalse(ok)
        self.assertIn("token", err)

    def test_serverchan_key(self):
        ok, err, cap = self._capture("serverchan", "SCT123456", {"code": 0})
        self.assertTrue(ok, err)
        self.assertEqual(cap["url"], "https://sctapi.ftqq.com/SCT123456.send")
        self.assertIn(b"desp=", cap["body"])

    def test_empty_address_rejected(self):
        ok, err = reminders.send("wecom", "  ", "x")
        self.assertFalse(ok)
        self.assertIn("没有填写", err)

    def test_format_text_marks_overdue(self):
        nodes = [{"project": "P", "name": "T1", "note": "", "plan_date": "2026-12-01",
                  "days_left": -2},
                 {"project": "P", "name": "T2", "note": "备注", "plan_date": "2026-12-13",
                  "days_left": 0}]
        text = reminders.format_text(nodes)
        self.assertIn("逾期 2 天", text)
        self.assertIn("今天到期", text)

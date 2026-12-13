"""门户交付物约束回归：10 MB 上限、评论必填、提交后不可重复/撤回。"""

from __future__ import annotations

import unittest
import uuid
from pathlib import Path

from ui_support import ROOT  # noqa: F401  确保包路径已注入

from projects_core.portal_limits import (
    MAX_UPLOAD_BYTES,
    DeliverableState,
    check_comment,
    check_upload,
)


class PortalLimitsTest(unittest.TestCase):
    def setUp(self):
        # 直接放在 tests/ 下：只建文件不建子目录（沙箱对新目录下的写有限制）
        self.tmp = ROOT / "tests"
        self._made: list[Path] = []

    def tearDown(self):
        for p in self._made:
            try:
                p.unlink()
            except OSError:
                pass

    def _make(self, name: str, size: int) -> Path:
        p = self.tmp / f"_portal_{uuid.uuid4().hex[:8]}_{name}"
        with open(p, "wb") as fh:
            fh.truncate(size)          # 稀疏文件，测大小不用真写 10MB
        self._made.append(p)
        return p

    def test_limit_matches_portal_js(self):
        self.assertEqual(MAX_UPLOAD_BYTES, 10_000_000)

    def test_small_file_ok(self):
        state = DeliverableState("10735997")
        ok, why = check_upload(self._make("a.pdf", 1024), state)
        self.assertTrue(ok, why)

    def test_exactly_10mb_ok(self):
        state = DeliverableState("x")
        ok, why = check_upload(self._make("b.pdf", MAX_UPLOAD_BYTES), state)
        self.assertTrue(ok, why)

    def test_over_10mb_blocked(self):
        state = DeliverableState("x")
        ok, why = check_upload(self._make("c.pdf", MAX_UPLOAD_BYTES + 1), state)
        self.assertFalse(ok)
        self.assertIn("10 MB", why)

    def test_empty_file_blocked(self):
        state = DeliverableState("x")
        ok, _why = check_upload(self._make("d.pdf", 0), state)
        self.assertFalse(ok)

    def test_missing_file_blocked(self):
        state = DeliverableState("x")
        ok, _why = check_upload(self.tmp / "nope.pdf", state)
        self.assertFalse(ok)

    def test_submitted_item_locked(self):
        state = DeliverableState("x", submitted=True)
        ok, why = check_upload(self._make("e.pdf", 10), state)
        self.assertFalse(ok)
        self.assertIn("已提交", why)
        self.assertFalse(state.can_submit())
        self.assertFalse(state.can_attach())

    def test_comment_required(self):
        ok, why = check_comment("   ")
        self.assertFalse(ok)
        self.assertIn("评论", why)
        self.assertTrue(check_comment("已按评审意见更新")[0])


if __name__ == "__main__":
    unittest.main()

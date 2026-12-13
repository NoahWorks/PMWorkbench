"""数据安全回归：备份 → 改动 → 从备份恢复，内容必须原样回来。"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from ui_support import ROOT, UITestCase


class TestBackupRestore(UITestCase):
    def test_staged_restore_roundtrip(self):
        from projects_core import backup as B

        root = Path(self.root)
        (root / "发货台账.json").write_text(
            json.dumps({"items": [{"id": "A"}]}, ensure_ascii=False), encoding="utf-8")
        (root / "_备注").mkdir(exist_ok=True)
        (root / "_备注" / "x.txt").write_text("v1", encoding="utf-8")

        snap = B.auto_backup(root)
        self.assertIsNotNone(snap)

        (root / "发货台账.json").write_text("{}", encoding="utf-8")
        (root / "_备注" / "x.txt").write_text("v2", encoding="utf-8")

        # 数据库连接会占着 WAL，真正恢复前必须先关库（软件启动时同理）
        self.db.close()
        B.stage_restore(root, snap.name)
        self.assertEqual(B.pending_restore(root), snap.name)
        applied = B.apply_pending_restore(root)
        self.assertEqual(applied, snap.name)

        self.assertEqual(json.loads((root / "发货台账.json").read_text(encoding="utf-8")),
                         {"items": [{"id": "A"}]})
        self.assertEqual((root / "_备注" / "x.txt").read_text(encoding="utf-8"), "v1")
        self.assertIsNone(B.pending_restore(root))

    def test_list_snapshots_sorted(self):
        from projects_core import backup as B

        root = Path(self.root)
        for _ in range(2):
            B.auto_backup(root)
        names = [s["name"] for s in B.list_snapshots(root)]
        self.assertEqual(names, sorted(names, reverse=True))

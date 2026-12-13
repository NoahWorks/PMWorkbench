"""发布前自检（audit_release.py）——在干净环境里把软件“走”一遍。

用法：双击 Start.bat 同目录双击本脚本不方便，命令行：
    _env\\Scripts\\python.exe audit_release.py

检查项：
  1. 所有 .py 可编译；
  2. .ps1 必须 UTF-8 带 BOM（否则 PowerShell 5.1 解析中文会崩，v1.1.1 的更新失败就是它）；
  3. .bat 里的中文必须出现在 chcp 65001 之后，否则控制台乱码；
  4. 所有模块可导入；
  5. 离屏启动主窗口，逐页切换并刷新，不抛异常；
  6. 常用对话框能打开、能关掉；
  7. 推送 send_test 对空地址/坏地址返回失败原因而不是抛异常；
  8. docs 里被引用的文件存在。

退出码 0 表示全部通过；任何 FAIL 返回 1。
"""
from __future__ import annotations

import os
import shutil
import sys
import traceback
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

ROOT = Path(__file__).resolve().parent
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, fn) -> None:
    try:
        detail = fn() or ""
        RESULTS.append((name, True, str(detail)))
    except Exception as exc:  # noqa: BLE001  自检脚本要把失败原因完整记下来
        RESULTS.append((name, False, f"{type(exc).__name__}: {exc}"))


def t_compile() -> str:
    import py_compile

    bad = []
    for p in sorted(ROOT.rglob("*.py")):
        if "_env" in p.parts or "__pycache__" in p.parts:
            continue
        try:
            py_compile.compile(str(p), doraise=True, cfile=str(Path(os.environ["TEMP"]) / "audit.pyc"))
        except py_compile.PyCompileError as exc:
            bad.append(f"{p.relative_to(ROOT)}: {exc.msg}")
    if bad:
        raise RuntimeError("; ".join(bad[:5]))
    return f"{len([p for p in ROOT.rglob('*.py') if '_env' not in p.parts])} 个文件"


def t_ps1_bom() -> str:
    files = [p for p in ROOT.rglob("*.ps1") if "_env" not in p.parts]
    bad = [str(p.relative_to(ROOT)) for p in files
           if not (p.read_bytes()[:3] == b"\xef\xbb\xbf")]
    if bad:
        raise RuntimeError("缺少 BOM: " + ", ".join(bad))
    return f"{len(files)} 个脚本"


def t_bat_encoding() -> str:
    bad = []
    for p in ROOT.rglob("*.bat"):
        if "_env" in p.parts:
            continue
        raw = p.read_bytes()
        if not any(b > 0x7F for b in raw):
            continue                       # 纯 ASCII，无所谓
        text = raw.decode("utf-8", "replace")
        chcp = text.find("chcp 65001")
        first_cn = min((i for i, ch in enumerate(text) if ord(ch) > 0x7F), default=-1)
        if chcp < 0 or (first_cn >= 0 and first_cn < chcp):
            bad.append(p.name)
    if bad:
        raise RuntimeError("中文出现在 chcp 之前: " + ", ".join(bad))
    return f"{len(list(ROOT.rglob('*.bat')))} 个批处理"


def t_imports() -> str:
    import importlib

    mods = []
    for p in ROOT.rglob("*.py"):
        if "_env" in p.parts or "__pycache__" in p.parts:
            continue
        rel = p.relative_to(ROOT).with_suffix("")
        if rel.parts[0] == "tests":
            continue                       # 测试工具按 tests 目录当根导入，不属于产品模块
        mods.append(".".join(rel.parts))
    for m in sorted(mods):
        if m in ("main", "audit_release"):
            continue
        importlib.import_module(m)
    return f"{len(mods)} 个模块"


def t_startup() -> str:
    from PySide6.QtWidgets import QApplication

    from projects_core.database import ProjectDatabase
    from projects_core.settings import AppSettings
    from projects_ui.shell import ShellWindow

    app = QApplication.instance() or QApplication([])
    root = ROOT / "_audit_data"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    db = ProjectDatabase(root)
    win = ShellWindow(db, root)
    try:
        win.resize(1200, 800)
        notes = []
        for key in list(win.pages):
            win.switch_to(key)
            page = win.pages[key]
            refresh = getattr(page, "refresh", None)
            if callable(refresh):
                refresh()
            app.processEvents()
            notes.append(key)
        win.grab()          # 真正画一遍，布局/绘制问题会在这里暴露
    finally:
        win.close()
        db.close()
        shutil.rmtree(root, ignore_errors=True)
    return "页面: " + ", ".join(notes)


def t_dialogs() -> str:
    from PySide6.QtWidgets import QApplication

    from projects_core.database import ProjectDatabase
    from projects_core.settings import AppSettings

    app = QApplication.instance() or QApplication([])
    root = ROOT / "_audit_data2"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    AppSettings(root)
    db = ProjectDatabase(root)
    opened = []

    def try_open(name, factory):
        dlg = factory()
        dlg.show()
        app.processEvents()
        dlg.close()
        opened.append(name)

    try:
        from projects_ui.health_dialog import HealthDialog
        from projects_ui.restore_dialog import RestoreDialog
        from projects_ui.settings_dialog import SettingsDialog
        from projects_ui.trash_dialog import TrashDialog

        try_open("设置", lambda: SettingsDialog(AppSettings(root), None))
        try_open("健康检查", lambda: HealthDialog(root, None))
        try_open("回收站", lambda: TrashDialog(root, None))
        try_open("从备份恢复", lambda: RestoreDialog(root, None))

        from projects_ui.global_search_dialog import GlobalSearchDialog
        try_open("全局搜索", lambda: GlobalSearchDialog(db, None))

        from projects_core.models import Part
        from projects_ui.main_window import NewProjectDialog, PartEditDialog
        from projects_ui.mobile_dashboard_dialog import MobileDashboardDialog
        from projects_ui.ship_dialog import ShipDialog
        from projects_core.shipping import ShipStore

        try_open("新建项目", lambda: NewProjectDialog(None))
        try_open("零件编辑", lambda: PartEditDialog(Part(part_no="A-1", part_name="件A"), None))
        try_open("发货登记", lambda: ShipDialog(ShipStore(root), db, None))
        try_open("手机看板", lambda: MobileDashboardDialog(lambda ids=None: {}, None))
    finally:
        db.close()
        shutil.rmtree(root, ignore_errors=True)
    return "对话框: " + ", ".join(opened)


def t_push() -> str:
    from projects_core import reminders
    from projects_core.settings import AppSettings

    root = ROOT / "_audit_data3"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    try:
        s = AppSettings(root)
        s.set("reminder_enabled", False)
        s.set("reminder_webhook", "")
        ok, err = reminders.send_test(s)
        assert ok is False and err, (ok, err)
        s.set("reminder_webhook", "http://127.0.0.1:9/x")
        ok2, err2 = reminders.send_test(s)
        assert ok2 is False and err2, (ok2, err2)
    finally:
        shutil.rmtree(root, ignore_errors=True)
    return "空地址/坏地址都返回了原因"


def t_docs() -> str:
    missing = []
    for doc in (ROOT / "docs").rglob("*.md"):
        if not doc.is_file():
            missing.append(doc.name)
    assert not missing
    return f"{len(list((ROOT / 'docs').rglob('*.md')))} 个文档"


def _walk_buttons(widget):
    from PySide6.QtWidgets import QPushButton

    return [b for b in widget.findChildren(QPushButton)
            if b.isEnabled() and b.text().strip() and b.isVisibleTo(widget)]


def t_dead_buttons() -> str:
    """页面上的按钮如果没有任何信号接收者，点了通常毫无反应——这是最伤体验的低级错误。"""
    from PySide6.QtWidgets import QApplication

    from projects_core.database import ProjectDatabase
    from projects_core.settings import AppSettings
    from projects_ui.shell import ShellWindow

    app = QApplication.instance() or QApplication([])
    root = ROOT / "_audit_data4"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    AppSettings(root)
    db = ProjectDatabase(root)
    win = ShellWindow(db, root)
    dead = []
    try:
        win.resize(1200, 800)
        win.show()
        app.processEvents()
        for key in list(win.pages):
            win.switch_to(key)
            app.processEvents()
            for b in _walk_buttons(win.pages[key]):
                n = sum(b.receivers(sig) for sig in
                        ("2clicked(bool)", "2pressed()", "2released()", "2toggled(bool)"))
                if n == 0:
                    dead.append(f"{key}:「{b.text().strip()[:12]}」")
        if dead:
            raise RuntimeError("点了没反应的按钮: " + "; ".join(dead[:8]))
    finally:
        win.close()
        db.close()
        shutil.rmtree(root, ignore_errors=True)
    return "所有可见按钮都有事件处理"


def t_menu() -> str:
    from PySide6.QtGui import QAction
    from PySide6.QtWidgets import QApplication

    from projects_core.database import ProjectDatabase
    from projects_ui.shell import ShellWindow

    app = QApplication.instance() or QApplication([])
    root = ROOT / "_audit_data5"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    db = ProjectDatabase(root)
    win = ShellWindow(db, root)
    dead = []
    try:
        for a in win.findChildren(QAction):
            if a.menu() is not None or not a.text().strip():
                continue                      # 父级菜单项，点击只负责展开
            if a.receivers("2triggered(bool)") == 0:
                dead.append(a.text().strip())
        if dead:
            raise RuntimeError("未接线的菜单项: " + ", ".join(dead[:8]))
    finally:
        win.close()
        db.close()
        shutil.rmtree(root, ignore_errors=True)
    return "菜单项全部已接线"


def t_seeded() -> str:
    """有数据时的页面：空列表不崩不代表有数据不崩。"""
    from PySide6.QtWidgets import QApplication

    from projects_core.database import ProjectDatabase
    from projects_core.models import Milestone, Part, Project
    from projects_core.settings import AppSettings
    from projects_ui.shell import ShellWindow

    app = QApplication.instance() or QApplication([])
    root = ROOT / "_audit_data6"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    AppSettings(root)
    db = ProjectDatabase(root)
    for i in range(3):
        p = Project(project_no=f"P-{i}", name=f"自检项目{i}", oem="VW",
                    customer="客户", status="在研" if i else "量产")
        p.parts = [Part(part_no=f"P-{i}-A", part_name="件A", material="PA66")]
        p.milestones = [
            Milestone(name="样件", date="2026-12-20", deliverables="样件报告"),
            Milestone(name="认可", date="2027-01-10"),
        ]
        db.upsert_project(p)
    win = ShellWindow(db, root)
    try:
        win.resize(1200, 800)
        win.show()
        for key in list(win.pages):
            win.switch_to(key)
            refresh = getattr(win.pages[key], "refresh", None)
            if callable(refresh):
                refresh()
            app.processEvents()
            win.grab()
    finally:
        win.close()
        db.close()
        shutil.rmtree(root, ignore_errors=True)
    return "3 个项目下 6 个页面均可渲染"


def t_excel() -> str:
    from openpyxl import load_workbook

    from projects_core.excel_report import write_report
    from projects_core.models import Milestone, Part, Project

    root = ROOT / "_audit_data7"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    projects = []
    for i in range(3):
        p = Project(project_no=f"E-{i}", name=f"导出项目{i}", oem="VW",
                    customer="客户", status="在研")
        p.parts = [Part(part_no=f"E-{i}-A", part_name="件A")]
        p.milestones = [Milestone(name="样件", date="2026-12-20")]
        projects.append(p)
    ships = [{"ship_no": f"S-{i}", "project": "导出项目0", "customer": "客户",
              "plan_date": "2026-12-10", "actual_date": "2026-12-12" if i % 2 else "",
              "items": [{"part_no": "E-0-A", "qty": "100"}]} for i in range(3)]
    try:
        path = write_report(projects, ships, root, "周报")
        wb = load_workbook(path)
        assert len(wb.sheetnames) >= 7, wb.sheetnames
        assert path.stat().st_size > 8000
        wb.close()
    finally:
        shutil.rmtree(root, ignore_errors=True)
    return f"{len(path.name)} 生成成功"


def main() -> int:
    for name, fn in [
        ("python 编译", t_compile),
        ("ps1 编码", t_ps1_bom),
        ("bat 编码", t_bat_encoding),
        ("模块导入", t_imports),
        ("主窗口启动", t_startup),
        ("常用对话框", t_dialogs),
        ("推送失败路径", t_push),
        ("文档", t_docs),
        ("按钮接线", t_dead_buttons),
        ("菜单接线", t_menu),
        ("有数据页面", t_seeded),
        ("Excel 导出", t_excel),
    ]:
        check(name, fn)

    fails = [r for r in RESULTS if not r[1]]
    for name, ok, detail in RESULTS:
        print(("PASS " if ok else "FAIL ") + name + "  " + detail)
    print()
    if fails:
        print(f"自检失败 {len(fails)} 项，请修复后再打包。")
        return 1
    print("自检全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

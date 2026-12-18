"""启动/更新脚本与文档的静态回归测试（不依赖 Windows / PowerShell）。

运行：python -m unittest tests.test_scripts_static -v
check_env.py 的行为用子进程实测；bat/ps1 只能在 Windows 上真跑，
这里锁住审计修复的关键结构，防止以后改脚本时把修复改回去。
"""

import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8-sig")


def run_check_env(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(ROOT / "check_env.py"), *args],
        capture_output=True, text=True, timeout=60)


class CheckEnvTest(unittest.TestCase):
    def test_no_args_prints_usage_and_exits_zero(self):
        for args in ((), ("-h",), ("--help",)):
            r = run_check_env(*args)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("用法", r.stdout)

    def test_bad_args_exit_two(self):
        self.assertEqual(run_check_env("only-one").returncode, 2)
        self.assertEqual(run_check_env("a", "b", "--bogus").returncode, 2)

    def test_stamp_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            req = Path(td) / "requirements.txt"
            stamp = Path(td) / "_env" / "req.stamp"
            req.write_text("openpyxl==3.1.3\n")
            # 无记录 → 不一致
            self.assertEqual(run_check_env(str(req), str(stamp)).returncode, 1)
            # --done 写记录后 → 一致
            self.assertEqual(
                run_check_env(str(req), str(stamp), "--done").returncode, 0)
            self.assertTrue(stamp.is_file())
            self.assertEqual(run_check_env(str(req), str(stamp)).returncode, 0)
            # 清单变了 → 不一致
            req.write_text("openpyxl==3.1.4\n")
            self.assertEqual(run_check_env(str(req), str(stamp)).returncode, 1)
            # 清单缺失 → 无法判断，按一致处理（不触发重装）
            req.unlink()
            self.assertEqual(run_check_env(str(req), str(stamp)).returncode, 0)

    def test_probe_reports_missing_module(self):
        spec = importlib.util.spec_from_file_location(
            "check_env", ROOT / "check_env.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(mod.probe(["json", "hashlib"]), [])
        failed = mod.probe(["json", "pmw_no_such_module_xyz"])
        self.assertEqual(len(failed), 1)
        self.assertIn("pmw_no_such_module_xyz", failed[0])
        # 探活清单覆盖 requirements 的关键包
        for name in ("PySide6", "openpyxl", "numpy", "scipy", "requests", "qrcode"):
            self.assertTrue(
                any(m.startswith(name) for m in mod.PROBE_MODULES), name)


class UpdatePs1StaticTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ps1 = read("Update.ps1")

    def test_accepts_source_parameter(self):
        self.assertIn("param([string]$Source", self.ps1)

    def test_waits_for_app_to_exit(self):
        self.assertIn("$waitSeconds = 60", self.ps1)
        self.assertIn("Start-Sleep", self.ps1)
        self.assertIn("Get-RunningApp", self.ps1)

    def test_process_match_full_path_case_insensitive(self):
        self.assertIn("OrdinalIgnoreCase", self.ps1)
        self.assertIn("Join-Path $appDir 'main.py'", self.ps1)
        # 不再用裸 Contains('main.py') 误伤别的目录
        self.assertNotIn("Contains('main.py')", self.ps1)

    def test_manifest_complete_and_no_ghost_file(self):
        for item in ("'projects_core'", "'projects_ui'", "'assets'", "'docs'",
                     "'main.py'", "'check_env.py'", "'Start.bat'",
                     "'Update.bat'", "'Update.ps1'", "'requirements.txt'",
                     "'README.md'"):
            self.assertIn(item, self.ps1)
        self.assertNotIn("安装测试说明.txt", self.ps1)
        # 动旧代码前校验：缺失清单在备份移动之前判定
        self.assertLess(self.ps1.index("$missing"),
                        self.ps1.index("Move-Item -LiteralPath $p -Destination $backupDir"))

    def test_backup_move_inside_rollback(self):
        # 备份移动与安装在同一个 try 里，catch 里有恢复逻辑
        try_at = self.ps1.index("New-Item -ItemType Directory -Path $backupDir")
        catch_at = self.ps1.index("正在恢复为更新前的版本")
        move_at = self.ps1.index("Move-Item -LiteralPath $p -Destination $backupDir")
        self.assertLess(try_at, move_at)
        self.assertLess(move_at, catch_at)
        self.assertIn("$moved", self.ps1)
        self.assertIn("$installed", self.ps1)

    def test_pip_success_writes_stamp(self):
        self.assertIn("check_env.py') $reqPath $stampPath --done", self.ps1)
        self.assertIn("req.stamp", self.ps1)

    def test_backup_name_collision_proof(self):
        self.assertIn("yyyyMMdd_HHmmss_fff", self.ps1)
        self.assertIn("NewGuid", self.ps1)

    def test_no_source_is_careful(self):
        # 无参数：交互确认 / 非交互报错要求 -Source，不默默选最新
        self.assertIn("Read-Host", self.ps1)
        self.assertIn("IsInputRedirected", self.ps1)
        self.assertIn("-Source <zip 路径>", self.ps1)

    def test_cleanup_only_zip_inside_app_dir(self):
        self.assertIn("$sourceIsZip", self.ps1)
        self.assertIn("StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)",
                      self.ps1)

    def test_update_bat_deferred(self):
        self.assertIn("Update.bat.new", self.ps1)

    def test_encoding_bom_crlf(self):
        data = (ROOT / "Update.ps1").read_bytes()
        self.assertTrue(data.startswith(b"\xef\xbb\xbf"))
        self.assertNotIn(b"\n", data.replace(b"\r\n", b""))


class StartBatStaticTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bat = read("Start.bat")

    def test_python_version_range(self):
        self.assertIn("(3,11) <= sys.version_info[:2] <= (3,13)", self.bat)
        self.assertIn("for %%V in (3.13 3.12 3.11)", self.bat)
        self.assertNotIn(">= (3, 10)", self.bat)
        self.assertNotIn(">= (3,10)", self.bat)

    def test_dependency_probe_and_reinstall(self):
        self.assertIn("check_env.py\" --probe", self.bat)
        self.assertIn("--force-reinstall", self.bat)
        self.assertIn("PROBE_TRIED", self.bat)

    def test_delete_env_fallback_guidance(self):
        self.assertIn("删除本目录下的 _env 文件夹", self.bat)
        self.assertIn("不影响数据", self.bat)

    def test_pip_upgrade_error_checked(self):
        lines = self.bat.splitlines()
        for i, line in enumerate(lines):
            if "--upgrade pip" in line:
                self.assertIn("errorlevel", lines[i + 1])
                break
        else:
            self.fail("未找到 pip 升级命令")

    def test_applies_pending_update_bat(self):
        self.assertIn("Update.bat.new", self.bat)

    def test_crlf(self):
        data = (ROOT / "Start.bat").read_bytes()
        self.assertNotIn(b"\n", data.replace(b"\r\n", b""))


class DocsStaticTest(unittest.TestCase):
    def test_readme_python_must_preinstall(self):
        s = read("README.md")
        self.assertIn("3.11–3.13", s)
        self.assertIn("不会安装 Python 本体", s)
        self.assertNotIn("无需手动安装", s)
        self.assertNotIn("会自动准备，无需手动安装", s)

    def test_readme_data_dir_chosen_on_first_run(self):
        s = read("README.md")
        self.assertIn("由你选择数据目录", s)
        self.assertNotIn("数据默认在程序目录", s)

    def test_readme_pause_guidance_correct(self):
        s = read("README.md")
        self.assertNotIn("在最后加一行 `pause`", s)
        self.assertIn("在终端中打开", s)

    def test_readme_reminder_channels_and_limits(self):
        s = read("README.md")
        self.assertIn("PushPlus", s)
        self.assertIn("Server酱", s)
        self.assertIn("每天最多三条", s)
        self.assertIn("最多列 8 个节点", s)

    def test_readme_update_interval_default(self):
        self.assertIn("默认每 6 小时", read("README.md"))

    def test_push_doc_limits_match_implementation(self):
        s = read("docs/推送配置说明.md")
        self.assertIn("每天最多推 3 条", s)
        self.assertNotIn("每天最多推 1 条", s)
        self.assertIn("最多列 8 个节点", s)
        self.assertNotIn("最多列 20 条", s)

    def test_update_notes_manual_overwrite_risk(self):
        s = read("docs/更新说明_v1.2.2.txt")
        self.assertIn("残留", s)
        self.assertIn("混版", s)
        self.assertIn("Update.bat", s)


if __name__ == "__main__":
    unittest.main()

# PMWorkbench

Velao 项目管理工作台（本地数据 + 门户研究记录）。

- 版本：v1.1.6
- 运行：Windows，双击 `Start.bat`（首次会自动安装依赖到 `_env/`）
- 数据目录与程序目录分离；升级只替换代码目录，数据不动
- 检查更新：默认已内置本仓库，启动 8 秒后自动检查（6 小时一次）；也可以在帮助 → 检查更新手动触发
- 发版步骤见 `docs/GitHub发布与自动更新.md`

## 运行环境

- Windows 10/11，64 位；Python 3.13（`Start.bat` 会优先使用 `_env/` 里的解释器）
- 依赖版本见 `requirements.txt`，首次启动由 `Start.bat` 安装到 `_env/`：

| 依赖 | 版本 | 用途 |
|---|---|---|
| PySide6 | 6.12.1 | 桌面界面 |
| openpyxl | 3.1.3 | Excel 导入/导出、CPK 报告 |
| numpy | 2.4.4 | CPK 计算 |
| scipy | 1.16.2 | CPK 过程能力计算 |
| requests | 2.32.5 | GitHub 更新检查、门户抓取 |
| qrcode | 8.2 | 手机看板二维码 |

源码目录说明：

| 目录 | 内容 |
|---|---|
| `projects_core/` | 数据层：数据库、备份、发货、SRM、CPK、报表 Excel、推送、更新检查 |
| `projects_ui/` | 界面层：主壳、项目库、时间线、发货、SRM、CPK、设置、更新对话框 |
| `assets/` | 图标、CPK 模板、发货单模板 |
| `docs/` | 设计与使用文档、更新说明 |
| `tests/` | 单元测试与离屏 UI 冒烟 |

不包含、也请勿提交：`_env/`、`_备份/`、`_更新/`、`_日志/`、`settings.json`、任何项目数据。

# GitHub 发布与自动更新

这份文档说明怎么把源码放到 GitHub、怎么发版，以及软件里「检查更新 → 下载并升级」
是怎么工作的。按顺序做一次，以后每次发版只做第 3 步。

---

## 1. 建仓库并上传源码（第一次）

1. 在 GitHub 新建一个仓库，建议 **Public**（私有仓库无法匿名检查更新）。
   仓库名例如 `PMWorkbench`，不要勾选自动生成 README。
2. 上传**源码目录**（不是数据目录）：`main.py`、`projects_core/`、`projects_ui/`、
   `assets/`、`docs/`、`tests/`、`requirements.txt`、`Start.bat`、`Update.bat`、
   `Update.ps1` 等。
   - **不要上传**：数据目录里的项目数据、`_env/` 运行环境、`_备份/`、
     `_更新/`、日志、任何带账号密码的文件。
   - 推送前可运行：`python tools/scan_secrets.py`（若有），或人工搜索
     `password`、`token`、`cookie`、`session` 等关键词。
3. 需要我代为推送时，提供一个 **Fine-grained PAT**：
   - GitHub → Settings → Developer settings → Fine-grained tokens → Generate new token
   - Repository access：只选 `PMWorkbench`
   - Permissions → Repository permissions → **Contents: Read and write**
   - 有效期选 7~30 天，推送完成后可立即撤销
   - 令牌只用于这一次推送，不会写进软件，也不会进仓库。

## 2. 让软件知道你的仓库（一次性配置）

二选一：

- 打开软件 → 设置 → 关于 → 「GitHub 更新仓库」填 `你的用户名/PMWorkbench`，保存；
- 或在数据目录放一个 `更新源.txt`，第一行写 `你的用户名/PMWorkbench`
  （也可以写完整的 GitHub 地址）。

## 3. 每次发版（发布 Release）

1. 用构建脚本生成安装包，例如 `PMWorkbench_v1.1.6.zip`（只含代码，不含 `_env`）。
2. 在 GitHub 仓库 → Releases → Draft a new release：
   - Tag：`v1.1.6`（与 `projects_core/app_version.py` 的版本号一致）
   - Title：`v1.1.6`
   - 说明：复制 `docs/更新说明_v1.1.6.txt` 的内容
   - 附件：上传 `PMWorkbench_v1.1.6.zip`
   - 勾选 **Publish release**
3. 同事在旧版里点「帮助 → 检查更新」：
   - 软件读取 `https://api.github.com/repos/<owner>/<repo>/releases/latest`；
   - 发现新版本后弹出更新窗口，显示更新说明、包大小；
   - 点「下载并升级」：后台下载到 `数据目录/_更新/`，校验是含 `main.py` 的 zip，
     复制到安装目录，然后启动 `Update.ps1` 覆盖代码目录并保留数据目录和 `_env`。

## 4. 常见问题

- **提示「仓库不存在，或还没有发布 Release」**：仓库名填错，或只 push 了源码但没发
  Release；检查更新读的是「最新 Release」，不是默认分支。
- **私有仓库检查不到**：GitHub 匿名接口不返回私有仓库；要么改 Public，要么不用
  自动检查、手动下载。
- **更新包必须是 zip 且包含 `main.py`**：软件会校验，不通过会删掉重下。
- **数据目录不会被更新覆盖**：`Update.ps1` 只替换代码目录；`_备份`、项目数据、
  `_模板`、`settings.json` 都保留。
- **更新脚本窗口闪退**：以「管理员身份」运行 `Update.bat`，或看
  `数据目录/_日志/` 里的记录。

## 5. 我不需要你提供的东西

- 不需要 GitHub 密码、不需要开启 2FA 绕过；
- 不需要把软件数据目录上传；
- 不需要把 PAT 写进任何配置文件或聊天之外的记录。

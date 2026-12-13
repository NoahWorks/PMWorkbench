# PMWorkbench 项目模块 —— 一键更新
# 用法一：把新的 zip 更新包放到本文件夹，双击 Update.bat
# 用法二：把 zip 文件（或解压后的文件夹）拖到 Update.bat 上
# 做法：备份旧代码 → 换上新代码 → 依赖有变化时更新运行环境；任何一步失败都会恢复成更新前的版本。
# 数据目录和 _env 运行环境不会被改动。

param([string]$Source)
$ErrorActionPreference = 'Stop'
$appDir = Split-Path -Parent $MyInvocation.MyCommand.Path

$codeDirs  = @('projects_core', 'projects_ui', 'assets')
$codeFiles = @('main.py', 'check_env.py', 'Start.bat', 'requirements.txt', 'README.md', '安装测试说明.txt', 'Update.ps1')
$keepBackups = 3

function Fail([string]$msg) {
    Write-Host ''
    Write-Host $msg -ForegroundColor Red
    exit 1
}

Write-Host 'PMWorkbench 项目模块 · 更新' -ForegroundColor Cyan
Write-Host "软件目录：$appDir"
Write-Host ''

# ---- 1. 找到更新包 ----
if (-not $Source) {
    $zips = @(Get-ChildItem -Path $appDir -Filter '*.zip' -File | Sort-Object LastWriteTime -Descending)
    if ($zips.Count -eq 0) {
        Fail '未找到更新包。请把新的 zip 文件放到本文件夹后再运行，或把它拖到 Update.bat 上。'
    }
    $Source = $zips[0].FullName
    Write-Host "使用更新包：$($zips[0].Name)"
}

$tmp = Join-Path $env:TEMP ('pmw_update_' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $tmp | Out-Null

try {
    if (Test-Path -LiteralPath $Source -PathType Container) {
        $src = (Resolve-Path -LiteralPath $Source).Path
    } else {
        Write-Host '正在解压更新包……'
        # 先检查压缩包条目：带 .. 或绝对路径的条目可能在解压时写到目标目录之外。
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        $zip = [System.IO.Compression.ZipFile]::OpenRead((Resolve-Path -LiteralPath $Source).Path)
        try {
            foreach ($e in $zip.Entries) {
                $n = $e.FullName -replace '\\', '/'
                if ($n -match '(^|/)\.\.(/|$)' -or $n -match '^[A-Za-z]:' -or $n.StartsWith('/')) {
                    Fail "更新包内含有非法路径（$($e.FullName)），未对软件做任何改动。"
                }
            }
        } finally {
            $zip.Dispose()
        }
        Expand-Archive -LiteralPath $Source -DestinationPath $tmp -Force
        $entries = @(Get-ChildItem -LiteralPath $tmp)
        if ($entries.Count -eq 1 -and $entries[0].PSIsContainer) { $src = $entries[0].FullName }
        else { $src = $tmp }
    }
    foreach ($need in @('main.py', 'projects_ui', 'projects_core')) {
        if (-not (Test-Path -LiteralPath (Join-Path $src $need))) {
            Fail "更新包内容不完整（缺少 $need），未对软件做任何改动。"
        }
    }

    # ---- 2. 软件是否在运行 ----
    $prefix = $appDir.TrimEnd('\') + '\'
    # 优先用 WMI 精确匹配命令行；WMI 被禁用或拒绝访问时退化为按 python 路径判断，
    # 保证“能查就精确查，查不了也不至于把更新卡死”。
    $running = @()
    try {
        $running = @(Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {
            $_.CommandLine -and $_.CommandLine.Contains('main.py') -and $_.ExecutablePath -and $_.ExecutablePath.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)
        })
    } catch {
        $envPrefix = $prefix + '_env\'
        $running = @(Get-Process -Name python, pythonw -ErrorAction SilentlyContinue | Where-Object {
            $p = $null
            try { $p = $_.Path } catch { $p = $null }
            $p -and $p.StartsWith($envPrefix, [StringComparison]::OrdinalIgnoreCase)
        })
    }
    if ($running.Count -gt 0) {
        Fail '软件正在运行，请先关闭软件，再重新运行本文件。'
    }

    # ---- 3. 备份旧代码（移走，避免留下已经删除或改名的旧文件） ----
    $stamp = Get-Date -Format 'yyyyMMdd_HHmmss'
    $backupDir = Join-Path $appDir ('_backup\' + $stamp)
    New-Item -ItemType Directory -Path $backupDir -Force | Out-Null
    $reqPath = Join-Path $appDir 'requirements.txt'
    $oldReq = ''
    if (Test-Path -LiteralPath $reqPath) { $oldReq = (Get-Content -LiteralPath $reqPath -Raw) }

    Write-Host '正在备份旧版本……'
    $moved = @()
    foreach ($d in $codeDirs) {
        $p = Join-Path $appDir $d
        if (Test-Path -LiteralPath $p) { Move-Item -LiteralPath $p -Destination $backupDir; $moved += $d }
    }
    foreach ($f in $codeFiles) {
        $p = Join-Path $appDir $f
        if (Test-Path -LiteralPath $p) { Move-Item -LiteralPath $p -Destination $backupDir; $moved += $f }
    }

    try {
        Write-Host '正在放入新版本……'
        foreach ($d in $codeDirs) {
            if (Test-Path -LiteralPath (Join-Path $src $d)) {
                robocopy (Join-Path $src $d) (Join-Path $appDir $d) /E /NFL /NDL /NJH /NJS /NP | Out-Null
                if ($LASTEXITCODE -ge 8) { throw "复制 $d 失败（robocopy 返回 $LASTEXITCODE）" }
            }
        }
        foreach ($f in $codeFiles) {
            $p = Join-Path $src $f
            if (Test-Path -LiteralPath $p) { Copy-Item -LiteralPath $p -Destination $appDir -Force }
        }
        if (-not (Test-Path -LiteralPath (Join-Path $appDir 'projects_ui\shell.py'))) { throw '新版本文件不完整' }

        # ---- 4. 依赖有变化 → 更新运行环境 ----
        $newReq = ''
        if (Test-Path -LiteralPath $reqPath) { $newReq = (Get-Content -LiteralPath $reqPath -Raw) }
        $py = Join-Path $appDir '_env\Scripts\python.exe'
        if (($newReq -ne $oldReq) -and (Test-Path -LiteralPath $py)) {
            Write-Host '本次更新的依赖有变化，正在更新运行环境，需要几分钟……' -ForegroundColor Yellow
            & $py -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r $reqPath
            if ($LASTEXITCODE -ne 0) { throw '运行环境更新失败' }
        }
    } catch {
        Write-Host ''
        Write-Host "更新过程中出错：$_" -ForegroundColor Red
        Write-Host '正在恢复为更新前的版本……'
        foreach ($d in $codeDirs) { Remove-Item -LiteralPath (Join-Path $appDir $d) -Recurse -Force -ErrorAction SilentlyContinue }
        foreach ($f in $codeFiles) { Remove-Item -LiteralPath (Join-Path $appDir $f) -Force -ErrorAction SilentlyContinue }
        Get-ChildItem -LiteralPath $backupDir -Force | Move-Item -Destination $appDir -Force
        Remove-Item -LiteralPath $backupDir -Recurse -Force -ErrorAction SilentlyContinue
        Fail '已恢复为更新前的版本，可以继续照常使用。'
    }

    # ---- 5. 只保留最近几份备份 ----
    $backupRoot = Join-Path $appDir '_backup'
    if (Test-Path -LiteralPath $backupRoot) {
        Get-ChildItem -LiteralPath $backupRoot -Directory | Sort-Object Name -Descending |
            Select-Object -Skip $keepBackups | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
    }

    Write-Host ''
    Write-Host '更新完成。双击 Start.bat 打开软件。' -ForegroundColor Green
    Write-Host "旧版本已备份到：$backupRoot"
}
finally {
    Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
}

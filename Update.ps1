# PMWorkbench 项目模块 —— 一键更新
# 用法一（软件内自动更新）：Update.ps1 -Source <zip 路径>，直接用指定的包，不再猜。
# 用法二：把新的 zip 更新包放到本文件夹，双击 Update.bat，按提示确认要用的包。
# 用法三：把 zip 文件（或解压后的文件夹）拖到 Update.bat 上。
# 做法：校验新包完整 → 等软件退出 → 备份旧代码 → 换上新代码 → 依赖有变化时
# 更新运行环境并写依赖记录；备份/替换/装依赖任何一步失败都会恢复成更新前的版本。
# 数据目录和 _env 运行环境不会被改动（依赖变化时只往 _env 里装包）。

param([string]$Source, [switch]$Yes)
$ErrorActionPreference = 'Stop'
$appDir = Split-Path -Parent $MyInvocation.MyCommand.Path

$codeDirs  = @('projects_core', 'projects_ui', 'assets', 'docs')
$codeFiles = @('main.py', 'check_env.py', 'Start.bat', 'Update.bat', 'Update.ps1', 'requirements.txt', 'README.md')
$keepBackups = 3
$waitSeconds = 60

function Fail([string]$msg) {
    Write-Host ''
    Write-Host $msg -ForegroundColor Red
    exit 1
}

function Get-RunningApp {
    # 返回正在运行本目录软件的进程列表。精确口径：命令行里含本目录 main.py 的完整
    # 路径（大小写不敏感，避免误伤别的目录的同名 main.py，也避免漏掉大小写不同的
    # 路径）；WMI 不可用时退化为「python 在本目录 _env 下」，查不了也不卡死更新。
    $prefix = $appDir.TrimEnd('\') + '\'
    $mainPath = Join-Path $appDir 'main.py'
    $mainPathAlt = $mainPath -replace '\\', '/'
    try {
        return @(Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {
            $_.CommandLine -and (
                $_.CommandLine.IndexOf($mainPath, [StringComparison]::OrdinalIgnoreCase) -ge 0 -or
                $_.CommandLine.IndexOf($mainPathAlt, [StringComparison]::OrdinalIgnoreCase) -ge 0)
        })
    } catch {
        $envPrefix = $prefix + '_env\'
        return @(Get-Process -Name python, pythonw -ErrorAction SilentlyContinue | Where-Object {
            $p = $null
            try { $p = $_.Path } catch { $p = $null }
            $p -and $p.StartsWith($envPrefix, [StringComparison]::OrdinalIgnoreCase)
        })
    }
}

Write-Host 'PMWorkbench 项目模块 · 更新' -ForegroundColor Cyan
Write-Host "软件目录：$appDir"
Write-Host ''

# ---- 1. 找到更新包 ----
$sourceIsZip = $false
if (-not $Source) {
    $zips = @(Get-ChildItem -Path $appDir -Filter '*.zip' -File -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending)
    if ($zips.Count -eq 0) {
        Fail '未找到更新包。请把新的 zip 文件放到本文件夹后再运行，或把它拖到 Update.bat 上。'
    }
    # 没指定包时不能默默拿最新的就装：旧包/别的 zip 放错了会把软件降级或装错。
    # 交互场景（双击 Update.bat）列出候选让用户确认；非交互场景直接报错，
    # 要求用 -Source 指定，绝不卡在等输入上。
    $interactive = $false
    try {
        $interactive = [Environment]::UserInteractive -and -not [Console]::IsInputRedirected
    } catch { $interactive = $false }
    if (-not $Yes -and -not $interactive) {
        Fail '未指定更新包，且当前不是交互窗口。请用 Update.ps1 -Source <zip 路径> 指定要安装的包。'
    }
    if ($Yes) {
        $Source = $zips[0].FullName
    } else {
        Write-Host '在本文件夹找到以下 zip 文件（按修改时间从新到旧）：'
        for ($i = 0; $i -lt $zips.Count; $i++) {
            Write-Host ("  {0}. {1}（{2:yyyy-MM-dd HH:mm}，{3:N1} MB）" -f ($i + 1), $zips[$i].Name, $zips[$i].LastWriteTime, ($zips[$i].Length / 1MB))
        }
        $answer = Read-Host '输入序号选择更新包，直接回车选第 1 个，输入 q 取消'
        if ($answer -match '^\s*q\s*$') { Fail '已取消，未对软件做任何改动。' }
        $pick = 1
        if ($answer.Trim() -ne '') {
            if (-not [int]::TryParse($answer.Trim(), [ref]$pick) -or $pick -lt 1 -or $pick -gt $zips.Count) {
                Fail '输入的序号不对，未对软件做任何改动。'
            }
        }
        $Source = $zips[$pick - 1].FullName
    }
    Write-Host "使用更新包：$(Split-Path -Leaf $Source)"
}
if (-not (Test-Path -LiteralPath $Source)) {
    Fail "找不到更新包：$Source`n未对软件做任何改动。"
}
$sourceFull = (Resolve-Path -LiteralPath $Source).Path
if (-not (Test-Path -LiteralPath $sourceFull -PathType Container)) {
    if ([IO.Path]::GetExtension($sourceFull) -ine '.zip') {
        Fail "更新包不是 zip 文件：$sourceFull`n未对软件做任何改动。"
    }
    $sourceIsZip = $true
}

$tmp = Join-Path $env:TEMP ('pmw_update_' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $tmp | Out-Null

try {
    if (Test-Path -LiteralPath $sourceFull -PathType Container) {
        $src = $sourceFull
    } else {
        Write-Host '正在解压更新包……'
        # 先检查压缩包条目：带 .. 或绝对路径的条目可能在解压时写到目标目录之外。
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        $zip = [System.IO.Compression.ZipFile]::OpenRead($sourceFull)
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
        Expand-Archive -LiteralPath $sourceFull -DestinationPath $tmp -Force
        $entries = @(Get-ChildItem -LiteralPath $tmp)
        if ($entries.Count -eq 1 -and $entries[0].PSIsContainer) { $src = $entries[0].FullName }
        else { $src = $tmp }
    }
    # 动旧代码之前按完整清单校验新包：缺任何必需项都拒绝，避免换到一半才发现
    # 新包不完整、软件被换成半成品。
    $missing = @()
    foreach ($need in ($codeDirs + $codeFiles)) {
        if (-not (Test-Path -LiteralPath (Join-Path $src $need))) { $missing += $need }
    }
    if (-not (Test-Path -LiteralPath (Join-Path $src 'projects_ui\shell.py'))) {
        $missing += 'projects_ui\shell.py'
    }
    if ($missing.Count -gt 0) {
        Fail ("更新包内容不完整（缺少：" + ($missing -join '、') + "），未对软件做任何改动。")
    }

    # ---- 2. 等软件退出 ----
    # 软件内自动更新是「先启动本脚本、再退出软件」，脚本一启动就判「正在运行」
    # 会把自动更新卡死。先等一会儿（手动运行时也可以在这段时间里关掉软件），
    # 超时还没退才报错。
    $running = @(Get-RunningApp)
    if ($running.Count -gt 0) {
        Write-Host "软件正在运行，等待它退出（最多 $waitSeconds 秒）……" -ForegroundColor Yellow
        $deadline = (Get-Date).AddSeconds($waitSeconds)
        while ($running.Count -gt 0 -and (Get-Date) -lt $deadline) {
            Start-Sleep -Seconds 2
            $running = @(Get-RunningApp)
        }
        if ($running.Count -gt 0) {
            Fail '软件仍在运行，请先关闭软件，再重新运行本文件。未对软件做任何改动。'
        }
        Write-Host '软件已退出，继续更新。'
    }

    # ---- 3. 备份旧代码并换上新代码（整个阶段都在回滚保护内） ----
    # 备份目录名带毫秒和随机后缀：同一秒内连跑两次也不会撞名互相覆盖。
    $stamp = (Get-Date -Format 'yyyyMMdd_HHmmss_fff') + '_' + [guid]::NewGuid().ToString('N').Substring(0, 6)
    $backupRoot = Join-Path $appDir '_backup'
    $backupDir = Join-Path $backupRoot $stamp
    $reqPath = Join-Path $appDir 'requirements.txt'
    $oldReq = ''
    if (Test-Path -LiteralPath $reqPath) { $oldReq = (Get-Content -LiteralPath $reqPath -Raw) }

    $moved = @()      # 已从软件目录移进备份的旧项
    $installed = @()  # 已放进软件目录的新项（含部分复制的）
    try {
        New-Item -ItemType Directory -Path $backupDir -Force | Out-Null
        Write-Host '正在备份旧版本……'
        foreach ($d in $codeDirs) {
            $p = Join-Path $appDir $d
            if (Test-Path -LiteralPath $p) { Move-Item -LiteralPath $p -Destination $backupDir; $moved += $d }
        }
        foreach ($f in $codeFiles) {
            $p = Join-Path $appDir $f
            if (Test-Path -LiteralPath $p) { Move-Item -LiteralPath $p -Destination $backupDir; $moved += $f }
        }

        Write-Host '正在放入新版本……'
        foreach ($d in $codeDirs) {
            $installed += $d
            robocopy (Join-Path $src $d) (Join-Path $appDir $d) /E /NFL /NDL /NJH /NJS /NP | Out-Null
            if ($LASTEXITCODE -ge 8) { throw "复制 $d 失败（robocopy 返回 $LASTEXITCODE）" }
        }
        foreach ($f in $codeFiles) {
            if ($f -eq 'Update.bat') {
                # 本脚本多半是被 Update.bat 启动的，cmd 还在读那个文件：直接覆盖
                # 可能让它读到新文件中间的半截命令。新版先放成 Update.bat.new，
                # 下次双击 Start.bat 时再换上；期间先把旧版放回原处，保证
                # Update.bat 始终存在、能用。
                Copy-Item -LiteralPath (Join-Path $src $f) -Destination (Join-Path $appDir 'Update.bat.new') -Force
                $installed += 'Update.bat.new'
                $oldBat = Join-Path $backupDir 'Update.bat'
                if (Test-Path -LiteralPath $oldBat) {
                    Copy-Item -LiteralPath $oldBat -Destination $appDir -Force
                    $installed += 'Update.bat'
                } else {
                    Move-Item -LiteralPath (Join-Path $appDir 'Update.bat.new') -Destination (Join-Path $appDir 'Update.bat') -Force
                    $installed = @($installed | Where-Object { $_ -ne 'Update.bat.new' }) + 'Update.bat'
                }
            } else {
                $installed += $f
                Copy-Item -LiteralPath (Join-Path $src $f) -Destination $appDir -Force
            }
        }
        if (-not (Test-Path -LiteralPath (Join-Path $appDir 'projects_ui\shell.py'))) { throw '新版本文件不完整' }

        # ---- 4. 依赖有变化 → 更新运行环境，并写依赖记录 ----
        # 不写 req.stamp 的话，下次启动 Start.bat 会以为依赖没装过、再装一遍。
        $newReq = ''
        if (Test-Path -LiteralPath $reqPath) { $newReq = (Get-Content -LiteralPath $reqPath -Raw) }
        $py = Join-Path $appDir '_env\Scripts\python.exe'
        if (($newReq -ne $oldReq) -and (Test-Path -LiteralPath $py)) {
            Write-Host '本次更新的依赖有变化，正在更新运行环境，需要几分钟……' -ForegroundColor Yellow
            & $py -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple --timeout 20 --retries 2 -r $reqPath
            if ($LASTEXITCODE -ne 0) {
                Write-Host '主镜像安装失败，改用备用镜像重试……' -ForegroundColor Yellow
                & $py -m pip install -i https://mirrors.aliyun.com/pypi/simple --timeout 20 --retries 2 -r $reqPath
            }
            if ($LASTEXITCODE -ne 0) { throw '运行环境更新失败' }
            $stampPath = Join-Path $appDir '_env\req.stamp'
            & $py (Join-Path $appDir 'check_env.py') $reqPath $stampPath --done
            if ($LASTEXITCODE -ne 0) {
                # 记录没写上不回滚：下次启动 Start.bat 会发现不一致并自动补装，
                # 是安全的自愈路径，为它把整个更新退回去不值得。
                Write-Host '提醒：依赖记录没写上，下次启动时会自动再检查一遍依赖。' -ForegroundColor Yellow
            }
        }
    } catch {
        Write-Host ''
        Write-Host "更新过程中出错：$_" -ForegroundColor Red
        if ($moved.Count -eq 0 -and $installed.Count -eq 0) {
            Remove-Item -LiteralPath $backupDir -Recurse -Force -ErrorAction SilentlyContinue
            Fail '更新尚未开始改动文件，软件保持原样，可以继续照常使用。'
        }
        Write-Host '正在恢复为更新前的版本……'
        # 只删「已移走的旧项 + 已放入的新项」：没被动过的旧文件绝不能删。
        $restoreProblems = @()
        foreach ($item in ((@($moved) + @($installed)) | Select-Object -Unique)) {
            $p = Join-Path $appDir $item
            Remove-Item -LiteralPath $p -Recurse -Force -ErrorAction SilentlyContinue
            if (Test-Path -LiteralPath $p) { $restoreProblems += $item }
        }
        if (Test-Path -LiteralPath $backupDir) {
            foreach ($child in @(Get-ChildItem -LiteralPath $backupDir -Force)) {
                try {
                    Move-Item -LiteralPath $child.FullName -Destination $appDir -Force -ErrorAction Stop
                } catch {
                    $restoreProblems += $child.Name
                }
            }
        }
        if ($restoreProblems.Count -gt 0) {
            Fail ("恢复时有文件没能放回（" + ($restoreProblems -join '、') +
                "）。旧版本备份保留在：$backupDir`n请把该文件夹里的内容手动复制回软件目录，或联系维护人员。")
        }
        Remove-Item -LiteralPath $backupDir -Recurse -Force -ErrorAction SilentlyContinue
        Fail '已恢复为更新前的版本，可以继续照常使用。更新包已保留，可以重试。'
    }

    # ---- 5. 只保留最近几份备份 ----
    if (Test-Path -LiteralPath $backupRoot) {
        Get-ChildItem -LiteralPath $backupRoot -Directory | Sort-Object Name -Descending |
            Select-Object -Skip $keepBackups | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
    }

    # ---- 6. 清理本次用掉的更新包 ----
    # 只删放在软件目录里的那个包（自动下载/手动放进来的）；拖进来的外部文件
    # 不动。删不掉只提醒，不影响更新结果。
    if ($sourceIsZip) {
        $prefix = $appDir.TrimEnd('\') + '\'
        if ($sourceFull.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) {
            try {
                Remove-Item -LiteralPath $sourceFull -Force -ErrorAction Stop
                Write-Host "已清理用掉的更新包：$(Split-Path -Leaf $sourceFull)"
            } catch {
                Write-Host "提醒：更新包没能自动删除（$sourceFull），可以手动删掉。" -ForegroundColor Yellow
            }
        }
    }

    Write-Host ''
    Write-Host '更新完成。双击 Start.bat 打开软件。' -ForegroundColor Green
    Write-Host "旧版本已备份到：$backupDir"
}
finally {
    Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
}

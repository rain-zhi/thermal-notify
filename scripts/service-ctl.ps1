param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("start", "stop", "status")]
    [string]$Action,
    [string]$ConfigPath = ""
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
if (-not $ConfigPath) { $ConfigPath = Join-Path $Root "config.json" }
elseif (-not [System.IO.Path]::IsPathRooted($ConfigPath)) { $ConfigPath = Join-Path (Get-Location).Path $ConfigPath }
$ConfigPath = [System.IO.Path]::GetFullPath($ConfigPath)
# 与 bridge.py 保持一致：配置里的相对路径（log_dir / pid_file / archive_dir / ntfy 缓存等）
# 以配置文件所在目录为基准解析，而不是固定仓库根目录。
$ConfigDir = Split-Path -Parent $ConfigPath

$VenvPython = Join-Path $Root ".venv\Scripts\python.exe"
$BridgePy = Join-Path $Root "bridge.py"
$NtfyExe = Join-Path $Root "vendor\ntfy-server\ntfy.exe"
$LogDir = Join-Path $ConfigDir "logs"

function Write-Info([string]$msg) { Write-Host "[thermal-notify] $msg" }
function Write-Warn([string]$msg) { Write-Host "[thermal-notify] WARN: $msg" -ForegroundColor Yellow }
function Write-Err([string]$msg) { Write-Host "[thermal-notify] ERROR: $msg" -ForegroundColor Red }

function Resolve-CfgPath([string]$value) {
    if ([System.IO.Path]::IsPathRooted($value)) { return $value }
    return (Join-Path $ConfigDir $value)
}

function Get-Config {
    if (-not (Test-Path -LiteralPath $ConfigPath)) { throw "配置文件不存在: $ConfigPath" }
    $cfg = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
    return $cfg
}

function Get-NtfyPort($cfg) {
    $u = [uri]$cfg.ntfy_url
    if ($u.Port -gt 0) { return $u.Port }
    return 80
}

function Test-PortListening([int]$Port) {
    $conn = Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue | Where-Object { $_.LocalPort -eq $Port }
    return @($conn).Count -gt 0
}

function Get-OwnedProcesses([string]$Kind) {
    # 只按精确路径/命令行识别本服务启动的进程，绝不按端口/进程名误杀 8088/8089/8090。
    $all = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue)
    if ($Kind -eq "ntfy") {
        return @($all | Where-Object {
            $_.ExecutablePath -and ($_.ExecutablePath.Trim() -ieq $NtfyExe.Trim())
        })
    }
    if ($Kind -eq "watcher") {
        # Windows venv 的 python.exe 是启动器，会再拉起一个真实 python 子进程；
        # 两者命令行都含本项目的 bridge.py 绝对路径，因此按命令行精确匹配。
        $bridgePattern = [regex]::Escape($BridgePy)
        return @($all | Where-Object {
            $_.Name -match '^pythonw?\.exe$' -and $_.CommandLine -and
            ($_.CommandLine -match $bridgePattern)
        })
    }
    return @()
}

function Get-PidFileProcess([string]$PidFile, [string]$Kind) {
    if (-not (Test-Path -LiteralPath $PidFile)) { return $null }
    $text = (Get-Content -LiteralPath $PidFile -Raw -ErrorAction SilentlyContinue)
    if (-not $text -or -not ($text.Trim() -match '^\d+$')) { return $null }
    $procId = [int]$text.Trim()
    $owned = Get-OwnedProcesses $Kind | Where-Object { $_.ProcessId -eq $procId }
    return @($owned)[0]
}

function Write-PidFile([string]$PidFile, [int]$ProcessId) {
    $dir = Split-Path -Parent $PidFile
    if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    Set-Content -LiteralPath $PidFile -Value "$ProcessId" -Encoding ascii
}

function Remove-PidFile([string]$PidFile) {
    if (Test-Path -LiteralPath $PidFile) { Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue }
}

function Format-Arg([string]$arg) {
    if ($arg -match '[\s"]') { return '"' + ($arg -replace '"', '\"') + '"' }
    return $arg
}

function Wait-Health([string]$HealthUrl, [int]$TimeoutSec = 20) {
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        try {
            $r = Invoke-WebRequest -UseBasicParsing -Uri $HealthUrl -TimeoutSec 1
            if ($r.StatusCode -eq 200) {
                $j = $r.Content | ConvertFrom-Json
                if ($j.healthy -eq $true) { return $true }
            }
        } catch { }
        Start-Sleep -Milliseconds 250
    }
    return $false
}

function Wait-AckHealth([string]$HealthUrl, [int]$TimeoutSec = 15) {
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        try {
            $r = Invoke-WebRequest -UseBasicParsing -Uri $HealthUrl -TimeoutSec 1
            if ($r.StatusCode -eq 200) {
                $j = $r.Content | ConvertFrom-Json
                if ($j.ok -eq $true) { return $true }
            }
        } catch { }
        Start-Sleep -Milliseconds 250
    }
    return $false
}

function Show-Tail([string]$Path, [int]$Lines = 15) {
    if (Test-Path -LiteralPath $Path) {
        Write-Host "--- $Path (最后 $Lines 行) ---"
        Get-Content -LiteralPath $Path -Tail $Lines -Encoding UTF8 -ErrorAction SilentlyContinue | ForEach-Object { Write-Host $_ }
    }
}

function Start-Services {
    $cfg = Get-Config
    foreach ($f in @($VenvPython, $BridgePy, $NtfyExe)) {
        if (-not (Test-Path -LiteralPath $f)) { throw "缺少文件: $f" }
    }
    $LogDir = if ($cfg.log_dir) { Resolve-CfgPath ([string]$cfg.log_dir) } else { Join-Path $ConfigDir "logs" }
    $ArchiveDir = if ($cfg.archive_dir) { Resolve-CfgPath ([string]$cfg.archive_dir) } else { Join-Path $ConfigDir "data\archive" }
    $ntfyDataDir = Join-Path $ConfigDir "data\ntfy"
    foreach ($d in @($LogDir, $ArchiveDir, $ntfyDataDir)) {
        if (-not (Test-Path -LiteralPath $d)) { New-Item -ItemType Directory -Path $d -Force | Out-Null }
    }
    $ntfyPidFile = Join-Path $ConfigDir "data\ntfy.pid"
    $watcherPidFile = if ($cfg.pid_file) { Resolve-CfgPath ([string]$cfg.pid_file) } else { Join-Path $ConfigDir "data\watcher.pid" }
    $port = Get-NtfyPort $cfg
    $ntfyBase = ([string]$cfg.ntfy_url).TrimEnd("/")
    $healthUrl = "$ntfyBase/v1/health"
    $publicBase = ([string]$cfg.public_base_url).TrimEnd("/")
    $ackPort = if ($cfg.ack_port) { [int]$cfg.ack_port } else { 2587 }
    $ackPublicBase = if ($cfg.ack_public_base_url) { ([string]$cfg.ack_public_base_url).TrimEnd("/") } else { "http://127.0.0.1:$ackPort" }
    $ackHealthUrl = "http://127.0.0.1:$ackPort/health"

    if ($publicBase -match '127\.0\.0\.1|localhost|\[::1\]') {
        Write-Info "检测到回环 public_base_url=$publicBase：按 USB/adb reverse 模式运行"
        Write-Info "  手机侧需执行: adb reverse tcp:$port tcp:$port 与 adb reverse tcp:$ackPort tcp:$ackPort"
        Write-Info "  回实验室局域网请改为 http://192.168.1.100:2586 / ack_public_base_url=http://192.168.1.100:2587"
    }

    # ---- ntfy 服务端 ----
    $ntfyOwned = @(Get-OwnedProcesses "ntfy")
    if ($ntfyOwned.Count -gt 0) {
        $ntfyId = [int]$ntfyOwned[0].ProcessId
        Write-PidFile $ntfyPidFile $ntfyId
        Write-Info "ntfy 已在运行 (pid=$ntfyId)，跳过启动"
    } else {
        if (Test-PortListening $port) {
            $owner = Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue | Select-Object -First 1
            throw "端口 $port 已被其它进程占用 (pid=$($owner.OwningProcess))，不会结束它；请先排查或改 config.json 的 ntfy_url"
        }
        $cacheFile = if ($cfg.ntfy_cache_file) { Resolve-CfgPath ([string]$cfg.ntfy_cache_file) } else { Join-Path $ConfigDir "data\ntfy\cache.db" }
        $attachDir = if ($cfg.ntfy_attachment_cache_dir) { Resolve-CfgPath ([string]$cfg.ntfy_attachment_cache_dir) } else { Join-Path $ConfigDir "data\ntfy\attachments" }
        $cacheDuration = if ($cfg.ntfy_cache_duration) { [string]$cfg.ntfy_cache_duration } else { "24h" }
        foreach ($p in @((Split-Path -Parent $cacheFile), $attachDir)) {
            if (-not (Test-Path -LiteralPath $p)) { New-Item -ItemType Directory -Path $p -Force | Out-Null }
        }
        $ntfyArgs = @(
            "serve",
            "--listen-http", "0.0.0.0:$port",
            "--base-url", $publicBase,
            "--cache-file", $cacheFile,
            "--cache-duration", $cacheDuration,
            "--attachment-cache-dir", $attachDir,
            "--attachment-expiry-duration", $cacheDuration,
            "--attachment-total-size-limit", "500M"
        ) | ForEach-Object { Format-Arg $_ }
        $argLine = $ntfyArgs -join " "
        $outLog = Join-Path $LogDir "ntfy.out.log"
        $errLog = Join-Path $LogDir "ntfy.err.log"
        Write-Info "启动 ntfy: 0.0.0.0:$port base-url=$publicBase"
        $p = Start-Process -FilePath $NtfyExe -ArgumentList $argLine -WorkingDirectory $Root `
            -WindowStyle Hidden -RedirectStandardOutput $outLog -RedirectStandardError $errLog -PassThru
        $ntfyId = [int]$p.Id
        Write-PidFile $ntfyPidFile $ntfyId
        if (-not (Wait-Health $healthUrl 20)) {
            Write-Err "ntfy 健康检查失败: $healthUrl"
            Show-Tail $errLog 20
            Show-Tail $outLog 20
            if (Get-Process -Id $ntfyId -ErrorAction SilentlyContinue) { Stop-Process -Id $ntfyId -Force -ErrorAction SilentlyContinue }
            Remove-PidFile $ntfyPidFile
            throw "ntfy 启动失败"
        }
        Write-Info "ntfy 启动成功 (pid=$ntfyId)"
    }
    if (-not (Wait-Health $healthUrl 10)) {
        throw "ntfy 未通过健康检查: $healthUrl"
    }

    # ---- watcher ----
    $watcherOwned = @(Get-OwnedProcesses "watcher")
    if ($watcherOwned.Count -gt 0) {
        $child = @($watcherOwned | Where-Object { $_.ExecutablePath -ine $VenvPython })
        $pick = if ($child.Count -gt 0) { $child[0] } else { $watcherOwned[0] }
        $watcherId = [int]$pick.ProcessId
        if (-not (Test-Path -LiteralPath $watcherPidFile)) { Write-PidFile $watcherPidFile $watcherId }
        Write-Info "watcher 已在运行 (pid=$watcherId)，跳过启动"
    } else {
        $pyArgs = @("-X", "utf8", "-u", $BridgePy, "--config", $ConfigPath) | ForEach-Object { Format-Arg $_ }
        $argLine = $pyArgs -join " "
        $outLog = Join-Path $LogDir "watcher.out.log"
        $errLog = Join-Path $LogDir "watcher.err.log"
        Write-Info "启动 watcher (venv python, 后台)"
        $p = Start-Process -FilePath $VenvPython -ArgumentList $argLine -WorkingDirectory $Root `
            -WindowStyle Hidden -RedirectStandardOutput $outLog -RedirectStandardError $errLog -PassThru
        $launcherId = [int]$p.Id
        Write-PidFile $watcherPidFile $launcherId
        Start-Sleep -Milliseconds 1200
        $ownedNow = @(Get-OwnedProcesses "watcher")
        if ($ownedNow.Count -eq 0) {
            Write-Err "watcher 启动后立即退出"
            Show-Tail (Join-Path $LogDir "watcher.log") 20
            Show-Tail $errLog 20
            Remove-PidFile $watcherPidFile
            $stillNtfy = @(Get-OwnedProcesses "ntfy")
            if ($stillNtfy.Count -gt 0) {
                Write-Warn "保留正在运行的 ntfy 以便排查；可用 stop-notify.bat 一并停止"
            }
            throw "watcher 启动失败"
        }
        # watcher 自己会把真实工作进程 PID 写入 pid 文件（覆盖启动器 PID）
        $watcherId = $launcherId
        $pidText = Get-Content -LiteralPath $watcherPidFile -Raw -ErrorAction SilentlyContinue
        if ($pidText -and $pidText.Trim() -match '^\d+$' -and (@($ownedNow | Where-Object { $_.ProcessId -eq [int]$pidText.Trim() }).Count -gt 0)) {
            $watcherId = [int]$pidText.Trim()
        }
        Write-Info "watcher 启动成功 (pid=$watcherId)"
    }

    # ---- ack 服务健康检查 ----
    if (-not (Wait-AckHealth $ackHealthUrl 15)) {
        Write-Err "ack 健康检查失败: $ackHealthUrl（期望 200 且 JSON 为 {\"ok\":true}）"
        Show-Tail (Join-Path $LogDir "watcher.log") 20
        Show-Tail (Join-Path $LogDir "watcher.err.log") 20
        throw "ack 健康检查失败: $ackHealthUrl"
    }
    Write-Info "ack 健康检查通过: $ackHealthUrl"

    Write-Host ""
    Write-Info "服务已就绪"
    Write-Host "  ntfy    : pid=$ntfyId  监听 0.0.0.0:$port  base-url=$publicBase"
    Write-Host "  watcher : pid=$watcherId  config=$ConfigPath  ack 监听 0.0.0.0:$ackPort  ack-base=$ackPublicBase"
    Write-Host "  订阅地址: $publicBase/$($cfg.topic)"
    Write-Host "  确认地址: $ackPublicBase/ack/<alert_id>  (健康检查 $ackPublicBase/health)"
    Write-Host "  日志目录: $LogDir  (watcher.log / ntfy.out.log / ntfy.err.log)"
    Write-Host "  存档目录: $ArchiveDir"
    exit 0
}

function Stop-Services {
    $cfg = $null
    try {
        $cfg = Get-Config
    } catch {
        Write-Warn "读取配置失败（$($_.Exception.Message)），改用默认 PID/端口路径清理本项目进程"
    }
    $ntfyPidFile = Join-Path $ConfigDir "data\ntfy.pid"
    $watcherPidFile = if ($cfg -and $cfg.pid_file) { Resolve-CfgPath ([string]$cfg.pid_file) } else { Join-Path $ConfigDir "data\watcher.pid" }
    $stoppedAny = $false

    # 只结束精确识别的本服务进程: watcher 先停，ntfy 后停。
    foreach ($kind in @("watcher", "ntfy")) {
        $targets = @(Get-OwnedProcesses $kind)
        $pidFile = if ($kind -eq "watcher") { $watcherPidFile } else { $ntfyPidFile }
        # 若 PID 文件记录了但进程已不在，清理陈旧文件
        if ($targets.Count -eq 0) {
            if (Test-Path -LiteralPath $pidFile) { Remove-PidFile $pidFile }
            Write-Info "$kind 未在运行"
            continue
        }
        # 先停真实 python 子进程，再停 venv 启动器
        foreach ($t in @($targets | Sort-Object { $_.ExecutablePath -ieq $VenvPython })) {
            $idToStop = [int]$t.ProcessId
            try {
                Stop-Process -Id $idToStop -Force -ErrorAction Stop
                Wait-Process -Id $idToStop -Timeout 5 -ErrorAction SilentlyContinue
                Write-Info "已停止 $kind (pid=$idToStop)"
                $stoppedAny = $true
            } catch {
                if (-not (Get-Process -Id $idToStop -ErrorAction SilentlyContinue)) {
                    # 子进程退出时 venv 启动器会随之退出，属正常
                    continue
                }
                Write-Warn "停止 $kind (pid=$idToStop) 失败: $($_.Exception.Message)"
            }
        }
        Remove-PidFile $pidFile
    }
    $port = 2586
    if ($cfg) {
        try { $port = Get-NtfyPort $cfg } catch { Write-Warn "ntfy_url 无效，使用默认端口 2586 做端口检查" }
    }
    Start-Sleep -Milliseconds 300
    if (Test-PortListening $port) {
        $owner = Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue | Select-Object -First 1
        Write-Warn "端口 $port 仍有监听 (pid=$($owner.OwningProcess))，可能不是本服务启动的进程，未处理"
    } else {
        Write-Info "端口 $port 已释放"
    }
    if (-not $stoppedAny) { Write-Info "没有需要停止的 thermal-notify 进程" }
    exit 0
}

function Show-Status {
    $cfg = Get-Config
    $port = Get-NtfyPort $cfg
    $ackPort = if ($cfg.ack_port) { [int]$cfg.ack_port } else { 2587 }
    $ackPublicBase = if ($cfg.ack_public_base_url) { ([string]$cfg.ack_public_base_url).TrimEnd("/") } else { "http://127.0.0.1:$ackPort" }
    $publicBase = ([string]$cfg.public_base_url).TrimEnd("/")
    $healthUrl = ([string]$cfg.ntfy_url).TrimEnd("/") + "/v1/health"
    $ackHealthUrl = "http://127.0.0.1:$ackPort/health"
    $watchers = @(Get-OwnedProcesses "watcher")
    $ntfys = @(Get-OwnedProcesses "ntfy")
    $health = "DOWN"
    try {
        $r = Invoke-WebRequest -UseBasicParsing -Uri $healthUrl -TimeoutSec 2
        if ($r.StatusCode -eq 200) { $health = $r.Content }
    } catch { }
    $ackHealth = "DOWN"
    try {
        $r2 = Invoke-WebRequest -UseBasicParsing -Uri $ackHealthUrl -TimeoutSec 2
        if ($r2.StatusCode -eq 200) { $ackHealth = $r2.Content }
    } catch { }
    Write-Host "thermal-notify 状态"
    Write-Host "  watcher : $($watchers.Count) 个进程 (含 venv 启动器) $(@($watchers | ForEach-Object { 'pid=' + $_.ProcessId }) -join ' ')"
    Write-Host "  ntfy    : $($ntfys.Count) 个进程 $(@($ntfys | ForEach-Object { 'pid=' + $_.ProcessId }) -join ' ')"
    Write-Host "  health  : $health  ($healthUrl)"
    Write-Host "  端口 $port 监听: $(Test-PortListening $port)"
    Write-Host "  ack 端口 $ackPort 监听: $(Test-PortListening $ackPort)  health: $ackHealth  (ack-base=$ackPublicBase)"
    Write-Host "  订阅地址: $publicBase/$($cfg.topic)"
    $other = @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue | Where-Object { $_.LocalPort -in 8088, 8089, 8090 } | Sort-Object LocalPort)
    foreach ($c in $other) {
        Write-Host "  (只读参考) 端口 $($c.LocalPort) -> pid=$($c.OwningProcess) 未被本脚本管理"
    }
    exit 0
}

try {
    switch ($Action) {
        "start"  { Start-Services }
        "stop"   { Stop-Services }
        "status" { Show-Status }
    }
} catch {
    Write-Err $_.Exception.Message
    exit 1
}
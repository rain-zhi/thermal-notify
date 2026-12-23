param(
    [string]$Version = "2.38.4",
    [string]$Url = "",
    [string]$OutDir = "",
    [string]$ExpectedSha256 = "49ff1a154945c7440d8502bc75a1db18ca08151a5a94dd2909a7c69e5508d201",
    [switch]$Extract
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
if (-not $OutDir) { $OutDir = Join-Path $Root "downloads" }
if (-not $Url) {
    $Url = "https://github.com/binwiederhier/ntfy/releases/download/v$Version/ntfy_${Version}_windows_amd64.zip"
}
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
$Zip = Join-Path $OutDir "ntfy_${Version}_windows_amd64.zip"
$Part = "$Zip.part"
$Expected = if ($ExpectedSha256) { $ExpectedSha256.ToLowerInvariant() } else { "" }
if (-not (Test-Path -LiteralPath $Zip)) {
    if (Test-Path -LiteralPath $Part) { Remove-Item -LiteralPath $Part -Force -ErrorAction SilentlyContinue }
    Write-Host "Downloading $Url"
    try {
        # 先下载到 .part，校验 SHA256 通过后再原子重命名，避免留下半截/损坏的正式文件。
        Invoke-WebRequest -Uri $Url -OutFile $Part -TimeoutSec 300
        $partSha = (Get-FileHash -LiteralPath $Part -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($Expected -and $partSha -ne $Expected) {
            throw "SHA256 mismatch: expected $ExpectedSha256 got $partSha"
        }
        Move-Item -LiteralPath $Part -Destination $Zip -Force
    } catch {
        if (Test-Path -LiteralPath $Part) { Remove-Item -LiteralPath $Part -Force -ErrorAction SilentlyContinue }
        throw
    }
} else {
    Write-Host "Reuse existing zip: $Zip"
}
$len = (Get-Item -LiteralPath $Zip).Length
$sha = (Get-FileHash -LiteralPath $Zip -Algorithm SHA256).Hash.ToLowerInvariant()
Write-Host "zip=$Zip"
Write-Host "size=$len"
Write-Host "sha256=$sha"
if ($Expected -and $sha -ne $Expected) {
    Remove-Item -LiteralPath $Zip -Force -ErrorAction SilentlyContinue
    throw "SHA256 mismatch: expected $ExpectedSha256 got $sha (已删除损坏的 $Zip)"
}
if ($Extract) {
    $VendorDir = Join-Path $Root "vendor\ntfy-server"
    New-Item -ItemType Directory -Force -Path $VendorDir | Out-Null
    $Tmp = Join-Path $OutDir ("extract_" + [guid]::NewGuid().ToString("N"))
    Expand-Archive -LiteralPath $Zip -DestinationPath $Tmp -Force
    $Exe = Get-ChildItem -LiteralPath $Tmp -Recurse -Filter "ntfy.exe" | Select-Object -First 1
    if (-not $Exe) { throw "ntfy.exe not found in archive" }
    Copy-Item -Path (Join-Path $Exe.Directory.FullName "*") -Destination $VendorDir -Recurse -Force
    Remove-Item -LiteralPath $Tmp -Recurse -Force
    Write-Host "extracted to $VendorDir"
}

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
if (-not (Test-Path -LiteralPath $Zip)) {
    Write-Host "Downloading $Url"
    Invoke-WebRequest -Uri $Url -OutFile $Zip
} else {
    Write-Host "Reuse existing zip: $Zip"
}
$len = (Get-Item -LiteralPath $Zip).Length
$sha = (Get-FileHash -LiteralPath $Zip -Algorithm SHA256).Hash.ToLowerInvariant()
Write-Host "zip=$Zip"
Write-Host "size=$len"
Write-Host "sha256=$sha"
if ($ExpectedSha256 -and $sha -ne $ExpectedSha256.ToLowerInvariant()) {
    throw "SHA256 mismatch: expected $ExpectedSha256 got $sha"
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

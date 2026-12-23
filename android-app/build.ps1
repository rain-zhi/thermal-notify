param(
    [string]$JbrBin = "",
    [string]$ToolchainDir = ""
)
$ErrorActionPreference = "Stop"
$AppDir = $PSScriptRoot
$Root = Split-Path -Parent $AppDir
if (-not $JbrBin) {
    if ($env:JAVA_HOME) { $JbrBin = Join-Path $env:JAVA_HOME "bin" }
    else { throw "请通过 -JbrBin 指定 JDK 的 bin 目录，或设置 JAVA_HOME（需要 javac/keytool/java）" }
}
if (-not $ToolchainDir) {
    if ($env:ANDROID_HOME) { $ToolchainDir = $env:ANDROID_HOME }
    elseif ($env:ANDROID_SDK_ROOT) { $ToolchainDir = $env:ANDROID_SDK_ROOT }
    else { $ToolchainDir = Join-Path $Root "android-toolchain" }
}

$AndroidJar = Join-Path $ToolchainDir "platforms\android-35\android.jar"
$BtDir = Join-Path $ToolchainDir "build-tools\35.0.0"
$Aapt2 = Join-Path $BtDir "aapt2.exe"
$ZipAlign = Join-Path $BtDir "zipalign.exe"
$D8Jar = Join-Path $BtDir "lib\d8.jar"
$ApkSignerJar = Join-Path $BtDir "lib\apksigner.jar"
$Java = Join-Path $JbrBin "java.exe"
$Javac = Join-Path $JbrBin "javac.exe"
$Keytool = Join-Path $JbrBin "keytool.exe"

$BuildDir = Join-Path $AppDir "build"
$GenDir = Join-Path $BuildDir "gen"
$ClassesDir = Join-Path $BuildDir "classes"
$DexDir = Join-Path $BuildDir "dex"
$CompileRes = Join-Path $BuildDir "res.zip"
$BaseApk = Join-Path $BuildDir "base.apk"
$AlignedApk = Join-Path $BuildDir "aligned.apk"
$OutApk = Join-Path $BuildDir "thermal-alert.apk"
$LogPath = Join-Path $BuildDir "build.log"
$KeystoreDir = Join-Path $AppDir "keystore"
$Keystore = Join-Path $KeystoreDir "thermal-alert.keystore"
$StorePass = "thermalalert"
$KeyAlias = "thermalalert"

New-Item -ItemType Directory -Force -Path $BuildDir | Out-Null
Start-Transcript -Path $LogPath -Force | Out-Null
try {
    Write-Host "== thermal-alert build =="
    Write-Host "AppDir=$AppDir"
    Write-Host "ToolchainDir=$ToolchainDir"
    Write-Host "Time=$((Get-Date).ToString('o'))"
    foreach ($f in @($AndroidJar, $Aapt2, $ZipAlign, $D8Jar, $ApkSignerJar, $Java, $Javac, $Keytool)) {
        if (-not (Test-Path -LiteralPath $f)) { throw "缺少构建工具: $f" }
    }

    foreach ($d in @($GenDir, $ClassesDir, $DexDir)) {
        if (Test-Path -LiteralPath $d) { Remove-Item -LiteralPath $d -Recurse -Force }
        New-Item -ItemType Directory -Force -Path $d | Out-Null
    }
    foreach ($f in @($CompileRes, $BaseApk, $AlignedApk, $OutApk)) {
        if (Test-Path -LiteralPath $f) { Remove-Item -LiteralPath $f -Force }
    }

    # 1) 本地 keystore（仅用于本地调试签名，不放外部敏感凭据）
    if (-not (Test-Path -LiteralPath $Keystore)) {
        New-Item -ItemType Directory -Force -Path $KeystoreDir | Out-Null
        Write-Host "[1/7] keytool generate keystore: $Keystore"
        & $Keytool -genkeypair -v -keystore $Keystore -storepass $StorePass -keypass $StorePass `
            -alias $KeyAlias -keyalg RSA -keysize 2048 -validity 10000 `
            -dname "CN=ThermalAlert, OU=Local, O=Jiqigou, L=Local, ST=Local, C=CN" -noprompt
        if ($LASTEXITCODE -ne 0) { throw "keytool failed ($LASTEXITCODE)" }
    } else {
        Write-Host "[1/7] reuse keystore: $Keystore"
    }

    # 2) aapt2 compile resources
    Write-Host "[2/7] aapt2 compile"
    & $Aapt2 compile --dir (Join-Path $AppDir "res") -o $CompileRes
    if ($LASTEXITCODE -ne 0) { throw "aapt2 compile failed ($LASTEXITCODE)" }

    # 3) aapt2 link: resources + manifest + R.java
    Write-Host "[3/7] aapt2 link"
    & $Aapt2 link -o $BaseApk `
        --manifest (Join-Path $AppDir "AndroidManifest.xml") `
        -I $AndroidJar --java $GenDir `
        --min-sdk-version 26 --target-sdk-version 35 `
        --version-code 2 --version-name 1.1 `
        $CompileRes
    if ($LASTEXITCODE -ne 0) { throw "aapt2 link failed ($LASTEXITCODE)" }

    # 4) javac
    Write-Host "[4/7] javac"
    $Sources = @()
    $Sources += @(Get-ChildItem -LiteralPath (Join-Path $AppDir "src") -Recurse -Filter *.java | ForEach-Object { $_.FullName })
    $Sources += @(Get-ChildItem -LiteralPath $GenDir -Recurse -Filter *.java | ForEach-Object { $_.FullName })
    $ArgFile = Join-Path $BuildDir "javac.args"
    $ArgLines = $Sources | ForEach-Object { '"' + ($_ -replace '\\', '/') + '"' }
    Set-Content -LiteralPath $ArgFile -Value $ArgLines -Encoding UTF8
    Write-Host "  sources=$($Sources.Count)"
    & $Javac -encoding UTF-8 -source 8 -target 8 `
        -bootclasspath $AndroidJar -classpath $AndroidJar `
        -d $ClassesDir "@$ArgFile"
    if ($LASTEXITCODE -ne 0) { throw "javac failed ($LASTEXITCODE)" }

    # 5) d8 -> classes.dex
    Write-Host "[5/7] d8"
    $ClassFiles = @(Get-ChildItem -LiteralPath $ClassesDir -Recurse -Filter *.class | ForEach-Object { $_.FullName })
    Write-Host "  class files=$($ClassFiles.Count)"
    & $Java -cp $D8Jar com.android.tools.r8.D8 --release --lib $AndroidJar --min-api 26 `
        --output $DexDir @ClassFiles
    if ($LASTEXITCODE -ne 0) { throw "d8 failed ($LASTEXITCODE)" }
    $DexFile = Join-Path $DexDir "classes.dex"
    if (-not (Test-Path -LiteralPath $DexFile)) { throw "d8 未生成 $DexFile" }

    # 把 classes.dex 以不压缩方式写入 base.apk（PowerShell 7 自带 .NET ZipArchive）
    Write-Host "[5.5/7] add classes.dex into apk (stored)"
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = [System.IO.Compression.ZipFile]::Open($BaseApk, [System.IO.Compression.ZipArchiveMode]::Update)
    try {
        $old = $zip.GetEntry("classes.dex")
        if ($old) { $old.Delete() }
        $entry = $zip.CreateEntry("classes.dex", [System.IO.Compression.CompressionLevel]::NoCompression)
        $es = $entry.Open()
        try {
            $bytes = [System.IO.File]::ReadAllBytes($DexFile)
            $es.Write($bytes, 0, $bytes.Length)
        } finally {
            $es.Dispose()
        }
    } finally {
        $zip.Dispose()
    }

    # 6) zipalign
    Write-Host "[6/7] zipalign"
    & $ZipAlign -f -p 4 $BaseApk $AlignedApk
    if ($LASTEXITCODE -ne 0) { throw "zipalign failed ($LASTEXITCODE)" }

    # 7) apksigner (v2)
    Write-Host "[7/7] apksigner sign (v2)"
    & $Java -jar $ApkSignerJar sign `
        --ks $Keystore --ks-key-alias $KeyAlias `
        --ks-pass "pass:$StorePass" --key-pass "pass:$StorePass" `
        --v1-signing-enabled false --v2-signing-enabled true `
        --out $OutApk $AlignedApk
    if ($LASTEXITCODE -ne 0) { throw "apksigner sign failed ($LASTEXITCODE)" }

    Write-Host "== apksigner verify =="
    & $Java -jar $ApkSignerJar verify --verbose --print-certs $OutApk
    if ($LASTEXITCODE -ne 0) { throw "apksigner verify failed ($LASTEXITCODE)" }

    Write-Host "== aapt2 dump badging =="
    & $Aapt2 dump badging $OutApk | Select-String -Pattern "package:|sdkVersion|targetSdkVersion|application-label|uses-permission" | ForEach-Object { $_.Line }

    $hash = (Get-FileHash -LiteralPath $OutApk -Algorithm SHA256).Hash
    $size = (Get-Item -LiteralPath $OutApk).Length
    Write-Host "APK=$OutApk"
    Write-Host "SIZE=$size"
    Write-Host "SHA256=$hash"
    Set-Content -LiteralPath (Join-Path $BuildDir "build_info.txt") -Encoding UTF8 -Value @(
        "built_at=$((Get-Date).ToString('o'))"
        "apk=$OutApk"
        "size=$size"
        "sha256=$hash"
        "min_sdk=26"
        "target_sdk=35"
        "package=com.jiqigou.thermalalert"
        "signing=v2 (apksigner, keystore=$Keystore)"
    )
    Write-Host "BUILD_OK"
} catch {
    Write-Host "BUILD_FAILED: $($_.Exception.Message)" -ForegroundColor Red
    throw
} finally {
    try { Stop-Transcript | Out-Null } catch { }
}
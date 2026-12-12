# game-buddy companion APK: javac -> d8 -> aapt2 -> sign. Output gamebuddy.apk
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

$SDK   = "$env:LOCALAPPDATA\Android\Sdk"
$BT    = "$SDK\build-tools\36.0.0"
$AJAR  = "$SDK\platforms\android-36\android.jar"
$JAVAC = "E:\tools\jdk-21\bin\javac.exe"
$JAR   = "E:\tools\jdk-21\bin\jar.exe"
$KS    = "$root\gamebuddy.keystore"

if (-not (Test-Path $KS)) {
    & "E:\tools\jdk-21\bin\keytool.exe" -genkeypair -alias gb -keyalg RSA -keysize 2048 -validity 10000 `
        -keystore $KS -storepass gamebuddy123 -keypass gamebuddy123 -dname "CN=GameBuddy" | Out-Null
    Write-Host "New keystore $KS (backup to E:\my_data\)"
}

if (Test-Path out) { Remove-Item -Recurse -Force out }
New-Item -ItemType Directory -Force out\classes, out\dex | Out-Null

Write-Host "[1/5] javac"
& $JAVAC -encoding UTF-8 -source 8 -target 8 -cp $AJAR -d out\classes (Get-ChildItem -Recurse src -Filter *.java | ForEach-Object FullName)
if ($LASTEXITCODE) { throw "javac failed" }

Write-Host "[2/5] d8"
& "$BT\d8.bat" --min-api 22 --lib $AJAR --output out\dex (Get-ChildItem -Recurse out\classes -Filter *.class | ForEach-Object FullName)
if ($LASTEXITCODE) { throw "d8 failed" }

Write-Host "[3/5] aapt2 link"
& "$BT\aapt2.exe" link -o out\gamebuddy-base.apk -I $AJAR --manifest AndroidManifest.xml
if ($LASTEXITCODE) { throw "aapt2 failed" }

Write-Host "[4/5] dex + zipalign"
& $JAR uf out\gamebuddy-base.apk -C out\dex classes.dex
& "$BT\zipalign.exe" -f 4 out\gamebuddy-base.apk out\gamebuddy-aligned.apk
if ($LASTEXITCODE) { throw "zipalign failed" }

Write-Host "[5/5] sign"
& "$BT\apksigner.bat" sign --ks $KS --ks-pass pass:gamebuddy123 --key-pass pass:gamebuddy123 --out gamebuddy.apk out\gamebuddy-aligned.apk
if ($LASTEXITCODE) { throw "sign failed" }

Write-Host "Done: $root\gamebuddy.apk"
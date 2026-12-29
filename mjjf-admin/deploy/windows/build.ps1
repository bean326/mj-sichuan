param(
    [Parameter(Mandatory = $true)][string]$Python,
    [Parameter(Mandatory = $true)][string]$Caddy,
    [string]$Recognition,
    [string]$Destination,
    [string]$BuildRoot
)

$ErrorActionPreference = 'Stop'
$admin = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
if (!$Recognition) { $Recognition = Join-Path (Split-Path -Parent $admin) 'mjjf' }
if (!$Destination) { $Destination = Join-Path $admin 'release' }
$recognitionRoot = (Resolve-Path -LiteralPath $Recognition).Path
$caddyExe = (Resolve-Path -LiteralPath $Caddy).Path
$pythonExe = (Resolve-Path -LiteralPath $Python).Path
if (!$BuildRoot) { $BuildRoot = [IO.Path]::GetTempPath() }
$buildRootPath = (Resolve-Path -LiteralPath $BuildRoot).Path
$build = Join-Path $buildRootPath ('mjjf-package-' + [guid]::NewGuid().ToString('N'))
$stage = Join-Path $build 'install'
$bundle = Join-Path $build 'bundles'
New-Item -ItemType Directory -Path $stage,$bundle,$Destination -Force | Out-Null
$output = (Resolve-Path -LiteralPath $Destination).Path
$source = Join-Path $admin 'web/dist/index.html'
if (!(Test-Path -LiteralPath $source -PathType Leaf)) { throw 'Run npm run build under web before packaging.' }
$model = Join-Path $recognitionRoot 'models/score_digits.onnx'
$hash = (Get-FileHash -LiteralPath $model -Algorithm SHA256).Hash
if ($hash -ne '6d00c0f6cb49192ab1461778e27772496b408b3502aaac71d1e79be394c5599e') { throw 'FY3 模型校验失败。' }
$basePython = & $pythonExe -c 'import sys; print(sys.base_prefix)'
if ($LASTEXITCODE) { throw 'Could not locate Python runtime assets.' }
$trustPolicy = Join-Path $basePython 'Lib/codex-rejected-cas.pem'
$runtimeAssets = @()
if (Test-Path -LiteralPath $trustPolicy -PathType Leaf) { $runtimeAssets = @('--add-data',"${trustPolicy}:.") }

function Invoke-Freeze([string[]]$Arguments) {
    & $pythonExe -m PyInstaller --noconfirm --distpath $bundle --workpath (Join-Path $build 'work') --specpath $build @runtimeAssets @Arguments
    if ($LASTEXITCODE) { throw "PyInstaller failed: $LASTEXITCODE" }
}

Invoke-Freeze @('--onedir','--name','mjjf-admin','--exclude-module','pymysql','--add-data',"$admin/competition_schema.sql:.",'--add-data',"$admin/web/dist:web/dist",(Join-Path $admin 'admin_app.py'))
Invoke-Freeze @('--onedir','--name','mjjf-ocr','--collect-binaries','onnxruntime','--add-data',"${model}:models",(Join-Path $recognitionRoot 'ocr_service.py'))
Invoke-Freeze @('--onefile','--windowed','--name','mjjf-launcher',(Join-Path $PSScriptRoot 'launch_local.py'))

Copy-Item -LiteralPath (Join-Path $bundle 'mjjf-admin') -Destination (Join-Path $stage 'admin') -Recurse
Copy-Item -LiteralPath (Join-Path $bundle 'mjjf-ocr') -Destination (Join-Path $stage 'ocr') -Recurse
Copy-Item -LiteralPath (Join-Path $bundle 'mjjf-launcher.exe') -Destination $stage
foreach ($file in @('connect.html', 'connect.js', 'connect.css')) {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot $file) -Destination $stage
}
Copy-Item -LiteralPath (Join-Path $recognitionRoot 'static') -Destination (Join-Path $stage 'ocr/player-web') -Recurse
$proxy = Join-Path $stage 'proxy'
New-Item -ItemType Directory -Path $proxy | Out-Null
Copy-Item -LiteralPath $caddyExe -Destination (Join-Path $proxy 'caddy.exe')
$license = Join-Path (Split-Path -Parent $caddyExe) 'LICENSE'
if (Test-Path -LiteralPath $license -PathType Leaf) { Copy-Item -LiteralPath $license -Destination $proxy }
$payload = Join-Path $build 'payload.zip'
Push-Location -LiteralPath $stage
try {
    & $pythonExe -m zipfile -c $payload 'admin' 'ocr' 'proxy' 'mjjf-launcher.exe' 'connect.html' 'connect.js' 'connect.css'
    if ($LASTEXITCODE) { throw "Installation bundle failed: $LASTEXITCODE" }
} finally { Pop-Location }

Invoke-Freeze @('--onefile','--windowed','--name','MJJF-Site-Setup','--add-data',"${payload}:.",(Join-Path $PSScriptRoot 'install_local.py'))
$setup = Join-Path $output 'MJJF-Site-Setup.exe'
Copy-Item -LiteralPath (Join-Path $bundle 'MJJF-Site-Setup.exe') -Destination $setup -Force
$checksum = Get-FileHash -LiteralPath $setup -Algorithm SHA256
Set-Content -LiteralPath "$setup.sha256" -Value "$($checksum.Hash)  MJJF-Site-Setup.exe" -Encoding ascii
$checksum
Write-Output "Staging folder for verification: $stage"

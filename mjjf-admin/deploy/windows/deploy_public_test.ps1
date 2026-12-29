param(
    [ValidateSet('Install', 'Admin', 'Ocr', 'Front')][string]$Mode = 'Install',
    [string]$PublicIp,
    [ValidateRange(1024, 65535)][int]$HttpsPort = 32443,
    [string]$Administrator = 'organizer'
)

$ErrorActionPreference = 'Stop'
$taskNames = @('MJJF-Public-Test-Admin', 'MJJF-Public-Test-Ocr', 'MJJF-Public-Test-Front')
$ports = @(80, $HttpsPort, 8010, 8011)
$root = Join-Path $env:ProgramData 'MJJF-Public-Test'
$database = Join-Path $root 'data\events.sqlite3'
$settings = Join-Path $root 'settings.json'
$caddyfile = Join-Path $root 'Caddyfile'
$admin = Join-Path $root 'admin\mjjf-admin.exe'
$ocr = Join-Path $root 'ocr\mjjf-ocr.exe'
$front = Join-Path $root 'proxy\caddy.exe'
$playerWeb = Join-Path $root 'ocr\player-web'

if ($Mode -ne 'Install') {
    $config = Get-Content -LiteralPath $settings -Raw | ConvertFrom-Json
    $env:MJJF_ADMIN_SECRET = $config.AdminSecret
    $env:MJJF_OCR_TOKEN = $config.OcrToken
    $env:MJJF_PUBLIC_ORIGIN = $config.PublicOrigin
    $env:MJJF_OCR_ORIGIN = 'http://127.0.0.1:8011'
    $env:PYTHONUTF8 = '1'
    $env:PYTHONUNBUFFERED = '1'
    $env:PYTHONIOENCODING = 'utf-8'
    $logs = Join-Path $root 'logs'
    $outputLog = Join-Path $logs ($Mode + '.out.log')
    $errorLog = Join-Path $logs ($Mode + '.err.log')
    switch ($Mode) {
        'Admin' { $program = $admin; $arguments = "--db `"$database`" serve --behind-proxy --port 8010 --player-web `"$playerWeb`"" }
        'Ocr' { $program = $ocr; $arguments = '--port 8011 --warmup' }
        'Front' { $program = $front; $arguments = "run --config `"$caddyfile`" --adapter caddyfile" }
    }
    $child = Start-Process -FilePath $program -ArgumentList $arguments -WorkingDirectory $root -WindowStyle Hidden -RedirectStandardOutput $outputLog -RedirectStandardError $errorLog -PassThru -Wait
    exit $child.ExitCode
}

$address = $null
if ($PublicIp -notmatch '^(\d{1,3}\.){3}\d{1,3}$' -or
    ![Net.IPAddress]::TryParse($PublicIp, [ref]$address) -or $address.ToString() -ne $PublicIp) {
    throw 'Pass the server public IPv4 address with -PublicIp.'
}
$bytes = $address.GetAddressBytes()
if ($bytes[0] -in 0,10,127 -or $bytes[0] -ge 224 -or
    ($bytes[0] -eq 100 -and $bytes[1] -in (64..127)) -or
    ($bytes[0] -eq 169 -and $bytes[1] -eq 254) -or
    ($bytes[0] -eq 172 -and $bytes[1] -in (16..31)) -or
    ($bytes[0] -eq 192 -and $bytes[1] -eq 168)) {
    throw 'Use the server external IPv4 address, not a private or loopback address.'
}
if ($Administrator -cnotmatch '\A[a-z0-9_.-]{3,40}\z') { throw 'Invalid administrator username.' }
if ($HttpsPort -in 8010,8011,8443) { throw 'Choose an HTTPS port other than 8010, 8011 or 8443.' }
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
if (!$principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run this installer in an elevated PowerShell window.'
}
if ((Test-Path -LiteralPath $root) -or (Get-ScheduledTask -TaskName $taskNames -ErrorAction SilentlyContinue) -or
    (Get-NetFirewallRule -Name 'MJJF-Public-Test-HTTPS' -ErrorAction SilentlyContinue)) {
    throw 'A previous MJJF public test installation exists. Inspect it before retrying; nothing was overwritten.'
}
$listeners = @(Get-NetTCPConnection -State Listen | Where-Object { $_.LocalPort -in $ports })
if ($listeners.Count) {
    $listeners | Format-Table LocalAddress, LocalPort, OwningProcess | Out-Host
    throw 'Deployment ports already in use. No existing processes were stopped.'
}
foreach ($file in @('admin\mjjf-admin.exe', 'ocr\mjjf-ocr.exe', 'ocr\player-web\index.html', 'proxy\caddy.exe')) {
    if (!(Test-Path -LiteralPath (Join-Path $PSScriptRoot $file) -PathType Leaf)) { throw "Missing package file: $file" }
}

function New-Secret {
    $random = [Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $secret = New-Object byte[] 32
        $random.GetBytes($secret)
        return ([BitConverter]::ToString($secret) -replace '-', '').ToLowerInvariant()
    } finally { $random.Dispose() }
}

New-Item -ItemType Directory -Path $root | Out-Null
& icacls.exe $root /inheritance:r /grant:r '*S-1-5-32-544:(OI)(CI)F' '*S-1-5-18:(OI)(CI)F' '*S-1-5-19:(OI)(CI)RX' | Out-Host
if ($LASTEXITCODE) { throw 'Cannot secure the installation directory.' }
foreach ($folder in @('data', 'logs', 'certificates')) {
    $path = Join-Path $root $folder
    New-Item -ItemType Directory -Path $path | Out-Null
    & icacls.exe $path /grant:r '*S-1-5-19:(OI)(CI)M' | Out-Null
    if ($LASTEXITCODE) { throw "Cannot grant the service write access to $folder." }
}
foreach ($file in @('admin', 'ocr', 'proxy')) {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot $file) -Destination $root -Recurse
}
$runner = Join-Path $root 'deploy_public_test.ps1'
Copy-Item -LiteralPath $PSCommandPath -Destination $runner
$publicOrigin = "https://${PublicIp}:$HttpsPort"
@{ AdminSecret = (New-Secret); OcrToken = (New-Secret); PublicOrigin = $publicOrigin } | ConvertTo-Json | Set-Content -LiteralPath $settings -Encoding ASCII
$storage = (Join-Path $root 'certificates').Replace('\', '/')
@"
{
    admin off
    skip_install_trust
    auto_https disable_redirects
    https_port $HttpsPort
    default_sni $PublicIp
    servers {
        protocols h1 h2
    }
    storage file_system {
        root "$storage"
    }
}
http://$PublicIp {
    respond 404
}
$publicOrigin {
    tls {
        issuer acme {
            dir https://acme-v02.api.letsencrypt.org/directory
            profile shortlived
            disable_tlsalpn_challenge
        }
    }
    header Strict-Transport-Security "max-age=31536000"
    @private path /health /health/* /internal /internal/*
    respond @private 404
    reverse_proxy 127.0.0.1:8010
}
"@ | Set-Content -LiteralPath $caddyfile -Encoding ASCII
& $front validate --config $caddyfile --adapter caddyfile
if ($LASTEXITCODE) { throw 'Caddy configuration validation failed.' }

$env:PYTHONIOENCODING = 'utf-8'
Write-Host 'Choose the first administrator password (6-12 characters) when prompted.'
& $admin --db $database create-account $Administrator
if ($LASTEXITCODE) { throw 'Administrator setup failed. Public access is still disabled.' }

$account = (New-Object Security.Principal.SecurityIdentifier('S-1-5-19')).Translate([Security.Principal.NTAccount]).Value
$servicePrincipal = New-ScheduledTaskPrincipal -UserId $account -LogonType ServiceAccount
$trigger = New-ScheduledTaskTrigger -AtStartup
$taskSettings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 10 -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable
$shell = Join-Path $PSHOME 'powershell.exe'
function Register-MjjfTask([string]$modeName) {
    $task = 'MJJF-Public-Test-' + $modeName
    $action = New-ScheduledTaskAction -Execute $shell -Argument "-NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -File `"$runner`" -Mode $modeName" -WorkingDirectory $root
    Register-ScheduledTask -TaskName $task -Action $action -Trigger $trigger -Settings $taskSettings -Principal $servicePrincipal | Out-Null
}
Register-MjjfTask 'Admin'
Register-MjjfTask 'Ocr'
Start-ScheduledTask -TaskName 'MJJF-Public-Test-Admin'
Start-ScheduledTask -TaskName 'MJJF-Public-Test-Ocr'

$deadline = (Get-Date).AddSeconds(90)
$ready = $false
do {
    try {
        $backend = Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:8010/health/ready' -TimeoutSec 2
        $worker = Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:8011/health/ready' -TimeoutSec 2
        $ready = $backend.StatusCode -eq 204 -and $worker.StatusCode -eq 204
    } catch {
        Start-Sleep -Seconds 2
    }
} while (!$ready -and (Get-Date) -lt $deadline)
if (!$ready) { throw "Backend or OCR not ready. Public access is still disabled. Check $root\logs." }

New-NetFirewallRule -Name 'MJJF-Public-Test-HTTPS' -DisplayName 'MJJF Public Test (ACME and HTTPS)' -Direction Inbound -Action Allow -Protocol TCP -LocalPort 80,$HttpsPort -Program $front | Out-Null
Register-MjjfTask 'Front'
Start-ScheduledTask -TaskName 'MJJF-Public-Test-Front'
Write-Host "Backend and OCR passed readiness checks. Public URL: $publicOrigin/manage/"
Write-Host "Allow TCP 80 and $HttpsPort in the cloud security group; check certificate issuance in $root\logs\Front.err.log."

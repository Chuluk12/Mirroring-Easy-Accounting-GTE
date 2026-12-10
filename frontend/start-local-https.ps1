param(
  [string]$LanIp = '192.168.10.92',
  [string]$ApiTarget = 'http://127.0.0.1:5000'
)

$ErrorActionPreference = 'Stop'
$projectDir = $PSScriptRoot
$certDir = Join-Path $projectDir '.local-https'
$serverPfx = Join-Path $certDir 'server.pfx'
$passwordFile = Join-Path $certDir 'pfx-passphrase.txt'
$caDownload = Join-Path $projectDir 'public\gte-local-test-ca.cer'
$caFile = Join-Path $certDir 'gte-local-test-ca.cer'

New-Item -ItemType Directory -Path $certDir -Force | Out-Null

if (-not (Test-Path -LiteralPath $serverPfx) -or -not (Test-Path -LiteralPath $passwordFile) -or -not (Test-Path -LiteralPath $caFile)) {
  $root = New-SelfSignedCertificate `
    -Type Custom `
    -Subject 'CN=GTE Local PWA Test Root' `
    -CertStoreLocation 'Cert:\CurrentUser\My' `
    -KeyAlgorithm RSA `
    -KeyLength 2048 `
    -HashAlgorithm SHA256 `
    -KeyUsage CertSign, CRLSign, DigitalSignature `
    -KeyExportPolicy NonExportable `
    -NotAfter (Get-Date).AddYears(3) `
    -TextExtension @('2.5.29.19={critical}{text}ca=TRUE&pathlength=0')

  $server = New-SelfSignedCertificate `
    -Type Custom `
    -Subject "CN=$LanIp" `
    -Signer $root `
    -CertStoreLocation 'Cert:\CurrentUser\My' `
    -KeyAlgorithm RSA `
    -KeyLength 2048 `
    -HashAlgorithm SHA256 `
    -KeyUsage DigitalSignature, KeyEncipherment `
    -KeyExportPolicy Exportable `
    -NotAfter (Get-Date).AddYears(2) `
    -TextExtension @(
      "2.5.29.17={text}IPAddress=$LanIp&DNS=localhost",
      '2.5.29.37={text}1.3.6.1.5.5.7.3.1'
    )

  $pfxPassword = [Guid]::NewGuid().ToString('N')
  $securePassword = ConvertTo-SecureString -String $pfxPassword -AsPlainText -Force
  Export-PfxCertificate -Cert $server -FilePath $serverPfx -Password $securePassword | Out-Null
  Set-Content -LiteralPath $passwordFile -Value $pfxPassword -NoNewline -Encoding ASCII
  Export-Certificate -Cert $root -FilePath $caFile -Type CERT | Out-Null
  Copy-Item -LiteralPath $caFile -Destination $caDownload -Force
}

$env:VITE_LOCAL_HTTPS = 'true'
$env:LOCAL_API_PROXY_TARGET = $ApiTarget
Set-Location -LiteralPath $projectDir

Write-Host ''
Write-Host 'Local HTTPS PWA server starting:' -ForegroundColor Cyan
Write-Host "  https://${LanIp}:5176/qc/inpeksi-spk?pwa-dev=1"
Write-Host ''
Write-Host 'Download this root certificate from the existing HTTP server, then install it on Samsung:' -ForegroundColor Yellow
Write-Host '  http://192.168.10.92:5175/gte-local-test-ca.cer'
Write-Host 'Samsung: Settings > Security and privacy > More security settings > Install a certificate > CA certificate.'
Write-Host 'After testing, remove the user CA certificate from the same security settings page.'
Write-Host ''

& npm run dev -- --host 0.0.0.0 --port 5176 --strictPort

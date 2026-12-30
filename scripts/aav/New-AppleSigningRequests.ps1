# Windows PowerShell 5.1+. Creates two encrypted private keys locally.
# Only the .certSigningRequest files go to Apple. Never share the .key files.
[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
$git = (Get-Command git.exe -CommandType Application).Source
$root = Split-Path (Split-Path $git)
$openssl = Join-Path $root 'usr\bin\openssl.exe'
if (!(Test-Path -LiteralPath $openssl)) {
    $openssl = (Get-Command openssl.exe -CommandType Application).Source
}
$folder = Join-Path $env:LOCALAPPDATA 'AAV-Apple-N27RZ948MY'
if (Test-Path -LiteralPath $folder) {
    throw "Existing directory $folder. Keep the original keys. No files overwritten."
}
New-Item -ItemType Directory -Path $folder | Out-Null
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
& "$env:WINDIR\System32\icacls.exe" $folder /inheritance:r /grant:r ("*" + $sid + ':(OI)(CI)F') | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Unable to restrict the key directory.' }
foreach ($label in @('Apple-Distribution','Developer-ID-Application')) {
    Write-Host "Choose and save a strong new local encryption passphrase for $label."
    $key = Join-Path $folder "$label.key"
    $request = Join-Path $folder "$label.certSigningRequest"
    & $openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -aes-256-cbc -out $key
    if ($LASTEXITCODE -ne 0) { throw 'Key generation failed.' }
    Write-Host 'Re-enter that same passphrase for the request.'
    & $openssl req -new -sha256 -key $key -subj "/CN=AAV $label/O=Equality Software LTD/C=GB" -out $request
    if ($LASTEXITCODE -ne 0) { throw 'Request generation failed. Keep the key.' }
    & $openssl req -in $request -noout -verify
    if ($LASTEXITCODE -ne 0) { throw 'Request verification failed.' }
    Write-Host "Public request ready: $request"
}
Write-Host 'Keep the encrypted keys and their passphrases private. Back them up securely.'
Start-Process explorer.exe -ArgumentList ('"' + $folder + '"')

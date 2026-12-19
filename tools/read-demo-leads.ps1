#Requires -Version 7.5
# -Enroll is a one-time operation. Only the public verification key leaves Windows.
[CmdletBinding()]
param([switch]$Enroll, [switch]$AsJson)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
if (-not $IsWindows -or ($Enroll -and $AsJson)) { throw 'Use PowerShell 7 on the enrolled Windows PC.' }
$name = 'ATLAS-Demo-Leads-Reader-v1'
$provider = [System.Security.Cryptography.CngProvider]::MicrosoftSoftwareKeyStorageProvider
if (-not [System.Security.Cryptography.CngKey]::Exists($name, $provider)) {
    if (-not $Enroll) { throw 'Demo Leads signing key is unavailable for this Windows account.' }
    $params = [System.Security.Cryptography.CngKeyCreationParameters]::new()
    $params.Provider = $provider
    $params.ExportPolicy = [System.Security.Cryptography.CngExportPolicies]::None
    $params.KeyUsage = [System.Security.Cryptography.CngKeyUsages]::Signing
    $params.Parameters.Add([System.Security.Cryptography.CngProperty]::new(
        'Length', [BitConverter]::GetBytes([int]3072), [System.Security.Cryptography.CngPropertyOptions]::None))
    [System.Security.Cryptography.CngKey]::Create(
        [System.Security.Cryptography.CngAlgorithm]::Rsa, $name, $params).Dispose()
}
$key = [System.Security.Cryptography.CngKey]::Open($name, $provider)
try {
    if ($key.KeySize -ne 3072 -or $key.IsMachineKey -or [int]$key.ExportPolicy -ne 0 -or
        $key.KeyUsage -ne [System.Security.Cryptography.CngKeyUsages]::Signing) {
        throw 'Unexpected Demo signing key configuration.'
    }
    $rsa = [System.Security.Cryptography.RSACng]::new($key)
    if ($Enroll) { return [Convert]::ToBase64String($rsa.ExportSubjectPublicKeyInfo()) }
    $origin = 'https://demo.atlasscheduling.com'
    $url = "$origin/leads/sheet"
    $timestamp = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
    $nonce = [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(32)).ToLowerInvariant()
    $message = [Text.Encoding]::UTF8.GetBytes("POST $url`n$timestamp`n$nonce")
    $signature = $rsa.SignData($message, [Security.Cryptography.HashAlgorithmName]::SHA256,
        [Security.Cryptography.RSASignaturePadding]::Pkcs1)
} finally {
    if ($rsa) { $rsa.Dispose() }
    $key.Dispose()
}
$body = @{ timestamp = $timestamp; nonce = $nonce; signature = [Convert]::ToBase64String($signature) }
$response = Invoke-WebRequest -Uri $url -Method Post -ContentType 'application/json' -Headers @{ Origin = $origin } `
    -Body (ConvertTo-Json $body -Compress) -MaximumRedirection 0 -TimeoutSec 30 -SkipHttpErrorCheck
if ($response.StatusCode -ne 200 -or $response.Headers['Content-Type'][0] -notlike 'application/json*') {
    throw "Demo Leads export failed (HTTP $($response.StatusCode))."
}
$data = $response.Content | ConvertFrom-Json -DateKind String
if ($data.leads -isnot [array] -or ($data.PSObject.Properties.Name -join ',') -cne 'leads') {
    throw 'Unexpected Demo response.'
}
$seen = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
foreach ($row in $data.leads) {
    if (($row.PSObject.Properties.Name -join ',') -cne 'email,first_verified,last_verified,visits,contact_permission,contact_opt_in_at' -or
        $row.email -isnot [string] -or $row.email -notmatch '^[!-~]+@[a-z0-9.-]+$' -or
        -not $seen.Add($row.email.Trim()) -or $row.visits -isnot [long] -or $row.visits -lt 1 -or
        $row.contact_permission -isnot [bool] -or $row.contact_permission -ne ($null -ne $row.contact_opt_in_at)) {
        throw 'Invalid or duplicate Demo Leads data.'
    }
    $stamps = @($row.first_verified, $row.last_verified)
    if ($row.contact_permission) { $stamps += $row.contact_opt_in_at }
    foreach ($stamp in $stamps) {
        if ($stamp -isnot [string] -or $stamp -notmatch '^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$') { throw 'Invalid verification time.' }
    }
}
if ($AsJson) { return $response.Content }
Write-Output "Verified Demo Leads connection. Unique addresses: $($data.leads.Count)"

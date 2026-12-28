# Verifies a downloaded Windows native payload before it is staged: the
# archive bytes must match the expected SHA-256 digest and carry a build
# provenance attestation that verifies for this repository.
#
# Dot-source this file, then call Assert-WindowsPayloadVerified.

function Assert-WindowsPayloadVerified {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)] [string]$ArchivePath,
        [Parameter(Mandatory)] [AllowEmptyString()] [string]$ExpectedSha256,
        [Parameter(Mandatory)] [string]$Repository
    )
    $ErrorActionPreference = 'Stop'
    if (-not (Test-Path -LiteralPath $ArchivePath -PathType Leaf)) {
        throw "windows-native-artifacts.zip is missing: $ArchivePath"
    }
    $expected = "$ExpectedSha256".Trim().ToLowerInvariant()
    if ($expected -notmatch '^[a-f0-9]{64}$') {
        throw "payload_sha256 input is required for a non-dry-run build and must be a 64-character SHA-256 digest; got '$expected'"
    }
    $actual = (Get-FileHash -Algorithm SHA256 -LiteralPath $ArchivePath).Hash.ToLowerInvariant()
    if ($actual -ne $expected) {
        throw "windows-native-artifacts.zip digest mismatch: expected $expected, got $actual"
    }
    $attestationOutput = (& gh attestation verify $ArchivePath --repo $Repository 2>&1 | Out-String)
    if ($LASTEXITCODE -ne 0) {
        throw "gh attestation verify failed for windows-native-artifacts.zip (exit $LASTEXITCODE): the payload carries no verifiable build provenance attestation. $($attestationOutput.Trim())"
    }
    Write-Information -MessageData "PASS: windows-native-artifacts.zip matches $actual and carries a verified build provenance attestation." -InformationAction Continue
    return $actual
}

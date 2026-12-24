# Installs the pinned Inno Setup compiler recorded in
# scripts/bundle-versions-windows.env: download, verify the SHA-256 before
# running it, install silently, and prove the resolved compiler reports the
# pinned engine version. Never trust a runner-preinstalled compiler or a
# floating Chocolatey package.
#
# Dot-source this file, then call Install-PinnedInnoSetup.

function Read-InnoSetupPin {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)] [string]$PinsPath,
        [Parameter(Mandatory)] [string]$Name
    )
    $values = @()
    foreach ($line in (Get-Content -LiteralPath $PinsPath)) {
        $trimmed = $line.Trim()
        if (-not $trimmed -or $trimmed.StartsWith('#')) { continue }
        if ($trimmed.StartsWith($Name + '=')) { $values += $trimmed.Substring($Name.Length + 1) }
    }
    if ($values.Count -ne 1) {
        throw "Expected exactly one $Name pin in $PinsPath, found $($values.Count)"
    }
    return $values[0]
}

function Assert-InnoSetupInstallerDigest {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)] [string]$Path,
        [Parameter(Mandatory)] [string]$ExpectedSha256
    )
    if ($ExpectedSha256 -notmatch '^[a-f0-9]{64}$') {
        throw "Invalid INNO_SETUP_SHA256 pin: $ExpectedSha256"
    }
    $actualSha256 = (Get-FileHash -Algorithm SHA256 -LiteralPath $Path).Hash.ToLowerInvariant()
    if ($actualSha256 -ne $ExpectedSha256) {
        throw "Inno Setup installer SHA-256 mismatch: expected $ExpectedSha256, got $actualSha256"
    }
    return $actualSha256
}

function Find-InnoSetupCompiler {
    [CmdletBinding()]
    param()
    foreach ($programFiles in @(${env:ProgramFiles(x86)}, $env:ProgramFiles)) {
        if ($programFiles) {
            $candidate = Join-Path $programFiles 'Inno Setup 6\ISCC.exe'
            if (Test-Path -LiteralPath $candidate -PathType Leaf) {
                return $candidate
            }
        }
    }
    $found = Get-Command -Name 'ISCC.exe' -ErrorAction SilentlyContinue
    if ($found) {
        return $found.Source
    }
    return $null
}

function Assert-InnoSetupCompilerVersion {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)] [string]$IsccPath,
        [Parameter(Mandatory)] [string]$ExpectedVersion
    )
    # ISCC.exe's embedded version resource is 0.0.0.0 in the official Inno
    # Setup releases, so prove the version from the compiler engine itself:
    # compile a minimal throwaway script and require its reported engine
    # version to equal the pin exactly.
    $tempRoot = if ($env:RUNNER_TEMP) { $env:RUNNER_TEMP } else { [System.IO.Path]::GetTempPath() }
    $probeId = [guid]::NewGuid().ToString('N')
    $probeDir = Join-Path $tempRoot "inno-setup-version-probe-$probeId"
    $probeScript = Join-Path $probeDir 'version-probe.iss'
    New-Item -ItemType Directory -Force -Path $probeDir | Out-Null
    $probeContent = @"
[Setup]
AppName=Version Probe
AppVersion=1.0.0
DefaultDirName={tmp}\iscc-version-probe
OutputDir=$probeDir
OutputBaseFilename=version-probe
Uninstallable=no
"@
    try {
        Set-Content -LiteralPath $probeScript -Value $probeContent -Encoding ASCII
        $probeOutput = (& $IsccPath $probeScript 2>&1 | Out-String)
        $probeExit = $LASTEXITCODE
    } finally {
        Remove-Item -LiteralPath $probeDir -Recurse -Force -ErrorAction SilentlyContinue
    }
    if ($probeExit -ne 0) {
        throw "Inno Setup version probe compile exited ${probeExit}: $probeOutput"
    }
    if ($probeOutput -notmatch ('Compiler engine version:.*\b' + [regex]::Escape($ExpectedVersion) + '\b')) {
        throw "Inno Setup version mismatch: expected pinned $ExpectedVersion, compiler reported: $($probeOutput.Trim())"
    }
    return ([regex]::Match($probeOutput, 'Compiler engine version:[^\r\n]*')).Value.Trim()
}

function Install-PinnedInnoSetup {
    [CmdletBinding()]
    param(
        [string]$PinsPath = 'scripts/bundle-versions-windows.env'
    )
    $ErrorActionPreference = 'Stop'
    $expectedVersion = Read-InnoSetupPin -PinsPath $PinsPath -Name 'INNO_SETUP_VERSION'
    $installerUrl = Read-InnoSetupPin -PinsPath $PinsPath -Name 'INNO_SETUP_URL'
    $expectedSha256 = Read-InnoSetupPin -PinsPath $PinsPath -Name 'INNO_SETUP_SHA256'
    if ($installerUrl -notmatch '^https://') {
        throw "Invalid INNO_SETUP_URL pin: $installerUrl"
    }
    $tempRoot = if ($env:RUNNER_TEMP) { $env:RUNNER_TEMP } else { [System.IO.Path]::GetTempPath() }
    $installerPath = Join-Path $tempRoot "innosetup-$expectedVersion.exe"
    Invoke-WebRequest -Uri $installerUrl -OutFile $installerPath -UseBasicParsing
    $actualSha256 = Assert-InnoSetupInstallerDigest -Path $installerPath -ExpectedSha256 $expectedSha256
    $installProcess = Start-Process -FilePath $installerPath -ArgumentList @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/SP-') -Wait -PassThru
    if ($installProcess.ExitCode -ne 0) {
        throw "Inno Setup silent install exited $($installProcess.ExitCode)"
    }
    $isccPath = Find-InnoSetupCompiler
    if (-not $isccPath) {
        throw 'ISCC.exe is not available after the pinned Inno Setup install: it is not under Program Files\Inno Setup 6 or on PATH.'
    }
    $engineVersion = Assert-InnoSetupCompilerVersion -IsccPath $isccPath -ExpectedVersion $expectedVersion
    Write-Information -MessageData "ISCC: $isccPath (pinned $expectedVersion; sha256 $actualSha256; $engineVersion)" -InformationAction Continue
    Add-Content -Path $env:GITHUB_PATH -Value (Split-Path -Parent $isccPath)
    Add-Content -Path $env:GITHUB_ENV -Value "INNO_SETUP_VERSION=$expectedVersion"
    Add-Content -Path $env:GITHUB_ENV -Value "INNO_SETUP_SHA256=$actualSha256"
}

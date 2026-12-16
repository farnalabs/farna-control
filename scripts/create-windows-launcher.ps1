#!/usr/bin/env pwsh
# Validate the Windows native-launcher contract.
#
# This helper never manufactures a fake PE: it only inspects a binary that
# already exists. Two modes, so the dry-run CI step (where no native Windows
# runtime exists yet) and the real packaging path can both be honest:
#
#   default         Validate the output path shape, then report whether a native
#                   binary is present. When it is absent the helper prints a loud
#                   SKIP and exits 0 without creating anything, so the dry-run
#                   step can assert "no fake executable was created". Packaging
#                   itself stays fail-closed in .github/workflows/windows-installer.yml.
#
#   -RequireBinary  Fail closed when the binary is absent, then execute it and
#                   verify every command the installer depends on. Use this only
#                   where a real native runtime is guaranteed to exist.

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^\d+\.\d+\.\d+$')]
    [string]$Version,

    [Parameter(Mandatory = $true)]
    [ValidateNotNullOrEmpty()]
    [string]$OutputPath,

    [Parameter(Mandatory = $false)]
    [switch]$RequireBinary,

    # Optional staged bundle root. When supplied, validate the bundled MXC
    # executor tree (FAR-3318) at <BundleRoot>\mxc using the artefact's
    # build-info.json: the executor and every pinned asset the manifest lists
    # must be present, along with LICENSE, SHA256SUMS and build-info.json.
    [Parameter(Mandatory = $false)]
    [string]$BundleRoot
)

$ErrorActionPreference = 'Stop'

if ([System.IO.Path]::GetExtension($OutputPath) -ne '.exe') {
    throw "Windows launcher output must be a native .exe path: $OutputPath"
}

$requiredCommands = @('start', 'stop', 'status', 'doctor', 'support', 'version', 'env', 'logs')

if (-not (Test-Path -LiteralPath $OutputPath -PathType Leaf)) {
    if ($RequireBinary) {
        throw "Windows launcher binary not found at $OutputPath"
    }
    Write-Output "SKIP: no native Windows launcher binary at $OutputPath."
    Write-Output "SKIP: runtime contract checks ($($requiredCommands -join ', ')) were not exercised."
    Write-Output "SKIP: this helper never creates a binary; packaging stays fail-closed in the workflow."
    # return, not exit: the caller is usually a CI step in the same pwsh session.
    return
}

Write-Output "Validating Windows launcher contract for version $Version..."

# Test that the binary runs and shows help
$helpResult = & $OutputPath --help 2>&1
if ($LASTEXITCODE -ne 0) {
    throw "Windows launcher --help failed with exit code ${LASTEXITCODE}: $helpResult"
}

# PowerShell -notmatch over the captured native output array filters line by
# line and is truthy whenever any line lacks the pattern (FAR-2346), so flatten
# the multi-line help into one string before matching.
$helpText = $helpResult -join "`n"

$missingCommands = @()
foreach ($cmd in $requiredCommands) {
    if ($helpText -notmatch "\b$cmd\b") {
        $missingCommands += $cmd
    }
}
if ($missingCommands.Count -gt 0) {
    throw "Windows launcher missing required commands: $($missingCommands -join ', ')"
}

# Validate doctor --report flag exists
$doctorHelp = & $OutputPath doctor --help 2>&1
if ($LASTEXITCODE -ne 0) {
    throw "Windows launcher doctor --help failed with exit code ${LASTEXITCODE}: $doctorHelp"
}
$doctorHelpText = $doctorHelp -join "`n"
if ($doctorHelpText -notmatch '--report') {
    throw "Windows launcher doctor command missing --report flag"
}

# Validate support command exists
$supportHelp = & $OutputPath support --help 2>&1
if ($LASTEXITCODE -ne 0) {
    throw "Windows launcher support --help failed with exit code ${LASTEXITCODE}: $supportHelp"
}

if ($BundleRoot) {
    $mxcDir = Join-Path $BundleRoot 'mxc'
    $buildInfoPath = Join-Path $mxcDir 'build-info.json'
    if (-not (Test-Path -LiteralPath $buildInfoPath -PathType Leaf)) {
        throw "Staged bundle is missing the MXC provenance manifest: $buildInfoPath"
    }
    $buildInfo = Get-Content -LiteralPath $buildInfoPath -Raw | ConvertFrom-Json
    if ($buildInfo.platform -ne 'windows-x64') {
        throw "Staged bundle MXC payload is for platform '$($buildInfo.platform)', expected 'windows-x64'"
    }
    $expectedExecutor = 'wxc-exec.exe'
    if ($buildInfo.executor -ne $expectedExecutor) {
        throw "Staged bundle MXC executor is '$($buildInfo.executor)', expected '$expectedExecutor'"
    }
    $requiredMxc = @($expectedExecutor)
    foreach ($asset in @($buildInfo.assets)) {
        if ($asset -and $asset.name) { $requiredMxc += [string]$asset.name }
    }
    $requiredMxc += @('LICENSE', 'SHA256SUMS', 'build-info.json')
    foreach ($name in ($requiredMxc | Select-Object -Unique)) {
        $path = Join-Path $mxcDir $name
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
            throw "Staged bundle MXC tree is missing $name`: $path"
        }
        if ((Get-Item -LiteralPath $path).Length -eq 0) {
            throw "Staged bundle MXC file is empty: $path"
        }
    }
    Write-Output "Bundled MXC executor contract validated: $mxcDir\$expectedExecutor"
}

Write-Output "Windows native runtime contract validated for version $Version."
Write-Output "All required commands present: $($requiredCommands -join ', ')"
Write-Output "doctor --report flag verified"
Write-Output "support command verified"

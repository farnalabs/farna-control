#!/usr/bin/env pwsh
param(
    [ValidateSet('msvc', 'clang-cl')]
    [string]$Compiler = 'msvc',
    [string]$OutputPath = 'modulo.exe',
    [switch]$Debug
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

function Copy-DirectoryContents {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)] [string]$Source,
        [Parameter(Mandatory)] [string]$Destination
    )

    # Merge the source's children into the destination. Copying the source
    # directory itself into an existing directory nests it (src/src), so every
    # payload is staged by piping its children instead. Re-staging into an
    # existing tree overwrites files in place and is therefore idempotent.
    $separator = [System.IO.Path]::DirectorySeparatorChar
    $sourcePath = (Get-Item -LiteralPath $Source -Force).FullName
    $destinationPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Destination)
    $comparison = if ($separator -eq '\') { [System.StringComparison]::OrdinalIgnoreCase } else { [System.StringComparison]::Ordinal }
    $sourceKey = $sourcePath.TrimEnd([char[]]@('\', '/'))
    $destinationKey = $destinationPath.TrimEnd([char[]]@('\', '/'))
    if ([string]::Equals($sourceKey, $destinationKey, $comparison)) {
        # Source already is the destination (e.g. re-staging in place); nothing to copy.
        return
    }
    New-Item -ItemType Directory -Force -Path $destinationPath | Out-Null
    Get-ChildItem -LiteralPath $sourcePath -Force | Copy-Item -Destination $destinationPath -Recurse -Force
}

function Copy-OptionalVcRuntimeDlls {
    [CmdletBinding()]
    param([Parameter(Mandatory)] [string]$StagePath)
    # The VC runtime DLLs are staged only when the PBS tree ships them (a clean
    # host may lack them), and their output contract is conditional: if the
    # source existed, the copy must exist too. Keeping the copy and its proof
    # together here keeps Invoke-WindowsBundleStaging within the cognitive
    # complexity budget (powershelldre:S3776).
    foreach ($vcruntimeDll in @('vcruntime140.dll', 'vcruntime140_1.dll')) {
        $source = Join-Path $StagePath "runtime/python/$vcruntimeDll"
        if (-not (Test-Path -LiteralPath $source -PathType Leaf)) { continue }
        $destination = Join-Path $StagePath "runtime/bin/$vcruntimeDll"
        Copy-Item -LiteralPath $source -Destination $destination -Force
        if (-not (Test-Path -LiteralPath $destination -PathType Leaf)) { throw "Bundle staging output missing: runtime/bin/$vcruntimeDll" }
    }
}

function Invoke-WindowsBundleStaging {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)] [string]$StagePath,
        [Parameter(Mandatory)] [string]$PythonRoot,
        [Parameter(Mandatory)] [string]$BackendSource,
        [Parameter(Mandatory)] [string]$SitePackagesSource,
        [Parameter(Mandatory)] [string]$FrontendDistSource,
        [Parameter(Mandatory)] [string]$LauncherPath,
        # Release version recorded in modulo-runtime.json; omitted when unknown.
        [string]$Version,
        [switch]$PreserveExisting
    )

    $ErrorActionPreference = 'Stop'
    if (-not $PreserveExisting -and (Test-Path -LiteralPath $StagePath)) { Remove-Item -LiteralPath $StagePath -Recurse -Force }
    New-Item -ItemType Directory -Force -Path (Join-Path $StagePath 'runtime/python'), (Join-Path $StagePath 'runtime/python/Lib/site-packages'), (Join-Path $StagePath 'runtime/bin'), (Join-Path $StagePath 'backend'), (Join-Path $StagePath 'frontend-dist'), (Join-Path $StagePath 'bin') | Out-Null
    # python3.dll is the CPython stable-ABI forwarder. It is REQUIRED, not
    # optional: the abi3 wheels in site-packages (cryptography's _rust) link it,
    # so a PBS tree without it produces a bundle whose extensions cannot load.
    # Failing here keeps the break at staging instead of on the operator's host.
    foreach ($required in @(
        (Join-Path $PythonRoot 'python.exe'),
        (Join-Path $PythonRoot 'python312.dll'),
        (Join-Path $PythonRoot 'python3.dll'),
        $BackendSource,
        $SitePackagesSource,
        $FrontendDistSource,
        $LauncherPath
    )) {
        if (-not (Test-Path -LiteralPath $required)) { throw "Bundle staging input missing: $required" }
    }
    Copy-DirectoryContents -Source $PythonRoot -Destination (Join-Path $StagePath 'runtime/python')
    Copy-DirectoryContents -Source $BackendSource -Destination (Join-Path $StagePath 'backend/src')
    Copy-DirectoryContents -Source $SitePackagesSource -Destination (Join-Path $StagePath 'runtime/python/Lib/site-packages')
    Copy-DirectoryContents -Source $FrontendDistSource -Destination (Join-Path $StagePath 'frontend-dist')
    Copy-Item -LiteralPath $LauncherPath -Destination (Join-Path $StagePath 'bin/modulo.exe') -Force
    # The launcher invokes runtime\bin\python3.exe; provide both interpreter entry points.
    Copy-Item -LiteralPath (Join-Path $StagePath 'runtime/python/python.exe') -Destination (Join-Path $StagePath 'runtime/bin/python3.exe') -Force
    Copy-Item -LiteralPath (Join-Path $StagePath 'runtime/python/python312.dll') -Destination (Join-Path $StagePath 'runtime/bin/python312.dll') -Force
    # FAR-3120: extension-module dependency search is the .pyd directory, the
    # application directory (runtime\bin, where python3.exe lives) and System32 -
    # never PATH (CPython, "Finding modules" / DLL search since 3.8). cryptography
    # ships the abi3 wheel, so _rust.pyd links the stable-ABI forwarder
    # python3.dll, which is not in any of those directories unless we put it
    # there. pydantic_core and asyncpg build cp312 wheels that link python312.dll
    # (present), which is why only _rust fails. Stage python3.dll beside the
    # interpreter, and the VC runtime DLLs when the PBS tree carries them (a
    # clean host may lack them). Everything that lands in runtime/bin is added to
    # the input/output contracts above and below so this can never silently regress.
    Copy-Item -LiteralPath (Join-Path $StagePath 'runtime/python/python3.dll') -Destination (Join-Path $StagePath 'runtime/bin/python3.dll') -Force
    Copy-OptionalVcRuntimeDlls -StagePath $StagePath
    foreach ($required in @(
        (Join-Path $StagePath 'runtime/python/python.exe'),
        (Join-Path $StagePath 'runtime/python/python312.dll'),
        (Join-Path $StagePath 'runtime/bin/python3.exe'),
        (Join-Path $StagePath 'runtime/bin/python312.dll'),
        (Join-Path $StagePath 'runtime/bin/python3.dll'),
        (Join-Path $StagePath 'backend/src'),
        (Join-Path $StagePath 'runtime/python/Lib/site-packages'),
        (Join-Path $StagePath 'frontend-dist'),
        (Join-Path $StagePath 'bin/modulo.exe')
    )) {
        if (-not (Test-Path -LiteralPath $required)) { throw "Bundle staging output missing: $required" }
    }
    # deploy/windows/modulo.iss requires this marker at the bundle root and
    # nothing else writes it. "contract" is the field scripts/test-windows-installer.ps1
    # pins; the .iss only checks that the file exists.
    $marker = [ordered]@{ contract = 'native-windows-v1'; arch = 'amd64' }
    if ($Version) { $marker['version'] = $Version }
    $markerPath = Join-Path $StagePath 'modulo-runtime.json'
    [System.IO.File]::WriteAllText($markerPath, (($marker | ConvertTo-Json -Compress) + "`n"), (New-Object System.Text.UTF8Encoding($false)))
    if (-not (Test-Path -LiteralPath $markerPath -PathType Leaf)) { throw "Bundle staging output missing: $markerPath" }
    return $StagePath
}

function Invoke-WindowsLauncherBuild {
    $sourceFile = Join-Path $PSScriptRoot 'modulo-launcher.c'
    if (-not (Test-Path -LiteralPath $sourceFile -PathType Leaf)) { throw "Source file not found: $sourceFile" }
    $compilerExe = if ($Compiler -eq 'msvc') { 'cl.exe' } else { 'clang-cl.exe' }
    $compiler = Get-Command $compilerExe -ErrorAction SilentlyContinue
    if ($null -eq $compiler) { throw "Compiler '$compilerExe' not found in PATH." }
    # /wd4711: informational auto-inline note; /wd5045: informational Spectre
    # mitigation hint. Both are emitted under /Wall and would fail /WX.
    $flags = @('/nologo', '/Wall', '/WX', '/wd4201', '/wd4214', '/wd4115', '/wd4514', '/wd4711', '/wd5045')
    $flags += if ($Debug) { @('/Od', '/Zi', '/MDd') } else { @('/O2', '/MD') }
    $buildArgs = $flags + @("/Fe:$OutputPath", $sourceFile)
    & $compiler.Source @buildArgs
    if ($LASTEXITCODE -ne 0) { throw "Compilation failed with exit code $LASTEXITCODE" }
    if (-not (Test-Path -LiteralPath $OutputPath -PathType Leaf)) { throw "Output file not created: $OutputPath" }
    # The message goes to the information stream so a caller's pipeline output is
    # untouched; -InformationAction Continue keeps it visible in the CI log,
    # where the default SilentlyContinue preference would swallow it.
    Write-Information -MessageData "Built $OutputPath with $compilerExe" -InformationAction Continue
}

if ($MyInvocation.InvocationName -ne '.') {
    Invoke-WindowsLauncherBuild
}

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
    $runtimeBin = Join-Path $StagePath 'runtime/bin'
    Copy-Item -LiteralPath (Join-Path $StagePath 'runtime/python/python.exe') -Destination (Join-Path $runtimeBin 'python3.exe') -Force
    # FAR-3167: CPython loads an extension module (.pyd) with
    # LOAD_LIBRARY_SEARCH_DEFAULT_DIRS | LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR, so a
    # .pyd's dependent DLLs resolve from the APPLICATION directory (the directory
    # of the running interpreter) and the .pyd's own directory - never from
    # PYTHONHOME or PATH. The launcher runs runtime\bin\python3.exe, so
    # runtime\bin is the application directory. PBS ships python3.dll and the
    # MSVC CRT (vcruntime140*.dll) at the Python root; an abi3 extension such as
    # cryptography's _rust.pyd imports python3.dll, and other MSVC-built .pyds
    # import VCRUNTIME140.dll. Previously only python312.dll was copied beside
    # the interpreter, so those two were unreachable and the staged launcher
    # failed with "DLL load failed while importing _rust". Mirror every
    # root-level runtime DLL beside the interpreter (the Python root is
    # validated above, so this cannot silently copy nothing).
    foreach ($runtimeDll in @(Get-ChildItem -LiteralPath $PythonRoot -File -Filter '*.dll')) {
        Copy-Item -LiteralPath $runtimeDll.FullName -Destination $runtimeBin -Force
    }
    # Assert the mirroring itself: every root-level DLL the Python tree ships
    # must now sit beside the interpreter. The real pinned PBS tree carries
    # python3.dll and vcruntime140*.dll, so this fails loudly if a future layout
    # stops them being copied; the staged-runtime import (Test-WindowsStagedRuntime)
    # is the end-to-end proof that they are reachable.
    foreach ($rootDll in @(Get-ChildItem -LiteralPath $PythonRoot -File -Filter '*.dll')) {
        $mirrored = Join-Path $runtimeBin $rootDll.Name
        if (-not (Test-Path -LiteralPath $mirrored -PathType Leaf)) { throw "Bundle staging output missing mirrored runtime DLL: $mirrored" }
    }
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

function Test-WindowsStagedRuntime {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)] [string]$StagePath
    )

    # Proves the staged bundle actually runs, not merely that files are present.
    # The import goes through runtime\bin\python3.exe - the interpreter entry
    # point the launcher spawns - so it exercises the same Windows DLL search
    # that loads extension modules. FAR-3167 shipped a bundle whose
    # cryptography _rust.pyd could not find python3.dll / VCRUNTIME140.dll
    # because they lived only in runtime\python; this import fails on that
    # layout and passes once the root DLLs are mirrored into runtime\bin.
    $ErrorActionPreference = 'Stop'
    $pythonExe = Join-Path $StagePath 'runtime/bin/python3.exe'
    $pythonHome = Join-Path $StagePath 'runtime/python'
    # Discover the shipped launcher by extension rather than naming it, so this
    # assertion tracks the artefact and does not hard-code a product string.
    $launchers = @(Get-ChildItem -LiteralPath (Join-Path $StagePath 'bin') -File -Filter '*.exe')
    if ($launchers.Count -ne 1) {
        throw "Staged bin directory must hold exactly one launcher executable, found $($launchers.Count)."
    }
    $launcher = $launchers[0].FullName
    foreach ($required in @($pythonExe, $launcher, (Join-Path $StagePath 'runtime/bin/python3.dll'))) {
        if (-not (Test-Path -LiteralPath $required -PathType Leaf)) { throw "Staged runtime missing required file: $required" }
    }

    $previousHome = $env:PYTHONHOME
    $previousPath = $env:PATH
    try {
        # Mirror the launcher's environment: PYTHONHOME points at the PBS tree
        # and runtime\bin leads PATH. PYTHONHOME alone does not add a DLL search
        # directory (CPython only registers the directory holding pythonXY.dll),
        # so this import genuinely depends on the staged layout, not the host.
        $env:PYTHONHOME = $pythonHome
        $env:PATH = (Join-Path $StagePath 'runtime/bin') + [System.IO.Path]::PathSeparator + $env:PATH
        $importOutput = & $pythonExe -c "from cryptography.fernet import Fernet; print('cryptography.fernet import OK')" 2>&1
        $importExit = [int]$LASTEXITCODE
    } finally {
        # Windows PowerShell 5.1 and pwsh differ on assigning $null to an env
        # var, so remove an originally-unset variable explicitly.
        if ($null -eq $previousHome) { Remove-Item -Path Env:PYTHONHOME -ErrorAction SilentlyContinue } else { $env:PYTHONHOME = $previousHome }
        if ($null -eq $previousPath) { Remove-Item -Path Env:PATH -ErrorAction SilentlyContinue } else { $env:PATH = $previousPath }
    }
    if ($importExit -ne 0) {
        throw "Staged runtime cannot import cryptography.fernet (exit $importExit): $(($importOutput | Out-String).Trim())"
    }

    # The launcher itself imports farna.cli.main -> cryptography.fernet, so
    # --help is the end-to-end proof through the shipped binary. Click always
    # renders a "Usage:" banner, so that is what a successful run must contain.
    $help = & $launcher --help 2>&1
    $helpExit = [int]$LASTEXITCODE
    if ($helpExit -ne 0 -or ($help -notmatch 'Usage')) {
        throw "Staged launcher --help failed: exit=$helpExit output=$(($help | Out-String).Trim())"
    }
    return $true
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

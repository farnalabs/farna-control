#!/usr/bin/env pwsh
param(
    [ValidateSet('msvc', 'clang-cl')]
    [string]$Compiler = 'msvc',
    [string]$OutputPath = 'modulo.exe',
    [switch]$Debug
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

# The canonical Redis-compatible executable the Windows bundle must expose.
# farna.launcher.entry.WINDOWS_REQUIRED_BUNDLED_BINARIES resolves ``GarnetServer``
# out of the bundle's single bin directory (FAR-2323: Garnet replaced the
# MSYS2-built Valkey). This literal is the producer side;
# scripts/windows/check_windows_bundle_payload.py is the build-time gate that
# reads the resolver's own tuple back off the staged tree, so the two cannot
# drift apart silently.
$script:BundledGarnetExecutables = @('GarnetServer.exe')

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

function Import-PostgresPayload {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)] [string]$PostgresSource,
        [Parameter(Mandatory)] [string]$StagePath
    )

    # FAR-2556: stage the bundled PostgreSQL runtime payload. The launcher
    # resolves every bundled executable from ONE directory (<bundle>\bin, which the
    # compiled launcher exports), and PostgreSQL finds share\ and lib\ by trimming
    # its own bin directory - so a payload staged as <bundle>\pg\bin passes a
    # file-existence checklist and still dies on the operator's first boot
    # (initdb cannot read share\postgres.bki). A PostgreSQL install prefix is
    # exactly bin + share + lib, so the three substrees land side by side at the
    # bundle root: initdb at <bundle>\bin\initdb.exe then reads
    # <bundle>\share\postgres.bki and the server loads <bundle>\lib\*.dll.
    foreach ($subtree in @('bin', 'share', 'lib')) {
        $sourceSubtree = Join-Path $PostgresSource $subtree
        if (-not (Test-Path -LiteralPath $sourceSubtree -PathType Container)) {
            throw "PostgreSQL payload source is incomplete: $sourceSubtree is missing (a bundlable PostgreSQL tree is an install prefix with bin, share and lib)"
        }
        Copy-DirectoryContents -Source $sourceSubtree -Destination (Join-Path $StagePath $subtree)
    }
    foreach ($subtree in @('share', 'lib')) {
        $stagedSubtree = Join-Path $StagePath $subtree
        if (-not (Test-Path -LiteralPath $stagedSubtree -PathType Container)) { throw "Bundle staging output missing: $stagedSubtree" }
        if (@(Get-ChildItem -LiteralPath $stagedSubtree -Force).Count -eq 0) { throw "Bundle staging output is empty: $stagedSubtree" }
    }
}

function Import-GarnetPayload {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)] [string]$GarnetSource,
        [Parameter(Mandatory)] [string]$StagePath
    )

    # Copy the WHOLE publish output, not only GarnetServer.exe: the
    # self-contained win-x64 publish carries the .NET runtime, Garnet's own
    # assemblies and any native dependencies beside the executable, and Windows
    # resolves them from the application directory (bin\). A bin-only copy of
    # the entry point would fail on the operator's host rather than here.
    if (-not (Test-Path -LiteralPath $GarnetSource -PathType Container)) { throw "Garnet publish source directory is missing: $GarnetSource" }
    Copy-DirectoryContents -Source $GarnetSource -Destination (Join-Path $StagePath 'bin')
    $stagedBin = Join-Path $StagePath 'bin'
    foreach ($canonicalName in $script:BundledGarnetExecutables) {
        $sourcePath = Join-Path $GarnetSource $canonicalName
        if (-not (Test-Path -LiteralPath $sourcePath -PathType Leaf)) { throw "Garnet publish source missing: $sourcePath (the self-contained publish output must contain $canonicalName)" }
        if (-not (Test-Path -LiteralPath (Join-Path $stagedBin $canonicalName) -PathType Leaf)) { throw "Bundle staging output missing: $(Join-Path $stagedBin $canonicalName)" }
    }
}

function Import-MxcPayload {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)] [string]$MxcSource,
        [Parameter(Mandatory)] [string]$StagePath
    )

    # FAR-3318: stage the pinned MXC Windows executor payload into
    # <bundle>\mxc, the path the launcher exports as FARNA_CONTROL_INSTALL_ROOT
    # and the resolver reads (<install_root>\mxc\wxc-exec.exe). The source is
    # the verified mxc-windows-x64 artefact staged by scripts/mxc_bundle_stage.py;
    # this function re-checks its SHA256SUMS before copying (so a tampered or
    # incomplete payload fails staging, not the operator's first dispatch) and
    # requires every file the installer/executor contract needs.
    if (-not (Test-Path -LiteralPath $MxcSource -PathType Container)) {
        throw "MXC payload source directory is missing: $MxcSource"
    }
    $requiredMxcFiles = @(
        'wxc-exec.exe',
        'wxc-host-prep.exe',
        'winhttp-proxy-shim.exe',
        'plm.exe',
        'LICENSE',
        'SHA256SUMS',
        'build-info.json'
    )
    foreach ($requiredName in $requiredMxcFiles) {
        $sourcePath = Join-Path $MxcSource $requiredName
        if (-not (Test-Path -LiteralPath $sourcePath -PathType Leaf)) {
            throw "MXC payload source is missing $requiredName`: $sourcePath"
        }
    }
    $manifestPath = Join-Path $MxcSource 'build-info.json'
    $buildInfo = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
    if ($buildInfo.platform -ne 'windows-x64' -or $buildInfo.executor -ne 'wxc-exec.exe') {
        throw "MXC payload build-info.json is not the windows-x64/wxc-exec.exe artefact: platform=$($buildInfo.platform) executor=$($buildInfo.executor)"
    }
    $sumsPath = Join-Path $MxcSource 'SHA256SUMS'
    $recorded = @{}
    foreach ($line in (Get-Content -LiteralPath $sumsPath)) {
        $trimmed = "$line".Trim()
        if (-not $trimmed) { continue }
        if ($trimmed -notmatch '^([0-9a-fA-F]{64})  (.+)$') {
            throw "MXC payload SHA256SUMS has an unparsable line: $trimmed"
        }
        $expected = $Matches[1].ToLowerInvariant()
        $relative = $Matches[2]
        if ($relative -match '(?:^[\\/]|[A-Za-z]:)|(?:^|[\\/])\.\.(?:[\\/]|$)') {
            throw "MXC payload SHA256SUMS contains an unsafe path: $relative"
        }
        $filePath = Join-Path $MxcSource $relative
        if (-not (Test-Path -LiteralPath $filePath -PathType Leaf)) {
            throw "MXC payload file named by SHA256SUMS is missing: $relative"
        }
        $actual = (Get-FileHash -Algorithm SHA256 -LiteralPath $filePath).Hash.ToLowerInvariant()
        if ($actual -ne $expected) {
            throw "MXC payload integrity check FAILED for ${relative}: expected $expected got $actual"
        }
        $recorded[$relative] = $true
    }
    foreach ($requiredName in @('wxc-exec.exe', 'wxc-host-prep.exe', 'winhttp-proxy-shim.exe', 'plm.exe', 'LICENSE')) {
        if (-not $recorded.ContainsKey($requiredName)) {
            throw "MXC payload SHA256SUMS does not cover required file $requiredName"
        }
    }
    $destination = Join-Path $StagePath 'mxc'
    Copy-DirectoryContents -Source $MxcSource -Destination $destination
    foreach ($requiredName in @('wxc-exec.exe', 'wxc-host-prep.exe', 'winhttp-proxy-shim.exe', 'plm.exe', 'LICENSE', 'SHA256SUMS', 'build-info.json')) {
        $stagedPath = Join-Path $destination $requiredName
        if (-not (Test-Path -LiteralPath $stagedPath -PathType Leaf)) {
            throw "MXC payload staging output is missing $requiredName`: $stagedPath"
        }
    }
}

function Copy-RuntimeDlls {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)] [string]$PythonRoot,
        [Parameter(Mandatory)] [string]$RuntimeBin
    )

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
        Copy-Item -LiteralPath $runtimeDll.FullName -Destination $RuntimeBin -Force
    }
    # Assert the mirroring itself: every root-level DLL the Python tree ships
    # must now sit beside the interpreter. The real pinned PBS tree carries
    # python3.dll and vcruntime140*.dll, so this fails loudly if a future layout
    # stops them being copied; the staged-runtime import (Test-WindowsStagedRuntime)
    # is the end-to-end proof that they are reachable.
    foreach ($rootDll in @(Get-ChildItem -LiteralPath $PythonRoot -File -Filter '*.dll')) {
        $mirrored = Join-Path $RuntimeBin $rootDll.Name
        if (-not (Test-Path -LiteralPath $mirrored -PathType Leaf)) { throw "Bundle staging output missing mirrored runtime DLL: $mirrored" }
    }
}

function Copy-BackendRootFiles {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)] [string]$BackendSource,
        [Parameter(Mandatory)] [string]$StagePath
    )

    # FAR-2346: the bundle must carry the backend's Alembic config beside
    # backend/src. The API (_resolve_alembic_ini) and the launcher
    # (health_checks.resolve_alembic_ini) walk parents of the module looking
    # for alembic.ini; with none in the bundle that walk falls through to the
    # cwd and resolve_migration_script_location() then looks for
    # <cwd>/src/farna/db/migrations - missing in a bundle - so boot fails with
    # FileNotFoundError. BackendSource is the src tree (the workflow passes
    # backend/src), so the backend root holding alembic.ini, pyproject.toml and
    # uv.lock is its parent. alembic.ini is REQUIRED: fail staging loudly rather
    # than produce a bundle that dies on the operator's first boot.
    $backendRoot = Split-Path -Parent ((Get-Item -LiteralPath $BackendSource -Force).FullName)
    $backendRootFiles = @('alembic.ini', 'pyproject.toml', 'uv.lock')
    $alembicIniSource = Join-Path $backendRoot 'alembic.ini'
    if (-not (Test-Path -LiteralPath $alembicIniSource -PathType Leaf)) {
        throw "Backend source is missing alembic.ini: $alembicIniSource (the Windows bundle requires backend/alembic.ini beside backend/src; without it the boot resolves the migration tree under the bundle root and fails)"
    }
    foreach ($backendRootFile in $backendRootFiles) {
        $sourcePath = Join-Path $backendRoot $backendRootFile
        # pyproject.toml and uv.lock are copied when present (macOS/Linux bundle
        # parity); only alembic.ini is required, checked above.
        if (Test-Path -LiteralPath $sourcePath -PathType Leaf) {
            Copy-Item -LiteralPath $sourcePath -Destination (Join-Path $StagePath ('backend/' + $backendRootFile)) -Force
        }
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
        # Release version recorded in the runtime marker; omitted when unknown.
        [string]$Version,
        # FAR-2556: the bundled PostgreSQL runtime payload. The value is a
        # directory shaped like a PostgreSQL install prefix - bin, share and lib -
        # which is both the extracted official archive root (pgsql\) and an
        # already-staged bundle root (windows-installer.yml re-stages a payload
        # with exactly this shape). Omitted only for fixtures that do not need a
        # database; the bundled-artifact workflow always supplies it, and
        # scripts/windows/check_windows_bundle_payload.py fails the build when the
        # produced tree cannot satisfy the launcher.
        [string]$PostgresSource,
        # FAR-2556 / FAR-2323: the Garnet self-contained publish directory.
        # Its contents (GarnetServer.exe, the bundled .NET runtime and dependent
        # assemblies) are merged into <bundle>\bin, where the launcher resolves
        # GarnetServer.exe and Windows resolves the adjacent DLLs.
        [string]$GarnetSource,
        # FAR-3318: the verified pinned MXC Windows executor payload (mxc-windows-x64
        # artefact staged by scripts/mxc_bundle_stage.py). Copied to <bundle>\mxc.
        [string]$MxcSource,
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
    Copy-BackendRootFiles -BackendSource $BackendSource -StagePath $StagePath
    Copy-DirectoryContents -Source $SitePackagesSource -Destination (Join-Path $StagePath 'runtime/python/Lib/site-packages')
    Copy-DirectoryContents -Source $FrontendDistSource -Destination (Join-Path $StagePath 'frontend-dist')
    # FAR-2556: stage the bundled PostgreSQL + Garnet runtime payload. The launcher
    # resolves every bundled executable from ONE directory (<bundle>\bin, which the
    # compiled launcher exports), and PostgreSQL finds share\ and lib\ by trimming
    # its own bin directory - so a payload staged as <bundle>\pg\bin passes a
    # file-existence checklist and still dies on the operator's first boot
    # (initdb cannot read share\postgres.bki). A PostgreSQL install prefix is
    # exactly bin + share + lib, so the three substrees land side by side at the
    # bundle root: initdb at <bundle>\bin\initdb.exe then reads
    # <bundle>\share\postgres.bki and the server loads <bundle>\lib\*.dll.
    # Payload staging happens BEFORE the launcher copy so the launcher in bin\ is always
    # the launcher this invocation was given (a re-staged payload carries its own
    # copy of the launcher in bin\).
    if ($PostgresSource) {
        Import-PostgresPayload -PostgresSource $PostgresSource -StagePath $StagePath
    }
    if ($GarnetSource) {
        Import-GarnetPayload -GarnetSource $GarnetSource -StagePath $StagePath
    }
    if ($MxcSource) {
        Import-MxcPayload -MxcSource $MxcSource -StagePath $StagePath
    }
    Copy-Item -LiteralPath $LauncherPath -Destination (Join-Path $StagePath 'bin/modulo.exe') -Force
    # The launcher invokes runtime\bin\python3.exe; provide both interpreter entry points.
    $runtimeBin = Join-Path $StagePath 'runtime/bin'
    Copy-Item -LiteralPath (Join-Path $StagePath 'runtime/python/python.exe') -Destination (Join-Path $runtimeBin 'python3.exe') -Force
    Copy-RuntimeDlls -PythonRoot $PythonRoot -RuntimeBin $runtimeBin
    foreach ($required in @(
        (Join-Path $StagePath 'runtime/python/python.exe'),
        (Join-Path $StagePath 'runtime/python/python312.dll'),
        (Join-Path $StagePath 'runtime/bin/python3.exe'),
        (Join-Path $StagePath 'runtime/bin/python312.dll'),
        (Join-Path $StagePath 'runtime/bin/python3.dll'),
        (Join-Path $StagePath 'backend/src'),
        (Join-Path $StagePath 'backend/alembic.ini'),
        (Join-Path $StagePath 'runtime/python/Lib/site-packages'),
        (Join-Path $StagePath 'frontend-dist'),
        (Join-Path $StagePath 'bin/modulo.exe')
    )) {
        if (-not (Test-Path -LiteralPath $required)) { throw "Bundle staging output missing: $required" }
    }
    # the installer requires this marker at the bundle root and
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
    # FAR-3047 adds the optional Docker client (aiodocker) to the same proof: an
    # installed bundle whose backend sync skipped the `docker` extra boots and
    # reports runner_workspace_reconcile degraded on a host with Docker running.
    $ErrorActionPreference = 'Stop'
    $pythonExe = Join-Path $StagePath 'runtime/bin/python3.exe'
    $pythonHome = Join-Path $StagePath 'runtime/python'
    # The staged launcher is the executable at the contract path the installer
    # requires (the installer's BUNDLE_DIR\bin\ launcher contract) and that
    # Invoke-WindowsBundleStaging writes. Do NOT discover it as "the only .exe in
    # bin": since FAR-2556 bin\ also holds the bundled PostgreSQL and Garnet
    # executables, which is exactly the layout farna.launcher.entry resolves.
    $launcher = Join-Path $StagePath 'bin/modulo.exe'
    if (-not (Test-Path -LiteralPath $launcher -PathType Leaf)) {
        throw "Staged bundle is missing the launcher at bin/modulo.exe"
    }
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
        # FAR-3047: `docker` is an OPTIONAL extra, so nothing else in the payload
        # proves it was installed. Without it a native Windows install with
        # Docker Desktop running degrades runner_workspace_reconcile with
        # "No module named 'aiodocker'", which reads to the operator as a Docker
        # engine that cannot be reached. Import it from the bundle's OWN
        # interpreter and packages (runtime\python\Lib\site-packages, where the
        # backend sync puts it) rather than trusting the lockfile or the build
        # venv. -B keeps the import from writing __pycache__ into the staged tree
        # that is then zipped and shipped.
        $aiodockerOutput = & $pythonExe -B -c "import aiodocker; print('aiodocker import OK')" 2>&1
        $aiodockerExit = [int]$LASTEXITCODE
    } finally {
        # Windows PowerShell 5.1 and pwsh differ on assigning $null to an env
        # var, so remove an originally-unset variable explicitly.
        if ($null -eq $previousHome) { Remove-Item -Path Env:PYTHONHOME -ErrorAction SilentlyContinue } else { $env:PYTHONHOME = $previousHome }
        if ($null -eq $previousPath) { Remove-Item -Path Env:PATH -ErrorAction SilentlyContinue } else { $env:PATH = $previousPath }
    }
    if ($importExit -ne 0) {
        throw "Staged runtime cannot import cryptography.fernet (exit $importExit): $(($importOutput | Out-String).Trim())"
    }
    if ($aiodockerExit -ne 0) {
        throw "Staged runtime cannot import aiodocker (exit $aiodockerExit): $(($aiodockerOutput | Out-String).Trim()). The backend sync is missing the 'docker' extra (uv sync --extra docker), so a native Windows install with Docker Desktop running would report the Docker engine unreachable."
    }

    # The launcher itself imports farna.cli.main -> cryptography.fernet, so
    # --help is the end-to-end proof through the shipped binary. Click always
    # renders a "Usage:" banner, so that is what a successful run must contain.
    $help = & $launcher --help 2>&1
    $helpExit = [int]$LASTEXITCODE
    # PowerShell's -notmatch over an array filters per line, so it is truthy on
    # any multi-line output with a line lacking the pattern. Flatten the help
    # into one string before matching, the same way the workflow gate does.
    $helpText = $help -join "`n"
    if ($helpExit -ne 0 -or ($helpText -notmatch 'Usage')) {
        throw "Staged launcher --help failed: exit=$helpExit output=$(($helpText).Trim())"
    }
    return $true
}

function Save-ProcessEnvVar {
    # Capture the current process value of each named variable so a finally block
    # can put the environment back exactly as it was. An unset variable is
    # captured as $null, which Restore-ProcessEnvVar turns back into "unset".
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)] [string[]]$Name
    )

    $snapshot = [ordered]@{}
    foreach ($variable in $Name) {
        $snapshot[$variable] = [System.Environment]::GetEnvironmentVariable($variable, 'Process')
    }
    return $snapshot
}

function Restore-ProcessEnvVar {
    # .NET deletes a process environment variable when the value is $null, which
    # matches the originally-unset case on Windows PowerShell 5.1 and pwsh.
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)] $Snapshot
    )

    foreach ($variable in $Snapshot.Keys) {
        [System.Environment]::SetEnvironmentVariable($variable, $Snapshot[$variable], 'Process')
    }
}

function Test-WindowsFirstRunSetupRoute {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)] [string]$StagePath
    )

    # Proves the shipped app's public first-run setup contract on the staged
    # Windows runtime. The native Windows launcher cannot boot the stack yet
    # (the data-dir lock, detach and stop seams are POSIX-only TODOs), so this
    # sends a REAL HTTP GET /api/v1/setup/status through the ASGI app with only
    # the DB dependency overridden to a fake zero-account session: requires_setup
    # must be true (no human account yet) and setup_allowed must be true (loopback
    # client, first-run flag on). The macOS and Linux smokes exercise the same
    # route against a fully booted stack.
    $ErrorActionPreference = 'Stop'
    $pythonExe = Join-Path $StagePath 'runtime/bin/python3.exe'
    $sitePackages = Join-Path $StagePath 'runtime/python/Lib/site-packages'
    $backendSrc = Join-Path $StagePath 'backend/src'
    foreach ($required in @($pythonExe, $sitePackages, $backendSrc)) {
        if (-not (Test-Path -LiteralPath $required)) { throw "Staged bundle missing required path for the setup proof: $required" }
    }

    $pythonHome = Join-Path $StagePath 'runtime/python'
    $pythonPath = @($backendSrc, $sitePackages, (Join-Path $StagePath 'runtime/Lib')) -join [System.IO.Path]::PathSeparator

    $envSnapshot = Save-ProcessEnvVar -Name @(
        'PYTHONHOME', 'PATH', 'PYTHONPATH', 'SECRET_KEY', 'FERNET_KEY',
        'DATABASE_URL', 'FARNA_CONTROL_USERS', 'FARNA_CONTROL_FIRST_RUN_SETUP'
    )
    $scriptPath = Join-Path ([System.IO.Path]::GetTempPath()) ("farna-setup-route-" + [guid]::NewGuid().ToString('N') + ".py")
    try {
        # Mirror the launcher's environment (PYTHONHOME + runtime\bin on PATH),
        # then add the bundle's own source/site-packages so the real route module
        # imports. The values below are non-secret placeholders: enough for
        # Settings() to construct; only the route's client gate is under test.
        $env:PYTHONHOME = $pythonHome
        $env:PATH = (Join-Path $StagePath 'runtime/bin') + [System.IO.Path]::PathSeparator + $env:PATH
        $env:PYTHONPATH = $pythonPath
        $env:SECRET_KEY = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        $env:FERNET_KEY = 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='
        $env:DATABASE_URL = 'postgresql+asyncpg://localhost/test'
        $env:FARNA_CONTROL_USERS = ''
        $env:FARNA_CONTROL_FIRST_RUN_SETUP = '1'
        $script = @'
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

from farna.api.dependencies import get_db_session
from farna.api.routes import setup as setup_module
from farna.settings import Settings, get_settings


class _ZeroAccountsResult:
    def scalar_one(self) -> int:
        return 0


class _ZeroAccounts:
    def begin(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def execute(self, *_args, **_kwargs):
        return _ZeroAccountsResult()


def _main():
    app = FastAPI()
    app.include_router(setup_module.router)
    settings = Settings()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_db_session] = lambda: _ZeroAccounts()
    with TestClient(app, client=("127.0.0.1", 54321)) as client:
        response = client.get("/api/v1/setup/status")
    print("setup/status: " + str(response.status_code) + " " + response.text)
    payload = response.json() if response.status_code == 200 else {}
    problems = []
    if response.status_code != 200:
        problems.append("GET /api/v1/setup/status returned " + str(response.status_code) + ", expected 200")
    if payload.get("requires_setup") is not True:
        problems.append("requires_setup is " + repr(payload.get("requires_setup")) + ", expected true on a fresh install")
    if payload.get("setup_allowed") is not True:
        problems.append("setup_allowed is " + repr(payload.get("setup_allowed")) + ", expected true for the loopback client with the first-run flag on")
    if problems:
        raise SystemExit("; ".join(problems))


_main()
'@
        [System.IO.File]::WriteAllText($scriptPath, $script, (New-Object System.Text.UTF8Encoding($false)))
        $output = & $pythonExe $scriptPath 2>&1
        $exitCode = [int]$LASTEXITCODE
        if ($exitCode -ne 0) {
            throw "staged runtime could not prove the first-run setup route (exit $exitCode): $(($output | Out-String).Trim())"
        }
        Write-Output ("  " + (($output | Out-String).Trim()))
    } finally {
        Remove-Item -LiteralPath $scriptPath -Force -ErrorAction SilentlyContinue
        Restore-ProcessEnvVar -Snapshot $envSnapshot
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

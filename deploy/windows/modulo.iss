; Farna Control Windows Installer — Inno Setup script
; Native Windows packaging is fail-closed until a real Windows bundle exists.
;
; Alpha launch path: this installer places the runtime bundle and creates the
; Start Menu and desktop shortcuts, which run `modulo.exe start` in the
; foreground. It does NOT register a Windows service - the launcher has no
; Windows service seam yet, and service mode is deferred to Beta (FAR-2347).
; INSTALLER-INFO.txt states the limitation before the user installs, and the
; installer's own log records it as well.
;
; Required ISPP defines:
;   VERSION_NUM - release version
;   BUNDLE_ARCH - amd64 (the only supported installer architecture)
;   BUNDLE_DIR  - extracted native Windows bundle root
; Optional ISPP define:
;   FARNA_CONTROL_URL  - local URL shown on the finished page for first-run setup
;
; Bundle contract:
;   BUNDLE_DIR\bin\modulo.exe
;   BUNDLE_DIR\modulo-runtime.json
;   BUNDLE_DIR\mxc\wxc-exec.exe, wxc-host-prep.exe, winhttp-proxy-shim.exe,
;   plm.exe, LICENSE, SHA256SUMS, build-info.json  (pinned MXC executor tree,
;   FAR-3318; copied to {app}\mxc where the launcher's FARNA_CONTROL_INSTALL_ROOT
;   points so the OS-sandbox resolver reads <install_root>\mxc\wxc-exec.exe)
; The launcher lives in bin\ because it resolves the bundle root as the parent of
; its own directory (runtime\, backend\, pg\, redis\ are siblings of bin\), so it
; installs to {app}\bin\modulo.exe. The marker is part of the native launcher contract. It must be shipped by
; the real runtime build and is deliberately required at compile time.
;
; Product analytics (FAR-2741): the wizard shows ONE optional page, defaulting to
; "do not send". Choosing to send writes the
; FARNA_CONTROL_PRODUCT_ANALYTICS_* settings into the native config file
; (the launcher's per-user data-dir config.env) before the launcher
; ever starts.
; Declining writes nothing at all, so "no telemetry by default" stays true.
; FAR-2747: the per-instance secret is NOT generated here. Pascal Script has
; only Setup's seeded Random, so a secret minted by the installer would be
; predictable and every install's HMAC key would be guessable. The launcher
; generates a 32-byte hex secret on first boot when the endpoint is set, and
; persists it in config.env, so the installer writes only the endpoint and the
; ON switch.
;
; Browser first-run setup (FAR-3085): the installer creates NO login account, and
; a fresh install has no human account to log in with. The launcher's on-start
; config.env composition writes FARNA_CONTROL_FIRST_RUN_SETUP=1 (off by default
; elsewhere), and a fresh install creates its first administrator in the browser
; at <FARNA_CONTROL_URL>/setup. The finished-page message below says so, scoped to
; a new installation, so it stays true on an upgrade over an existing install.
; Build example:
;   iscc /DVERSION_NUM=0.4.0 /DBUNDLE_ARCH=amd64 /DBUNDLE_DIR=C:\bundle modulo.iss
;
; The [Code] section is Inno Setup 6.2.2 Pascal Script. Only documented support
; functions are used; there is no WinAPI import. scripts/test-windows-installer.ps1
; compiles this file with ISCC 6.2.2 in CI, so a script that cannot build fails
; the build rather than shipping.
;
; Two rules the 6.2.2 compiler enforces that are easy to trip over:
;   1. A line whose first non-blank character is "#" is an ISPP directive, so a
;      character-code literal may never start a line (#13#10 belongs mid-line).
;   2. Only the functions in Inno Setup's support-function tables exist. There
;      is no Randomize (Setup seeds the generator itself at startup), and
;      dynamic arrays are resized with SetArrayLength, not SetLength.

#ifndef VERSION_NUM
  #error VERSION_NUM is required
#endif
#ifndef BUNDLE_ARCH
  #error BUNDLE_ARCH is required
#endif
#ifndef BUNDLE_DIR
  #error BUNDLE_DIR is required
#endif
#ifndef FARNA_CONTROL_URL
  #define FARNA_CONTROL_URL "http://127.0.0.1:18000"
#endif

#if BUNDLE_ARCH != "amd64"
  #error Unsupported BUNDLE_ARCH: only amd64 Windows installers are supported
#endif

; A line that begins with "#" is an ISPP directive, and a directive's argument is
; an ISPP expression - inline {#name} substitution only happens on ordinary
; lines. So the bundle checks below use BUNDLE_DIR as an expression rather than
; "{#BUNDLE_DIR}", which would test for a file literally named {#BUNDLE_DIR}.
#ifexist BUNDLE_DIR + "\bin\modulo.exe"
#else
  #error Required native runtime executable is missing from the bundle (BUNDLE_DIR\bin\modulo.exe)
#endif
#ifexist BUNDLE_DIR + "\modulo-runtime.json"
#else
  #error Required native runtime marker is missing from the bundle (BUNDLE_DIR\modulo-runtime.json)
#endif
; FAR-3318: the pinned MXC executor tree is required at compile time. A bundle
; missing an executor, a companion or the MIT licence must fail to compile
; rather than install an app whose OS-sandboxed local runner cannot resolve an
; executor and fails closed at dispatch.
#ifexist BUNDLE_DIR + "\mxc\wxc-exec.exe"
#else
  #error Required MXC executor is missing from the bundle (BUNDLE_DIR\mxc\wxc-exec.exe)
#endif
#ifexist BUNDLE_DIR + "\mxc\wxc-host-prep.exe"
#else
  #error Required MXC host-prep helper is missing from the bundle (BUNDLE_DIR\mxc\wxc-host-prep.exe)
#endif
#ifexist BUNDLE_DIR + "\mxc\winhttp-proxy-shim.exe"
#else
  #error Required MXC proxy shim is missing from the bundle (BUNDLE_DIR\mxc\winhttp-proxy-shim.exe)
#endif
#ifexist BUNDLE_DIR + "\mxc\plm.exe"
#else
  #error Required MXC process-lifetime helper is missing from the bundle (BUNDLE_DIR\mxc\plm.exe)
#endif
#ifexist BUNDLE_DIR + "\mxc\LICENSE"
#else
  #error Required MXC MIT licence is missing from the bundle (BUNDLE_DIR\mxc\LICENSE)
#endif
#ifexist BUNDLE_DIR + "\mxc\SHA256SUMS"
#else
  #error Required MXC integrity manifest is missing from the bundle (BUNDLE_DIR\mxc\SHA256SUMS)
#endif
#ifexist BUNDLE_DIR + "\mxc\build-info.json"
#else
  #error Required MXC provenance manifest is missing from the bundle (BUNDLE_DIR\mxc\build-info.json)
#endif

[Setup]
AppName=Farna Control
AppVersion={#VERSION_NUM}
AppPublisher=Farna Labs Ltd
AppPublisherURL=https://farna.dev/control/
AppSupportURL=https://farna.dev/control/docs/
AppUpdatesURL=https://github.com/farnalabs/farna-control/releases
DefaultDirName={localappdata}\Farna Control
DefaultGroupName=Farna Control
OutputDir=build/windows
OutputBaseFilename=farna-control-{#VERSION_NUM}-windows-{#BUNDLE_ARCH}
Compression=lzma2/ultra64
SolidCompression=yes
; FAR-3121 / ADR 031 Decision 9: per-user install. postgres.exe refuses to run
; elevated, and a machine-wide (ProgramData) install would leave the runtime
; credentials readable by every local user. PrivilegesRequired=lowest keeps the
; install un-elevated, and an explicit EMPTY override list stops the dialog
; offering an all-users scope.
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=
; x64compatible was introduced by Inno Setup 6.3, which deprecated x64. The
; release workflow still pins 6.2.2, which only knows x64, so the identifier is
; version-gated rather than swapped: the newer compiler then emits no
; deprecation warning and the older one still compiles.
#if VER >= EncodeVer(6,3,0)
ArchitecturesInstallIn64BitMode=x64compatible
ArchitecturesAllowed=x64compatible
#else
ArchitecturesInstallIn64BitMode=x64
ArchitecturesAllowed=x64
#endif
DisableProgramGroupPage=yes
DisableDirPage=auto
DisableReadyMemo=yes
DisableReadyPage=yes
DisableFinishedPage=no
WizardStyle=modern
AppId={{7B7A9F3B-69DA-4EA0-9EB8-0D8F2D4B8A6B}}
LicenseFile={#SourcePath}\..\..\LICENSE
InfoBeforeFile={#SourcePath}\INSTALLER-INFO.txt
Uninstallable=yes
UninstallDisplayIcon={app}\bin\modulo.exe
UninstallDisplayName=Farna Control {#VERSION_NUM}
CloseApplications=yes
RestartApplications=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Messages]
; FAR-3085: the finished page tells the operator where the first administrator
; comes from. The installer creates no account; the launcher opts this bundle
; into browser first-run setup (FARNA_CONTROL_FIRST_RUN_SETUP=1) and a fresh
; install has zero human accounts, so the /setup screen is offered. The note is
; scoped to a NEW installation because an upgrade over an existing install
; already has an administrator and /setup then answers "already set up".
; "%n" is Inno Setup's line break in a message string; {#FARNA_CONTROL_URL} is
; expanded at compile time to the local URL the finished page points the browser
; at for first-run setup. The post-install check box starts the launcher itself,
; not that URL.
FinishedLabel=Setup has finished installing [name] on your computer.%n%nOn a new installation, you create the first administrator in your browser at {#FARNA_CONTROL_URL}/setup once Farna Control is running. The installer does not create a login account.%n%nTick "Start Farna Control now" to start it, or start it later from the Start Menu. A console window stays open while Farna Control runs - keep it open.
FinishedLabelNoIcons=Setup has finished installing [name] on your computer.%n%nOn a new installation, you create the first administrator in your browser at {#FARNA_CONTROL_URL}/setup once Farna Control is running. The installer does not create a login account.%n%nStart Farna Control from the Start Menu (or tick "Start Farna Control now"). A console window stays open while Farna Control runs - keep it open.

[Files]
; The compile-time contract above is the primary guard. These explicit entries
; keep the installer payload contract visible and prevent optional-source flags
; from turning a missing runtime into a partial installation.
Source: "{#BUNDLE_DIR}\bin\modulo.exe"; DestDir: "{app}\bin"; Flags: ignoreversion
Source: "{#BUNDLE_DIR}\modulo-runtime.json"; DestDir: "{app}"; Flags: ignoreversion
; Everything else the bundle ships. skipifsourcedoesntexist is deliberate: the
; declared bundle contract is exactly the two files above, so a conforming
; bundle leaves this wildcard with nothing to copy, which Inno Setup otherwise
; rejects as "No files found matching ...".
Source: "{#BUNDLE_DIR}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs skipifsourcedoesntexist; Excludes: "bin\modulo.exe,modulo-runtime.json"

[Icons]
Name: "{group}\Farna Control"; Filename: "{app}\bin\modulo.exe"; Parameters: "start"; WorkingDir: "{app}"
Name: "{userdesktop}\Farna Control"; Filename: "{app}\bin\modulo.exe"; Parameters: "start"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
; The only post-install action is starting the launcher. It opens a console
; window and runs in the foreground (no Windows service is registered - see the
; header), so nowait lets Setup exit while the app keeps running, and
; skipifsilent keeps a silent install from starting the app.
Filename: "{app}\bin\modulo.exe"; Parameters: "start"; Description: "Start Farna Control now (keep the console window open while it runs)"; Flags: postinstall shellexec nowait unchecked skipifsilent; Check: ShouldOpenModulo

; No [UninstallRun] section: no Windows service is registered at install time,
; so there is no service to stop or delete on uninstall.

; FAR-3121 / ADR 031 Decision 6: uninstall PRESERVES the runtime data directory.
; Since the per-user install (FAR-3121) the data dir is %LOCALAPPDATA%\Farna
; Control\data - a CHILD of {app}. The program trees under {app} are removed
; explicitly here because the runtime generates untracked files inside them
; (.pyc bytecode caches under backend\ and runtime\), which Inno Setup otherwise
; leaves behind, and the launcher's data.lock at the app root is also untracked
; (FAR-3452). Because those entries are children of {app} and {app}\data is
; never named, the data directory survives. Do NOT add a filesandordirs entry
; for "{app}" or any entry naming "{app}\data"; the installer tests
; (test_install_per_user_far3121.py) fail if either reappears.
[UninstallDelete]
Type: filesandordirs; Name: "{app}\backend"
Type: filesandordirs; Name: "{app}\runtime"
Type: filesandordirs; Name: "{app}\frontend-dist"
Type: filesandordirs; Name: "{app}\lib"
Type: filesandordirs; Name: "{app}\share"
Type: filesandordirs; Name: "{app}\bin"
Type: files; Name: "{app}\data.lock"

[Code]
const
  MAX_INSTALL_LOGS = 5;
  MAX_LOG_BYTES = 1048576; { approximate cap on one install transcript }
  LOG_DIR_NAME = 'Modulo';
  LOG_PREFIX = 'install-';
  LOG_EXT = '.log';
  SUPPORT_REF_LENGTH = 8;
  HEX_CHARS = '0123456789abcdef';
  { Product analytics (FAR-2741): the launcher's config file lives in its data
    directory. The Windows data dir is per-user (FAR-3121 / ADR 031 D9):
    %LOCALAPPDATA%\Farna Control\data, so DATA_DIR_NAME is the data-root folder
    under localappdata (distinct from LOG_DIR_NAME, which stays under
    localappdata for install logs). The endpoint analytics is sent to. The
    instance secret is deliberately NOT generated here (FAR-2747) - the launcher
    mints and persists it on first boot. }
  DATA_DIR_NAME = 'Farna Control';
  ANALYTICS_DATA_SUBDIR = '\data';
  ANALYTICS_ENDPOINT_URL = 'https://telemetry.farna.dev';

var
  SupportRef: string;
  LogFilePath: string;
  CurrentStage: string;
  LogActive: Boolean;
  LogBytes: Integer;
  TruncationNoted: Boolean;
  InstallFailed: Boolean;
  InstallCompleted: Boolean;
  UserCancelled: Boolean;
  SupportBlockShown: Boolean;
  AnalyticsPage: TInputOptionWizardPage;

function GetLogDir: string;
begin
  Result := ExpandConstant('{localappdata}\' + LOG_DIR_NAME);
end;

{ Named WriteInstallLog, not Log: "Log" is an Inno Setup built-in support
  function and declaring our own would shadow it. }
procedure WriteInstallLog(const Msg: string);
var
  Line: string;
begin
  if not LogActive then
    Exit;
  Line := GetDateTimeString('yyyy-mm-dd hh:nn:ss', '-', ':') + ' ' + Msg + #13#10;
  if LogBytes + Length(Line) > MAX_LOG_BYTES then
  begin
    if not TruncationNoted then
    begin
      TruncationNoted := True;
      SaveStringToFile(LogFilePath,
        GetDateTimeString('yyyy-mm-dd hh:nn:ss', '-', ':') +
        ' [log truncated: transcript capped at ' + IntToStr(MAX_LOG_BYTES) +
        ' characters; later output discarded]' + #13#10, True);
    end;
    Exit;
  end;
  { Append via SaveStringToFile: Pascal Script has no file-handle API, and
    opening one handle per write would leak it. }
  if SaveStringToFile(LogFilePath, Line, True) then
    LogBytes := LogBytes + Length(Line)
  else
    LogActive := False;
end;

function EnsureLogDir: Boolean;
var
  LogDir: string;
begin
  LogDir := GetLogDir;
  if DirExists(LogDir) then
    Result := True
  else
    Result := ForceDirectories(LogDir);
end;

procedure PruneInstallLogs;
var
  LogDir: string;
  FindRec: TFindRec;
  Names: TArrayOfString;
  Count, I, J: Integer;
  TempName: string;
begin
  LogDir := GetLogDir;
  if not DirExists(LogDir) then
    Exit;
  Count := 0;
  if FindFirst(LogDir + '\' + LOG_PREFIX + '*' + LOG_EXT, FindRec) then
  begin
    try
      repeat
        { FindFirst also returns directories; a directory is never a log file. }
        if not DirExists(LogDir + '\' + FindRec.Name) then
        begin
          SetArrayLength(Names, Count + 1);
          Names[Count] := FindRec.Name;
          Count := Count + 1;
        end;
      until not FindNext(FindRec);
    finally
      FindClose(FindRec);
    end;
  end;

  { Called before the current run creates its own log, so keep one slot free. }
  if Count < MAX_INSTALL_LOGS then
    Exit;

  { Log names embed an ISO-8601 timestamp, so a descending string sort is a
    newest-first sort. }
  for I := 0 to Count - 2 do
    for J := 0 to Count - 2 - I do
      if CompareText(Names[J], Names[J + 1]) < 0 then
      begin
        TempName := Names[J];
        Names[J] := Names[J + 1];
        Names[J + 1] := TempName;
      end;

  for I := MAX_INSTALL_LOGS - 1 to Count - 1 do
    DeleteFile(LogDir + '\' + Names[I]);
end;

function GenerateSupportRef: string;
var
  I: Integer;
  S: string;
begin
  { A support reference is a correlation id printed in the log, not a secret,
    so Random() is sufficient and needs no WinAPI. Pascal Script has no
    Randomize: Setup calls it itself in InitializeCommonVars before any script
    runs, so the generator is already seeded when this executes. }
  S := '';
  for I := 1 to SUPPORT_REF_LENGTH do
    S := S + Copy(HEX_CHARS, Random(16) + 1, 1);
  Result := S;
end;

function GetTargetDescription: string;
begin
  { The version is known from the ISPP define }
  Result := 'bundle-v{#VERSION_NUM} (windows-{#BUNDLE_ARCH})';
end;

{ Everything between the REDACT-SOURCE markers is extracted verbatim by
  scripts/test-windows-installer.ps1, compiled with Free Pascal and executed
  against fixture cases. Keep this block free of Inno-only constructs. }
{ BEGIN REDACT-SOURCE }
function CharAt(const S: string; Index: Integer): Char;
begin
  if (Index >= 1) and (Index <= Length(S)) then
    Result := S[Index]
  else
    Result := #0;
end;

function FindFrom(const Needle, Haystack: string; Start: Integer): Integer;
var
  P: Integer;
begin
  if (Start < 1) or (Start > Length(Haystack)) then
  begin
    Result := 0;
    Exit;
  end;
  P := Pos(Needle, Copy(Haystack, Start, Length(Haystack) - Start + 1));
  if P = 0 then
    Result := 0
  else
    Result := Start + P - 1;
end;

function IsAuthorityDelimiter(C: Char): Boolean;
begin
  Result := (C = #0) or (C = '/') or (C = ' ') or (C = '@') or (C = '"') or
            (C = #13) or (C = #10);
end;

function IsValueDelimiter(C: Char): Boolean;
begin
  Result := (C = #0) or (C = ' ') or (C = '"') or (C = '''') or (C = ',') or
            (C = ';') or (C = ')') or (C = #13) or (C = #10);
end;

{ Replaces the value of one credential-shaped key ("key=value", "key: value")
  with [redacted]. Case-insensitive on the key, literal on the value. }
function RedactKeyValue(const Text, Token: string): string;
var
  S: string;
  P, ValueStart, ValueEnd: Integer;
begin
  S := Text;
  P := FindFrom(Token, Lowercase(S), 1);
  while P > 0 do
  begin
    ValueStart := P + Length(Token);
    while CharAt(S, ValueStart) = ' ' do
      ValueStart := ValueStart + 1;
    if (CharAt(S, ValueStart) = '=') or (CharAt(S, ValueStart) = ':') then
    begin
      ValueStart := ValueStart + 1;
      while (CharAt(S, ValueStart) = ' ') or (CharAt(S, ValueStart) = '"') or
            (CharAt(S, ValueStart) = '''') do
        ValueStart := ValueStart + 1;
      { Keep the authentication scheme visible; only the credential goes. }
      if Copy(Lowercase(S), ValueStart, 7) = 'bearer ' then
        ValueStart := ValueStart + 7
      else if Copy(Lowercase(S), ValueStart, 6) = 'basic ' then
        ValueStart := ValueStart + 6;
      ValueEnd := ValueStart;
      while not IsValueDelimiter(CharAt(S, ValueEnd)) do
        ValueEnd := ValueEnd + 1;
      if ValueEnd > ValueStart then
      begin
        Delete(S, ValueStart, ValueEnd - ValueStart);
        Insert('[redacted]', S, ValueStart);
        P := ValueStart + Length('[redacted]');
      end
      else
        P := ValueStart + 1;
    end
    else
      P := P + Length(Token);
    P := FindFrom(Token, Lowercase(S), P);
  end;
  Result := S;
end;

{ Removes credentials from installer diagnostics before they reach the install
  log or the support block. Two shapes are handled:
    1. scheme://user:password@host  ->  scheme://[redacted]@host
    2. key=value / key: value for a conservative list of credential keys.
  StringChangeEx is literal-only, so this is a real scanner, not a regex. }
function Redact(const Text: string): string;
var
  S: string;
  P, Q: Integer;
begin
  S := Text;

  P := FindFrom('://', S, 1);
  while P > 0 do
  begin
    Q := P + 3;
    while not IsAuthorityDelimiter(CharAt(S, Q)) do
      Q := Q + 1;
    if CharAt(S, Q) = '@' then
    begin
      { Only userinfo that carries a password separator is a credential. }
      if Pos(':', Copy(S, P + 3, Q - (P + 3))) > 0 then
      begin
        Delete(S, P + 3, Q - (P + 3));
        Insert('[redacted]', S, P + 3);
        Q := P + 3 + Length('[redacted]');
      end
      else
        Q := Q + 1;
    end
    else
      Q := P + 3;
    P := FindFrom('://', S, Q);
  end;

  S := RedactKeyValue(S, 'password');
  S := RedactKeyValue(S, 'passwd');
  S := RedactKeyValue(S, 'token');
  S := RedactKeyValue(S, 'secret');
  S := RedactKeyValue(S, 'api_key');
  S := RedactKeyValue(S, 'apikey');
  S := RedactKeyValue(S, 'api-key');
  S := RedactKeyValue(S, 'authorization');
  S := RedactKeyValue(S, 'access_key');
  S := RedactKeyValue(S, 'signature');
  S := RedactKeyValue(S, 'credential');
  S := RedactKeyValue(S, 'credentials');

  Result := S;
end;
{ END REDACT-SOURCE }

procedure PrintSupportBlock;
var
  TargetDesc: string;
  LogDisplay: string;
  Msg: string;
begin
  if SupportBlockShown then
    Exit;
  SupportBlockShown := True;
  TargetDesc := GetTargetDescription;
  if LogFilePath <> '' then
    LogDisplay := LogFilePath
  else
    LogDisplay := '(no log was created - the installer failed before logging started)';
  Msg := #13#10 +
    '----- Farna Control install failed: support reference ' + SupportRef + ' -----' + #13#10 +
    '  Install target   : ' + Redact(TargetDesc) + #13#10 +
    '  Failing stage    : ' + Redact(CurrentStage) + #13#10 +
    '  Install log      : ' + Redact(LogDisplay) + #13#10 +
    '  Support reference: ' + SupportRef + #13#10 + #13#10 +
    'Send this block AND the install log file above to Farna Control support so the' + #13#10 +
    'failure can be diagnosed: https://github.com/farnalabs/farna-control/issues' + #13#10 +
    '----- end of Farna Control install support block -----' + #13#10;
  WriteInstallLog(Msg);
  { MsgBox from [Code] is not suppressible by /SUPPRESSMSGBOXES (Inno Setup
    documents it among the five non-suppressible boxes), so an unattended
    /SILENT install would block on it. The transcript above already carries the
    support block; skip the dialog when Setup is running silently. }
  if not WizardSilent then
    MsgBox(Msg, mbError, MB_OK);
end;

procedure SetStage(const Stage: string);
begin
  CurrentStage := Stage;
  WriteInstallLog('Stage: ' + Stage);
end;

procedure MarkFailure(const Stage, Detail: string);
begin
  InstallFailed := True;
  CurrentStage := Stage;
  WriteInstallLog('FAILURE: ' + Detail);
end;

{ Records the deferred Windows service seam in the install transcript. Alpha
  installs a Start Menu shortcut that runs the launcher with the `start` argument
  in the foreground;
  no Windows service is registered because the launcher has no service mode yet
  (TODO(P3) in backend/src/farna/launcher/entry.py). This is a documented
  limitation, not a failure: nothing was attempted that could fail. }
procedure WriteServiceModeNotice;
begin
  WriteInstallLog(
    'NOTE: Windows service mode: Coming soon (Beta). This build installs a ' +
    'Start Menu shortcut that starts Farna Control in the foreground; no Windows ' +
    'service is registered.');
end;

{ --- product analytics opt-in (FAR-2741) ----------------------------------
  One optional wizard page, shown once, defaulting to "do not send". Choosing
  to send writes the endpoint and the ON switch into the launcher's config.env
  before it starts; the launcher adds the per-instance secret on first boot
  (FAR-2747 - Pascal Script has no cryptographic RNG). Declining writes
  nothing: absence is the off state, so the switch is deliberately NOT written
  as false. The page explains in plain words what is sent and where it goes. }

procedure InitializeWizard;
begin
  AnalyticsPage := CreateInputOptionPage(wpSelectTasks,
    'Product analytics (optional)',
    'Help improve Farna Control. Analytics is OFF unless you choose to send it.',
    'If you choose to send, once a day this instance sends aggregate counts only: ' +
    'how many organisations, pipelines, agents, schemas, teams, model backends, ' +
    'connector instances and triggers exist; run statistics (counts, durations ' +
    'and outcomes); counts of error families; and an inventory of which provider ' +
    'and connector types are in use. No prompts, pipeline outputs, credentials or ' +
    'customer content are sent. It goes to the Farnalabs telemetry service at ' +
    ANALYTICS_ENDPOINT_URL + '. You can turn it off later in the app ' +
    '(Administration, Product analytics); turning it on after declining ' +
    'requires updating the instance configuration.',
    True, False);
  AnalyticsPage.Add('Do not send analytics (default)');
  AnalyticsPage.Add('Send anonymous aggregate analytics');
  { Default OFF: the first option is the selected one. }
  AnalyticsPage.Values[0] := True;
end;

function AnalyticsOptedIn: Boolean;
begin
  Result := (AnalyticsPage <> nil) and AnalyticsPage.Values[1];
end;

function AnalyticsConfigPath: String;
begin
  Result := ExpandConstant('{localappdata}') + '\' + DATA_DIR_NAME + ANALYTICS_DATA_SUBDIR + '\config.env';
end;

{ True when a previous run already recorded an analytics decision in config.env.
  The page is skipped in that case, so the installer never shows a choice whose
  answer WriteProductAnalyticsConfig would have to ignore. On an upgrade from a
  version that predates FAR-2741 the launcher has written config.env but it has
  no analytics switch, so the page still appears and ACCEPT appends the keys. }
function AnalyticsConfigured: Boolean;
var
  ConfigPath: String;
  Content: AnsiString;
begin
  Result := False;
  ConfigPath := AnalyticsConfigPath;
  if not FileExists(ConfigPath) then
    Exit;
  if not LoadStringFromFile(ConfigPath, Content) then
    Exit;
  Result := Pos('FARNA_CONTROL_PRODUCT_ANALYTICS_ENABLED=', Content) > 0;
end;

function ShouldSkipPage(PageID: Integer): Boolean;
begin
  Result := (AnalyticsPage <> nil) and (PageID = AnalyticsPage.ID) and AnalyticsConfigured;
end;

procedure WriteProductAnalyticsConfig;
var
  ConfigDir: String;
  ConfigPath: String;
  Content: String;
  Existing: AnsiString;
  Append: Boolean;
begin
  if not AnalyticsOptedIn then
  begin
    WriteInstallLog('Product analytics: not enabled (default). No analytics settings written.');
    Exit;
  end;
  ConfigDir := ExpandConstant('{localappdata}') + '\' + DATA_DIR_NAME + ANALYTICS_DATA_SUBDIR;
  ConfigPath := ConfigDir + '\config.env';
  if not ForceDirectories(ConfigDir) then
  begin
    MarkFailure('post-install', 'could not create the native data directory for the analytics opt-in: ' + ConfigDir);
    Exit;
  end;
  Content :=
    'FARNA_CONTROL_PRODUCT_ANALYTICS_ENDPOINT_URL=' + ANALYTICS_ENDPOINT_URL + #13#10 +
    'FARNA_CONTROL_PRODUCT_ANALYTICS_ENABLED=true' + #13#10;
  { The page is only shown when the analytics switch is absent, so ACCEPT either
    creates config.env (fresh install) or appends to the launcher's existing
    file (an upgrade from a version that predates FAR-2741). Appending keeps the
    launcher's SECRET_KEY/FERNET_KEY lines intact. }
  Append := FileExists(ConfigPath);
  if Append then
  begin
    Existing := '';
    if LoadStringFromFile(ConfigPath, Existing) then
    begin
      if (Length(Existing) > 0) and (Existing[Length(Existing)] <> #10) then
        Content := #13#10 + Content;
    end;
  end;
  if not SaveStringToFile(ConfigPath, Content, Append) then
  begin
    MarkFailure('post-install', 'could not write the product-analytics settings to ' + ConfigPath);
    Exit;
  end;
  WriteInstallLog('Product analytics: opt-in accepted; endpoint and ON switch written to ' + ConfigPath + ' (the launcher generates the instance secret on first boot)');
end;

function InitializeSetup: Boolean;
begin
  SupportRef := GenerateSupportRef;
  CurrentStage := 'starting up (reading arguments)';
  LogFilePath := '';
  LogActive := False;
  LogBytes := 0;
  TruncationNoted := False;
  InstallFailed := False;
  InstallCompleted := False;
  UserCancelled := False;
  SupportBlockShown := False;

  if EnsureLogDir then
  begin
    PruneInstallLogs;
    LogFilePath := GetLogDir + '\' + LOG_PREFIX +
      GetDateTimeString('yyyymmddThhnnssZ', '-', ':') + '-' + SupportRef + LOG_EXT;
    if FileExists(LogFilePath) then
      DeleteFile(LogFilePath);
    LogActive := True;
    LogBytes := 0;
    WriteInstallLog('Farna Control installer started. Support reference: ' + SupportRef);
    WriteInstallLog('Version: ' + '{#VERSION_NUM}');
    WriteInstallLog('Architecture: ' + '{#BUNDLE_ARCH}');
    WriteInstallLog('Stage: ' + CurrentStage);
  end;
  { Logging is best-effort: when the directory cannot be created the install
    still proceeds, and PrintSupportBlock says no log was captured. }

  Result := True;
end;

procedure DeinitializeSetup;
begin
  if InstallFailed then
  begin
    if not UserCancelled then
      PrintSupportBlock;
  end
  else if InstallCompleted then
    WriteInstallLog('Installer finished successfully.')
  else if not UserCancelled then
  begin
    { Setup terminated without reaching ssDone: a fatal error, not a cancel. }
    InstallFailed := True;
    PrintSupportBlock;
  end;
  LogActive := False;
end;

function NextButtonClick(CurPageID: Integer): Boolean;
begin
  if CurPageID = wpWelcome then
    SetStage('welcome page')
  else if CurPageID = wpLicense then
    SetStage('license agreement')
  else if CurPageID = wpSelectDir then
    SetStage('select install directory')
  else if CurPageID = wpSelectTasks then
    SetStage('select additional tasks')
  else if CurPageID = wpReady then
    SetStage('ready to install');
  Result := True;
end;

procedure CancelButtonClick(CurPageID: Integer; var Cancel, Confirm: Boolean);
begin
  { A user cancel is not an install failure and must not print the support block. }
  UserCancelled := True;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssInstall then
    SetStage('installing files')
  else if CurStep = ssPostInstall then
  begin
    SetStage('post-install');
    { Nothing is registered here: Alpha's launch path is the Start Menu
      shortcut and the optional post-install start check box, and the transcript
      records that service mode is deferred. }
    WriteServiceModeNotice;
    { Record the analytics opt-in (if accepted) before the first launcher start. }
    WriteProductAnalyticsConfig;
  end
  else if CurStep = ssDone then
  begin
    SetStage('finished');
    InstallCompleted := True;
  end;
end;

function ShouldOpenModulo: Boolean;
begin
  Result := not IsUninstaller;
end;

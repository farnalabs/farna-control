/* Windows native launcher for the Farna Control single-install bundle. */
/* The launcher uses the checked-by-construction wide-string helpers below and
 * builds with /WX; MSVC's C4996 deprecation warning would otherwise fail it. */
#define _CRT_SECURE_NO_WARNINGS
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <string.h>
#include <wchar.h>

#define MAX_PATH_LEN 32767
#define ENVIRONMENT_BLOCK_LEN 131072

/* The Python child's process id (its process-GROUP id, because it is created
 * CREATE_NEW_PROCESS_GROUP). The console handler reads it to forward Ctrl-C /
 * Ctrl-Break to exactly that group. 0 means "not launched yet". */
static volatile DWORD g_child_process_group_id = 0;

/* Forward a console Ctrl-C / Ctrl-Break to the Python child's group as a
 * CTRL_BREAK_EVENT, so the child's ordinary shutdown path drives its ordered
 * teardown and the launcher stays alive to reap it. Close, logoff and shutdown
 * are left to default handling, which ends this process and so triggers the Job
 * Object's kill-on-close for the whole child tree.
 *
 * The signal MUST be forwarded as CTRL_BREAK_EVENT, never CTRL_C_EVENT:
 * GenerateConsoleCtrlEvent cannot generate a CTRL_C_EVENT for a process group.
 * With a nonzero group id the call reports success while the signal is never
 * generated, and the child is created CREATE_NEW_PROCESS_GROUP (Ctrl+C disabled
 * for the group anyway) - so a forwarded Ctrl+C would be a silent no-op AND
 * returning TRUE would suppress this process's own default termination. A
 * CTRL_BREAK_EVENT IS deliverable to the group; the child maps it to its
 * ordered shutdown path. Return TRUE only when the event was actually
 * delivered; a failed call returns FALSE so default handling still terminates
 * the launcher and, via the Job Object, the child tree. */
static BOOL WINAPI console_ctrl_handler(DWORD ctrl_type) {
    DWORD group = g_child_process_group_id;
    if ((ctrl_type == CTRL_C_EVENT || ctrl_type == CTRL_BREAK_EVENT) && group != 0) {
        if (GenerateConsoleCtrlEvent(CTRL_BREAK_EVENT, group)) {
            return TRUE; /* delivered to the child's group: keep waiting to reap it */
        }
        return FALSE; /* could not forward: fall back to default termination */
    }
    return FALSE;
}

/* Create an unnamed Job Object whose members die when its last handle closes.
 * Binding the launched child (and, by inheritance, its whole subtree) makes a
 * launcher crash or a close-button click an orphan-free teardown: the kernel
 * kills the tree even when no code of ours gets to run. Returns NULL on
 * failure; the caller then falls back to the process-group teardown. */
static HANDLE create_kill_on_close_job(void) {
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION limits;
    HANDLE job;
    memset(&limits, 0, sizeof(limits));
    job = CreateJobObjectW(NULL, NULL);
    if (job == NULL) return NULL;
    limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
    if (!SetInformationJobObject(job, JobObjectExtendedLimitInformation, &limits, sizeof(limits))) {
        CloseHandle(job);
        return NULL;
    }
    return job;
}

static BOOL get_executable_dir(wchar_t *buf, DWORD buf_len) {
    DWORD len = GetModuleFileNameW(NULL, buf, buf_len);
    wchar_t *last_slash;
    if (len == 0 || len >= buf_len) return FALSE;
    last_slash = wcsrchr(buf, L'\\');
    if (last_slash == NULL) return FALSE;
    *last_slash = L'\0';
    return TRUE;
}

static BOOL path_append(wchar_t *dest, size_t dest_len, const wchar_t *component) {
    size_t used = wcslen(dest);
    size_t component_len = wcslen(component);
    size_t separator = used > 0 && dest[used - 1] != L'\\' ? 1 : 0;
    if (used + separator + component_len + 1 > dest_len) return FALSE;
    if (separator) dest[used++] = L'\\';
    wmemcpy(dest + used, component, component_len + 1);
    return TRUE;
}

static BOOL build_path(wchar_t *buffer, size_t buffer_len, const wchar_t *root, const wchar_t *first, const wchar_t *second) {
    if (wcslen(root) >= buffer_len) return FALSE;
    wcscpy(buffer, root);
    if (!path_append(buffer, buffer_len, first)) return FALSE;
    return second == NULL || path_append(buffer, buffer_len, second);
}

#define ENV_READ_ERROR (-1)
#define ENV_READ_SKIP 0
#define ENV_READ_FOUND 1

/* Returns ENV_READ_FOUND with a value, ENV_READ_SKIP when an optional variable
 * is absent or empty, or ENV_READ_ERROR when a required variable is unusable.
 * A present-but-empty variable returns zero from GetEnvironmentVariableW while
 * GetLastError stays ERROR_SUCCESS, so length alone cannot distinguish it from
 * an absent variable. */
static int read_inherited_env(const wchar_t *name, wchar_t *value, size_t value_len, BOOL required) {
    DWORD length;
    DWORD error;
    SetLastError(ERROR_SUCCESS);
    length = GetEnvironmentVariableW(name, value, (DWORD)value_len);
    if (length == 0) {
        error = GetLastError();
        if (error == ERROR_ENVVAR_NOT_FOUND || error == ERROR_SUCCESS) {
            /* Absent or present-but-empty: skip optional, reject required. */
            return required ? ENV_READ_ERROR : ENV_READ_SKIP;
        }
        return ENV_READ_ERROR;
    }
    return length < value_len ? ENV_READ_FOUND : ENV_READ_ERROR;
}

static BOOL append_environment_entry(wchar_t *block, size_t block_len, size_t *used, const wchar_t *name, const wchar_t *value) {
    size_t name_len = wcslen(name);
    size_t value_len = wcslen(value);
    size_t entry_len = name_len + 1 + value_len + 1;
    if (*used + entry_len + 1 > block_len) return FALSE;
    wmemcpy(block + *used, name, name_len);
    *used += name_len;
    block[(*used)++] = L'=';
    wmemcpy(block + *used, value, value_len);
    *used += value_len;
    block[(*used)++] = L'\0';
    block[*used] = L'\0';
    return TRUE;
}

static BOOL append_inherited_env(wchar_t *block, size_t block_len, size_t *used, const wchar_t *name, BOOL required) {
    wchar_t value[ENVIRONMENT_BLOCK_LEN];
    int status = read_inherited_env(name, value, sizeof(value) / sizeof(value[0]), required);
    if (status == ENV_READ_SKIP) return TRUE;
    if (status == ENV_READ_ERROR) return FALSE;
    return append_environment_entry(block, block_len, used, name, value);
}

/*
 * Build the child environment instead of inheriting the caller's environment.
 * The allowlist deliberately excludes interpreter/DLL and certificate controls
 * such as PYTHONHOME, PYTHONUSERBASE, OPENSSL_CONF, SSL_CERT_FILE,
 * SSL_CERT_DIR, REQUESTS_CA_BUNDLE, and CURL_CA_BUNDLE. TLS uses the Windows
 * certificate store; the bundled runtime owns every executable search path.
 * Identity and Windows service plumbing remain available to the child.
 *
 * Operator-facing FARNA_CONTROL_* settings are forwarded deliberately from
 * the launching process through the explicit operator_env_allowlist below -
 * never by copying arbitrary inherited FARNA_CONTROL_* variables. The clean
 * child environment is intentional: secrets (database URLs, secret/Fernet
 * keys, admin/demo credentials, USERS, API keys, tokens, licence and signing
 * material) are NOT forwarded and remain owned by config.env/secrets.json.
 * FARNA_CONTROL_FIRST_RUN_SETUP is deliberately NOT forwarded either: it is a
 * default composed into config.env (config_source.compose_config), so a
 * process export must not outrank the persisted value (FAR-3085).
 *
 * Each listed name is optional: absent or empty is skipped, and a present
 * value keeps the operator's value. The list is kept in lockstep with the
 * documented configuration reference and its contract tests
 * (backend/tests/unit/launcher/test_env_contract.py).
 */
static const wchar_t *const operator_env_allowlist[] = {
    /* Logging, diagnostics and environment identity. */
    L"FARNA_CONTROL_LOG_LEVEL",
    L"FARNA_CONTROL_SLOW_CALLBACK_WARN_MS",
    L"FARNA_CONTROL_ENV",
    /* Readiness health-check timeouts and hygiene grading thresholds. */
    L"FARNA_CONTROL_HEALTH_TIMEOUT_SECONDS",
    L"FARNA_CONTROL_HEALTH_DB_TIMEOUT_SECONDS",
    L"FARNA_CONTROL_HEALTH_REDIS_TIMEOUT_SECONDS",
    L"FARNA_CONTROL_HEALTH_CHECKPOINTER_TIMEOUT_SECONDS",
    L"FARNA_CONTROL_HEALTH_MIGRATIONS_TIMEOUT_SECONDS",
    L"FARNA_CONTROL_HEALTH_DB_HYGIENE_TIMEOUT_SECONDS",
    L"FARNA_CONTROL_HEALTH_DB_HYGIENE_MIN_DEAD_TUPLES",
    L"FARNA_CONTROL_HEALTH_DB_HYGIENE_DEAD_RATIO",
    /* Token/session and streaming timeouts. */
    L"FARNA_CONTROL_WS_TOKEN_TTL_SECONDS",
    L"FARNA_CONTROL_ACCESS_TOKEN_MINUTES",
    L"FARNA_CONTROL_REFRESH_TOKEN_TTL_HOURS",
    L"FARNA_CONTROL_SSE_ZOMBIE_TIMEOUT_SECONDS",
    /* Auth rate-limiting throttle knobs (not the bypass token secret). */
    L"FARNA_CONTROL_AUTH_RATE_LIMIT_ENABLED",
    L"FARNA_CONTROL_AUTH_MAX_ATTEMPTS",
    L"FARNA_CONTROL_AUTH_WINDOW_SECONDS",
    /* Observability configuration. */
    L"FARNA_CONTROL_TELEMETRY_ENABLED",
    L"FARNA_CONTROL_OTLP_TRACES_ENDPOINT",
    L"FARNA_CONTROL_OTEL_SERVICE_NAME"
};

static BOOL build_clean_environment(const wchar_t *bundle_root, const wchar_t *bundle_bin_dir, const wchar_t *frontend_dist_dir, const wchar_t *python_path, const wchar_t *path_value, wchar_t **environment) {
    static const wchar_t *const inherited_allowlist[] = {
        L"SYSTEMROOT", L"WINDIR", L"TEMP", L"TMP", L"USERPROFILE", L"APPDATA", L"LOCALAPPDATA",
        L"PROGRAMDATA", L"ALLUSERSPROFILE", L"HOMEDRIVE", L"HOMEPATH", L"USERNAME", L"USERDOMAIN",
        L"USERDOMAIN_ROAMINGPROFILE", L"COMPUTERNAME", L"LOGONSERVER", L"SESSIONNAME", L"NUMBER_OF_PROCESSORS",
        L"PROCESSOR_ARCHITECTURE", L"PROCESSOR_IDENTIFIER", L"PROCESSOR_LEVEL", L"PROCESSOR_REVISION",
        L"OS", L"PATHEXT", L"COMSPEC", L"SERVICE_NAME", L"SERVICE_ID", L"SERVICE_INSTANCE_ID"
    };
    wchar_t *block = (wchar_t *)calloc(ENVIRONMENT_BLOCK_LEN, sizeof(wchar_t));
    size_t used = 0;
    size_t index;
    wchar_t python_home[MAX_PATH_LEN];
    if (block == NULL) return FALSE;
    for (index = 0; index < sizeof(inherited_allowlist) / sizeof(inherited_allowlist[0]); index++) {
        BOOL required = wcscmp(inherited_allowlist[index], L"SYSTEMROOT") == 0 || wcscmp(inherited_allowlist[index], L"WINDIR") == 0;
        if (!append_inherited_env(block, ENVIRONMENT_BLOCK_LEN, &used, inherited_allowlist[index], required)) {
            free(block);
            return FALSE;
        }
    }
    for (index = 0; index < sizeof(operator_env_allowlist) / sizeof(operator_env_allowlist[0]); index++) {
        if (!append_inherited_env(block, ENVIRONMENT_BLOCK_LEN, &used, operator_env_allowlist[index], FALSE)) {
            free(block);
            return FALSE;
        }
    }
    if (!build_path(python_home, MAX_PATH_LEN, bundle_root, L"runtime", L"python") ||
        !append_environment_entry(block, ENVIRONMENT_BLOCK_LEN, &used, L"PATH", path_value) ||
        !append_environment_entry(block, ENVIRONMENT_BLOCK_LEN, &used, L"PYTHONPATH", python_path) ||
        !append_environment_entry(block, ENVIRONMENT_BLOCK_LEN, &used, L"PYTHONHOME", python_home) ||
        /* The NAME must equal farna.launcher.entry.BUNDLED_BIN_DIR_ENV - the
         * resolver reads exactly this variable and ignores any other spelling.
         * The VALUE here is <bundle>\bin, which today holds only modulo.exe:
         * scripts/windows/build-launcher.ps1 stages no PostgreSQL/Redis payload
         * at all, so the Windows boot gate cannot pass regardless of this name.
         * FAR-2554 aligns the NAME only; the Windows bundled payload layout is
         * a separate follow-up. Do not read this as functional alignment. */
        !append_environment_entry(block, ENVIRONMENT_BLOCK_LEN, &used, L"FARNA_CONTROL_BUNDLED_BIN_DIR", bundle_bin_dir) ||
        /* FAR-3318: the OS-sandbox executor resolver reads
         * <install_root>/mxc/<executor> using farna.launcher.env_contract
         * INSTALL_ROOT_ENV. The installer places the pinned MXC tree at
         * <bundle>\\mxc (copied from the verified artefact and signed before
         * packaging), so the launcher states the bundle root as the install
         * root; the resolver then finds <bundle>\\mxc\\wxc-exec.exe. */
        !append_environment_entry(block, ENVIRONMENT_BLOCK_LEN, &used, L"FARNA_CONTROL_INSTALL_ROOT", bundle_root) ||
        /* The single-port SPA contract (farna.launcher.env_contract). This is a
         * NEW capability on Windows, not a rename: before FAR-2563 this launcher
         * exported no SPA name at all, so a Windows install never served the
         * built SPA (build-launcher.ps1 does stage <bundle>\frontend-dist). The
         * names must be the canonical FARNA_CONTROL_* spelling the API reads.
         * .github/workflows/windows-artifacts.yml compiles this file on every
         * push to main that touches it, on a weekly schedule and on dispatch,
         * so it does get compiled in CI; but the default Alpha release path
         * skips windows-native-artifacts/windows-installer unless
         * include_windows=true, so nothing packages or boots the Windows
         * bundle there. A compile also cannot compare these names with the
         * Python readers, so the anchored C sweep in
         * backend/tests/unit/launcher/test_env_contract.py is the contract
         * gate. */
        !append_environment_entry(block, ENVIRONMENT_BLOCK_LEN, &used, L"FARNA_CONTROL_SERVE_SPA", L"1") ||
        /* The browser first-run setup flag (FAR-3085 / FAR-3080) is NOT set
         * here, and must not be. It is a default, not a lock: the native
         * launcher opts the bundle in by composing FARNA_CONTROL_FIRST_RUN_SETUP=1
         * into the config.env it writes on start (farna.launcher.config_source
         * .compose_config). Forcing it into the child environment block would
         * outrank BOTH a persisted config.env value and an operator's setting,
         * so an operator who disabled /setup would find it silently re-enabled
         * on the next boot (write_pinned_env_file rewrites config.env from the
         * resolved value every start). Letting config_source derive it keeps the
         * documented env > config.env > derived precedence intact. */
        !append_environment_entry(block, ENVIRONMENT_BLOCK_LEN, &used, L"FARNA_CONTROL_FRONTEND_DIST", frontend_dist_dir)) {
        free(block);
        return FALSE;
    }
    *environment = block;
    return TRUE;
}

static BOOL checked_add_size(size_t *total, size_t value) {
    if (value > SIZE_MAX - *total) return FALSE;
    *total += value;
    return TRUE;
}

static BOOL quoted_arg_length(const wchar_t *arg, size_t *length) {
    size_t result = 2;
    const wchar_t *cursor;
    size_t backslashes = 0;
    for (cursor = arg; *cursor != L'\0'; cursor++) {
        if (*cursor == L'\\') {
            if (backslashes == SIZE_MAX) return FALSE;
            backslashes++;
        } else {
            size_t escaped_segment;
            if (backslashes == SIZE_MAX) return FALSE;
            escaped_segment = backslashes + 1;
            if (*cursor == L'"' && !checked_add_size(&result, escaped_segment)) return FALSE;
            if (!checked_add_size(&result, escaped_segment)) return FALSE;
            backslashes = 0;
        }
    }
    if (backslashes > (SIZE_MAX - result) / 2) return FALSE;
    *length = result + backslashes * 2;
    return TRUE;
}

/* Emit a pending run of backslashes verbatim, as a literal character needs. */
static wchar_t *emit_backslashes(wchar_t *cursor, size_t backslashes) {
    while (backslashes > 0) {
        *cursor++ = L'\\';
        backslashes--;
    }
    return cursor;
}

/* Emit a pending run of backslashes doubled, as a literal quote requires so the
 * child's argument parser reads the run back verbatim. */
static wchar_t *emit_doubled_backslashes(wchar_t *cursor, size_t backslashes) {
    while (backslashes > 0) {
        *cursor++ = L'\\';
        *cursor++ = L'\\';
        backslashes--;
    }
    return cursor;
}

static wchar_t *append_quoted_arg(wchar_t *cursor, const wchar_t *arg) {
    size_t backslashes = 0;
    *cursor++ = L'"';
    for (const wchar_t *source = arg; *source != L'\0'; source++) {
        if (*source == L'\\') {
            backslashes++;
            continue;
        }
        if (*source == L'"') {
            cursor = emit_doubled_backslashes(cursor, backslashes);
            *cursor++ = L'\\';
            backslashes = 0;
        }
        cursor = emit_backslashes(cursor, backslashes);
        backslashes = 0;
        *cursor++ = *source;
    }
    cursor = emit_backslashes(cursor, backslashes);
    *cursor++ = L'"';
    return cursor;
}

static wchar_t *build_command_line(const wchar_t *python_exe, int argc, wchar_t *argv[]) {
    static const wchar_t module_invocation[] = L" -m farna.cli.main";
    size_t total = 0;
    size_t argument_length;
    int index;
    wchar_t *command_line;
    wchar_t *cursor;

    if (!quoted_arg_length(python_exe, &argument_length) ||
        !checked_add_size(&total, argument_length) ||
        !checked_add_size(&total, wcslen(module_invocation)) ||
        !checked_add_size(&total, 1)) {
        return NULL;
    }
    for (index = 1; index < argc; index++) {
        if (!quoted_arg_length(argv[index], &argument_length) ||
            !checked_add_size(&total, argument_length) ||
            !checked_add_size(&total, 1)) {
            return NULL;
        }
    }
    if (total > SIZE_MAX / sizeof(wchar_t)) return NULL;
    command_line = (wchar_t *)malloc(total * sizeof(wchar_t));
    if (command_line == NULL) return NULL;
    cursor = append_quoted_arg(command_line, python_exe);
    wcscpy(cursor, module_invocation);
    cursor += wcslen(module_invocation);
    for (index = 1; index < argc; index++) {
        *cursor++ = L' ';
        cursor = append_quoted_arg(cursor, argv[index]);
    }
    *cursor = L'\0';
    return command_line;
}

static BOOL build_pythonpath(const wchar_t *bundle_root, wchar_t *pythonpath, size_t pythonpath_len) {
    wchar_t component[MAX_PATH_LEN];
    if (wcslen(bundle_root) >= MAX_PATH_LEN) return FALSE;
    wcscpy(component, bundle_root);
    if (!path_append(component, MAX_PATH_LEN, L"backend") || !path_append(component, MAX_PATH_LEN, L"src")) return FALSE;
    if (wcslen(component) + 1 > pythonpath_len) return FALSE;
    wcscpy(pythonpath, component);
    wcscpy(component, bundle_root);
    if (!path_append(component, MAX_PATH_LEN, L"runtime") || !path_append(component, MAX_PATH_LEN, L"python") || !path_append(component, MAX_PATH_LEN, L"Lib") || !path_append(component, MAX_PATH_LEN, L"site-packages")) return FALSE;
    if (wcslen(pythonpath) + 1 + wcslen(component) + 1 > pythonpath_len) return FALSE;
    wcscat(pythonpath, L";");
    wcscat(pythonpath, component);
    wcscpy(component, bundle_root);
    if (!path_append(component, MAX_PATH_LEN, L"runtime") || !path_append(component, MAX_PATH_LEN, L"Lib")) return FALSE;
    if (wcslen(pythonpath) + 1 + wcslen(component) + 1 > pythonpath_len) return FALSE;
    wcscat(pythonpath, L";");
    wcscat(pythonpath, component);
    return TRUE;
}

int wmain(int argc, wchar_t *argv[]) {
    /* These path buffers total ~1 MB; keeping them on the default 1 MB stack
     * overflows it. The launcher is single-threaded, so make them static. */
    static wchar_t exe_dir[MAX_PATH_LEN];
    static wchar_t bundle_root[MAX_PATH_LEN];
    static wchar_t bundle_bin_dir[MAX_PATH_LEN];
    static wchar_t frontend_dist[MAX_PATH_LEN];
    static wchar_t runtime_bin[MAX_PATH_LEN];
    static wchar_t path_value[MAX_PATH_LEN * 4];
    static wchar_t pythonpath[MAX_PATH_LEN * 4];
    static wchar_t python_exe[MAX_PATH_LEN];
    wchar_t *last_slash;
    wchar_t *command_line;
    wchar_t *environment = NULL;
    STARTUPINFOW startup = {0};
    PROCESS_INFORMATION process = {0};
    HANDLE job = NULL;
    DWORD exit_code;

    if (!get_executable_dir(exe_dir, MAX_PATH_LEN)) {
        fwprintf(stderr, L"Failed to get executable directory\n");
        return 1;
    }
    wcscpy(bundle_root, exe_dir);
    last_slash = wcsrchr(bundle_root, L'\\');
    if (last_slash == NULL) {
        fwprintf(stderr, L"Unexpected launcher location\n");
        return 1;
    }
    *last_slash = L'\0';
    if (!build_path(bundle_bin_dir, MAX_PATH_LEN, bundle_root, L"bin", NULL) ||
        !build_path(frontend_dist, MAX_PATH_LEN, bundle_root, L"frontend-dist", NULL) ||
        !build_path(runtime_bin, MAX_PATH_LEN, bundle_root, L"runtime", L"bin") ||
        wcslen(bundle_bin_dir) + 1 + wcslen(runtime_bin) + 1 > sizeof(path_value) / sizeof(path_value[0]) ||
        !build_pythonpath(bundle_root, pythonpath, sizeof(pythonpath) / sizeof(pythonpath[0]))) {
        fwprintf(stderr, L"Failed to construct bundle paths\n");
        return 1;
    }
    wcscpy(path_value, bundle_bin_dir);
    wcscat(path_value, L";");
    wcscat(path_value, runtime_bin);
    if (!build_path(python_exe, MAX_PATH_LEN, bundle_root, L"runtime", L"bin") || !path_append(python_exe, MAX_PATH_LEN, L"python3.exe") || GetFileAttributesW(python_exe) == INVALID_FILE_ATTRIBUTES) {
        fwprintf(stderr, L"Python executable not found at runtime\\bin\\python3.exe (runtime/python must contain the complete PBS tree)\n");
        return 1;
    }
    if (!build_clean_environment(bundle_root, bundle_bin_dir, frontend_dist, pythonpath, path_value, &environment)) {
        fwprintf(stderr, L"Failed to construct the clean bundled runtime environment\n");
        return 1;
    }
    command_line = build_command_line(python_exe, argc, argv);
    if (command_line == NULL) {
        fwprintf(stderr, L"Failed to build Python command line\n");
        free(environment);
        return 1;
    }
    startup.cb = sizeof(startup);
    job = create_kill_on_close_job();
    if (!SetConsoleCtrlHandler(console_ctrl_handler, TRUE)) {
        fwprintf(stderr, L"Warning: could not install the console control handler (error %lu)\n", GetLastError());
    }
    if (!CreateProcessW(python_exe, command_line, NULL, NULL, TRUE, CREATE_UNICODE_ENVIRONMENT | CREATE_NEW_PROCESS_GROUP, environment, bundle_root, &startup, &process)) {
        fwprintf(stderr, L"Failed to launch Python (error %lu)\n", GetLastError());
        if (job != NULL) CloseHandle(job);
        free(command_line);
        free(environment);
        return 1;
    }
    free(command_line);
    free(environment);
    g_child_process_group_id = process.dwProcessId;
    if (job != NULL && !AssignProcessToJobObject(job, process.hProcess)) {
        /* A locked-down host may refuse the assignment (e.g. an inherited job
         * that cannot nest). The process-group teardown still runs; only the
         * crash-proof kill-on-close backstop is lost, so warn and continue. */
        fwprintf(stderr, L"Warning: could not bind the child to the Job Object (error %lu); teardown falls back to the process group\n", GetLastError());
    }
    WaitForSingleObject(process.hProcess, INFINITE);
    if (!GetExitCodeProcess(process.hProcess, &exit_code)) exit_code = 1;
    g_child_process_group_id = 0;
    CloseHandle(process.hProcess);
    CloseHandle(process.hThread);
    if (job != NULL) {
        /* Closing the last job handle triggers kill-on-close: any descendant
         * that outlived the child (a crashed child leaving a service behind)
         * is reaped here rather than orphaning the stack. */
        CloseHandle(job);
    }
    return (int)exit_code;
}

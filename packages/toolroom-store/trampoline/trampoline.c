/*
 * Minimal Win32 PE32+ executable trampoline for livery.toolroom.store.
 *
 * Replaces `.cmd` wrappers for `.exe` targets on Windows so arguments
 * pass directly via CreateProcessW without cmd.exe mangling `^`, `%VAR%`,
 * `&`, or quotes.
 *
 * Trailer format appended to the end of this binary:
 *   [PE32+ image]
 *   [UTF-8 target path][NUL][UTF-8 quoted command-line prefix]
 *   [uint32_le payload_byte_length]
 *   [4-byte magic: 'L', 'S', 'H', 'M']
 *
 * Built freestanding against kernel32.dll only (no CRT, no SDK headers).
 */

typedef unsigned char uint8_t;
typedef unsigned short uint16_t;
typedef unsigned int uint32_t;
typedef int int32_t;
typedef unsigned long long uint64_t;
typedef long long int64_t;

#define GENERIC_READ 0x80000000U
#define FILE_SHARE_ALL 0x00000007U
#define OPEN_EXISTING 3U
#define FILE_ATTRIBUTE_NORMAL 0x00000080U
#define FILE_BEGIN 0U
#define CP_UTF8 65001U
#define HEAP_ZERO_MEMORY 0x00000008U
#define INFINITE 0xFFFFFFFFU
#define STD_ERROR_HANDLE ((uint32_t)-12)
#define MAX_WPATH 32768U
#define MAX_PAYLOAD (1024U * 1024U)
#define CTRL_C_EVENT 0U
#define CTRL_BREAK_EVENT 1U

typedef struct {
    uint32_t cb;
    uint16_t *lpReserved;
    uint16_t *lpDesktop;
    uint16_t *lpTitle;
    uint32_t dwX;
    uint32_t dwY;
    uint32_t dwXSize;
    uint32_t dwYSize;
    uint32_t dwXCountChars;
    uint32_t dwYCountChars;
    uint32_t dwFillAttribute;
    uint32_t dwFlags;
    uint16_t wShowWindow;
    uint16_t cbReserved2;
    uint8_t *lpReserved2;
    void *hStdInput;
    void *hStdOutput;
    void *hStdError;
} STARTUPINFOW;

typedef struct {
    void *hProcess;
    void *hThread;
    uint32_t dwProcessId;
    uint32_t dwThreadId;
} PROCESS_INFORMATION;

typedef int32_t (*PHANDLER_ROUTINE)(uint32_t);

__declspec(dllimport) uint32_t GetModuleFileNameW(
    void *hModule, uint16_t *lpFilename, uint32_t nSize
);
__declspec(dllimport) void *CreateFileW(
    const uint16_t *lpFileName,
    uint32_t dwDesiredAccess,
    uint32_t dwShareMode,
    void *lpSecurityAttributes,
    uint32_t dwCreationDisposition,
    uint32_t dwFlagsAndAttributes,
    void *hTemplateFile
);
__declspec(dllimport) int32_t GetFileSizeEx(void *hFile, int64_t *lpFileSize);
__declspec(dllimport) int32_t SetFilePointerEx(
    void *hFile,
    int64_t liDistanceToMove,
    int64_t *lpNewFilePointer,
    uint32_t dwMoveMethod
);
__declspec(dllimport) int32_t ReadFile(
    void *hFile,
    void *lpBuffer,
    uint32_t nNumberOfBytesToRead,
    uint32_t *lpNumberOfBytesRead,
    void *lpOverlapped
);
__declspec(dllimport) int32_t CloseHandle(void *hObject);
__declspec(dllimport) int32_t MultiByteToWideChar(
    uint32_t CodePage,
    uint32_t dwFlags,
    const char *lpMultiByteStr,
    int32_t cbMultiByte,
    uint16_t *lpWideCharStr,
    int32_t cchWideChar
);
__declspec(dllimport) uint16_t *GetCommandLineW(void);
__declspec(dllimport) void *GetProcessHeap(void);
__declspec(dllimport) void *HeapAlloc(
    void *hHeap, uint32_t dwFlags, uint64_t dwBytes
);
__declspec(dllimport) int32_t SetConsoleCtrlHandler(
    PHANDLER_ROUTINE HandlerRoutine, int32_t Add
);
__declspec(dllimport) int32_t CreateProcessW(
    const uint16_t *lpApplicationName,
    uint16_t *lpCommandLine,
    void *lpProcessAttributes,
    void *lpThreadAttributes,
    int32_t bInheritHandles,
    uint32_t dwCreationFlags,
    void *lpEnvironment,
    const uint16_t *lpCurrentDirectory,
    STARTUPINFOW *lpStartupInfo,
    PROCESS_INFORMATION *lpProcessInformation
);
__declspec(dllimport) uint32_t WaitForSingleObject(
    void *hHandle, uint32_t dwMilliseconds
);
__declspec(dllimport) int32_t GetExitCodeProcess(
    void *hProcess, uint32_t *lpExitCode
);
__declspec(dllimport) void *GetStdHandle(uint32_t nStdHandle);
__declspec(dllimport) int32_t WriteFile(
    void *hFile,
    const void *lpBuffer,
    uint32_t nNumberOfBytesToWrite,
    uint32_t *lpNumberOfBytesWritten,
    void *lpOverlapped
);
__declspec(dllimport) void ExitProcess(uint32_t uExitCode);

static void die(const char *msg, uint32_t len) {
    void *err = GetStdHandle(STD_ERROR_HANDLE);
    uint32_t written = 0;
    if (err && err != (void *)(int64_t)-1) {
        WriteFile(err, msg, len, &written, 0);
    }
    ExitProcess(127U);
}

static int32_t ctrl_handler(uint32_t ctrl_type) {
    /* Let the child process handle Ctrl-C / Ctrl-Break while we wait. */
    if (ctrl_type == CTRL_C_EVENT || ctrl_type == CTRL_BREAK_EVENT) {
        return 1;
    }
    return 0;
}

static uint16_t *utf8_to_wide(
    void *heap, const char *src, uint32_t src_len, uint32_t *out_chars
) {
    int32_t needed = MultiByteToWideChar(CP_UTF8, 0U, src, (int32_t)src_len, 0, 0);
    if (needed <= 0) {
        return 0;
    }
    uint16_t *buf = (uint16_t *)HeapAlloc(
        heap, HEAP_ZERO_MEMORY, ((uint64_t)needed + 1U) * sizeof(uint16_t)
    );
    if (!buf) {
        return 0;
    }
    int32_t written = MultiByteToWideChar(
        CP_UTF8, 0U, src, (int32_t)src_len, buf, needed
    );
    if (written <= 0) {
        return 0;
    }
    buf[written] = 0;
    if (out_chars) {
        *out_chars = (uint32_t)written;
    }
    return buf;
}

static const uint16_t *skip_argv0(const uint16_t *cmd) {
    /*
     * Exact Win32 argv[0] scanning rule: skip leading spaces/tabs; if the
     * executable name starts with `"`, scan to the matching `"` (backslashes
     * are literal in argv[0]); otherwise scan to the next space, tab, or NUL.
     * Everything from that point forward is the caller's exact raw argument tail.
     */
    while (*cmd == L' ' || *cmd == L'\t') {
        cmd++;
    }
    if (*cmd == L'"') {
        cmd++;
        while (*cmd && *cmd != L'"') {
            cmd++;
        }
        if (*cmd == L'"') {
            cmd++;
        }
    } else {
        while (*cmd && *cmd != L' ' && *cmd != L'\t') {
            cmd++;
        }
    }
    return cmd;
}

void mainCRTStartup(void) {
    void *heap = GetProcessHeap();
    uint16_t *exe_path = (uint16_t *)HeapAlloc(
        heap, HEAP_ZERO_MEMORY, (uint64_t)MAX_WPATH * sizeof(uint16_t)
    );
    if (!exe_path) {
        die("trampoline: out of memory\r\n", 27U);
    }
    uint32_t path_len = GetModuleFileNameW(0, exe_path, MAX_WPATH);
    if (path_len == 0U || path_len >= MAX_WPATH) {
        die("trampoline: cannot locate executable\r\n", 38U);
    }

    void *file = CreateFileW(
        exe_path, GENERIC_READ, FILE_SHARE_ALL, 0, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, 0
    );
    if (file == (void *)(int64_t)-1) {
        die("trampoline: cannot open executable\r\n", 36U);
    }

    int64_t file_size = 0;
    if (!GetFileSizeEx(file, &file_size) || file_size < 16) {
        CloseHandle(file);
        die("trampoline: missing launcher payload\r\n", 38U);
    }

    uint8_t footer[8];
    uint32_t got = 0;
    if (!SetFilePointerEx(file, file_size - 8, 0, FILE_BEGIN) ||
        !ReadFile(file, footer, 8U, &got, 0) || got != 8U ||
        footer[4] != 'L' || footer[5] != 'S' || footer[6] != 'H' || footer[7] != 'M') {
        CloseHandle(file);
        die("trampoline: invalid launcher trailer\r\n", 38U);
    }

    uint32_t payload_len =
        (uint32_t)footer[0] |
        ((uint32_t)footer[1] << 8) |
        ((uint32_t)footer[2] << 16) |
        ((uint32_t)footer[3] << 24);
    if (payload_len == 0U || payload_len > MAX_PAYLOAD ||
        (int64_t)payload_len > file_size - 8) {
        CloseHandle(file);
        die("trampoline: invalid payload length\r\n", 36U);
    }

    char *payload = (char *)HeapAlloc(heap, HEAP_ZERO_MEMORY, (uint64_t)payload_len + 1U);
    if (!payload) {
        CloseHandle(file);
        die("trampoline: out of memory\r\n", 27U);
    }
    if (!SetFilePointerEx(file, file_size - 8 - (int64_t)payload_len, 0, FILE_BEGIN) ||
        !ReadFile(file, payload, payload_len, &got, 0) || got != payload_len) {
        CloseHandle(file);
        die("trampoline: cannot read payload\r\n", 33U);
    }
    CloseHandle(file);

    /* Payload layout: <target_utf8>\0<prefix_utf8> */
    uint32_t sep = 0U;
    while (sep < payload_len && payload[sep] != '\0') {
        sep++;
    }
    if (sep == 0U || sep + 1U >= payload_len) {
        die("trampoline: malformed payload\r\n", 31U);
    }

    uint32_t prefix_chars = 0U;
    uint16_t *wtarget = utf8_to_wide(heap, payload, sep, 0);
    uint16_t *wprefix = utf8_to_wide(
        heap, payload + sep + 1U, payload_len - sep - 1U, &prefix_chars
    );
    if (!wtarget || !wprefix) {
        die("trampoline: invalid UTF-8 payload\r\n", 35U);
    }

    const uint16_t *tail = skip_argv0(GetCommandLineW());
    uint32_t tail_chars = 0U;
    while (tail[tail_chars] != 0) {
        tail_chars++;
    }

    uint32_t need_space =
        (tail_chars > 0U && tail[0] != L' ' && tail[0] != L'\t') ? 1U : 0U;
    uint16_t *cmdline = (uint16_t *)HeapAlloc(
        heap,
        HEAP_ZERO_MEMORY,
        ((uint64_t)prefix_chars + (uint64_t)need_space + (uint64_t)tail_chars + 1U) *
            sizeof(uint16_t)
    );
    if (!cmdline) {
        die("trampoline: out of memory\r\n", 27U);
    }
    for (uint32_t i = 0U; i < prefix_chars; i++) {
        cmdline[i] = wprefix[i];
    }
    if (need_space) {
        cmdline[prefix_chars] = L' ';
    }
    for (uint32_t i = 0U; i < tail_chars; i++) {
        cmdline[prefix_chars + need_space + i] = tail[i];
    }
    cmdline[prefix_chars + need_space + tail_chars] = 0;

    STARTUPINFOW si;
    volatile uint8_t *si_bytes = (volatile uint8_t *)&si;
    for (uint32_t i = 0U; i < (uint32_t)sizeof(si); i++) {
        si_bytes[i] = 0;
    }
    si.cb = (uint32_t)sizeof(si);

    PROCESS_INFORMATION pi;
    volatile uint8_t *pi_bytes = (volatile uint8_t *)&pi;
    for (uint32_t i = 0U; i < (uint32_t)sizeof(pi); i++) {
        pi_bytes[i] = 0;
    }

    SetConsoleCtrlHandler(ctrl_handler, 1);

    if (!CreateProcessW(wtarget, cmdline, 0, 0, 1, 0U, 0, 0, &si, &pi)) {
        die("trampoline: failed to launch target\r\n", 37U);
    }
    CloseHandle(pi.hThread);
    WaitForSingleObject(pi.hProcess, INFINITE);
    uint32_t code = 1U;
    GetExitCodeProcess(pi.hProcess, &code);
    CloseHandle(pi.hProcess);
    ExitProcess(code);
}

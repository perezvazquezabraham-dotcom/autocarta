"""Cierra dialogos modales conocidos de Photoshop (solo los seguros)."""
import ctypes
import sys
from ctypes import wintypes

u = ctypes.windll.user32
CB = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

SAFE_PATTERNS = (
    "no se pueden localizar los recursos enlazados",
    "cannot locate linked resources",
    "missing fonts",
    "fuentes perdidas",
    "algunas fuentes no se pueden encontrar",
    "tiene más de 2 gb",
    "tiene mas de 2 gb",
    "más de 2 gb",
    "mas de 2 gb",
    "larger than 2 gb",
    "exceeds 2 gb",
    "greater than 2 gb",
    "more than 2 gb",
    "grupos de capas anidadas",
    "nested layer groups",
    "anteriores a photoshop cs6",
    "prior to photoshop cs6",
)

_SAFE_OK_BUTTONS = (
    "ok",
    "aceptar",
    "guardar",
    "save",
    "sí",
    "si",
    "yes",
    "continuar",
    "continue",
)


def _text(hwnd):
    n = u.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 1)
    u.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def _cls(hwnd):
    buf = ctypes.create_unicode_buffer(256)
    u.GetClassNameW(hwnd, buf, 256)
    return buf.value


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def find_pids_by_exe(exe_name: str) -> list[int]:
    """PIDs por nombre de .exe via Toolhelp32 de Win32 (0 subprocesos)."""
    if sys.platform != "win32" or not exe_name:
        return []
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        kernel32.Process32FirstW.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W)]
        kernel32.Process32FirstW.restype = wintypes.BOOL
        kernel32.Process32NextW.argtypes = kernel32.Process32FirstW.argtypes
        kernel32.Process32NextW.restype = wintypes.BOOL
        snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
        if not snapshot or snapshot == ctypes.c_void_p(-1).value:
            return []
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            target = str(exe_name).casefold()
            pids: list[int] = []
            ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
            while ok:
                if entry.szExeFile.casefold() == target:
                    pids.append(int(entry.th32ProcessID))
                ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
            return pids
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(snapshot))
    except Exception:  # noqa: BLE001 - diagnostico: sin procesos ante cualquier fallo
        return []


def ps_pids():
    try:
        return find_pids_by_exe("photoshop.exe")
    except Exception:  # noqa: BLE001
        return []


def dismiss_safe_dialogs(verbose=False):
    """Busca dialogos seguros y pulsa OK. Devuelve lista de textos cerrados."""
    closed = []
    pids = ps_pids()
    if not pids:
        return closed
    tops = []

    def cb(hwnd, lp):
        pid = wintypes.DWORD()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids and u.IsWindowVisible(hwnd):
            tops.append(hwnd)
        return True

    u.EnumWindows(CB(cb), 0)
    for t in tops:
        kids = []

        def cb2(hwnd, lp):
            kids.append(hwnd)
            return True

        u.EnumChildWindows(t, CB(cb2), 0)
        texts = [_text(k).lower() for k in kids]
        joined = " | ".join(texts)
        if not any(p in joined for p in SAFE_PATTERNS):
            continue
        ok = None
        for k in kids:
            btn_lbl = _text(k).replace("&", "").strip().lower()
            if _cls(k) == "Button" and btn_lbl in _SAFE_OK_BUTTONS:
                ok = k
                break
        if ok:
            u.SendMessageW(ok, 0x00F5, 0, 0)  # BM_CLICK
            closed.append(_text(t) or joined[:80])
            if verbose:
                print("dialog dismissed:", closed[-1])
    return closed


def inspect_visible_dialogs():
    """Enumera (solo lectura) ventanas visibles de Photoshop: titulo y textos."""
    try:
        pids = ps_pids()
        if not pids:
            return []
        tops = []

        def cb(hwnd, lp):
            pid = wintypes.DWORD()
            u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value in pids and u.IsWindowVisible(hwnd):
                tops.append(hwnd)
            return True

        u.EnumWindows(CB(cb), 0)
        dialogs = []
        for t in tops:
            kids = []

            def cb2(hwnd, lp):
                kids.append(hwnd)
                return True

            u.EnumChildWindows(t, CB(cb2), 0)
            texts = [x for x in (_text(k).strip() for k in kids) if x][:8]
            dialogs.append({"title": _text(t).strip(), "texts": texts})
        return dialogs
    except Exception:  # noqa: BLE001 - diagnostico: nunca debe romper el lote
        return []


if __name__ == "__main__":
    print(dismiss_safe_dialogs(verbose=True))

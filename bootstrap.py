# Только стандартная библиотека: запускается до импорта внешних зависимостей,
# которые могут быть ещё не установлены.
from __future__ import annotations

import atexit
import importlib
from importlib import metadata
import os
import platform
import re
import signal
import subprocess
import sys


ROOT = os.path.dirname(os.path.abspath(__file__))
REQUIREMENTS = os.path.join(ROOT, "requirements.txt")
PIP_TIMEOUT = 900
SUPERVISED_ENV = "SEAL_SUPERVISED"
RESTART_CODE = 75  # не менять: его ждёт уже запущенный процесс-надзиратель на Windows

_LINE_RE = re.compile(
    r"^([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*([^;]*?)\s*(?:;\s*(.*))?$"
)
_MARKER_RE = re.compile(
    r"""^\s*(sys_platform|platform_system|os_name|python_version)\s*(==|!=|>=|<=|>|<)\s*["']([^"']*)["']\s*$"""
)
_CLAUSE_RE = re.compile(r"^(===|==|!=|~=|>=|<=|>|<)\s*(\S+)$")

_CONSOLE_RESTORE_CALLBACKS: list = []


def disable_windows_quick_edit() -> bool:
    """
    Отключает режим QuickEdit в консоли Windows, чтобы случайный клик мышью
    в окне консоли не ставил работу бота на паузу до нажатия Esc/Enter.
    При завершении процесса исходный режим консоли восстанавливается.
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.GetStdHandle.restype = ctypes.c_void_p
        kernel32.GetConsoleMode.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32))
        kernel32.SetConsoleMode.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
        handle = kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False  # ввод перенаправлен (служба, pipe и т.п.)
        # Снимаем ENABLE_QUICK_EDIT_MODE (0x0040) и ставим ENABLE_EXTENDED_FLAGS (0x0080)
        new_mode = (mode.value & ~0x0040) | 0x0080
        if new_mode != mode.value and kernel32.SetConsoleMode(handle, new_mode):
            orig = mode.value
            _CONSOLE_RESTORE_CALLBACKS.append(lambda: kernel32.SetConsoleMode(handle, orig))
            atexit.register(restore_console_mode)
            return True
    except Exception:
        pass
    return False


def restore_console_mode() -> None:
    """Восстанавливает исходный режим консоли Windows (вызывается также перед os._exit)."""
    while _CONSOLE_RESTORE_CALLBACKS:
        try:
            _CONSOLE_RESTORE_CALLBACKS.pop()()
        except Exception:
            pass


def _release(version: str) -> tuple[int, ...]:
    numbers: list[int] = []
    for part in str(version or "").split("."):
        match = re.match(r"\d+", part)
        if not match:
            break
        numbers.append(int(match.group()))
        if match.group() != part:
            break
    return tuple(numbers)


def _compare(a: tuple[int, ...], b: tuple[int, ...]) -> int:
    size = max(len(a), len(b))
    a_pad = a + (0,) * (size - len(a))
    b_pad = b + (0,) * (size - len(b))
    return (a_pad > b_pad) - (a_pad < b_pad)


def _clause_ok(installed: str, clause: str) -> bool:
    match = _CLAUSE_RE.match(clause.strip())
    if not match:
        return True
    op, wanted = match.groups()
    if op == "===":
        return installed == wanted
    if wanted.endswith(".*") and op in ("==", "!="):
        prefix = _release(wanted[:-2])
        equal = _release(installed)[: len(prefix)] == prefix
        return equal if op == "==" else not equal
    cmp_val = _compare(_release(installed), _release(wanted))
    if op == "~=":
        upper = _release(wanted)[:-1]
        return cmp_val >= 0 and _release(installed)[: len(upper)] == upper
    return {
        "==": cmp_val == 0,
        "!=": cmp_val != 0,
        ">=": cmp_val >= 0,
        "<=": cmp_val <= 0,
        ">": cmp_val > 0,
        "<": cmp_val < 0,
    }[op]


def _spec_satisfied(installed: str, spec: str) -> bool:
    clean_spec = (spec or "").strip()
    if not clean_spec:
        return True
    try:
        from packaging.specifiers import SpecifierSet
        from packaging.version import Version

        return Version(installed) in SpecifierSet(clean_spec)
    except Exception:
        for clause in filter(None, (c.strip() for c in clean_spec.split(","))):
            if not _clause_ok(installed, clause):
                return False
        return True


def _marker_applies(marker: str) -> bool | None:
    """Возвращает True/False если маркер распознан, или None если решение лучше оставить pip."""
    if not marker:
        return True
    try:
        from packaging.markers import Marker

        return bool(Marker(marker).evaluate())
    except Exception:
        pass
    values = {
        "sys_platform": sys.platform,
        "platform_system": platform.system(),
        "os_name": os.name,
    }
    for part in re.split(r"\s+and\s+", marker.strip()):
        match = _MARKER_RE.match(part)
        if not match:
            return None
        name, op, value = match.groups()
        if name == "python_version":
            ok = _clause_ok(f"{sys.version_info[0]}.{sys.version_info[1]}", op + value)
        elif op in ("==", "!="):
            ok = (values[name] == value) == (op == "==")
        else:
            return None
        if not ok:
            return False
    return True


def _installed_version(name: str) -> str | None:
    candidates = dict.fromkeys(
        (name, name.replace("-", "_"), name.replace("_", "-"), name.lower())
    )
    for candidate in candidates:
        try:
            return metadata.version(candidate)
        except metadata.PackageNotFoundError:
            continue
    return None


def requirement_problem(line: str, absent_only: bool = False) -> str | None:
    """
    Проверяет одну строку из requirements.txt через importlib.metadata (+ packaging при наличии).
    Возвращает описание проблемы или None, если зависимость удовлетворена.
    """
    line = (line or "").split(" #", 1)[0].strip()
    if not line or line.startswith(("#", "-")):
        return None
    match = _LINE_RE.match(line)
    if not match:
        return None
    name, spec, marker = match.groups()
    if _marker_applies(marker or "") is not True:
        return None
    installed = _installed_version(name)
    if installed is None:
        return f"{name} не установлен"
    if absent_only:
        return None
    if not _spec_satisfied(installed, spec or ""):
        return f"{name} {installed}, нужен {spec}"
    return None


def is_package_installed(requirement_string: str) -> bool:
    """Замена pkg_resources.require(): True, если пакет установлен и подходит по версии."""
    return requirement_problem(requirement_string) is None


def missing_requirements(path: str = REQUIREMENTS, absent_only: bool = False) -> list[str]:
    if not path or not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [
            problem
            for problem in (requirement_problem(line, absent_only=absent_only) for line in f)
            if problem
        ]


def install_requirements(path: str = REQUIREMENTS, timeout: int | None = PIP_TIMEOUT) -> bool:
    if not path or not os.path.exists(path):
        return True
    if not missing_requirements(path):
        return True
    subprocess.check_call(
        [sys.executable, "-m", "pip", "install", "-r", path],
        timeout=timeout,
    )
    importlib.invalidate_caches()
    return not missing_requirements(path)


def ensure_requirements(path: str = REQUIREMENTS) -> bool:
    problems = missing_requirements(path)
    if not problems:
        return True
    preview = "; ".join(problems[:5]) + ("..." if len(problems) > 5 else "")
    print(
        f"[*] Устанавливаю зависимости ({preview}), это может занять пару минут...",
        flush=True,
    )
    try:
        if install_requirements(path):
            return True
    except Exception as e:
        print(f"[WARN] Не удалось установить зависимости: {e}", flush=True)
    if not missing_requirements(path, absent_only=True):
        print("[*] Продолжаю запуск с уже установленными версиями библиотек", flush=True)
        return True
    print(
        f'[ERROR] Установите зависимости вручную: "{sys.executable}" -m pip install -r "{path}"',
        flush=True,
    )
    return False


def supervise() -> int | None:
    """
    Лёгкий процесс-надзиратель на Windows: перезапускает бота в том же окне консоли,
    когда дочерний процесс завершается с кодом RESTART_CODE (75).
    На Linux/macOS и внутри уже запущенного дочернего процесса возвращает None.
    """
    if sys.platform != "win32" or os.environ.get(SUPERVISED_ENV):
        return None
    orig_argv = getattr(sys, "orig_argv", None)
    args = [sys.executable] + (orig_argv[1:] if orig_argv and len(orig_argv) > 1 else sys.argv)
    env = dict(os.environ, **{SUPERVISED_ENV: "1"})
    stopping: list[bool] = []
    previous = signal.signal(signal.SIGINT, lambda *_: stopping.append(True))
    try:
        while True:
            try:
                process = subprocess.Popen(args, env=env)
            except OSError:
                return None
            code = process.wait()
            if code != RESTART_CODE or stopping:
                # Windows отдаёт беззнаковый код (например Ctrl+C = 0xC000013A), sys.exit ждёт int32
                return code - (1 << 32) if code >= (1 << 31) else code
    finally:
        signal.signal(signal.SIGINT, previous)


run_windows_supervisor = supervise

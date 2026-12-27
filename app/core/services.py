"""Reusable, side-effect-explicit services.

Everything here is a plain function: no ``sys.argv``, no ``print``, no
``sys.exit``. Failures are raised as typed exceptions so the GUI can never be
killed by a library call (the legacy ``find_install_dir`` called ``sys.exit``).
"""
from __future__ import annotations

import glob
import html
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from typing import Callable, Iterable, Sequence

from packaging import version as pkg_version

from .atomic_io import rmtree_with_retry, temporary_workspace
from .cancellation import CancellationToken
from .config import Settings, UNRAR_DLL
from .models import (
    AppSpec, LocalKind, LocalSpec, NotInstalled, QueryFailed, TimedOut,
)
from .ports import CREATE_NO_WINDOW, ProcessPort, SubprocessPort

try:
    import win32api
except ImportError:  # pragma: no cover - allows core import on non-Windows
    win32api = None

try:
    import winreg
except ImportError:  # pragma: no cover - allows core import on non-Windows
    winreg = None

# Interval used when a task is suspended in "等待连接".
NETWORK_POLL_SECONDS = 2.0

# Flags from wininet.h used by InternetGetConnectedState.
INTERNET_CONNECTION_MODEM = 0x01
INTERNET_CONNECTION_LAN = 0x02
INTERNET_CONNECTION_PROXY = 0x04
INTERNET_CONNECTION_OFFLINE = 0x20

# CLSID_NetworkListManager: Windows' own Internet connectivity verdict.
_NLM_CLSID = "{DCB00C01-570F-4A9B-8D69-199FDBA5723B}"


# --------------------------------------------------------------------------
# network
# --------------------------------------------------------------------------
def _nlm_connected() -> bool | None:
    """Ask Windows Network List Manager; ``None`` when COM is unavailable."""
    if sys.platform != "win32":
        return None
    try:
        import pythoncom
        import win32com.client
    except ImportError:  # pragma: no cover - pywin32 is optional at runtime
        return None
    try:
        pythoncom.CoInitialize()
    except Exception:  # pragma: no cover - COM may be initialized as MTA
        return None
    manager = None
    try:
        manager = win32com.client.Dispatch(_NLM_CLSID)
        return bool(manager.IsConnectedToInternet)
    except Exception:  # pragma: no cover - NLM is missing on old Windows
        return None
    finally:
        # Release the COM interface before shutting down this thread's COM.
        manager = None
        pythoncom.CoUninitialize()


def _wininet_connected() -> tuple[bool, str] | None:
    """Fallback for machines without Network List Manager."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        flags = wintypes.DWORD(0)
        connected = ctypes.windll.wininet.InternetGetConnectedState(
            ctypes.byref(flags), 0)
    except (AttributeError, OSError):  # pragma: no cover
        return None
    state = flags.value
    if state & INTERNET_CONNECTION_OFFLINE:
        return False, "系统处于脱机模式"
    if not connected or not state & (
            INTERNET_CONNECTION_MODEM | INTERNET_CONNECTION_LAN
            | INTERNET_CONNECTION_PROXY):
        return False, "系统当前没有网络连接"
    kind = ("代理" if state & INTERNET_CONNECTION_PROXY else
            "局域网" if state & INTERNET_CONNECTION_LAN else "拨号")
    return True, f"网络已连接（{kind}）"


def _probe_reachability(timeout: float = 1.0) -> tuple[bool, str]:
    """Last-resort TCP probe, also used on non-Windows platforms."""
    import socket
    for host, port in (("www.msftconnecttest.com", 80), ("1.1.1.1", 443),
                       ("8.8.8.8", 443)):
        try:
            with socket.create_connection((host, port), timeout):
                return True, "网络已连接"
        except OSError:
            continue
    return False, "系统当前没有网络连接"


def network_status() -> tuple[bool, str]:
    """Return ``(connected, description)`` for the current Windows network.

    Network List Manager reports whether Windows itself has Internet access,
    so a connected-but-dead Wi-Fi is correctly seen as offline. Never raises:
    a detection failure degrades to the next available backend.
    """
    if sys.platform == "win32":
        connected = _nlm_connected()
        if connected is not None:
            return ((True, "网络已连接") if connected
                    else (False, "Windows 未连接到 Internet"))
        wininet = _wininet_connected()
        if wininet is not None:
            return wininet
    return _probe_reachability()


def query_rendered(url: str, *, timeout: int = 40) -> str:
    """Render a JS-challenged page with headless Edge, as a separate process."""
    candidates = [
        os.environ.get("MSEdgePath", ""),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    edge = next((p for p in candidates if p and os.path.isfile(p)), "")
    if not edge:
        raise QueryFailed("未找到 msedge.exe，无法渲染页面")
    profile = os.path.join(tempfile.gettempdir(), "update-scripts-edge-profile")
    args = [
        edge, "--headless", "--disable-gpu", "--no-sandbox",
        f"--user-data-dir={profile}", "--dump-dom", url,
    ]
    try:
        result = subprocess.run(
            args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=timeout, creationflags=CREATE_NO_WINDOW,
        )
        return result.stdout.decode("utf-8", errors="replace")
    except subprocess.TimeoutExpired as exc:
        raise TimedOut("页面渲染超时") from exc
    except Exception as exc:
        raise QueryFailed(f"页面渲染失败: {exc}") from exc


# --------------------------------------------------------------------------
# local filesystem / versions
# --------------------------------------------------------------------------
def desktop_dir() -> str:
    return os.path.join(os.path.expanduser("~"), "Desktop")


def _search_roots(settings: Settings | None) -> list[str]:
    return list((settings.search_paths if settings else []) or [
        r"C:\Program Files", r"C:\Program Files (x86)"
    ])


def _iter_install_dirs(names: str | Sequence[str],
                       settings: Settings | None = None):
    if isinstance(names, str):
        names = [names]
    for name in names:
        for root in _search_roots(settings):
            yield os.path.join(root, name)


def find_install_dir(names: str | Sequence[str], settings: Settings | None = None,
                     create: bool = False) -> str:
    """Find the first existing directory. Pure path lookup, no app semantics."""
    if isinstance(names, str):
        names = [names]
    for path in _iter_install_dirs(names, settings):
        if os.path.isdir(path):
            return path
    if create:
        path = os.path.join(_search_roots(settings)[0], names[0])
        os.makedirs(path, exist_ok=True)
        return path
    raise NotInstalled("未安装: " + ", ".join(names))


def _local_target_present(root: str, local: LocalSpec | None) -> bool:
    """Whether a candidate directory actually contains the app's files."""
    if local is None or not local.target:
        return True
    if local.kind in (LocalKind.APPX, LocalKind.INSTALLED, LocalKind.COMMAND,
                      LocalKind.CUSTOM):
        return True
    if local.kind == LocalKind.GLOB:
        return bool(glob.glob(os.path.join(root, local.target)))
    return os.path.isfile(os.path.join(root, local.target))


def resolve_install_dir(spec: AppSpec, settings: Settings | None = None,
                        create: bool = False) -> str:
    """Find an install directory that really belongs to ``spec``."""
    names = spec.install_dirs
    if isinstance(names, str):
        names = [names]
    for path in _iter_install_dirs(names, settings):
        if os.path.isdir(path) and _local_target_present(path, spec.local):
            return path
    if create:
        path = os.path.join(_search_roots(settings)[0], names[0])
        os.makedirs(path, exist_ok=True)
        return path
    raise NotInstalled("未安装: " + ", ".join(names))


def program_path(spec: AppSpec, settings: Settings | None = None) -> str:
    """Path of the app's main executable, or its directory when the recipe
    does not name one. "" when the app is not installed."""
    if not spec.install_dirs:
        return ""
    try:
        root = resolve_install_dir(spec, settings)
    except Exception:
        return ""
    if spec.local and spec.local.kind in (LocalKind.EXE, LocalKind.PARTS,
                                          LocalKind.MTIME):
        return os.path.join(root, spec.local.target)
    return root


def get_file_version_parts(exe_path: str) -> tuple[int, int, int, int]:
    if win32api is None:
        raise QueryFailed("需要 pywin32 才能读取文件版本")
    if not os.path.isfile(exe_path):
        raise NotInstalled(f"找不到主程序: {exe_path}")
    info = win32api.GetFileVersionInfo(exe_path, os.sep)
    ms, ls = info["FileVersionMS"], info["FileVersionLS"]
    return win32api.HIWORD(ms), win32api.LOWORD(ms), win32api.HIWORD(ls), win32api.LOWORD(ls)


def get_file_version(exe_path: str) -> str:
    return "%d.%d.%d.%d" % get_file_version_parts(exe_path)


def get_product_version(exe_path: str) -> str:
    """Read ProductVersion from the localized string table.

    Some installers leave the fixed FileVersion/ProductVersion fields at
    x.y.0.0 and keep the real release version only in StringFileInfo.
    """
    if win32api is None:
        raise QueryFailed("需要 pywin32 才能读取产品版本")
    if not os.path.isfile(exe_path):
        raise NotInstalled(f"找不到主程序: {exe_path}")
    try:
        translations = win32api.GetFileVersionInfo(
            exe_path, "\\VarFileInfo\\Translation") or ()
        for lang, codepage in translations:
            subblock = (f"\\StringFileInfo\\{lang:04x}{codepage:04x}"
                        "\\ProductVersion")
            try:
                value = win32api.GetFileVersionInfo(exe_path, subblock)
            except Exception:
                continue
            if isinstance(value, str) and value.strip():
                return value.strip()
    except Exception:
        pass
    info = win32api.GetFileVersionInfo(exe_path, os.sep)
    ms, ls = info["ProductVersionMS"], info["ProductVersionLS"]
    return "%d.%d.%d.%d" % (
        win32api.HIWORD(ms), win32api.LOWORD(ms),
        win32api.HIWORD(ls), win32api.LOWORD(ls))


def get_appx_version(package_name: str) -> str:
    try:
        from winsdk.windows.management.deployment import PackageManager  # type: ignore
        from winsdk.windows.applicationmodel import Package  # type: ignore
        _ = Package
    except ImportError:
        try:
            from winrt.windows.management.deployment import PackageManager  # type: ignore
        except ImportError as exc:
            raise QueryFailed("需要 winsdk/winrt 才能读取 AppX 版本") from exc
    try:
        packages = PackageManager().find_packages_for_user("")
        for package in packages:
            if package.id.name == package_name:
                v = package.id.version
                return f"{v.major}.{v.minor}.{v.build}.{v.revision}"
    except Exception as exc:
        raise QueryFailed(f"AppX 版本读取失败: {exc}") from exc
    raise NotInstalled(f"未找到 AppX 包: {package_name}")


def get_installed_app_version(name: str, pattern: str = "") -> str:
    """Read DisplayVersion of an installed app from Windows' Uninstall keys.

    Covers 64-bit machine, 32-bit machine (WOW6432Node) and per-user installs.
    ``name`` matches DisplayName (exact > prefix > substring), or ``pattern``
    overrides the match with a regular expression.
    """
    if winreg is None:
        raise QueryFailed("仅 Windows 支持查询已安装应用版本")
    roots = (
        (winreg.HKEY_LOCAL_MACHINE,
         r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER,
         r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    )
    needle = name.strip().lower()
    found: list[tuple[int, str]] = []
    for hive, path in roots:
        try:
            with winreg.OpenKey(hive, path) as root:
                index = 0
                while True:
                    try:
                        subkey = winreg.EnumKey(root, index)
                    except OSError:
                        break
                    index += 1
                    try:
                        with winreg.OpenKey(root, subkey) as key:
                            display = str(
                                winreg.QueryValueEx(key, "DisplayName")[0] or ""
                            ).strip()
                            if not display:
                                continue
                            try:
                                if winreg.QueryValueEx(key, "SystemComponent")[0] == 1:
                                    continue
                            except OSError:
                                pass
                            version = str(
                                winreg.QueryValueEx(key, "DisplayVersion")[0] or ""
                            ).strip()
                    except OSError:
                        continue
                    if pattern:
                        priority = 1 if re.search(pattern, display, re.I) else 0
                    else:
                        lower = display.lower()
                        priority = (3 if lower == needle else
                                    2 if lower.startswith(needle + " ") else
                                    1 if needle and needle in lower else 0)
                    if priority and version:
                        found.append((priority, version))
        except OSError:
            continue
    if not found:
        raise NotInstalled(f"未找到已安装应用: {name}")

    def _rank(entry: tuple[int, str]):
        priority, value = entry
        try:
            parsed = pkg_version.parse(value)
        except Exception:
            parsed = pkg_version.parse("0")
        return (priority, parsed)

    return max(found, key=_rank)[1]


def get_local_version(local: LocalSpec | None, install_dir: str = "",
                      *, hooks: dict | None = None, ctx=None) -> str:
    if local is None:
        return ""
    kind = local.kind
    if kind == LocalKind.CUSTOM:
        fn = (hooks or {}).get(local.custom)
        if fn is None:
            raise QueryFailed(f"未注册的本地版本钩子: {local.custom}")
        return str(fn(ctx))
    if kind == LocalKind.EXE:
        return get_file_version(os.path.join(install_dir, local.target))
    if kind == LocalKind.PRODUCT:
        return get_product_version(os.path.join(install_dir, local.target))
    if kind == LocalKind.APPX:
        return get_appx_version(local.target)
    if kind == LocalKind.INSTALLED:
        return get_installed_app_version(local.target, local.pattern)
    if kind == LocalKind.PARTS:
        parts = get_file_version_parts(os.path.join(install_dir, local.target))
        return local.pattern % parts if local.pattern else "%d.%d.%d.%d" % parts
    if kind == LocalKind.FILE:
        path = os.path.join(install_dir, local.target)
        if not os.path.isfile(path):
            raise NotInstalled(f"找不到版本文件: {path}")
        text = open(path, "r", encoding="utf-8", errors="replace").read()
        match = re.search(local.pattern, text, flags=re.M)
        if not match:
            raise QueryFailed("版本文件解析失败")
        return match.group(1)
    if kind == LocalKind.COMMAND:
        result = subprocess.run(
            shlex.split(local.target), stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=20,
            creationflags=CREATE_NO_WINDOW,
        )
        text = result.stdout.decode("utf-8", errors="replace")
        match = re.search(local.pattern, text, flags=re.M) if local.pattern else None
        return match.group(1) if match else text.splitlines()[0] if text else ""
    if kind == LocalKind.GLOB:
        matches = glob.glob(os.path.join(install_dir, local.target))
        if not matches:
            raise NotInstalled(f"找不到版本文件: {local.target}")
        name = os.path.basename(matches[0])
        match = re.search(local.pattern, name) if local.pattern else None
        return match.group(1) if match else name
    if kind == LocalKind.MTIME:
        path = os.path.join(install_dir, local.target)
        if not os.path.isfile(path):
            raise NotInstalled(f"找不到主程序: {path}")
        return time.strftime("%Y%m%d", time.localtime(os.path.getmtime(path)))
    raise QueryFailed(f"未知的本地版本方式: {kind}")


def is_newer(remote: str, local: str, *, lexicographic: bool = False) -> bool:
    if not remote:
        return False
    if not local or local == "0":
        return True
    try:
        if lexicographic:
            return remote > local
        return pkg_version.parse(remote) > pkg_version.parse(local)
    except Exception:
        return remote != local


# --------------------------------------------------------------------------
# archives
# --------------------------------------------------------------------------
def _archive_reason(exc: BaseException) -> str:
    """py7zr reports unsupported filters as ``(b'\\x03...', 'BCJ2 ...')``."""
    parts = [str(arg) for arg in exc.args if not isinstance(arg, bytes)]
    text = " ".join(parts).strip() or str(exc) or type(exc).__name__
    if "BCJ2" in text.upper():
        return "压缩包使用了 py7zr 不支持的 BCJ2 过滤器"
    return text[:180]


def _winrar_exe(settings: Settings | None) -> str:
    try:
        folder = find_install_dir("WinRAR", settings)
    except NotInstalled as exc:
        raise QueryFailed(
            "未找到 WinRAR，无法解压此压缩包（建议安装 WinRAR 或 7-Zip）"
        ) from exc
    exe = os.path.join(folder, "WinRAR.exe")
    if not os.path.isfile(exe):
        raise QueryFailed("找不到 WinRAR.exe，无法解压此压缩包")
    return exe


def _winrar_extract(path: str, dest: str, settings: Settings | None) -> None:
    exe = _winrar_exe(settings)
    code = SubprocessPort().run(
        [exe, "x", "-o+", "-inul", "-ibck", path, dest + os.sep],
    )
    # WinRAR returns 0 on success and 1 for non-fatal warnings.
    if code not in (0, 1):
        raise QueryFailed(f"WinRAR 解压失败（退出码 {code}）")


def _winrar_list(path: str, settings: Settings | None) -> list[str]:
    """List members via WinRAR when py7zr cannot read the archive header."""
    with temporary_workspace(prefix="us-7z-list-") as tmp:
        _winrar_extract(path, tmp, settings)
        names: list[str] = []
        for root, dirs, files in os.walk(tmp):
            for name in dirs:
                rel = os.path.relpath(os.path.join(root, name), tmp)
                names.append(rel.replace(os.sep, "/") + "/")
            for name in files:
                rel = os.path.relpath(os.path.join(root, name), tmp)
                names.append(rel.replace(os.sep, "/"))
        return names


def _clear_extracted(dest: str) -> None:
    """Discard a partial py7zr extraction before retrying with WinRAR."""
    for name in os.listdir(dest):
        item = os.path.join(dest, name)
        if os.path.isdir(item) and not os.path.islink(item):
            rmtree_with_retry(item)
        else:
            try:
                os.remove(item)
            except OSError:
                pass


def _unrar_rarfile():
    """Import unrar.rarfile after pointing it at the bundled UnRAR DLL.

    unrarlib reads UNRAR_LIB_PATH at import time, so the variable must be set
    before the module is loaded; setdefault() would also keep a stale value.
    """
    if UNRAR_DLL.is_file():
        os.environ["UNRAR_LIB_PATH"] = str(UNRAR_DLL)
    from unrar import rarfile
    return rarfile


def list_archive(path: str) -> list[str]:
    lower = path.lower()
    if lower.endswith(".zip"):
        with zipfile.ZipFile(path) as zf:
            return zf.namelist()
    if lower.endswith(".7z"):
        try:
            import py7zr
            with py7zr.SevenZipFile(path, "r") as zf:
                return zf.getnames()
        except ImportError:
            return _winrar_list(path, None)
        except Exception as exc:
            try:
                return _winrar_list(path, None)
            except Exception as fallback_exc:
                raise QueryFailed(
                    f"读取 .7z 失败：{_archive_reason(exc)}；{fallback_exc}"
                ) from exc
    if lower.endswith(".rar"):
        try:
            with _unrar_rarfile().RarFile(path) as rf:
                return rf.namelist()
        except ImportError as exc:
            raise QueryFailed("需要 unrar 才能读取 .rar 压缩包") from exc
        except (LookupError, OSError):
            return _winrar_list(path, None)
    raise QueryFailed(f"不支持的压缩包: {path}")


def extract_archive(path: str, dest: str, *, settings: Settings | None = None) -> None:
    os.makedirs(dest, exist_ok=True)
    lower = path.lower()
    if lower.endswith(".zip"):
        with zipfile.ZipFile(path) as zf:
            zf.extractall(dest)
        return
    if lower.endswith(".7z"):
        try:
            import py7zr
        except ImportError:
            _winrar_extract(path, dest, settings)
            return
        try:
            with py7zr.SevenZipFile(path, "r") as zf:
                zf.extractall(dest)
        except Exception as exc:
            # VLC nightly builds use the BCJ2 filter, which py7zr cannot
            # decode. py7zr may already have written part of the archive, so
            # the WinRAR fallback must start from a clean directory.
            from .logging_setup import get_logger
            get_logger().info("py7zr 解压失败，改用 WinRAR：%s",
                              _archive_reason(exc))
            _clear_extracted(dest)
            try:
                _winrar_extract(path, dest, settings)
            except Exception as fallback_exc:
                raise QueryFailed(
                    f"解压失败：{_archive_reason(exc)}；{fallback_exc}"
                ) from exc
        return
    if lower.endswith(".rar"):
        try:
            with _unrar_rarfile().RarFile(path) as rf:
                rf.extractall(dest)
            return
        except (ImportError, LookupError, OSError):
            _winrar_extract(path, dest, settings)
            return
    _winrar_extract(path, dest, settings)


# --------------------------------------------------------------------------
# processes / system side effects
# --------------------------------------------------------------------------
def run_process(args: Sequence[str], *, port: ProcessPort | None = None,
                token: CancellationToken | None = None,
                on_output: Callable[[str], None] | None = None) -> int:
    return (port or SubprocessPort()).run(
        list(args), token=token, on_output=on_output
    )


def kill_process(image_name: str, *, tree: bool = False) -> None:
    """Terminate a process; ``tree`` also kills the child processes it started."""
    args = ["taskkill", "/F"]
    if tree:
        args.append("/T")
    args += ["/IM", image_name]
    try:
        subprocess.run(
            args,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=30, creationflags=CREATE_NO_WINDOW, check=False,
        )
    except Exception:
        pass


def append_env_var(name: str, values: Iterable[str]) -> bool:
    """Append to a machine-wide env var. Returns False when not elevated."""
    try:
        import winreg
        subkey = r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, subkey, 0,
                           winreg.KEY_READ | winreg.KEY_WRITE) as key:
            try:
                current, regtype = winreg.QueryValueEx(key, name)
            except FileNotFoundError:
                current, regtype = "", winreg.REG_EXPAND_SZ
            parts = [p for p in current.split(";") if p]
            changed = False
            for value in values:
                if value and value not in parts:
                    parts.append(value)
                    changed = True
            if changed:
                winreg.SetValueEx(key, name, 0, regtype, ";".join(parts))
        try:
            import ctypes
            ctypes.windll.user32.SendMessageTimeoutW(
                0xFFFF, 0x001A, 0, "Environment", 0x0002, 5000, None
            )
        except Exception:
            pass
        return changed
    except Exception:
        return False


def delete_registry_key(key: str) -> None:
    try:
        subprocess.run(
            ["reg", "delete", key, "/f"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=30, creationflags=CREATE_NO_WINDOW, check=False,
        )
    except Exception:
        pass


def remove_desktop_shortcut(name: str) -> None:
    public = os.environ.get("PUBLIC", r"C:\Users\Public")
    directories = (desktop_dir(), os.path.join(public, "Desktop"))
    for directory in dict.fromkeys(directories):
        for candidate in (name, name + ".lnk"):
            path = os.path.join(directory, candidate)
            if os.path.isfile(path):
                try:
                    os.remove(path)
                except OSError:
                    pass


def open_path(path: str) -> None:
    if not path or not os.path.exists(path):
        return
    if sys.platform == "win32":
        os.startfile(path)  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open", path])


def open_url(url: str) -> None:
    if not url:
        return
    target = html.unescape(url)
    if sys.platform == "win32":
        os.startfile(target)  # type: ignore[attr-defined]
    else:
        import webbrowser
        webbrowser.open(target)


def open_explorer(path: str) -> None:
    if path and os.path.isdir(path):
        subprocess.Popen(["explorer", path], creationflags=CREATE_NO_WINDOW)

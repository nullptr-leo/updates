"""The update engine: one pipeline, driven by declarative AppSpec.

Replaces ``sys.executable -u update-xxx.py`` plus stdout regex parsing. All
state changes are emitted as :class:`ProgressEvent`; nothing here touches Qt.
"""
from __future__ import annotations

import glob
import json
import os
import re
import shlex
import shutil
import time
import traceback
from typing import Any, Callable, Mapping

from . import cache, http, services
from .atomic_io import temporary_workspace
from .cancellation import CancellationToken
from .config import Settings, download_dir
from .logging_setup import get_logger
from .models import (
    AddToPath, AppSpec, Cancelled, CustomPost, DeleteRegistryKey, DeployMode,
    ErrorInfo, InstallKind, InstallSpec, Kill, KillTree, LogLevel, Mode,
    NotInstalled, OpenInstallDir, OpenUrl, Phase, ProgressEvent, QueryFailed,
    RemoteInfo, RemoteKind, RemoteSpec, RemoveShortcut, ResponseKind,
    VersionTransform,
)
from .ports import ProcessPort, SubprocessPort

Emit = Callable[[ProgressEvent], None]
Hooks = Mapping[str, Mapping[str, Callable[..., Any]]]

# How many times a task may be restarted after a connection loss.
NETWORK_ATTEMPTS = 3

# Windows success codes for installers: 0 = done, 1641 = reboot started,
# 3010 = reboot required. Both reboot codes are a successful install.
INSTALL_SUCCESS_CODES = frozenset({0, 1641, 3010})


def _strip_last(version: str) -> str:
    parts = version.split(".")
    return ".".join(parts[:-1]) if len(parts) > 1 else version


def _prerelease_dot(version: str) -> str:
    """Fold a pre-release suffix into a comparable numeric component."""
    match = re.fullmatch(r"(\d+(?:\.\d+)*)-.*?(\d+)$", version)
    return f"{match.group(1)}.{match.group(2)}" if match else version


# Post-processing of a raw version string, by VersionTransform.
_TRANSFORMS: dict[VersionTransform, Callable[[str], str]] = {
    VersionTransform.DIGITS_DOT: lambda raw: ".".join(raw),
    VersionTransform.STRIP_LAST: _strip_last,
    VersionTransform.PRERELEASE_DOT: _prerelease_dot,
}


def _transform(raw: str, transform: VersionTransform | None) -> str:
    return _TRANSFORMS[transform](raw) if transform is not None else raw


def _json_path(text: str, path: str) -> Any:
    data = json.loads(text)
    value: Any = data
    for part in path.split("."):
        if isinstance(value, dict):
            value = value[part]
        elif isinstance(value, list):
            value = value[int(part)]
        else:
            raise KeyError(part)
    return value


_LOCK_HINTS = (
    "winerror 32", "winerror 33", "errno 13", "permission denied",
    "access is denied", "拒绝访问", "另一个程序正在使用",
)


def _is_lock_error(exc: BaseException) -> bool:
    """Whether a copy failed because Windows still holds the files open."""
    if isinstance(exc, shutil.Error):
        problems = exc.args[0] if exc.args and isinstance(exc.args[0], list) else []
        reasons = [str(item[2]).lower() for item in problems
                   if isinstance(item, (tuple, list)) and len(item) == 3]
    else:
        reasons = [str(exc).lower()]
    return any(hint in reason for reason in reasons for hint in _LOCK_HINTS)


def _friendly(exc: BaseException) -> str:
    name = type(exc).__name__
    if any(token in name for token in ("Connection", "Timeout", "HTTP", "Proxy")):
        return "网络错误"
    if isinstance(exc, shutil.Error):
        problems = exc.args[0] if exc.args and isinstance(exc.args[0], list) else []
        files = [os.path.basename(str(item[1])) for item in problems
                 if isinstance(item, (tuple, list)) and len(item) == 3]
        return ("文件被占用，无法覆盖：" + "、".join(dict.fromkeys(files))
                if files else str(exc) or name)
    return str(exc) or name


def _version_label(version: str, date: Any) -> str:
    """Display helper: ``3.0.22`` + build date -> ``3.0.22 (2026-11-12)``.

    Only used for the UI strings: version comparison, download URLs and
    package names keep using the plain version.
    """
    stamp = str(date or "").strip()
    if not version or not stamp or not stamp.strip("0"):
        return version
    if len(stamp) == 8 and stamp.isdigit():
        stamp = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:]}"
    return f"{version} ({stamp})"


class Context:
    """Small facade passed to custom recipe hooks."""

    def __init__(self, engine: "UpdateEngine", spec: AppSpec,
                 token: CancellationToken) -> None:
        self.engine = engine
        self.spec = spec
        self.settings = engine.settings
        self.token = token
        self.port = engine.port

    def get(self, url: str, **kwargs: Any) -> str:
        self.token.raise_if_cancelled()
        kwargs.setdefault("settings", self.settings)
        kwargs.setdefault("spec", self.spec)
        return self.engine.http.get_text(url, **kwargs)

    def redirected(self, url: str) -> str:
        self.token.raise_if_cancelled()
        return self.engine.http.final_url(
            url, settings=self.settings, spec=self.spec)

    def rendered(self, url: str) -> str:
        self.token.raise_if_cancelled()
        return services.query_rendered(url)

    def install_dir(self, create: bool = False) -> str:
        return services.resolve_install_dir(self.spec, self.settings, create)

    def replace_tree(self, source: str, target: str) -> None:
        """Overlay ``source`` onto ``target`` the way the built-in extract
        install does: taskkill returns before Windows releases the file
        handles, so a copy that hits a lock re-closes the app and retries."""
        unlock = lambda: self.engine._close_running(self.spec)
        self.engine._retry_on_lock(
            lambda: shutil.copytree(source, target, dirs_exist_ok=True), unlock)

    def log(self, message: str) -> None:
        get_logger().info("[%s] %s", self.spec.id, message)
        self.engine.emit(
            ProgressEvent(app_id=self.spec.id, phase=Phase.CHECKING, message=message)
        )


class UpdateEngine:
    def __init__(
        self,
        settings: Settings,
        emit: Emit,
        port: ProcessPort | None = None,
        hooks: Hooks | None = None,
        *,
        wait_for_network: bool = True,
    ) -> None:
        self.settings = settings
        self.emit = emit
        self.port = port or SubprocessPort()
        self.http = http.client()
        self.hooks: Hooks = hooks or {}
        self.log = get_logger()
        # One-shot CLI runs report "等待连接" instead of blocking forever.
        self.wait_for_network = wait_for_network

    # ------------------------------------------------------------------
    def _hook(self, group: str, name: str) -> Callable[..., Any]:
        fn = self.hooks.get(group, {}).get(name)
        if fn is None:
            raise QueryFailed(f"未注册的钩子: {group}.{name}")
        return fn

    def _send(self, spec: AppSpec, phase: Phase, **kwargs: Any) -> None:
        self.emit(ProgressEvent(app_id=spec.id, phase=phase, **kwargs))

    @staticmethod
    def _extension(url: str, spec: AppSpec) -> str:
        for ext in (".msixbundle", ".zip", ".7z", ".rar", ".exe", ".msi"):
            if ext in url.lower():
                return ext
        return ".exe" if spec.install and spec.install.kind == InstallKind.INSTALLER else ".zip"

    # ------------------------------------------------------------------
    # pipeline stages
    # ------------------------------------------------------------------
    def _local_version(self, spec: AppSpec, mode: Mode, ctx: Context) -> str:
        if mode.is_force:
            return "0" if spec.local is not None else ""
        if spec.local is None:
            return ""
        install_dir = ctx.install_dir() if spec.install_dirs else ""
        raw = services.get_local_version(
            spec.local, install_dir,
            hooks=self.hooks.get("local", {}), ctx=ctx,
        )
        return _transform(raw, spec.local.transform)

    def installed_version(self, spec: AppSpec,
                          token: CancellationToken | None = None) -> str:
        """Version currently on disk, "" when it cannot be read."""
        if token is not None:
            token.raise_if_cancelled()
        try:
            return self._local_version(spec, Mode.CHECK,
                                       Context(self, spec, token or CancellationToken()))
        except Exception:
            return ""

    def _remote_info(self, spec: AppSpec, ctx: Context) -> RemoteInfo:
        remote: RemoteSpec | None = spec.remote
        if remote is None:
            return RemoteInfo()
        if remote.kind == RemoteKind.CUSTOM:
            result = self._hook("remote", remote.custom)(ctx)
            return result if isinstance(result, RemoteInfo) else RemoteInfo(version=str(result))
        if remote.kind == RemoteKind.REDIRECT:
            final = self.http.final_url(
                remote.url, settings=self.settings, spec=spec)
            version, raw = self._extract_version(remote, final)
            return RemoteInfo(version=version, raw_version=raw,
                              url=final, text=final)
        if remote.kind == RemoteKind.HEADLESS:
            text = services.query_rendered(remote.url)
        else:
            text = self.http.get_text(
                remote.url, settings=self.settings, spec=spec,
                headers=dict(remote.headers or {}),
            )
        if remote.kind == RemoteKind.FINDALL_MAX:
            found = [v if isinstance(v, str) else (v or "0")
                     for v in re.findall(remote.pattern, text, flags=re.M)]
            if not found:
                raise QueryFailed("未在页面找到版本号")
            version = _max_version(found)
            return RemoteInfo(version=version, raw_version=version, text=text)
        if remote.kind == RemoteKind.JSON:
            raw = str(_json_path(text, remote.pattern))
            return RemoteInfo(version=_transform(raw, remote.transform),
                              raw_version=raw, text=text)
        version, raw = self._extract_version(remote, text)
        return RemoteInfo(version=version, raw_version=raw, text=text)

    @staticmethod
    def _extract_version(remote: RemoteSpec, text: str) -> tuple[str, str]:
        last_error: Exception | None = None
        for pattern in remote.pattern.split("||"):
            try:
                for match in re.finditer(pattern, text, flags=re.M | re.I):
                    groups = match.groups()
                    if remote.transform == VersionTransform.GROUPS_JOIN:
                        raw = "".join(g or "" for g in groups[1:])
                    else:
                        raw = (groups[0] or "") if groups else match.group(0)
                    value = _transform(raw, remote.transform)
                    if value and value.strip():
                        return value, raw
            except Exception as exc:
                last_error = exc
        raise QueryFailed(f"版本解析失败: {remote.url}") from last_error

    def _download_url(self, spec: AppSpec, info: RemoteInfo, ctx: Context) -> str:
        dl = spec.download
        if dl is None:
            return info.url
        if dl.custom:
            return str(self._hook("download", dl.custom)(ctx, info))
        if dl.from_response is not None:
            source = dl.from_response
            if source.kind == ResponseKind.REGEX:
                match = re.search(source.pattern, info.text, flags=re.M)
                if match:
                    return match.group(1) if match.groups() else match.group(0)
            else:
                return str(_json_path(info.text, source.pattern))
            raise QueryFailed("下载地址解析失败")
        if dl.url == "{remote_url}":
            return info.url
        return (dl.url.replace("{version}", info.version)
                .replace("{raw_version}", info.raw_version or info.version)
                .replace("{remote_version}", info.version))

    def resolve_download_url(self, spec: AppSpec,
                             token: CancellationToken | None = None) -> str:
        """Resolve the current download URL without running the pipeline."""
        if token is not None:
            token.raise_if_cancelled()
        ctx = Context(self, spec, token or CancellationToken())
        info = self._remote_info(spec, ctx)
        return self._download_url(spec, info, ctx)

    def _download(self, url: str, dest: str, spec: AppSpec,
                  token: CancellationToken) -> None:
        last_emit = 0.0
        emit_interval = 0.2

        def progress(current: int, total: int) -> None:
            # Throttle by time, not by percentage: on a slow link a 1% step
            # of a 500MB package means several minutes without any feedback.
            nonlocal last_emit
            now = time.monotonic()
            final = bool(total) and current >= total
            if not final and now - last_emit < emit_interval:
                return
            last_emit = now
            text = (f"{current / 1048576:.1f}M/{total / 1048576:.1f}M"
                    if total else f"{current / 1048576:.1f}M")
            self._send(spec, Phase.DOWNLOADING, message=text,
                       current=current, total=total)

        self.http.download(url, dest, settings=self.settings, spec=spec,
                           token=token, on_progress=progress)

    @staticmethod
    def _extract_source(root: str, inst: InstallSpec) -> str:
        if inst.mode in (DeployMode.SUBDIR_GLOB, DeployMode.SUBDIR):
            found = [p for p in glob.glob(os.path.join(root, inst.subdir))
                     if os.path.isdir(p)]
            if found:
                return found[0]
        if inst.mode == DeployMode.COPY_FILE:
            found = glob.glob(os.path.join(root, "**", inst.subdir), recursive=True)
            if found:
                return found[0]
        return root

    @staticmethod
    def _close_running(spec: AppSpec) -> None:
        """Close the app before overwriting its files (post-install kill is too late)."""
        for action in spec.post:
            if isinstance(action, Kill) and action.image:
                services.kill_process(action.image)
            elif isinstance(action, KillTree) and action.image:
                services.kill_process(action.image, tree=True)

    @staticmethod
    def _retry_on_lock(operation: Callable[[], None],
                       on_lock: Callable[[], None] | None = None,
                       attempts: int = 3) -> None:
        """Retry a copy while Windows is still releasing file handles.

        The caller has already closed the app and its process tree; a short
        backoff is still needed because taskkill returns before the handles
        are gone. Never guesses process names from the failed file paths.
        """
        for attempt in range(attempts):
            try:
                operation()
                return
            except (shutil.Error, PermissionError) as exc:
                if attempt == attempts - 1 or not _is_lock_error(exc):
                    raise
                if on_lock is not None:
                    on_lock()
                time.sleep(0.5 * (attempt + 1))

    def _install(self, spec: AppSpec, dest: str, info: RemoteInfo,
                 ctx: Context, token: CancellationToken) -> None:
        inst: InstallSpec | None = spec.install
        if inst is None or inst.kind == InstallKind.MANUAL:
            return
        self._close_running(spec)
        if inst.kind == InstallKind.CUSTOM:
            self._hook("install", inst.custom)(ctx, info, dest)
            return
        if inst.kind == InstallKind.DESKTOP:
            filename = (spec.download.filename if spec.download and spec.download.filename
                        else f"{info.version}{self._extension(dest, spec)}")
            os.makedirs(services.desktop_dir(), exist_ok=True)
            shutil.copy2(dest, os.path.join(services.desktop_dir(), filename))
            return
        if inst.kind == InstallKind.INSTALLER:
            args = [dest] + shlex.split(inst.args)
            code = services.run_process(
                args, port=self.port, token=token,
                on_output=lambda line: self._send(
                    spec, Phase.INSTALLING, message=line[:120]
                ),
            )
            if code not in INSTALL_SUCCESS_CODES:
                raise QueryFailed(f"安装程序退出码 {code}")
            if code:
                self.log.info("[%s] 安装程序退出码 %s（需要重启）", spec.id, code)
                self._send(spec, Phase.INSTALLING, message="安装完成，需要重启电脑")
            return
        if inst.kind == InstallKind.COPY:
            target_dir = ctx.install_dir(create=True)
            target = os.path.join(target_dir, inst.subdir)
            for attempt in range(3):
                try:
                    shutil.copy2(dest, target)
                    return
                except PermissionError:
                    if attempt == 2:
                        raise
                    services.kill_process(os.path.basename(target))
                    time.sleep(0.5)
            return
        if inst.kind == InstallKind.EXTRACT:
            target_dir = ctx.install_dir(create=True)
            unlock = lambda: self._close_running(spec)
            with temporary_workspace(prefix="us-extract-") as tmp:
                services.extract_archive(dest, tmp, settings=self.settings)
                source = self._extract_source(tmp, inst)
                if inst.mode == DeployMode.RTREE_FIRST:
                    shutil.rmtree(target_dir, ignore_errors=True)
                if inst.mode == DeployMode.COPY_FILE:
                    name = (os.path.basename(source)
                            if any(c in inst.subdir for c in "*?")
                            else inst.subdir)
                    target = os.path.join(target_dir, name)
                    self._retry_on_lock(lambda: shutil.copy2(source, target), unlock)
                else:
                    self._retry_on_lock(
                        lambda: shutil.copytree(source, target_dir, dirs_exist_ok=True),
                        unlock)
            return
        raise QueryFailed(f"未知的安装方式: {inst.kind}")

    def _post(self, spec: AppSpec, info: RemoteInfo, ctx: Context,
              token: CancellationToken) -> None:
        for action in spec.post:
            token.raise_if_cancelled()
            handler = _POST_HANDLERS.get(type(action))
            if handler is not None:
                handler(self, action, spec, info, ctx)

    def _manual(self, spec: AppSpec, info: RemoteInfo, ctx: Context,
                token: CancellationToken) -> None:
        self._post(spec, info, ctx, token)
        if not any(isinstance(action, OpenUrl) for action in spec.post):
            services.open_url(spec.homepage)

    def _finish_error(self, spec: AppSpec, phase: Phase, exc: BaseException,
                      local: str, remote: str) -> None:
        if phase == Phase.CANCELLED:
            self.log.info("[%s] 任务已取消", spec.id)
            cache.update_app_cache(spec.id, phase=phase.value)
            self._send(
                spec, phase, message="已取消", local_version=local,
                remote_version=remote, finished=True,
                error=ErrorInfo(kind="Cancelled", message="已取消"),
            )
            return
        self.log.error("[%s] %s: %s\n%s", spec.id, phase.value, exc,
                       traceback.format_exc())
        cache.update_app_cache(spec.id, phase=phase.value)
        self._send(
            spec, phase, message=_friendly(exc),
            local_version=local, remote_version=remote, finished=True,
            error=ErrorInfo(kind=type(exc).__name__, message=_friendly(exc),
                            detail=traceback.format_exc()),
        )

    # ------------------------------------------------------------------
    # network gating
    # ------------------------------------------------------------------
    @staticmethod
    def _network_status() -> tuple[bool, str]:
        try:
            return services.network_status()
        except Exception as exc:
            get_logger().warning("读取 Windows 网络状态失败: %s", exc)
            return True, "网络状态未知"

    def _await_network(self, spec: AppSpec, token: CancellationToken,
                       *, hold: bool = False) -> None:
        """Suspend the task in WAITING_NETWORK until Windows is online again."""
        online, detail = self._network_status()
        if online and not hold:
            return
        self._send(spec, Phase.WAITING_NETWORK,
                   message=f"{detail}，等待连接…")
        while True:
            token.raise_if_cancelled()
            if token.wait(services.NETWORK_POLL_SECONDS):
                raise Cancelled("任务已取消")
            online, _ = self._network_status()
            if online:
                break
        self.log.info("[%s] 网络已连接，继续执行", spec.id)
        self._send(spec, Phase.QUEUED, message="网络已连接，继续任务")

    # ------------------------------------------------------------------
    def run(self, spec: AppSpec, mode: Mode, token: CancellationToken) -> None:
        ctx = Context(self, spec, token)
        if not self.wait_for_network:
            online, detail = self._network_status()
            if not online:
                self._send(spec, Phase.WAITING_NETWORK,
                           message=f"{detail}，等待连接", finished=True)
                return
        retry_after_outage = False
        for attempt in range(NETWORK_ATTEMPTS):
            local = remote = ""
            upgrade_text = ""
            needs: bool | None = None
            not_installed = False
            try:
                self._await_network(spec, token, hold=retry_after_outage)
                retry_after_outage = False
                token.raise_if_cancelled()
                self._send(spec, Phase.CHECKING, message="读取本地版本")
                try:
                    local = self._local_version(spec, mode, ctx)
                except NotInstalled:
                    if mode != Mode.CHECK:
                        raise
                    local = ""
                    not_installed = True
                # Do not publish the plain version here: the remote resolver
                # supplies the build date, and sending a bare "3.0.25" would
                # overwrite the date-decorated label already in the table.
                self._send(spec, Phase.CHECKING, message="查询最新版本")

                info = self._remote_info(spec, ctx)
                version = info.version
                needs = services.is_newer(version, local,
                                          lexicographic=spec.lexicographic)
                if mode.is_force or info.extra.get("force_update"):
                    needs = True
                # An app that is not installed must never be reported as
                # updatable: is_newer(remote, "") would otherwise return True
                # and an unattended sweep could install it from scratch.
                if not_installed:
                    needs = False
                # Build dates are display-only; version comparison, download
                # URLs and package names keep using the plain version string.
                local = _version_label(local, info.extra.get("local_date"))
                remote = _version_label(version, info.extra.get("remote_date"))
                # A missing install or a force-mode sentinel has no real
                # version: show a dash instead of an empty/placeholder value.
                if not_installed or (mode.is_force and local.startswith("0")):
                    local = "—"
                self._send(spec, Phase.CHECKING, message="", local_version=local,
                           remote_version=remote, needs_update=needs)
                cache.update_app_cache(spec.id, local=local, remote=remote,
                                       needs_update=needs)
                self.log.info("[%s] local=%s remote=%s needs=%s",
                              spec.id, local, remote, needs)

                if mode == Mode.CHECK:
                    if not_installed:
                        phase, message = Phase.SKIPPED, "未安装"
                    elif needs:
                        phase, message = Phase.DONE, "检查完成"
                    else:
                        phase, message = Phase.UPTODATE, ""
                    cache.update_app_cache(spec.id, phase=phase.value)
                    self._send(spec, phase, message=message,
                               local_version=local, remote_version=remote,
                               needs_update=needs, finished=True,
                               level=LogLevel.DEBUG)
                    return
                if not needs:
                    cache.update_app_cache(spec.id, phase=Phase.UPTODATE.value)
                    self._send(spec, Phase.UPTODATE, local_version=local,
                               remote_version=remote, needs_update=False,
                               finished=True)
                    return
                if spec.manual_only or (spec.install and spec.install.kind == InstallKind.MANUAL):
                    self._manual(spec, info, ctx, token)
                    cache.update_app_cache(spec.id, phase=Phase.MANUAL.value)
                    self._send(spec, Phase.MANUAL, message="已打开下载页面",
                               local_version=local, remote_version=remote,
                               finished=True)
                    return

                self._send(spec, Phase.PREPARING, message="准备下载",
                           local_version=local, remote_version=remote,
                           needs_update=True)
                url = self._download_url(spec, info, ctx)
                self._send(spec, Phase.DOWNLOADING,
                           local_version=local, remote_version=remote,
                           needs_update=True)
                with temporary_workspace(prefix="us-") as tmp:
                    ext = self._extension(url, spec)
                    dest = os.path.join(tmp, f"{spec.id}{ext}")
                    self._download(url, dest, spec, token)
                    if mode == Mode.DOWNLOAD_ONLY:
                        target_dir = download_dir()
                        os.makedirs(target_dir, exist_ok=True)
                        filename = (f"{spec.id}-{version}{ext}" if version
                                    else f"{spec.id}{ext}")
                        shutil.copy2(dest, os.path.join(target_dir, filename))
                        cache.update_app_cache(
                            spec.id, phase=Phase.DOWNLOADED.value)
                        self._send(spec, Phase.DOWNLOADED, message=filename,
                                   local_version=local, remote_version=remote,
                                   finished=True)
                        return
                    before = local
                    self._send(spec, Phase.INSTALLING, message="正在安装",
                               local_version=local, remote_version=remote)
                    self._install(spec, dest, info, ctx, token)
                    self._post(spec, info, ctx, token)
                    # The installer replaced the versioned files; re-read the
                    # installed version for the final event and the cache.
                    try:
                        local = self._local_version(spec, Mode.CHECK, ctx) or version
                    except Exception as exc:
                        self.log.info("[%s] 安装后读取本地版本失败: %s",
                                      spec.id, exc)
                        local = version
                    upgrade_text = (
                        f"自动更新 {spec.name}: {before or '—'} -> {local}")
                    cache.update_app_cache(spec.id, local=local, remote=remote,
                                           needs_update=False,
                                           phase=Phase.DONE.value)
                cache.record_update_time()
                self._send(spec, Phase.DONE, message="更新完成",
                           local_version=local, remote_version=remote,
                           needs_update=False, finished=True,
                           update_log_text=upgrade_text)
                return
            except Cancelled as exc:
                self._finish_error(spec, Phase.CANCELLED, exc, local, remote)
                return
            except NotInstalled as exc:
                self.log.info("[%s] skipped: %s", spec.id, exc)
                cache.update_app_cache(spec.id, phase=Phase.SKIPPED.value)
                self._send(spec, Phase.SKIPPED, message=str(exc),
                           local_version=local, remote_version=remote,
                           needs_update=needs, finished=True,
                           error=ErrorInfo(kind="NotInstalled", message=str(exc)))
                return
            except Exception as exc:
                if (self.wait_for_network
                        and attempt + 1 < NETWORK_ATTEMPTS
                        and http.is_connection_error(exc)
                        and not self._network_status()[0]):
                    self.log.info("[%s] 网络中断，等待连接后重试", spec.id)
                    retry_after_outage = True
                    continue
                self._finish_error(spec, Phase.FAILED, exc, local, remote)
                return


# --------------------------------------------------------------------------
# post-install actions, dispatched by the action's type
# --------------------------------------------------------------------------
PostHandler = Callable[["UpdateEngine", Any, AppSpec, RemoteInfo, Context], None]


def _post_kill(engine: UpdateEngine, action: Kill, spec: AppSpec,
               info: RemoteInfo, ctx: Context) -> None:
    if action.image:
        services.kill_process(action.image)


def _post_kill_tree(engine: UpdateEngine, action: KillTree, spec: AppSpec,
                    info: RemoteInfo, ctx: Context) -> None:
    if action.image:
        services.kill_process(action.image, tree=True)


def _post_add_to_path(engine: UpdateEngine, action: AddToPath, spec: AppSpec,
                      info: RemoteInfo, ctx: Context) -> None:
    base = ctx.install_dir() if spec.install_dirs else ""
    if action.target in ("", "self", "."):
        path = base
    elif os.path.isabs(action.target):
        path = action.target
    else:
        path = os.path.join(base, action.target)
    services.append_env_var("PATH", [path])


def _post_remove_shortcut(engine: UpdateEngine, action: RemoveShortcut,
                          spec: AppSpec, info: RemoteInfo, ctx: Context) -> None:
    services.remove_desktop_shortcut(action.name)


def _post_delete_registry_key(engine: UpdateEngine, action: DeleteRegistryKey,
                              spec: AppSpec, info: RemoteInfo,
                              ctx: Context) -> None:
    services.delete_registry_key(action.key)


def _post_open_url(engine: UpdateEngine, action: OpenUrl, spec: AppSpec,
                   info: RemoteInfo, ctx: Context) -> None:
    services.open_url(action.url or info.extra.get("open_url", ""))


def _post_open_install_dir(engine: UpdateEngine, action: OpenInstallDir,
                           spec: AppSpec, info: RemoteInfo,
                           ctx: Context) -> None:
    if spec.install_dirs:
        try:
            services.open_explorer(ctx.install_dir())
        except NotInstalled:
            pass


def _post_custom(engine: UpdateEngine, action: CustomPost, spec: AppSpec,
                 info: RemoteInfo, ctx: Context) -> None:
    engine._hook("post", action.hook)(ctx, info)


_POST_HANDLERS: dict[type, PostHandler] = {
    Kill: _post_kill,
    KillTree: _post_kill_tree,
    AddToPath: _post_add_to_path,
    RemoveShortcut: _post_remove_shortcut,
    DeleteRegistryKey: _post_delete_registry_key,
    OpenUrl: _post_open_url,
    OpenInstallDir: _post_open_install_dir,
    CustomPost: _post_custom,
}


def _max_version(values: list[str]) -> str:
    from packaging.version import parse
    return str(max(values, key=lambda v: parse(v or "0")))

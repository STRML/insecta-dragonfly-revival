"""Process-wide and child-process hardware isolation guard for Insecta tests.

Install once at test startup via ``hw_guard.install()`` and pass
``env=hw_guard.child_env()`` to every Python subprocess so
``tests/hw_guard_site/sitecustomize.py`` activates the exact same refusals
before user or tool code executes.
"""

from __future__ import annotations

import builtins
import io
import ipaddress
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
from collections.abc import Mapping
from importlib.abc import Loader, MetaPathFinder
from importlib.machinery import ModuleSpec
from pathlib import Path
from typing import Any

SITE_DIR = Path(__file__).resolve().parent / "hw_guard_site"
_STATE_ATTR = "_insecta_hw_guard_state"
_GUARD_MARKER = "_insecta_hw_guard"
_BLOCKED_DEV_RE = re.compile(r"^/dev/(?:cu\.|tty\.usb|ttyUSB|ttyACM)")
_LEGACY_VENV_TOKEN = "odrive04-venv"
_TMP_DIR = Path(tempfile.gettempdir()).resolve()
_GUARD_LOCK = threading.RLock()
_FINDER_LOCAL = threading.local()


def _trip(message: str) -> RuntimeError:
    return RuntimeError(f"HARDWARE GUARD TRIPPED: {message}")


def _check_device_path(op: str, path: Any) -> None:
    if not isinstance(path, (str, bytes, os.PathLike)):
        return
    try:
        text = os.fsdecode(os.fspath(path))
    except (TypeError, ValueError):
        return
    candidates = [re.sub(r"^/+", "/", os.path.normpath(text))]
    try:
        if os.path.islink(text):
            candidates.append(re.sub(r"^/+", "/", os.path.realpath(text)))
    except OSError:
        pass
    for cand in candidates:
        if _BLOCKED_DEV_RE.match(cand):
            raise _trip(f"{op} refused serial hardware device {cand!r}")


def _is_loopback_host(host: Any, port: Any, *, allow_empty_ephemeral: bool) -> bool:
    if isinstance(host, (bytes, bytearray)):
        try:
            host = host.decode("ascii")
        except UnicodeDecodeError:
            return False
    if not isinstance(host, str):
        return False
    if allow_empty_ephemeral and host == "" and port == 0:
        return True
    if host.lower().rstrip(".") == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped.is_loopback
    return False


def _check_socket_addr(
    op: str,
    sock: socket.socket,
    address: Any,
    *,
    allow_empty_ephemeral: bool = False,
) -> None:
    if sock.family not in (socket.AF_INET, socket.AF_INET6):
        return
    if address is None:
        return
    if not isinstance(address, (tuple, list)) or len(address) < 2:
        raise _trip(f"socket.{op} refused malformed address {address!r}")
    if not _is_loopback_host(address[0], address[1], allow_empty_ephemeral=allow_empty_ephemeral):
        raise _trip(f"socket.{op} refused non-loopback address {address!r}")


def _check_subprocess_args(args: Any, executable: Any) -> None:
    targets: list[Any] = []
    if executable is not None:
        targets.append(executable)
    if isinstance(args, (str, bytes, os.PathLike)):
        targets.append(args)
    elif isinstance(args, (list, tuple)) and args:
        targets.append(args[0])
    for target in targets:
        try:
            text = os.fsdecode(os.fspath(target))
        except (TypeError, ValueError):
            continue
        if _LEGACY_VENV_TOKEN in text:
            raise _trip(f"subprocess refused legacy venv interpreter {text!r}")


def _is_fake_odrive_module(mod: Any) -> bool:
    if getattr(mod, "__insecta_fake__", False) is True:
        return True
    mod_file = getattr(mod, "__file__", None)
    if not isinstance(mod_file, str) or not mod_file:
        return False
    try:
        return Path(mod_file).resolve().is_relative_to(_TMP_DIR)
    except (OSError, ValueError):
        return False


def _blocked_find_any(*_args: Any, **_kwargs: Any) -> Any:
    raise _trip("real odrive.find_any() is blocked")


setattr(_blocked_find_any, _GUARD_MARKER, True)


def _guard_odrive_module(mod: Any) -> None:
    if mod is None or _is_fake_odrive_module(mod):
        return
    if hasattr(mod, "find_any"):
        existing = getattr(mod, "find_any")
        if not getattr(existing, _GUARD_MARKER, False):
            mod.find_any = _blocked_find_any


class _ODriveGuardLoader(Loader):
    def __init__(self, inner: Loader) -> None:
        self._inner = inner

    def create_module(self, spec: ModuleSpec) -> Any:
        if hasattr(self._inner, "create_module"):
            return self._inner.create_module(spec)
        return None

    def exec_module(self, module: Any) -> None:
        if hasattr(self._inner, "exec_module"):
            self._inner.exec_module(module)
        _guard_odrive_module(module)

    def load_module(self, fullname: str) -> Any:
        module = self._inner.load_module(fullname)
        _guard_odrive_module(module)
        return module


class _ODriveGuardFinder(MetaPathFinder):
    def find_spec(
        self,
        fullname: str,
        path: Any,
        target: Any = None,
    ) -> ModuleSpec | None:
        if fullname != "odrive" or getattr(_FINDER_LOCAL, "active", False):
            return None
        _FINDER_LOCAL.active = True
        try:
            for finder in list(sys.meta_path):
                if finder is self:
                    continue
                find_spec = getattr(finder, "find_spec", None)
                if find_spec is None:
                    continue
                spec = find_spec(fullname, path, target)
                if spec is not None and spec.loader is not None:
                    spec.loader = _ODriveGuardLoader(spec.loader)
                    return spec
            return None
        finally:
            _FINDER_LOCAL.active = False


def install() -> None:
    """Install all hardware-isolation hooks idempotently."""
    with _GUARD_LOCK:
        existing_state = getattr(sys, _STATE_ATTR, None)
        if existing_state is not None:
            _guard_odrive_module(sys.modules.get("odrive"))
            return

        orig_os_open = os.open
        orig_builtins_open = builtins.open
        orig_io_open = io.open
        orig_sendto = socket.socket.sendto
        orig_connect = socket.socket.connect
        orig_connect_ex = socket.socket.connect_ex
        orig_bind = socket.socket.bind
        orig_sendmsg = getattr(socket.socket, "sendmsg", None)
        orig_popen_init = subprocess.Popen.__init__

        def guarded_os_open(path: Any, flags: int, mode: int = 0o777, *args: Any, **kwargs: Any) -> int:
            _check_device_path("os.open", path)
            return orig_os_open(path, flags, mode, *args, **kwargs)

        def guarded_builtins_open(file: Any, *args: Any, **kwargs: Any) -> Any:
            _check_device_path("open", file)
            return orig_builtins_open(file, *args, **kwargs)

        def guarded_io_open(file: Any, *args: Any, **kwargs: Any) -> Any:
            _check_device_path("io.open", file)
            return orig_io_open(file, *args, **kwargs)

        def guarded_sendto(self: socket.socket, data: Any, *args: Any) -> int:
            if args:
                _check_socket_addr("sendto", self, args[-1])
            return orig_sendto(self, data, *args)

        def guarded_connect(self: socket.socket, address: Any) -> None:
            _check_socket_addr("connect", self, address)
            return orig_connect(self, address)

        def guarded_connect_ex(self: socket.socket, address: Any) -> int:
            _check_socket_addr("connect_ex", self, address)
            return orig_connect_ex(self, address)

        def guarded_bind(self: socket.socket, address: Any) -> None:
            _check_socket_addr("bind", self, address, allow_empty_ephemeral=True)
            return orig_bind(self, address)

        def guarded_sendmsg(self: socket.socket, buffers: Any, ancdata: Any = (), flags: int = 0, address: Any = None) -> int:
            if address is not None:
                _check_socket_addr("sendmsg", self, address)
            return orig_sendmsg(self, buffers, ancdata, flags, address)

        def guarded_popen_init(self: subprocess.Popen[Any], args: Any, *pargs: Any, **kwargs: Any) -> None:
            _check_subprocess_args(args, kwargs.get("executable"))
            orig_popen_init(self, args, *pargs, **kwargs)

        for fn in (
            guarded_os_open,
            guarded_builtins_open,
            guarded_io_open,
            guarded_sendto,
            guarded_connect,
            guarded_connect_ex,
            guarded_bind,
            guarded_sendmsg,
            guarded_popen_init,
        ):
            setattr(fn, _GUARD_MARKER, True)

        finder = _ODriveGuardFinder()
        os.open = guarded_os_open  # type: ignore[assignment]
        builtins.open = guarded_builtins_open  # type: ignore[assignment]
        io.open = guarded_io_open  # type: ignore[assignment]
        socket.socket.sendto = guarded_sendto  # type: ignore[method-assign]
        socket.socket.connect = guarded_connect  # type: ignore[method-assign]
        socket.socket.connect_ex = guarded_connect_ex  # type: ignore[method-assign]
        socket.socket.bind = guarded_bind  # type: ignore[method-assign]
        if orig_sendmsg is not None:
            socket.socket.sendmsg = guarded_sendmsg  # type: ignore[method-assign]
        subprocess.Popen.__init__ = guarded_popen_init  # type: ignore[method-assign]
        sys.meta_path.insert(0, finder)

        setattr(
            sys,
            _STATE_ATTR,
            {
                "finder": finder,
                "os_open": orig_os_open,
                "builtins_open": orig_builtins_open,
                "io_open": orig_io_open,
                "sendto": orig_sendto,
                "connect": orig_connect,
                "connect_ex": orig_connect_ex,
                "bind": orig_bind,
                "sendmsg": orig_sendmsg,
                "popen_init": orig_popen_init,
            },
        )
        _guard_odrive_module(sys.modules.get("odrive"))


def is_installed() -> bool:
    """Return True if the hardware guard is currently active in this process."""
    return getattr(sys, _STATE_ATTR, None) is not None


def child_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a copy of ``base_env`` with the guard sitecustomize prepended to PYTHONPATH."""
    env = dict(os.environ if base_env is None else base_env)
    site_str = str(SITE_DIR)
    existing = env.get("PYTHONPATH", "")
    parts = [p for p in existing.split(os.pathsep) if p and p != site_str]
    env["PYTHONPATH"] = os.pathsep.join([site_str, *parts])
    env["INSECTA_NO_HARDWARE"] = "1"
    return env

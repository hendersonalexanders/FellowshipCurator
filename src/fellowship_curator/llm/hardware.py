"""What this computer has to run a model with: memory, processor, graphics cards.

Graphics cards come from the bundled engine (`llama-server --list-devices`), which reports
the devices it can actually use and their true memory. Windows' usual WMI query caps video
memory at 4 GB, so it isn't used. The engine can't tell a built-in (integrated) GPU from a
graphics card, and built-in GPUs report the computer's whole shared memory, so DXGI
(DirectX) supplies each adapter's *dedicated* memory to tell them apart.
"""

from __future__ import annotations

import ctypes
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

MIB = 1024 * 1024
GIB = 1024 * MIB
NO_WINDOW = 0x08000000  # subprocess.CREATE_NO_WINDOW; keeps a console from flashing up

_DEVICE_LINE = re.compile(r"^\s*(?P<id>[A-Za-z]+\d+):\s+(?P<name>.+?)\s+\((?P<total>\d+) MiB")
# Built-in GPUs, for when DXGI can't say (other OSes, or a name that doesn't match).
_INTEGRATED_NAME = re.compile(
    r"Radeon\(TM\) Graphics|Radeon Graphics|Radeon \d+M\b|Vega \d+ Graphics"
    r"|Intel.*\b(UHD|Iris|HD) Graphics|Intel\(R\) (Arc\(TM\) )?Graphics$|Apple M\d",
    re.I,
)


@dataclass(frozen=True, slots=True)
class Gpu:
    device: str  # the engine's name for it, e.g. "Vulkan0"
    name: str
    memory: int  # bytes the engine can use on it
    integrated: bool


@dataclass(frozen=True, slots=True)
class Hardware:
    cpu_name: str
    cpu_threads: int
    ram: int  # bytes
    free_disk: int  # bytes free where models are stored
    gpus: tuple[Gpu, ...] = field(default_factory=tuple)

    @property
    def best_dedicated_gpu(self) -> Gpu | None:
        dedicated = [g for g in self.gpus if not g.integrated]
        return max(dedicated, key=lambda g: g.memory, default=None)

    @property
    def integrated_gpus(self) -> list[Gpu]:
        return [g for g in self.gpus if g.integrated]


def detect(engine: Path | None, models_dir: Path) -> Hardware:
    devices = list_devices(engine) if engine else []
    dedicated = dxgi_dedicated_memory()
    gpus = tuple(
        Gpu(dev_id, name, total, _is_integrated(name, dedicated))
        for dev_id, name, total in devices
    )
    return Hardware(
        cpu_name=cpu_name(),
        cpu_threads=os.cpu_count() or 1,
        ram=total_ram(),
        free_disk=shutil.disk_usage(models_dir).free,
        gpus=gpus,
    )


def parse_device_list(output: str) -> list[tuple[str, str, int]]:
    """`llama-server --list-devices` output -> [(device id, name, bytes)]."""
    devices = []
    for line in output.splitlines():
        if m := _DEVICE_LINE.match(line):
            devices.append((m["id"], m["name"], int(m["total"]) * MIB))
    return devices


def list_devices(engine: Path) -> list[tuple[str, str, int]]:
    try:
        result = subprocess.run(
            [str(engine), "--list-devices"], capture_output=True, text=True, timeout=60,
            creationflags=NO_WINDOW if sys.platform == "win32" else 0,
            encoding="utf-8", errors="replace",
        )
    except (OSError, subprocess.SubprocessError):
        log.exception("Could not list graphics devices with %s", engine)
        return []
    return parse_device_list(result.stdout + result.stderr)


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _is_integrated(name: str, dedicated: dict[str, int]) -> bool:
    memory = dedicated.get(_norm(name))
    if memory is not None:
        return memory < 2 * GIB  # built-in GPUs reserve little or nothing of their own
    return bool(_INTEGRATED_NAME.search(name))


def total_ram() -> int:
    if sys.platform == "win32":
        class MemoryStatus(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = MemoryStatus()
        status.dwLength = ctypes.sizeof(MemoryStatus)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return int(status.ullTotalPhys)
        return 0
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (ValueError, OSError, AttributeError):
        return 0


def cpu_name() -> str:
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
            ) as key:
                return str(winreg.QueryValueEx(key, "ProcessorNameString")[0]).strip()
        except OSError:
            pass
    return platform.processor() or "Unknown processor"


def dxgi_dedicated_memory() -> dict[str, int]:
    """Normalized adapter name -> dedicated video memory in bytes (Windows only)."""
    if sys.platform != "win32":
        return {}
    try:
        return _dxgi_adapters()
    except Exception:
        log.exception("DXGI adapter query failed")
        return {}


class _Guid(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_ulong), ("Data2", ctypes.c_ushort), ("Data3", ctypes.c_ushort),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _AdapterDesc1(ctypes.Structure):
    _fields_ = [
        ("Description", ctypes.c_wchar * 128), ("VendorId", ctypes.c_uint),
        ("DeviceId", ctypes.c_uint), ("SubSysId", ctypes.c_uint), ("Revision", ctypes.c_uint),
        ("DedicatedVideoMemory", ctypes.c_size_t), ("DedicatedSystemMemory", ctypes.c_size_t),
        ("SharedSystemMemory", ctypes.c_size_t), ("AdapterLuid", ctypes.c_longlong),
        ("Flags", ctypes.c_uint),
    ]


def _com_method(obj: ctypes.c_void_p, index: int, *argtypes: Any) -> Callable[..., int]:
    """Method `index` of a COM object's vtable, callable as f(obj, *args) -> HRESULT."""
    vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    proto = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)
    func: Callable[..., int] = proto(vtable[index])
    return func


def _dxgi_adapters() -> dict[str, int]:
    # IID_IDXGIFactory1 {770aae78-f26f-4dba-a829-253c83d1b387}
    iid = _Guid(0x770AAE78, 0xF26F, 0x4DBA,
                (ctypes.c_ubyte * 8)(0xA8, 0x29, 0x25, 0x3C, 0x83, 0xD1, 0xB3, 0x87))
    factory = ctypes.c_void_p()
    dxgi = ctypes.windll.dxgi
    if dxgi.CreateDXGIFactory1(ctypes.byref(iid), ctypes.byref(factory)) != 0:
        return {}
    adapters: dict[str, int] = {}
    try:
        enum_adapters1 = _com_method(factory, 12, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p))
        index = 0
        while True:
            adapter = ctypes.c_void_p()
            if enum_adapters1(factory, index, ctypes.byref(adapter)) != 0:
                break  # DXGI_ERROR_NOT_FOUND: no more adapters
            try:
                desc = _AdapterDesc1()
                get_desc1 = _com_method(adapter, 10, ctypes.POINTER(_AdapterDesc1))
                if get_desc1(adapter, ctypes.byref(desc)) == 0 and not desc.Flags & 2:  # software
                    adapters[_norm(desc.Description)] = int(desc.DedicatedVideoMemory)
            finally:
                _com_method(adapter, 2)(adapter)  # Release
            index += 1
    finally:
        _com_method(factory, 2)(factory)  # Release
    return adapters

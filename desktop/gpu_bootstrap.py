"""desktop/gpu_bootstrap.py -- Pre-Qt hardware acceleration & crash-loop guard.

Pure-stdlib (<15 ms) GPU environment prober and Qt/Chromium flag configurator
for Linux (X11 & Wayland) and Windows (D3D11/ANGLE) across NVIDIA, AMD, and
Intel GPUs. Must be invoked BEFORE ``QApplication`` and BEFORE any
``PySide6.QtWebEngine*`` import.
"""

from __future__ import annotations

import ctypes
import glob
import json
import logging
import os
import re
import shlex
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

log = logging.getLogger(__name__)

VALID_GPU_MODES = ("auto", "force_gpu", "software")
CRASH_FALLBACK_THRESHOLD = 2

_LINUX_VENDOR_MAP: Dict[str, str] = {
    "0x10de": "nvidia",
    "0x1002": "amd",
    "0x8086": "intel",
    "0x1af4": "vm",      # VirtIO
    "0x15ad": "vm",      # VMware
    "0x1234": "vm",      # QEMU / Bochs
    "0x80ee": "vm",      # VirtualBox
}

_WINDOWS_VENDOR_TOKENS: List[tuple[str, str]] = [
    ("VEN_10DE", "nvidia"),
    ("VEN_1002", "amd"),
    ("VEN_8086", "intel"),
    ("VEN_1414", "basic_render"),  # Microsoft Basic Render Driver
    ("VEN_1AF4", "vm"),
    ("VEN_15AD", "vm"),
    ("VEN_1234", "vm"),
    ("VEN_80EE", "vm"),
]

_HARDWARE_VENDORS = frozenset({"nvidia", "amd", "intel"})
_HEADLESS_QPA_PLATFORMS = frozenset({"offscreen", "minimal", "minimalegl"})

_LAST_DIAGNOSTICS: Optional[Dict[str, Any]] = None
_RUNTIME_RENDERER: str = ""


def record_runtime_renderer(renderer: str) -> None:
    """Record the live Chromium WebGL/GPU renderer string reported by ReportCanvas."""
    global _RUNTIME_RENDERER
    cleaned = str(renderer or "").strip()
    if not cleaned:
        return
    _RUNTIME_RENDERER = cleaned
    if _LAST_DIAGNOSTICS is not None:
        low = cleaned.lower()
        sw_tokens = ("swiftshader", "llvmpipe", "softpipe", "microsoft basic render")
        _LAST_DIAGNOSTICS["runtime_renderer"] = cleaned
        _LAST_DIAGNOSTICS["runtime_hw_verified"] = not any(tok in low for tok in sw_tokens)
    log.info("GPU runtime renderer verified: %s", cleaned)


# ---------------------------------------------------------------------------
# Persistent State & Permissions
# ---------------------------------------------------------------------------

def _app_data_dir() -> Path:
    """Return Lytrize's persistent app data directory without importing Qt."""
    override = os.environ.get("LYTRIZE_GPU_STATE_DIR")
    if override:
        base = Path(override).expanduser().resolve()
    else:
        env_db = os.environ.get("LYTRIZE_DB_PATH")
        if env_db:
            base = Path(env_db).expanduser().resolve().parent
        elif sys.platform == "win32":
            local_app = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
            base = (
                Path(local_app) / "Lytrize"
                if local_app
                else Path.home() / "AppData" / "Local" / "Lytrize"
            )
        else:
            xdg = os.environ.get("XDG_DATA_HOME")
            base = (
                Path(xdg) / "lytrize"
                if xdg
                else Path.home() / ".local" / "share" / "lytrize"
            )
    try:
        base.mkdir(parents=True, exist_ok=True)
        return base
    except OSError:
        if hasattr(os, "getuid"):
            uid_tag = f"_{os.getuid()}"
        else:
            import getpass
            uid_tag = "_" + re.sub(r"[^A-Za-z0-9_-]", "_", getpass.getuser() or "user")
        fallback = Path(tempfile.gettempdir()) / f"lytrize{uid_tag}"
        fallback.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            try:
                os.chmod(fallback, 0o700)
            except OSError:
                pass
        return fallback


def get_gpu_state_path() -> Path:
    """Return the path to ``gpu_state.json``."""
    return _app_data_dir() / "gpu_state.json"


def _default_state() -> Dict[str, Any]:
    return {
        "mode": "auto",
        "consecutive_crashes": 0,
        "boot_pending": False,
        "last_probe": {},
        "auto_fallback_reason": "",
    }


def _load_state() -> Dict[str, Any]:
    state = _default_state()
    path = get_gpu_state_path()
    try:
        if path.is_file():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                mode = str(raw.get("mode", "auto")).strip().lower()
                state["mode"] = mode if mode in VALID_GPU_MODES else "auto"
                try:
                    state["consecutive_crashes"] = max(0, int(raw.get("consecutive_crashes", 0)))
                except (TypeError, ValueError):
                    state["consecutive_crashes"] = 0
                state["boot_pending"] = bool(raw.get("boot_pending", False))
                lp = raw.get("last_probe")
                state["last_probe"] = lp if isinstance(lp, dict) else {}
                state["auto_fallback_reason"] = str(raw.get("auto_fallback_reason") or "")
    except Exception as exc:
        log.debug("gpu_bootstrap: could not read state file %s: %s", path, exc)
    return state


def _save_state(state: Dict[str, Any]) -> None:
    path = get_gpu_state_path()
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    payload = json.dumps(state, indent=2, sort_keys=True)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path.write_text(payload, encoding="utf-8")
        if os.name == "posix":
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
        os.replace(tmp_path, path)
        if os.name == "posix":
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
    except OSError as exc:
        log.debug("gpu_bootstrap: could not persist state file %s: %s", path, exc)
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Platform GPU Probing (<15 ms, pure stdlib)
# ---------------------------------------------------------------------------

def _is_truthy_env(name: str) -> bool:
    val = str(os.environ.get(name, "")).strip().lower()
    return val not in ("", "0", "false", "no", "off")


def _read_text_quiet(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _probe_linux_gpus() -> Dict[str, Any]:
    vendors: List[str] = []
    devices: List[Dict[str, str]] = []

    for vendor_path in sorted(glob.glob("/sys/class/drm/card[0-9]*/device/vendor")):
        raw_hex = _read_text_quiet(vendor_path).lower()
        if not raw_hex:
            continue
        vendor = _LINUX_VENDOR_MAP.get(raw_hex, "unknown")
        card_name = Path(vendor_path).parents[1].name
        devices.append({"card": card_name, "vendor_id": raw_hex, "vendor": vendor})
        if vendor not in vendors:
            vendors.append(vendor)

    render_nodes = sorted(glob.glob("/dev/dri/renderD*"))

    nvidia_driver_version: Optional[str] = None
    nvidia_driver_major: Optional[int] = None
    nvidia_drm_modeset: Optional[str] = None
    nvidia_proprietary = False

    nv_ver_text = _read_text_quiet("/proc/driver/nvidia/version")
    if nv_ver_text:
        nvidia_proprietary = True
        m = re.search(r"Kernel Module\s+(\d+(?:\.\d+)+)", nv_ver_text)
        if not m:
            m = re.search(r"(\d{3,4}\.\d+(?:\.\d+)*)", nv_ver_text)
        if m:
            nvidia_driver_version = m.group(1)
            try:
                nvidia_driver_major = int(nvidia_driver_version.split(".")[0])
            except ValueError:
                nvidia_driver_major = None
        if "nvidia" not in vendors:
            vendors.append("nvidia")

    modeset_raw = _read_text_quiet("/sys/module/nvidia_drm/parameters/modeset")
    if modeset_raw:
        up = modeset_raw.upper()
        nvidia_drm_modeset = "Y" if up in ("Y", "1", "TRUE") else "N"

    has_hw = any(v in _HARDWARE_VENDORS for v in vendors) and (bool(render_nodes) or nvidia_proprietary)

    return {
        "vendors": vendors,
        "devices": devices,
        "render_nodes": render_nodes,
        "nvidia_proprietary": nvidia_proprietary,
        "nvidia_driver_version": nvidia_driver_version,
        "nvidia_driver_major": nvidia_driver_major,
        "nvidia_drm_modeset": nvidia_drm_modeset,
        "has_hardware_gpu": has_hw,
    }


def _probe_windows_gpus() -> Dict[str, Any]:
    vendors: List[str] = []
    devices: List[Dict[str, str]] = []

    try:
        class _DISPLAY_DEVICEW(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.c_uint32),
                ("DeviceName", ctypes.c_wchar * 32),
                ("DeviceString", ctypes.c_wchar * 128),
                ("StateFlags", ctypes.c_uint32),
                ("DeviceID", ctypes.c_wchar * 128),
                ("DeviceKey", ctypes.c_wchar * 128),
            ]

        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        enum_fn = user32.EnumDisplayDevicesW
        enum_fn.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.POINTER(_DISPLAY_DEVICEW), ctypes.c_uint32]
        enum_fn.restype = ctypes.c_int

        idx = 0
        seen_ids: set[str] = set()
        while idx < 64:
            dd = _DISPLAY_DEVICEW()
            dd.cb = ctypes.sizeof(_DISPLAY_DEVICEW)
            if not enum_fn(None, idx, ctypes.byref(dd), 0):
                break
            idx += 1
            dev_id = (dd.DeviceID or "").upper()
            dev_str = (dd.DeviceString or "").strip()
            sig = f"{dev_id}|{dev_str}"
            if sig in seen_ids:
                continue
            seen_ids.add(sig)

            vendor = "unknown"
            for tok, name in _WINDOWS_VENDOR_TOKENS:
                if tok in dev_id:
                    vendor = name
                    break
            if vendor == "unknown":
                low = dev_str.lower()
                if "nvidia" in low:
                    vendor = "nvidia"
                elif "amd" in low or "radeon" in low:
                    vendor = "amd"
                elif "intel" in low:
                    vendor = "intel"
                elif "microsoft basic" in low:
                    vendor = "basic_render"

            devices.append({
                "device_name": dd.DeviceName,
                "device_string": dev_str,
                "device_id": dd.DeviceID,
                "vendor": vendor,
            })
            if vendor not in vendors:
                vendors.append(vendor)
    except Exception as exc:
        log.debug("gpu_bootstrap: Windows EnumDisplayDevicesW failed: %s", exc)

    has_hw = any(v in _HARDWARE_VENDORS for v in vendors)
    return {
        "vendors": vendors,
        "devices": devices,
        "render_nodes": [],
        "nvidia_proprietary": False,
        "nvidia_driver_version": None,
        "nvidia_driver_major": None,
        "nvidia_drm_modeset": None,
        "has_hardware_gpu": has_hw,
    }


def _select_primary_vendor(vendors: List[str], nvidia_proprietary: bool = False) -> str:
    if not vendors:
        return "none"
    if "nvidia" in vendors and (nvidia_proprietary or sys.platform == "win32"):
        return "nvidia"
    for preferred in ("amd", "intel", "nvidia", "vm", "basic_render"):
        if preferred in vendors:
            return preferred
    return vendors[0]


def probe_gpu_environment() -> Dict[str, Any]:
    """Detect OS, display server, headless/CI state, GPU vendor(s), and driver details."""
    plat = "linux" if sys.platform.startswith("linux") else ("win32" if sys.platform == "win32" else sys.platform)

    qpa = str(os.environ.get("QT_QPA_PLATFORM", "")).strip().lower()
    is_ci = _is_truthy_env("CI")
    force_sw_env = _is_truthy_env("LYTRIZE_SOFTWARE_GL")

    headless = False
    headless_reason = ""
    if force_sw_env:
        headless = True
        headless_reason = "LYTRIZE_SOFTWARE_GL"
    elif is_ci:
        headless = True
        headless_reason = "CI"
    elif qpa in _HEADLESS_QPA_PLATFORMS:
        headless = True
        headless_reason = f"QT_QPA_PLATFORM={qpa}"

    if plat == "win32":
        display_server = "win32"
        hw_info = _probe_windows_gpus()
    elif plat == "linux":
        has_wayland = bool(os.environ.get("WAYLAND_DISPLAY"))
        has_x11 = bool(os.environ.get("DISPLAY"))
        xdg_sess = str(os.environ.get("XDG_SESSION_TYPE", "")).strip().lower()
        if has_wayland or (xdg_sess == "wayland" and not has_x11):
            display_server = "wayland"
        elif has_x11 or xdg_sess == "x11":
            display_server = "x11"
        else:
            display_server = "headless"
            if not headless:
                headless = True
                headless_reason = "no DISPLAY or WAYLAND_DISPLAY"
        hw_info = _probe_linux_gpus()
    else:
        display_server = plat
        hw_info = {
            "vendors": [],
            "devices": [],
            "render_nodes": [],
            "nvidia_proprietary": False,
            "nvidia_driver_version": None,
            "nvidia_driver_major": None,
            "nvidia_drm_modeset": None,
            "has_hardware_gpu": False,
        }

    primary_vendor = _select_primary_vendor(
        hw_info["vendors"],
        nvidia_proprietary=bool(hw_info.get("nvidia_proprietary")),
    )

    return {
        "os": plat,
        "headless": headless,
        "headless_reason": headless_reason,
        "display_server": display_server,
        "vendors": hw_info["vendors"],
        "primary_vendor": primary_vendor,
        "devices": hw_info["devices"],
        "render_nodes": hw_info["render_nodes"],
        "has_hardware_gpu": bool(hw_info["has_hardware_gpu"]),
        "nvidia_proprietary": bool(hw_info.get("nvidia_proprietary")),
        "nvidia_driver_version": hw_info.get("nvidia_driver_version"),
        "nvidia_driver_major": hw_info.get("nvidia_driver_major"),
        "nvidia_drm_modeset": hw_info.get("nvidia_drm_modeset"),
    }


# ---------------------------------------------------------------------------
# Chromium Flag Merging & Environment Application
# ---------------------------------------------------------------------------

def _flag_key(token: str) -> str:
    if "=" in token:
        return token.split("=", 1)[0]
    return token


def _merge_chromium_flags(existing: str, desired: List[str]) -> str:
    """Preserve user-explicit Chromium flags while appending missing defaults."""
    existing_str = (existing or "").strip()
    try:
        tokens = shlex.split(existing_str) if existing_str else []
    except ValueError:
        tokens = existing_str.split() if existing_str else []

    present_keys = {_flag_key(tok) for tok in tokens}
    merged = list(tokens)
    for flag in desired:
        key = _flag_key(flag)
        if key not in present_keys:
            merged.append(flag)
            present_keys.add(key)
    return " ".join(merged)


def _apply_env_default(key: str, value: str, applied: Dict[str, str]) -> None:
    if key not in os.environ or not os.environ[key].strip():
        os.environ[key] = value
        applied[key] = value
    else:
        applied[key] = os.environ[key]


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def get_gpu_mode() -> str:
    """Return the persisted GPU mode: ``'auto'``, ``'force_gpu'``, or ``'software'``."""
    return str(_load_state().get("mode", "auto"))


def set_gpu_mode(mode: str) -> Dict[str, Any]:
    """Persist a new GPU mode and reset crash-loop counters."""
    norm = str(mode or "").strip().lower()
    if norm not in VALID_GPU_MODES:
        raise ValueError(f"Invalid GPU mode {mode!r}; expected one of {VALID_GPU_MODES}")
    state = _load_state()
    state["mode"] = norm
    state["consecutive_crashes"] = 0
    state["boot_pending"] = False
    state["auto_fallback_reason"] = ""
    _save_state(state)
    return dict(state)


def mark_boot_healthy() -> Dict[str, Any]:
    """Clear the boot-pending sentinel and reset consecutive crash count."""
    state = _load_state()
    state["boot_pending"] = False
    state["consecutive_crashes"] = 0
    _save_state(state)
    if _LAST_DIAGNOSTICS is not None:
        _LAST_DIAGNOSTICS["boot_pending"] = False
        _LAST_DIAGNOSTICS["consecutive_crashes"] = 0
    return dict(state)


def record_gpu_crash(reason: str = "") -> Dict[str, Any]:
    """Increment the persistent GPU crash counter (e.g. on WebEngine crash)."""
    state = _load_state()
    state["consecutive_crashes"] = int(state.get("consecutive_crashes", 0)) + 1
    if state["consecutive_crashes"] >= CRASH_FALLBACK_THRESHOLD and state.get("mode") == "auto":
        detail = f" ({reason})" if reason else ""
        state["auto_fallback_reason"] = (
            f"Auto-demoted to software safe mode after {state['consecutive_crashes']} "
            f"consecutive GPU crashes{detail}"
        )
    _save_state(state)
    if _LAST_DIAGNOSTICS is not None:
        _LAST_DIAGNOSTICS["consecutive_crashes"] = state["consecutive_crashes"]
        _LAST_DIAGNOSTICS["auto_fallback_reason"] = state["auto_fallback_reason"]
    return dict(state)


def get_gpu_diagnostics() -> Dict[str, Any]:
    """Return current GPU probe, persisted state, and active environment flags."""
    if _LAST_DIAGNOSTICS is not None:
        diag = dict(_LAST_DIAGNOSTICS)
        state = _load_state()
        diag["mode"] = state["mode"]
        diag["consecutive_crashes"] = state["consecutive_crashes"]
        diag["boot_pending"] = state["boot_pending"]
        diag["auto_fallback_reason"] = state["auto_fallback_reason"]
        if _RUNTIME_RENDERER:
            low = _RUNTIME_RENDERER.lower()
            sw_tokens = ("swiftshader", "llvmpipe", "softpipe", "microsoft basic render")
            diag["runtime_renderer"] = _RUNTIME_RENDERER
            diag["runtime_hw_verified"] = not any(tok in low for tok in sw_tokens)
        return diag

    state = _load_state()
    probe = state.get("last_probe") or probe_gpu_environment()
    return {
        "mode": state["mode"],
        "effective_mode": "software" if state["mode"] == "software" else "unconfigured",
        "profile": "unconfigured",
        "consecutive_crashes": state["consecutive_crashes"],
        "boot_pending": state["boot_pending"],
        "auto_fallback_reason": state["auto_fallback_reason"],
        "probe": probe,
        "applied_env": {
            k: os.environ.get(k, "")
            for k in (
                "QSG_RHI_BACKEND",
                "QT_QPA_PLATFORM",
                "QTWEBENGINE_FORCE_USE_GBM",
                "__GL_THREADED_OPTIMIZATIONS",
                "QTWEBENGINE_CHROMIUM_FLAGS",
            )
            if k in os.environ
        },
        "state_path": str(get_gpu_state_path()),
    }


def configure_gpu_environment() -> Dict[str, Any]:
    """Probe GPU, evaluate crash-loop guard, and configure Qt/WebEngine env vars.

    MUST be called BEFORE ``QApplication`` and BEFORE any ``QtWebEngine`` import.
    """
    global _LAST_DIAGNOSTICS

    state = _load_state()
    mode = state["mode"]

    # Crash-loop sentinel: if the previous GPU boot never called mark_boot_healthy(),
    # count it as a crash before deciding this boot's acceleration profile.
    if state.get("boot_pending"):
        state["consecutive_crashes"] = int(state.get("consecutive_crashes", 0)) + 1

    probe = probe_gpu_environment()
    state["last_probe"] = probe

    auto_fallback_reason = str(state.get("auto_fallback_reason") or "")
    use_software = False
    software_reason = ""

    if probe["headless"]:
        use_software = True
        software_reason = probe["headless_reason"] or "headless"
    elif mode == "software":
        use_software = True
        software_reason = "user_mode_software"
    elif mode == "auto" and state["consecutive_crashes"] >= CRASH_FALLBACK_THRESHOLD:
        use_software = True
        auto_fallback_reason = (
            f"Auto-demoted to software safe mode after {state['consecutive_crashes']} "
            f"consecutive GPU crashes"
        )
        software_reason = auto_fallback_reason
    elif mode == "auto" and not probe["has_hardware_gpu"]:
        use_software = True
        software_reason = "no_hardware_gpu"

    state["auto_fallback_reason"] = auto_fallback_reason

    applied_env: Dict[str, str] = {}
    desired_flags: List[str] = []
    profile = "software_safe_mode"

    if use_software:
        desired_flags = [
            "--disable-gpu",
            "--disable-gpu-compositing",
        ]
        state["boot_pending"] = False
    else:
        plat = probe["os"]
        ds = probe["display_server"]
        primary = probe["primary_vendor"]
        nv_prop = bool(probe.get("nvidia_proprietary"))

        # Qt 6 WebEngine enables GPU acceleration natively via Qt RHI + Chromium GPU.
        # Only set targeted, verified platform guards (no dead Qt 5 env vars, no
        # Chromium-unsupported ozone flags, no EGL-breaking Linux ANGLE overrides, and
        # keep Chromium's GPU blocklist active in default "auto" mode).
        force_override = (mode == "force_gpu")
        if plat == "win32":
            profile = f"windows_d3d11_{primary}"
            _apply_env_default("QSG_RHI_BACKEND", "d3d11", applied_env)
            desired_flags = [
                "--use-gl=angle",
                "--use-angle=d3d11",
                "--enable-gpu-rasterization",
            ]
            if force_override:
                desired_flags.append("--ignore-gpu-blocklist")
        elif plat == "linux" and (primary == "nvidia" and nv_prop):
            _apply_env_default("QSG_RHI_BACKEND", "opengl", applied_env)
            _apply_env_default("__GL_THREADED_OPTIMIZATIONS", "1", applied_env)
            if ds == "wayland":
                profile = "linux_wayland_nvidia"
                drv_major = probe.get("nvidia_driver_major")
                modeset = probe.get("nvidia_drm_modeset")
                if drv_major is None or drv_major < 555 or modeset != "Y":
                    _apply_env_default("QT_QPA_PLATFORM", "xcb", applied_env)
                    _apply_env_default("QTWEBENGINE_FORCE_USE_GBM", "0", applied_env)
                desired_flags = [
                    "--enable-gpu-rasterization",
                    "--disable-vulkan-surface",
                ]
            else:
                profile = "linux_x11_nvidia"
                desired_flags = [
                    "--enable-gpu-rasterization",
                    "--disable-vulkan-surface",
                ]
            if force_override:
                desired_flags.append("--ignore-gpu-blocklist")
        elif plat == "linux":
            _apply_env_default("QSG_RHI_BACKEND", "opengl", applied_env)
            desired_flags = [
                "--enable-gpu-rasterization",
            ]
            if force_override:
                desired_flags.append("--ignore-gpu-blocklist")
            if ds == "wayland":
                profile = f"linux_wayland_mesa_{primary}"
            else:
                profile = f"linux_x11_mesa_{primary}"
        else:
            profile = f"{plat}_default"
            desired_flags = [
                "--enable-gpu-rasterization",
            ]

        state["boot_pending"] = True

    merged_flags = _merge_chromium_flags(
        os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", ""),
        desired_flags,
    )
    os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = merged_flags
    applied_env["QTWEBENGINE_CHROMIUM_FLAGS"] = merged_flags

    _save_state(state)

    diagnostics: Dict[str, Any] = {
        "mode": mode,
        "effective_mode": "software" if use_software else "gpu",
        "profile": profile,
        "software_reason": software_reason,
        "consecutive_crashes": state["consecutive_crashes"],
        "boot_pending": state["boot_pending"],
        "auto_fallback_reason": auto_fallback_reason,
        "probe": probe,
        "applied_env": applied_env,
        "state_path": str(get_gpu_state_path()),
    }
    _LAST_DIAGNOSTICS = diagnostics
    log.info(
        "GPU bootstrap: mode=%s effective=%s profile=%s vendor=%s display=%s",
        mode,
        diagnostics["effective_mode"],
        profile,
        probe["primary_vendor"],
        probe["display_server"],
    )
    return dict(diagnostics)

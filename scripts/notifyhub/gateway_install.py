"""Install and manage the independent Feishu gateway across macOS and Windows."""
import csv
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

from . import installer, service
from .config import load_config, resolve_path, save_config
from .runtime import launcher_path
from .state import state_lock

ENGINES = ("dsh", "codex", "antigravity")
LABEL = "com.notifyhub.gateway"
WINDOWS = os.name == "nt"
WINDOWS_TASK_PREFIX = "NotifyHub Gateway"
MAX_LOG_BYTES = 5 * 1024 * 1024


def gateway_path(config_file):
    return Path(config_file).expanduser().resolve().with_name("gateway.json")


def _state_dir():
    return Path.home() / ".local/state/notifyhub"


def _supervisor_state_path():
    return _state_dir() / "gateway-supervisor.json"


def _supervisor_lock_path():
    return _state_dir() / "gateway-supervisor.lock"


def _supervisor_stop_path():
    return _state_dir() / "gateway-supervisor.stop"


def service_supported():
    return service._is_macos() or WINDOWS


def _windows_pythonw():
    current = Path(sys.executable)
    if current.name.lower() == "python.exe":
        candidate = current.with_name("pythonw.exe")
        if candidate.is_file():
            return str(candidate)
    return str(current)


def _windows_pid_alive(pid):
    if not WINDOWS or not isinstance(pid, int) or pid <= 0:
        return False
    import ctypes
    from ctypes import wintypes

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    api.OpenProcess.restype = wintypes.HANDLE
    api.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    api.WaitForSingleObject.restype = wintypes.DWORD
    api.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = api.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return False
    try:
        return api.WaitForSingleObject(handle, 0) == 258  # WAIT_TIMEOUT
    finally:
        api.CloseHandle(handle)


def _lock_is_held(lock_path):
    if not WINDOWS or not lock_path.exists():
        return False
    import msvcrt

    try:
        with open(lock_path, "a+b") as handle:
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                return True
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            return False
    except OSError:
        return False


def _bridge_lock_held(settings):
    sessions_path = (settings or {}).get("sessions_path") or "~/.local/state/notifyhub/bridge_sessions.json"
    return _lock_is_held(resolve_path(str(sessions_path)).with_suffix(".lock"))


def _acquire_supervisor_lock():
    lock_path = _supervisor_lock_path()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+b")
    try:
        if WINDOWS:
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def _read_supervisor_state():
    path = _supervisor_state_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def gateway_status():
    if service._is_macos():
        return service.status(LABEL)
    if not WINDOWS:
        return service.status(LABEL)
    info = _read_supervisor_state()
    pid = info.get("pid")
    if isinstance(pid, int) and _windows_pid_alive(pid) and _lock_is_held(_supervisor_lock_path()):
        child_pid = info.get("child_pid")
        display_pid = child_pid if isinstance(child_pid, int) and _windows_pid_alive(child_pid) else pid
        return {"loaded": True, "pid": str(display_pid), "reason": ""}
    return {"loaded": False, "pid": None, "reason": "独立网关未运行"}


def _validate_gateway_config(target):
    cfg = load_config(str(target))
    bridge = cfg.get("bridge", {})
    app = cfg.get("channels", {}).get("feishu_app", {})
    if not bridge.get("enabled") or not bridge.get("allow_open_ids") or not app.get("app_id") or not app.get("app_secret"):
        raise ValueError("先配置飞书凭据、启用 bridge 并填写经过核实的 open_id 白名单。")
    if importlib.util.find_spec("lark_oapi") is None:
        raise RuntimeError("当前 Python 缺少飞书 SDK，请安装 lark-oapi>=1.8,<2 后再启动网关。")
    return cfg


def _spawn_windows_daemon(target):
    _state_dir().mkdir(parents=True, exist_ok=True)
    _supervisor_stop_path().unlink(missing_ok=True)
    flags = (
        getattr(subprocess, "CREATE_NO_WINDOW", 0)
        | getattr(subprocess, "DETACHED_PROCESS", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    )
    command = [_windows_pythonw(), "-X", "utf8", str(launcher_path()), "--config", str(target), "gateway-daemon"]
    subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
        close_fds=True,
    )


def _control_path():
    return _state_dir() / 'gateway-control'


def ensure_gateway_running(config_file):
    """Best-effort on-demand start for the Windows background gateway."""
    if not WINDOWS or not config_file:
        return False
    target = Path(config_file).expanduser().resolve()
    if not target.is_file():
        return False
    try:
        cfg = _validate_gateway_config(target)
        with state_lock(_control_path()):
            if gateway_status().get('pid') or _lock_is_held(_supervisor_lock_path()) or _bridge_lock_held(cfg.get('bridge')):
                return False
            _spawn_windows_daemon(target)
            return True
    except (OSError, ValueError, RuntimeError):
        return False


def _stop_owned_child(child):
    if child is None or child.poll() is not None:
        return
    child.terminate()
    try:
        child.wait(timeout=5)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait(timeout=5)


def run_gateway_daemon(config_file):
    """Headless supervisor keeping the Windows independent gateway running."""
    target = Path(config_file).expanduser().resolve()
    lock = _acquire_supervisor_lock()
    if lock is None:
        return 0
    state_path = _supervisor_state_path()
    stop_path = _supervisor_stop_path()
    log_path = _state_dir() / "gateway.log"
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    fast_failures = 0
    child = None
    try:
        if log_path.exists() and log_path.stat().st_size > MAX_LOG_BYTES:
            log_path.write_bytes(b"")
        while not stop_path.exists():
            started = time.monotonic()
            with open(log_path, "ab") as log_handle:
                child = subprocess.Popen(
                    [sys.executable, "-X", "utf8", str(launcher_path()), "--config", str(target), "gateway"],
                    stdin=subprocess.DEVNULL,
                    stdout=log_handle,
                    stderr=log_handle,
                    creationflags=flags,
                )
            installer._write(state_path, {
                "pid": os.getpid(),
                "child_pid": child.pid,
                "config": str(target),
                "started_at": time.time(),
            })
            code = None
            while code is None:
                if stop_path.exists():
                    return 0
                code = child.poll()
                if code is None:
                    time.sleep(0.5)
            if code == 0:
                return 0
            if time.monotonic() - started < 3:
                fast_failures += 1
                if fast_failures >= 3:
                    return 1
            else:
                fast_failures = 0
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if stop_path.exists():
                    return 0
                time.sleep(0.5)
        return 0
    finally:
        try:
            _stop_owned_child(child)
        finally:
            state_path.unlink(missing_ok=True)
            stop_path.unlink(missing_ok=True)
            lock.close()


def save_options(config_file, options):
    target = gateway_path(config_file)
    ids = options.get("allow_open_ids")
    if not isinstance(ids, list) or any(not isinstance(item, str) or not re.fullmatch(r"ou_[A-Za-z0-9]+", item)
                                        for item in ids):
        raise ValueError("请填写核实过的 open_id，多个 ID 用逗号分隔。")
    enabled = options.get("enabled") is True
    engines = {name + "_enabled": options.get(name + "_enabled") is True for name in ENGINES}
    if enabled and (not ids or not any(engines.values())):
        raise ValueError("启用飞书续聊前，请填写白名单并选择至少一个 agent。")

    with state_lock(target):
        source = target if target.exists() else config_file
        config = load_config(source, expand=False)
        copy_app = target.exists() and options.get("use_notification_bot") is True
        if copy_app:
            config["channels"]["feishu_app"] = load_config(config_file, expand=False)["channels"]["feishu_app"]
        app = load_config(config_file if copy_app else source)["channels"]["feishu_app"]
        if enabled and not (app.get("app_id") and app.get("app_secret")):
            raise ValueError("请先保存飞书 App ID 和 App Secret。")
        bridge = config["bridge"]
        bridge.update(engines, enabled=enabled, allow_open_ids=list(dict.fromkeys(ids)),
                      card_actions=options.get("card_actions", bridge["card_actions"]) is True)
        installer._backup(target)
        save_config(config, target)
    return target


def _windows_task_name():
    result = subprocess.run(['whoami', '/user', '/fo', 'csv', '/nh'], capture_output=True,
                            text=True, errors='replace', check=True, timeout=6,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    row = next(csv.reader(result.stdout.splitlines()), [])
    sid = row[-1] if row else ''
    if not re.fullmatch(r'S-1(?:-[0-9]+)+', sid):
        raise RuntimeError('无法识别当前 Windows 用户，无法注册登录任务。')
    return f'{WINDOWS_TASK_PREFIX} {sid}', sid


def _task_xml(sid, executable, config_file):
    root = ET.Element('Task', {'version': '1.2', 'xmlns': 'http://schemas.microsoft.com/windows/2004/02/mit/task'})
    trigger = ET.SubElement(ET.SubElement(root, 'Triggers'), 'LogonTrigger')
    ET.SubElement(trigger, 'UserId').text = sid
    principal = ET.SubElement(ET.SubElement(root, 'Principals'), 'Principal', {'id': 'NotifyHubUser'})
    ET.SubElement(principal, 'UserId').text = sid
    ET.SubElement(principal, 'LogonType').text = 'InteractiveToken'
    ET.SubElement(principal, 'RunLevel').text = 'LeastPrivilege'
    settings = ET.SubElement(root, 'Settings')
    for key, value in {
        'MultipleInstancesPolicy': 'IgnoreNew', 'DisallowStartIfOnBatteries': 'false',
        'StopIfGoingOnBatteries': 'false', 'StartWhenAvailable': 'true', 'ExecutionTimeLimit': 'PT0S',
    }.items():
        ET.SubElement(settings, key).text = value
    restart = ET.SubElement(settings, 'RestartOnFailure')
    ET.SubElement(restart, 'Interval').text = 'PT1M'
    ET.SubElement(restart, 'Count').text = '3'
    action = ET.SubElement(ET.SubElement(root, 'Actions', {'Context': 'NotifyHubUser'}), 'Exec')
    ET.SubElement(action, 'Command').text = str(executable)
    ET.SubElement(action, 'Arguments').text = subprocess.list2cmdline(
        ['-X', 'utf8', str(launcher_path()), '--config', str(config_file), 'gateway-daemon'])
    return ET.ElementTree(root)


def _scheduler(*arguments):
    return subprocess.run(['schtasks.exe', *arguments], capture_output=True, text=True,
                          errors='replace', timeout=10,
                          creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


def windows_startup_installed():
    if not WINDOWS:
        return False
    try:
        name, _ = _windows_task_name()
        return _scheduler('/Query', '/TN', name).returncode == 0
    except (OSError, subprocess.SubprocessError, RuntimeError):
        return False


def configure_windows_startup(config_file, *, remove=False):
    if not WINDOWS:
        raise RuntimeError('登录任务只用于 Windows 独立网关。')
    name, sid = _windows_task_name()
    if remove:
        result = _scheduler('/Delete', '/TN', name, '/F')
    else:
        target = Path(config_file).expanduser().resolve()
        config = load_config(target)
        app, bridge = config['channels']['feishu_app'], config['bridge']
        if not (bridge['enabled'] and bridge['allow_open_ids']
                and app['app_id'] and app['app_secret']):
            raise RuntimeError('请先保存续聊设置和飞书应用凭据。')
        if importlib.util.find_spec('lark_oapi') is None:
            raise RuntimeError('请先在当前 Python 环境安装飞书 SDK。')
        executable = Path(sys.executable)
        windowless = executable.with_name('pythonw.exe')
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'notifyhub-task.xml'
            _task_xml(sid, windowless if windowless.is_file() else executable, target).write(
                path, encoding='utf-16', xml_declaration=True)
            result = _scheduler('/Create', '/TN', name, '/XML', str(path), '/F')
    if result.returncode:
        raise RuntimeError('Windows 任务计划程序操作失败：' + (result.stderr or result.stdout).strip()[-240:])


def _stop_windows_gateway():
    # PID files are for status only. The process that actually started the
    # gateway terminates it through its existing subprocess handle.
    if not _lock_is_held(_supervisor_lock_path()):
        return
    _supervisor_stop_path().write_text('stop\n', encoding='utf-8')
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline and _lock_is_held(_supervisor_lock_path()):
        time.sleep(0.1)
    if _lock_is_held(_supervisor_lock_path()):
        raise RuntimeError('后台网关尚未确认停止，请稍后刷新状态。')
    _supervisor_stop_path().unlink(missing_ok=True)


def install_gateway(config_file):
    target = Path(config_file).expanduser().resolve()
    cfg = _validate_gateway_config(target)
    if WINDOWS:
        with state_lock(_control_path()):
            _stop_windows_gateway()
            if _bridge_lock_held(cfg.get('bridge')):
                raise RuntimeError('已有独立网关在运行，请先关闭前台网关再启动后台网关。')
            _spawn_windows_daemon(target)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if gateway_status().get('pid'):
                    return 0
                time.sleep(0.1)
        raise RuntimeError('后台网关未确认启动，请检查 NotifyHub 网关日志。')
    if sys.platform != "darwin":
        raise RuntimeError("自动后台启动支持 macOS 和 Windows；Linux 请在终端运行 gateway。")
    state = _state_dir()
    state.mkdir(parents=True, exist_ok=True)
    plist = {
        "Label": LABEL,
        "ProgramArguments": [sys.executable, str(launcher_path()), "--config", str(target), "gateway"],
        "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 5,
        "StandardOutPath": str(state / "gateway.log"),
        "StandardErrorPath": str(state / "gateway.log"),
        "EnvironmentVariables": {"PATH": os.environ.get("PATH", os.defpath), "PYTHONDONTWRITEBYTECODE": "1"},
    }
    try:
        service.install(plist)
    except SystemExit as error:
        raise RuntimeError(str(error)) from error
    return 0


def stop_gateway():
    if WINDOWS:
        with state_lock(_control_path()):
            _stop_windows_gateway()
        return
    if service.is_loaded(LABEL):
        result = service._run(["launchctl", "unload", str(service.plist_path(LABEL))])
        if result.returncode:
            raise RuntimeError("网关停止失败，请在终端检查 launchd 状态。")

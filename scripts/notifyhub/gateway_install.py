"""Install a per-user gateway service using the saved bot settings."""
import csv
import importlib.util
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

from . import installer, service
from .config import load_config, save_config
from .runtime import launcher_path
from .state import state_lock

ENGINES = ("dsh", "codex", "antigravity")
LABEL = "com.notifyhub.gateway"
WINDOWS_TASK_PREFIX = "NotifyHub Gateway"


def gateway_path(config_file):
    return Path(config_file).expanduser().resolve().with_name("gateway.json")


def save_options(config_file, options):
    target = gateway_path(config_file)
    ids = options.get("allow_open_ids")
    if not isinstance(ids, list) or any(not isinstance(item, str) or not re.fullmatch(r"ou_[A-Za-z0-9]+", item)
                                        for item in ids):
        raise ValueError("请填写核实过的 open_id，多个 ID 用逗号分隔。")
    enabled = options.get("enabled") is True
    engines = {name + "_enabled": options.get(name + "_enabled") is True for name in ENGINES}
    if os.name == "nt":
        engines.update(dsh_enabled=False, codex_enabled=False)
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
        ['-X', 'utf8', str(launcher_path()), '--config', str(config_file), 'gateway'])
    return ET.ElementTree(root)


def _scheduler(*arguments):
    return subprocess.run(['schtasks.exe', *arguments], capture_output=True, text=True,
                          errors='replace', timeout=10,
                          creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


def windows_startup_installed():
    if os.name != 'nt':
        return False
    try:
        name, _ = _windows_task_name()
        return _scheduler('/Query', '/TN', name).returncode == 0
    except (OSError, subprocess.SubprocessError, RuntimeError):
        return False


def configure_windows_startup(config_file, *, remove=False):
    if os.name != 'nt':
        raise RuntimeError('登录任务只用于 Windows Antigravity 网关。')
    name, sid = _windows_task_name()
    if remove:
        _scheduler('/End', '/TN', name)
        result = _scheduler('/Delete', '/TN', name, '/F')
    else:
        target = Path(config_file).expanduser().resolve()
        config = load_config(target)
        app, bridge = config['channels']['feishu_app'], config['bridge']
        if not (bridge['enabled'] and bridge['antigravity_enabled'] and bridge['allow_open_ids']
                and app['app_id'] and app['app_secret']):
            raise RuntimeError('请先保存 Antigravity 续聊和飞书应用凭据。')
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


def install_gateway(config_file):
    if sys.platform != 'darwin':
        raise RuntimeError('自动常驻安装支持 macOS；Windows 和 Linux 请在终端运行 gateway。')
    target = Path(config_file).expanduser().resolve()
    cfg = load_config(str(target))
    bridge = cfg.get('bridge', {})
    app = cfg.get('channels', {}).get('feishu_app', {})
    if not bridge.get('enabled') or not bridge.get('allow_open_ids') or not app.get('app_id') or not app.get('app_secret'):
        raise ValueError('先配置飞书凭据、启用 bridge 并填写经过核实的 open_id 白名单。')
    if importlib.util.find_spec("lark_oapi") is None:
        raise RuntimeError('当前 Python 缺少飞书 SDK，请安装 lark-oapi>=1.8,<2 后再启动网关。')
    state = Path.home() / '.local/state/notifyhub'
    state.mkdir(parents=True, exist_ok=True)
    plist = {
        'Label': LABEL,
        'ProgramArguments': [sys.executable, str(launcher_path()), '--config', str(target), 'gateway'],
        'RunAtLoad': True, 'KeepAlive': True, 'ThrottleInterval': 5,
        'StandardOutPath': str(state / 'gateway.log'),
        'StandardErrorPath': str(state / 'gateway.log'),
        'EnvironmentVariables': {'PATH': os.environ.get('PATH', os.defpath), 'PYTHONDONTWRITEBYTECODE': '1'},
    }
    try:
        service.install(plist)
    except SystemExit as error:
        raise RuntimeError(str(error)) from error
    return 0


def stop_gateway():
    if service.is_loaded(LABEL):
        result = service._run(["launchctl", "unload", str(service.plist_path(LABEL))])
        if result.returncode:
            raise RuntimeError("网关停止失败，请在终端检查 launchd 状态。")

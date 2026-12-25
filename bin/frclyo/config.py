"""统一读取配置：缺字段补默认，错误配置明确失败，不静默降低隔离。"""
import copy
import ipaddress
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import tempfile
import warnings


def loopback_http_proxy(value):
    """只接受无认证、无路径的回环 HTTP 代理；不用 DNS，避免 localhost 被改写。"""
    if value == '':
        return None
    # 完整匹配排除空白、路径、查询、片段和用户信息；IPv6 必须有方括号。
    # 端口最多 64 个 ASCII 数字，容纳前导零并限制超长输入。
    match = re.fullmatch(r'http://(127\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}|\[[0-9A-Fa-f:]+\]):([0-9]{1,64})', value) if isinstance(value, str) else None
    if match:
        # 先去零再限制有效位数，整数转换最多处理五位；全零仍按无效端口处理。
        digits = match.group(2).lstrip('0')
        host = match.group(1).strip('[]')
        port = int(digits) if 1 <= len(digits) <= 5 else 0
        try:
            address = ipaddress.ip_address(host)
            if address.is_loopback and 1 <= port <= 65535:
                return str(address), port
        except ValueError:
            pass
    # 不回显原值，误填的密码也不会进入日志或进程参数。
    import sys
    print('已忽略无效的 codex.proxy：仅支持回环 IP、数字端口且无认证和路径的 HTTP 代理', file=sys.stderr)
    return None


# 提供方集合显式配置时以用户列出的键为准；已有家只补齐缺失字段。
DEFAULTS = {
    "version": 1, "board_port": 8789,
    "codex": {"proxy": "", "default_fast": True},
    # agy 空路径按 PATH、~/.gemini/bin/agy 查找，不增加启用开关。
    "agy": {"path": ""},
    "providers": {
        "deepseek": {"opencode_family": "deepseek", "api_host": "api.deepseek.com", "balance_api": "deepseek"},
        "moonshotai-cn": {"opencode_family": "moonshotai-cn", "api_host": "api.moonshot.cn", "balance_api": "moonshot"},
        "xiaomi": {"opencode_family": "xiaomi", "api_host": "api.xiaomimimo.com", "balance_api": ""},
        "zai-coding-plan": {"opencode_family": "zai-coding-plan", "api_host": "api.z.ai", "balance_api": "zai-quota"},
        "zhipuai": {"opencode_family": "zhipuai", "api_host": "open.bigmodel.cn", "balance_api": "zhipu-no-api"},
    },
}


def _windows_parts(value):
    """先做纯文本检查，尤其不能让 UNC 或设备路径先触发一次文件系统查询。"""
    path = PureWindowsPath(value)
    if not path.root or not re.fullmatch(r"[A-Za-z]:", path.drive):
        raise ValueError("Windows 数据路径必须是带盘符的本地绝对路径")
    for name in path.parts[1:]:
        # 同时挡住 NTFS 备用数据流、设备别名和结尾点/空格造成的同名路径。
        base = name.partition(".")[0].rstrip(" ").upper()
        if (name.endswith((" ", ".")) or re.search(r'[<>:"|?*\x00-\x1f]', name)
                or re.fullmatch(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³])", base)):
            raise ValueError("Windows 数据路径含有设备名或非法文件名")
    return path.parts


def check_local_path(path):
    """校验现有前缀，允许尚未创建的叶子。操作前调用，禁止跟随 Windows 目录联接。"""
    path = Path(path)
    if os.name != "nt":
        return path
    parts = _windows_parts(path)
    current = Path(parts[0])
    for name in parts[1:]:
        current /= name
        try:
            info = current.lstat()
        except FileNotFoundError:
            break
        if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("Windows 数据路径不能包含链接或重解析点")
        if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
            raise ValueError("Windows 数据文件不能有其他硬链接")
    return path


def layout_path(path):
    """Windows 先逐段 lstat，拒绝联接、设备名和 ..，再按稳定盘符路径比较。
    并发首次开卡时，resolve() 可能在探测尚未创建的路径和回溯父目录间遇到新目录，
    返回的路径会受时序或短文件名影响。POSIX 仍以真实路径检查符号链接。
    """
    path = check_local_path(path)
    return path if os.name == "nt" else path.resolve()


def publish_new(temporary, target):
    """临时文件与目标在同目录。Windows 的 rename 已保证目标存在时失败。"""
    if os.name == "nt":
        os.rename(temporary, check_local_path(target))
    else:
        os.link(temporary, target)


def _path(value, field):
    """路径规范成绝对路径，拒绝会破坏 shell/沙箱配置的控制字符。"""
    if not isinstance(value, str) or not value or any(ord(c) < 32 for c in value):
        raise ValueError("配置路径无效：" + field)
    path = Path(value).expanduser()
    if os.name == "nt" and (path.drive or path.root) and not path.is_absolute():
        raise ValueError("配置路径缺少盘符或根目录：" + field)
    return str(path.absolute())


def codex_home():
    """Codex 文件优先位于 CODEX_HOME，未设置时才使用当前 HOME。"""
    return Path(_path(os.environ.get("CODEX_HOME", "~/.codex"), "CODEX_HOME"))


def root_dir():
    """唯一根目录来自环境；规范别名，避免权限规则使用两种路径。"""
    root = check_local_path(_path(os.environ.get("FRCLYO_HOME", "~/AgentWork"), "FRCLYO_HOME")).resolve()
    forbidden = (Path.home() / "Desktop", Path.home() / "Documents",
                 Path.home() / "Library/Mobile Documents", Path.home() / "Library/CloudStorage")
    if os.name == "nt":
        # 不把任务资料意外存入 Windows 默认同步区。POSIX 限制保持不变。
        synced = [Path.home() / "OneDrive"]
        synced.extend(Path(os.environ[key]) for key in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer")
                      if os.environ.get(key))
        if root == Path(root.anchor) or any(root.is_relative_to(p) for p in synced):
            raise ValueError("Windows 数据根目录不能是整盘或 OneDrive 目录")
    if (root / ".git").exists() or any(root.is_relative_to(p.resolve()) for p in forbidden):
        raise ValueError("根目录不能是 git 仓库，也不能位于桌面、文稿或云盘目录")
    return root


def config_file(for_write=False):
    """测试覆盖优先；仅读取允许回退，写入永远采用新位置。"""
    if "FRCLYO_CONFIG" in os.environ:
        return check_local_path(_path(os.environ["FRCLYO_CONFIG"], "FRCLYO_CONFIG"))
    current = check_local_path(root_dir() / "配置/config.json")
    legacy = Path.home() / ".frclyo/config.json"
    return legacy if not for_write and not current.exists() and check_local_path(legacy).exists() else current


def migration_needed():
    """供 doctor 明确提醒，不自动搬运旧配置。"""
    return config_file() != config_file(for_write=True)


def load():
    """返回独立字典；每次读取，允许调用方修改返回值而不污染默认值。"""
    path = config_file()
    try:
        # Windows PowerShell 的 UTF-8 文本可能自带 BOM，写回仍统一使用无 BOM 的 UTF-8。
        with open(path, encoding="utf-8-sig" if os.name == "nt" else "utf-8") as stream:
            given = json.load(stream)
    except FileNotFoundError:
        given = {}
    except (ValueError, UnicodeError):
        # 不回显配置内容，避免误填的敏感值进入诊断。
        raise ValueError("配置文件不是有效 UTF-8 JSON") from None
    return _normalize(given)


def _normalize(given, warn_legacy=True):
    """读写共用校验和缺省合并，写入前发现错误。"""
    if not isinstance(given, dict):
        raise ValueError("配置必须为 JSON 对象")
    cfg = copy.deepcopy(DEFAULTS)
    cfg.update(copy.deepcopy(given))
    if type(cfg["version"]) is not int or cfg["version"] != 1:
        raise ValueError("只支持配置 version=1")
    if type(cfg["board_port"]) is not int or not 1 <= cfg["board_port"] <= 65535:
        raise ValueError("board_port 必须在 1～65535 之间")
    if not isinstance(cfg["codex"], dict):
        raise ValueError("codex 必须为对象")
    cfg["codex"] = dict(DEFAULTS["codex"], **cfg["codex"])
    if not isinstance(cfg["codex"]["proxy"], str) or type(cfg["codex"]["default_fast"]) is not bool:
        raise ValueError("codex.proxy 必须为文字，default_fast 必须为布尔值")
    # 路径由用户配置；拒绝错误类型，空串保留自动发现语义。
    if not isinstance(cfg["agy"], dict):
        raise ValueError("agy 必须为对象")
    cfg["agy"] = dict(DEFAULTS["agy"], **cfg["agy"])
    if not isinstance(cfg["agy"]["path"], str):
        raise ValueError("agy.path 必须为文字")
    if cfg["agy"]["path"]:
        cfg["agy"]["path"] = _path(cfg["agy"]["path"], "agy.path")
    if not isinstance(cfg["providers"], dict):
        raise ValueError("providers 必须为对象")
    for provider, fields in list(cfg["providers"].items()):
        if not re.fullmatch(r"[a-z0-9-]+", provider) or not isinstance(fields, dict):
            raise ValueError("提供方名字或配置无效")
        entry = dict(DEFAULTS["providers"].get(provider, {}), **fields)
        if not isinstance(entry.get("opencode_family"), str) or not re.fullmatch(r"[a-z0-9-]+", entry["opencode_family"]):
            raise ValueError("提供方缺少有效 opencode_family")
        host = entry.get("api_host")
        if not isinstance(host, str) or len(host) > 253 or not re.fullmatch(
                r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host, re.I):
            raise ValueError("api_host 必须为完整 DNS 主机名，不含协议、端口或路径")
        entry["api_host"] = host.lower()
        entry.setdefault("balance_api", "")
        cfg["providers"][provider] = entry
    entries = cfg.get("keychain_entries", {})
    if not isinstance(entries, dict):
        raise ValueError("keychain_entries 必须为对象")
    for provider, entry in entries.items():
        if provider not in cfg["providers"] or not isinstance(entry, dict):
            raise ValueError("keychain_entries 的家必须在 providers 中，条目必须为对象")
        for field in ("service", "account"):
            value = entry.get(field)
            if (not isinstance(value, str) or not value.strip() or value.startswith("-")
                    or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value)):
                raise ValueError("keychain_entries." + field + " 必须为非空文字，不含控制字符且不以 - 开头")
    # 数据路径只从根目录派生；忽略旧值且警告不回显内容，避免泄露误填凭据。
    for name in ("work_dir", "cards_dir", "perf_file"):
        if warn_legacy and name in given:
            warnings.warn("旧配置字段 " + name + " 已忽略；数据统一位于 FRCLYO_HOME", UserWarning)
    work = root_dir()
    derived = {"work_dir": work, "config_dir": work / "配置",
               "deliver_dir": work / "交付", "cards_dir": work / "任务卡",
               "ledger_file": work / "账本.jsonl", "perf_file": work / "表现记录.jsonl",
               "availability_file": work / "模型可用性.json", "board_log_file": work / "运行时/看板.log",
               "runtime_dir": work / "运行时/opencode", "control_dir": work / "运行时/控制/opencode", "assets_dir": work / "素材",
               "projects_dir": work / "项目", "records_dir": work / "台账",
               "backup_dir": work / "台账/备份", "archive_dir": work / "台账/归档",
               "framework_dir": work / "框架", "development_dir": work / "框架-开发"}
    # 旧目录若通过链接指向根外，也不能借派生路径绕过统一布局。
    if any(not layout_path(path).is_relative_to(work) for path in derived.values()):
        raise ValueError("数据路径不能通过符号链接移到根目录外")
    cfg.update({name: str(path) for name, path in derived.items()})
    cfg["opencode_config"] = _path(cfg.get("opencode_config", str(
        Path(__file__).resolve().parents[2] / "workers/opencode/opencode.worker.jsonc")), "opencode_config")
    for name in ("key_env_file", "models_snapshot_source"):
        if name in cfg:
            cfg[name] = _path(cfg[name], name)
    return cfg


def path_of(name):
    """公共路径接口只接受已知派生名字，不创建目录，保证只读调用无副作用。"""
    if name not in ("work_dir", "config_dir", "deliver_dir", "cards_dir", "ledger_file", "perf_file",
                    "availability_file", "board_log_file", "runtime_dir", "control_dir", "assets_dir", "projects_dir", "records_dir",
                    "backup_dir", "archive_dir", "framework_dir", "development_dir"):
        raise ValueError("未知路径名称：" + name)
    return load()[name]


def ensure_layout():
    """启动工人时创建数据目录；账本和表现文件留到有记录时再写。"""
    cfg = load()
    # 根下数据目录不能用符号链接挪出根；检测失败不创建任何布局。
    for name in ("deliver_dir", "cards_dir", "runtime_dir", "control_dir"):
        path = Path(cfg[name])
        if path != layout_path(path):
            raise ValueError("数据目录不能含符号链接：" + name)
    for name in ("work_dir", "deliver_dir", "cards_dir"):
        Path(cfg[name]).mkdir(parents=True, exist_ok=True)
    Path(cfg["perf_file"]).parent.mkdir(parents=True, exist_ok=True)
    return cfg


def _write(cfg, exclusive=False):
    """同目录临时文件落盘后原子发布；初始化不覆盖并发创建的配置。"""
    # 保存公共读取结果时剔除派生路径，避免把旧字段重新写进配置。
    if not isinstance(cfg, dict):
        raise ValueError("配置必须为 JSON 对象")
    cfg = {k: v for k, v in cfg.items() if k not in (
        "work_dir", "config_dir", "deliver_dir", "cards_dir", "ledger_file", "perf_file",
        "availability_file", "board_log_file", "runtime_dir", "control_dir", "assets_dir", "projects_dir", "records_dir",
        "backup_dir", "archive_dir", "framework_dir", "development_dir")}
    _normalize(cfg, warn_legacy=False)
    data = (json.dumps(cfg, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    path = config_file(for_write=True)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=".config-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            # Windows 按所在目录继承 NTFS ACL，不能把只读位当成 POSIX 权限。
            if os.name != "nt":
                os.fchmod(stream.fileno(), 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if exclusive:
            publish_new(temporary, path)
        else:
            os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def save(cfg):
    """整份保存传入配置，POSIX 使用 0600；校验失败不影响旧文件。"""
    _write(cfg)


def init_default(overrides):
    """仅首次生成默认配置；已有文件保持原字节，返回公共读取结果。"""
    path = config_file(for_write=True)
    if path.exists():
        return load()
    # 先合并默认字段，再保存未展开的用户路径，便于配置随 HOME 移动。
    _normalize(overrides, warn_legacy=False)
    value = copy.deepcopy(DEFAULTS)
    value.update(copy.deepcopy(overrides))
    value["codex"] = dict(DEFAULTS["codex"], **value["codex"])
    value["providers"] = {name: dict(DEFAULTS["providers"].get(name, {}), **entry)
                          for name, entry in value["providers"].items()}
    try:
        _write(value, exclusive=True)
    except FileExistsError:
        pass
    return load()

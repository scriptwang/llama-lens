"""配置加载：config.yaml（旧名 hosts.yaml 兼容）+ .env。

- 凭证：SSH 支持密钥认证（key_path）与密码认证（password / ${ENV} 引用）两种方式。
- 阈值：全局默认 + 每主机覆盖，加载时合并为每主机一份完整阈值表。
- 兼容 Python 3.9（不使用 3.10+ 语法）。
"""
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Optional, List, Dict, Any

import yaml

from .engine.spec import DEFAULT_ENGINE_TYPE, default_port, get_spec, is_auto, type_choices

log = logging.getLogger("llmlens.config")

# ---------------------------------------------------------------------------
# .env 加载（不引入外部依赖，简单 KEY=VALUE 解析）
# ---------------------------------------------------------------------------

def load_dotenv(path: str) -> None:
    """把 .env 中的 KEY=VALUE 载入 os.environ（已存在的环境变量不覆盖）。"""
    if not path or not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v


_ENV_RE = re.compile(r"\$\{(\w+)\}")


def resolve_env(value: Any) -> Any:
    """解析字符串中的 ${VAR} 环境变量引用。"""
    if isinstance(value, str):
        return _ENV_RE.sub(lambda m: os.environ.get(m.group(1), m.group(0)), value)
    return value


# ---------------------------------------------------------------------------
# 阈值
# ---------------------------------------------------------------------------

# 默认阈值表（与需求文档 §8 一致）。
# 注意：mtp 为“低于阈值告警”（inverted），其余为“高于阈值告警”。
DEFAULT_THRESHOLDS: Dict[str, Dict[str, float]] = {
    "gpu_util": {"warn": 80, "danger": 90},
    "gpu_mem": {"warn": 85, "danger": 95},
    "gpu_temp": {"warn": 75, "danger": 85},
    "gpu_power": {"warn": 85, "danger": 95},
    "cpu": {"warn": 80, "danger": 90},
    "mem": {"warn": 85, "danger": 95},
    "disk": {"warn": 80, "danger": 90},
    "ctx": {"warn": 80, "danger": 90},
    "mtp": {"warn": 80, "danger": 65},
    "queue": {"warn": 8, "danger": 16},
}

# 低于阈值才告警的指标（其余为高于阈值告警）
INVERTED_METRICS = {"mtp"}


def merge_thresholds(global_t: Optional[dict], host_t: Optional[dict]) -> Dict[str, Dict[str, float]]:
    """全局默认 → 全局覆盖 → 主机覆盖，逐字段合并。"""
    merged = {k: dict(v) for k, v in DEFAULT_THRESHOLDS.items()}
    for src in (global_t or {}, host_t or {}):
        for k, v in src.items():
            if k in merged and isinstance(v, dict):
                merged[k].update({kk: float(vv) for kk, vv in v.items() if kk in merged[k]})
    return merged


# ---------------------------------------------------------------------------
# 配置数据结构
# ---------------------------------------------------------------------------

@dataclass
class LlamaCfg:
    host: str
    port: int = 8080
    interval: float = 1.0        # /health + /slots 轮询间隔（秒）
    slow_interval: float = 30.0  # /props + /v1/models 轮询间隔（秒）
    timeout: float = 3.0         # 单次请求超时


@dataclass
class EngineCfg:
    """统一引擎配置（Engine 适配层入口）。

    type: llama_cpp | sglang；host 缺省回退 llama.host。
    llama_cpp 时 LlamaPoller 仍读 cfg.llama（保持旧行为），此处字段仅用于
    sglang 等引擎的 HTTP 地址与认证。
    """
    type: str = "llama_cpp"
    host: str = ""
    port: int = 0
    interval: float = 1.0        # 主采集周期（llama: /health+/slots；sglang: /v1/loads）
    slow_interval: float = 30.0  # 慢轮询（llama: /props+/v1/models；sglang: server/model 信息）
    timeout: float = 3.0         # 单次请求超时
    api_key: Optional[str] = None


@dataclass
class SshCfg:
    host: str
    port: int = 22
    user: str = "root"
    password: Optional[str] = None
    key_path: Optional[str] = None
    key_data: Optional[str] = None        # 私钥内容（界面添加的主机，加密存库后解密注入）
    key_passphrase: Optional[str] = None  # 私钥口令（可选）
    interval: float = 2.0        # 批量采集间隔（秒）
    keepalive: int = 15          # SSH keepalive（秒）
    timeout: float = 15.0        # 单条命令超时


@dataclass
class LogCfg:
    source: str = "journal"      # journal（systemd unit）| file（日志文件）
    unit: str = ""               # systemd unit 名（source=journal）；留空=按引擎端口反查
    path: Optional[str] = None   # 日志文件路径（source=file）
    follow: bool = True
    catchup_sec: int = 30


@dataclass
class HostConfig:
    id: str
    name: str
    llama: LlamaCfg
    ssh: SshCfg
    engine: EngineCfg = field(default_factory=EngineCfg)
    process_name: str = ""       # 留空=不写死，按引擎端口在 OS 侧反查（见 pollers/ssh_host.py）
    process_cmdline: str = ""    # cmdline 固定串进程识别（comm 名对不上的引擎，如 sglang）
    log: LogCfg = field(default_factory=LogCfg)
    disk_mounts: List[str] = field(default_factory=lambda: ["/"])
    systemd_unit: str = ""       # 留空=由 /proc/<pid>/cgroup 反查该进程真正归属的 unit
    thresholds: Dict[str, Dict[str, float]] = field(default_factory=dict)
    # 告警推送（webhook）
    notify_enabled: bool = False
    notify_type: str = "wecom"
    notify_url: str = ""


@dataclass
class GlobalConfig:
    push_interval: float = 1.0
    engine_points: int = 3600      # 引擎指标环形缓冲点数 @1s（1h）
    host_points: int = 1800      # host 指标环形缓冲点数 @2s（1h）
    thresholds: Dict[str, Dict[str, float]] = field(default_factory=dict)
    # 历史持久化（SQLite 两级存储，详见 docs/05）
    history_enabled: bool = True
    history_db_path: str = "data/history.db"   # 相对 base_dir
    history_raw_days: int = 7
    history_agg_days: int = 90
    history_events_days: int = 30
    history_flush_interval: float = 5.0
    # 电价（元/kWh，0 = 不显示费用）
    electricity_price: float = 0.0


@dataclass
class GatewayConfig:
    """统一网关配置（详见 docs/07）。"""
    enabled: bool = True
    default_host: str = ""
    affinity: bool = True
    same_model_lb: bool = False
    cross_model_fallback: bool = False
    fallback_rules: list = field(default_factory=list)
    model_prices: Dict[str, float] = field(default_factory=dict)
    audit_retention_days: int = 30
    trace_retention_days: int = 7
    db_path: str = "data/gateway.db"


@dataclass
class AppConfig:
    global_cfg: GlobalConfig
    hosts: List[HostConfig]
    port: int = 8000
    gateway: GatewayConfig = field(default_factory=GatewayConfig)


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------

def engine_http_base(cfg) -> str:
    """引擎 HTTP 基址（不含 /v1）：**与采集器同源**，代理/测试/压测才有资格说"引擎在线"。

    - sglang / vllm / ninfer：适配器照 `engine.host/port` 轮询（`engine.port` 是显式配置，
      未填时取引擎规格默认端口，如 sglang 30000）。
    - llama_cpp：采集走 `LlamaPoller`，它读 `llama.host/port`（历史行为，见 spec.use_llama_port），
      所以端口以 `llama.port` 为准。

    老代码在网关/测试里一律拼 `llama.host/port`，遇到 engine_port ≠ llama_port 的主机
    （sglang 30000 vs llama 8080）就变成「监控显示在线、网关打过去 502」。
    """
    ecfg = getattr(cfg, "engine", None)
    lhost, lport = cfg.llama.host, cfg.llama.port
    if ecfg is None:
        return "http://%s:%d" % (lhost, lport)
    host = (getattr(ecfg, "host", "") or "").strip() or lhost
    if (getattr(ecfg, "type", "") or "").lower() == "llama_cpp":
        port = int(lport or getattr(ecfg, "port", 0) or 0)
    else:
        port = int(getattr(ecfg, "port", 0) or lport or 0)
    return "http://%s:%d" % (host, port)


def _build_llama(d: dict) -> LlamaCfg:
    d = d or {}
    return LlamaCfg(
        host=d.get("host", ""),
        port=int(d.get("port", 8080)),
        interval=float(d.get("interval", 1.0)),
        slow_interval=float(d.get("slow_interval", 30.0)),
        timeout=float(d.get("timeout", 3.0)),
    )


def _build_engine(d: dict, llama_d: Optional[dict]) -> EngineCfg:
    d = d or {}
    llama_d = llama_d or {}
    etype = str(d.get("type", "")).strip().lower() or DEFAULT_ENGINE_TYPE
    if is_auto(etype):
        # auto 不是 SPECS 里的一条规格，而是「去这个端口上探测」的指令：
        # 端口只能取显式配置或 llama.port，兜到 8080（Strata/NInfer/llama-server 的默认端口）。
        fallback_port = int(llama_d.get("port") or 8080)
    else:
        try:
            get_spec(etype)            # 引擎白名单与默认值单一真相：engine/spec.py
        except ValueError:
            raise ValueError("engine.type 不支持: %s（支持: %s）" % (etype, ", ".join(type_choices())))
        fallback_port = default_port(etype)
    host = d.get("host") or llama_d.get("host", "")
    return EngineCfg(
        type=etype,
        host=host,
        port=int(d.get("port") or fallback_port),
        interval=float(d.get("interval", 1.0)),
        slow_interval=float(d.get("slow_interval", 30.0)),
        timeout=float(d.get("timeout", 3.0)),
        api_key=resolve_env(d.get("api_key")) or None,
    )


def _build_ssh(d: dict) -> SshCfg:
    d = d or {}
    password = resolve_env(d.get("password"))
    if password and _ENV_RE.search(password):
        log.warning("SSH 密码含未解析的环境变量引用 %s（检查 .env 是否已填写）", password)
    return SshCfg(
        host=d.get("host", ""),
        port=int(d.get("port", 22)),
        user=d.get("user", "root"),
        password=password,
        key_path=resolve_env(d.get("key_path")),
        interval=float(d.get("interval", 2.0)),
        keepalive=int(d.get("keepalive", 15)),
        timeout=float(d.get("timeout", 15.0)),
    )


def _build_log(d: dict) -> LogCfg:
    d = d or {}
    source = str(d.get("source", "journal")).lower()
    if source not in ("journal", "file"):
        raise ValueError("log.source 仅支持 journal | file，当前: %s" % source)
    return LogCfg(
        source=source,
        unit=d.get("unit") or "",
        path=resolve_env(d.get("path")),
        follow=bool(d.get("follow", True)),
        catchup_sec=int(d.get("catchup_sec", 30)),
    )


def _build_host(d: dict, global_t: dict) -> HostConfig:
    d = d or {}
    host_id = d.get("id")
    if not host_id:
        raise ValueError("hosts 条目缺少 id 字段")
    proc = d.get("process")
    if isinstance(proc, dict):
        process_name = proc.get("name") or ""
    else:
        process_name = d.get("process_name") or ""
    engine = _build_engine(d.get("engine"), d.get("llama"))
    # 进程身份（进程名 / cmdline / systemd unit / journal unit）在 yaml 里留空即为「不写死」，
    # 由采集器按引擎端口在 OS 侧反查。这里不按规格表兜底：规格给的名字是猜的，
    # 而且 engine.type=auto 时 get_spec 本来就取不到规格（auto 是指令，不是规格）。
    process_cmdline = d.get("process_cmdline", "") or ""
    process_cmdline = re.sub(r"[^\w .:/+-]", "", process_cmdline).strip()
    return HostConfig(
        id=str(host_id),
        name=d.get("name", host_id),
        llama=_build_llama(d.get("llama")),
        ssh=_build_ssh(d.get("ssh")),
        engine=engine,
        process_name=process_name,
        process_cmdline=process_cmdline,
        log=_build_log(d.get("log")),
        disk_mounts=[str(x) for x in (d.get("disk_mounts") or ["/"])],
        systemd_unit=d.get("systemd_unit") or "",
        thresholds=merge_thresholds(global_t, d.get("thresholds") or {}),
    )


def _config_file_path(base_dir: str) -> Optional[str]:
    """config.yaml 优先，回退旧名 hosts.yaml；都不存在返回 None。"""
    for name in ("config.yaml", "hosts.yaml"):
        path = os.path.join(base_dir, "config", name)
        if os.path.exists(path):
            return path
    return None


def _read_server_section(base_dir: str) -> dict:
    path = _config_file_path(base_dir)
    if not path:
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
        sec = raw.get("server")
        return sec if isinstance(sec, dict) else {}
    except Exception:
        return {}


def resolve_port(base_dir: Optional[str] = None) -> int:
    """面板端口：环境变量 PORT > config.yaml server.port > 8000。"""
    env = os.environ.get("PORT")
    if env:
        return int(env)
    base_dir = base_dir or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    port = _read_server_section(base_dir).get("port")
    return int(port) if port else 8000


def load_config(base_dir: str, env_file: Optional[str] = None,
                hosts_file: Optional[str] = None) -> AppConfig:
    """加载完整应用配置。base_dir 为项目根目录。

    配置文件优先 config/config.yaml；不存在时回退旧名 config/hosts.yaml（兼容老部署）。
    """
    env_file = env_file or os.path.join(base_dir, ".env")
    if hosts_file is None:
        hosts_file = _config_file_path(base_dir)
    load_dotenv(env_file)

    if hosts_file is None:
        raw = {}  # 无配置文件：全部用默认值
    else:
        with open(hosts_file, "r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}

    g_raw = raw.get("global") or {}
    h_raw = g_raw.get("history") or {}
    global_cfg = GlobalConfig(
        push_interval=float(g_raw.get("push_interval", 1.0)),
        engine_points=int(h_raw.get("engine_points",
                          h_raw.get("llama_points", 3600))),  # 旧键 llama_points 兼容
        host_points=int(h_raw.get("host_points", 1800)),
        thresholds=g_raw.get("thresholds") or {},
        history_enabled=bool(h_raw.get("enabled", True)),
        history_db_path=str(h_raw.get("db_path", "data/history.db")),
        history_raw_days=int(h_raw.get("raw_retention_days", 7)),
        history_agg_days=int(h_raw.get("agg_retention_days", 90)),
        history_events_days=int(h_raw.get("events_retention_days", 30)),
        history_flush_interval=float(h_raw.get("flush_interval", 5.0)),
        electricity_price=float(g_raw.get("electricity_price", 0.0)),
    )

    hosts = [_build_host(h, global_cfg.thresholds) for h in (raw.get("hosts") or [])]

    seen = set()
    for h in hosts:
        if h.id in seen:
            raise ValueError("重复的 host id: %s" % h.id)
        seen.add(h.id)
        if not (h.ssh.key_path or h.ssh.password or h.ssh.key_data):
            raise ValueError("host %s 未配置 SSH 凭证（key_path / key_data 或 password）" % h.id)
        if h.ssh.key_path:
            h.ssh.key_path = os.path.expanduser(h.ssh.key_path)

    port = resolve_port(base_dir)

    gw_raw = raw.get("gateway") or {}
    gw_strategy = gw_raw.get("strategy") or {}
    gateway_cfg = GatewayConfig(
        enabled=bool(gw_raw.get("enabled", True)),
        default_host=str(gw_raw.get("default_host", "")),
        affinity=bool(gw_strategy.get("affinity", True)),
        same_model_lb=bool(gw_strategy.get("same_model_lb", False)),
        cross_model_fallback=bool(gw_strategy.get("cross_model_fallback", False)),
        fallback_rules=gw_raw.get("fallback_rules") or [],
        model_prices=gw_raw.get("model_prices") or {},
        audit_retention_days=int(gw_raw.get("audit_retention_days", 30)),
        trace_retention_days=int(gw_raw.get("trace_retention_days", 7)),
        db_path=str(gw_raw.get("db_path", "data/gateway.db")),
    )
    return AppConfig(global_cfg=global_cfg, hosts=hosts, port=port, gateway=gateway_cfg)


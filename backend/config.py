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

from .engine.spec import AUTO_TYPE, default_port, get_spec, is_auto, type_choices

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
# danger 的准绳只有一条：服务已经坏了或即将坏，需要人现在动手。「忙」不是「坏」——
# 利用率/功率/接受率这类负荷指标只留 warn，红只留给温度红线、显存 OOM 边缘、
# 磁盘写满、引擎离线（2026-11-17 用户实报「危险项明显不合理」后重定口径）。
# 缺 danger 键 = 该指标无危险级（evaluate_alerts 对 None 自然跳过）。
DEFAULT_THRESHOLDS: Dict[str, Dict[str, float]] = {
    # 推理服务器满负荷是上班常态：90/95 的 danger 等于把开机报危险
    "gpu_util": {"warn": 80},
    # 真危险是 OOM 边缘；预分配池 9x% 是稳态（93% 曾天天 danger）
    "gpu_mem": {"warn": 85, "danger": 98},
    # 温度是物理红线，danger 保留
    "gpu_temp": {"warn": 75, "danger": 85},
    # 功率高但温度正常 = 没事；事故信号由温度承担
    "gpu_power": {"warn": 85},
    "cpu": {"warn": 80, "danger": 90},
    "mem": {"warn": 85, "danger": 95},
    # 大盘 90% 还能活很久；95+ 逼近写满（增速预测在体检，不在此键）
    "disk": {"warn": 80, "danger": 95},
    # 会话语义高水位=接近塞满不是事故；真事故（拒绝请求）走 kv.exhausted_delta
    "ctx": {"warn": 80},
    # 接受率是效率指标：低也照常出 token，与「坏没坏」无关
    "mtp": {"warn": 80},
    # 16 个排队可能只是批量任务在灌；堆到 32 才算堵
    "queue": {"warn": 8, "danger": 32},
}

# 低于阈值才告警的指标（其余为高于阈值告警）
INVERTED_METRICS = {"mtp"}


def merge_thresholds(global_t: Optional[dict], host_t: Optional[dict]) -> Dict[str, Dict[str, float]]:
    """全局默认 → 全局覆盖 → 主机覆盖，逐字段合并。"""
    merged = {k: dict(v) for k, v in DEFAULT_THRESHOLDS.items()}
    for src in (global_t or {}, host_t or {}):
        for k, v in src.items():
            if k in merged and isinstance(v, dict):
                # 字段名合法（在 DEFAULT_THRESHOLDS 任一层出现过 warn/danger）即可写入。
                # 不能只认「默认表当前有的键」：默认无 danger 的负荷指标（gpu_util 等，
                # 2026-11-17 口径）用户显式覆盖 danger 必须生效——此前只认默认键，
                # 用户写了等于没写（test_merge_thresholds_layered 实锤）。
                legal = set()
                for d in (DEFAULT_THRESHOLDS.get(k, {}), merged.get(k, {})):
                    legal |= set(d.keys())
                legal |= {"warn", "danger"}
                merged[k].update({kk: float(vv) for kk, vv in v.items() if kk in legal})
    return merged


# ---------------------------------------------------------------------------
# 配置数据结构
# ---------------------------------------------------------------------------

@dataclass
class LlamaCfg:
    """llama.cpp HTTP 轮询器（LlamaPoller）的采集节奏。

    只有节奏：地址不在这里。引擎地址是 engine.host/port，主机地址是 ssh.host。
    （旧版这里还带 host/port，等于同一台机器存两套地址端口，2026-11-10 删除；
    yaml 里若还写 llama.host / llama.port 会在加载时警告，改写到 engine: 下即可。）
    """
    interval: float = 1.0        # /health + /slots 轮询间隔（秒）
    slow_interval: float = 30.0  # /props + /v1/models 轮询间隔（秒）
    timeout: float = 3.0         # 单次请求超时


@dataclass
class EngineCfg:
    """统一引擎配置（Engine 适配层入口）。

    type: auto | llama_cpp | sglang | …（见 engine/spec.py）。
    host/port 是**所有**引擎（含 llama.cpp）唯一的 HTTP 地址：host 空 = 引擎就在 ssh.host
    那台机器上，port 0 = 用该引擎规格的默认端口。采集器、网关、【检测】、压测全部通过
    engine_http_base() 取同一个地址，不存在第二套。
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
    # 保留策略：0 = 永久保留（全量报文 + 换库归档模式下，数据只增不删）
    audit_retention_days: int = 0
    trace_retention_days: int = 0
    db_path: str = "data/gateway.db"
    # 换库归档（P1）：在线库达阈值整库换出为归档文件，在线库恒定小，不 VACUUM 不影响在线
    archive_dir: str = "data/archive"
    archive_threshold_mb: int = 256
    # 审计旁路内存预算（字节）：超限丢最老审计条目，锁死内存上界，绝不阻塞透传
    queue_budget_bytes: int = 64 * 1024 * 1024


@dataclass
class PowerConfig:
    """功耗模块（详见 docs/02 §14）。"""
    # 空闲窗口判定/夜间报告的时区（IANA 名，如 Asia/Shanghai）。
    # 空=跟随进程所在环境（旧行为）——prod 曾因容器 TZ=UTC 把 00:00-09:00
    # 判成北京白天，白天误杀（2026-11-28），部署必须显式写。
    timezone: str = ""


@dataclass
class AppConfig:
    global_cfg: GlobalConfig
    hosts: List[HostConfig]
    port: int = 8000
    gateway: GatewayConfig = field(default_factory=GatewayConfig)
    power: PowerConfig = field(default_factory=PowerConfig)


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------

def engine_http_base(cfg) -> str:
    """引擎 HTTP 基址（不含 /v1）：**与采集器同源**，代理/测试/压测才有资格说"引擎在线"。

    一条规则：
      地址 = engine.host；为空表示引擎就在 ssh.host 那台机器上。
      端口 = engine.port；为 0 表示用该引擎规格的默认端口（auto 用占位规格的默认端口）。

    历史上这里有两套地址端口（`llama.host/port` 与 `engine.host/port`），谁优先还要按引擎类型
    分支；两边不一致时就是「监控显示在线、网关打过去 502」。2026-11-10 起只剩这一条，
    采集器（含 llama.cpp 的 LlamaPoller）、网关、【检测】、压测全部走它。
    """
    ecfg = getattr(cfg, "engine", None)
    host = ""
    port = 0
    etype = AUTO_TYPE
    if ecfg is not None:
        host = (getattr(ecfg, "host", "") or "").strip()
        port = int(getattr(ecfg, "port", 0) or 0)
        etype = (getattr(ecfg, "type", "") or "").strip() or AUTO_TYPE
    if not host:
        ssh = getattr(cfg, "ssh", None)
        host = (getattr(ssh, "host", "") or "").strip() if ssh is not None else ""
    if not host:
        raise ValueError("无法确定引擎地址：engine.host 与 ssh.host 都为空")
    if ":" in host and not host.startswith("["):
        host = "[%s]" % host          # IPv6 字面量必须加方括号，否则 httpx 拼出的 URL 无效
    return "http://%s:%d" % (host, default_port(etype, port))


def _build_llama(d: dict) -> LlamaCfg:
    d = d or {}
    if d.get("host") or d.get("port"):
        log.warning("配置里 llama.host/llama.port 已废弃：引擎地址端口只认 engine.host/engine_port 一套。"
                    "本次仍按旧语义把它们当 engine 的缺省值（免得静默改地址），请移到 engine: 段下")
    return LlamaCfg(
        interval=float(d.get("interval", 1.0)),
        slow_interval=float(d.get("slow_interval", 30.0)),
        timeout=float(d.get("timeout", 3.0)),
    )


def _build_engine(d: dict, llama_d: Optional[dict]) -> EngineCfg:
    d = d or {}
    llama_d = llama_d or {}
    etype = str(d.get("type", "")).strip().lower() or AUTO_TYPE
    # 端口优先级：显式 engine.port > 旧配置里的 llama.port（已废弃，见 _build_llama 的警告）
    # > 该引擎规格的默认端口。auto 走占位规格的默认端口（auto 是指令，不是规格）。
    # 规则只有一条，且与 ctl.routers.hosts.resolve_engine_port、engine_http_base 共用
    # spec.default_port：两边各写一遍就会出现「面板说在线、网关打过去 502」。
    legacy_port = int(llama_d.get("port") or 0)
    if not is_auto(etype):
        try:
            get_spec(etype)            # 引擎白名单与默认值单一真相：engine/spec.py
        except ValueError:
            raise ValueError("engine.type 不支持: %s（支持: %s）" % (etype, ", ".join(type_choices())))
    fallback_port = default_port(etype, legacy_port)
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
        audit_retention_days=int(gw_raw.get("audit_retention_days", 0)),
        trace_retention_days=int(gw_raw.get("trace_retention_days", 0)),
        db_path=str(gw_raw.get("db_path", "data/gateway.db")),
        archive_dir=str(gw_raw.get("archive_dir", "data/archive")),
        archive_threshold_mb=int(gw_raw.get("archive_threshold_mb", 256)),
        queue_budget_bytes=int(gw_raw.get("queue_budget_bytes", 64 * 1024 * 1024)),
    )
    return AppConfig(global_cfg=global_cfg, hosts=hosts, port=port, gateway=gateway_cfg,
                     power=PowerConfig(timezone=str(((raw.get("power") or {}).get("timezone")) or "")))


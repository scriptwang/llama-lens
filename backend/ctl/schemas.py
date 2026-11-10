from typing import List, Optional

from pydantic import BaseModel

from ..engine.spec import AUTO_TYPE, DEFAULT_ENGINE_TYPE


class LoginReq(BaseModel):
    username: str
    password: str = ""


class HostConnectReq(BaseModel):
    alias: str = ""
    host: str
    port: int = 22
    username: str
    auth_type: str = "password"
    password: Optional[str] = None
    key_data: Optional[str] = None
    key_passphrase: Optional[str] = None
    browse_paths: Optional[str] = None
    # 监控配置（可选，缺省用默认值）
    mid: Optional[str] = None
    monitor_enabled: bool = True
    llama_host: Optional[str] = None
    llama_port: int = 8080
    llama_interval: float = 1.0
    llama_slow_interval: float = 30.0
    llama_timeout: float = 3.0
    ssh_interval: float = 2.0
    ssh_keepalive: int = 15
    ssh_timeout: float = 15.0
    key_path: Optional[str] = None
    # 这三个留空时按 engine/spec.py 的规格兜底（见 routers/hosts.py:spec_monitor_defaults）。
    # 写死 llama-server 字面量会让非 llama.cpp 主机的日志/进程单元指向错误的服务。
    process_name: Optional[str] = None
    systemd_unit: Optional[str] = None
    log_source: str = "journal"
    log_unit: Optional[str] = None
    log_path: Optional[str] = None
    log_follow: bool = True
    log_catchup_sec: int = 30
    disk_mounts: Optional[list] = None
    thresholds: Optional[dict] = None
    # 推理引擎配置：新主机默认 auto（按端口探测，见 engine/detect.py）。
    # 具体类型只在「探测认不出来、要人工覆盖」时才填。
    engine_type: str = AUTO_TYPE
    engine_host: Optional[str] = None
    engine_port: Optional[int] = None
    engine_interval: float = 1.0
    engine_slow_interval: float = 30.0
    engine_timeout: float = 3.0
    engine_api_key: Optional[str] = None
    process_cmdline: Optional[str] = None
    # 告警推送
    notify_enabled: bool = False
    notify_type: str = "wecom"
    notify_url: str = ""


class HostUpdateReq(BaseModel):
    alias: Optional[str] = None
    browse_paths: Optional[str] = None
    # 连接信息（None = 不修改；password/key_data 传空 = 不修改凭证）
    host: Optional[str] = None
    port: Optional[int] = None
    username: Optional[str] = None
    auth_type: Optional[str] = None
    password: Optional[str] = None
    key_data: Optional[str] = None
    key_passphrase: Optional[str] = None
    # 监控配置（None = 不修改）
    monitor_enabled: Optional[bool] = None
    llama_host: Optional[str] = None
    llama_port: Optional[int] = None
    llama_interval: Optional[float] = None
    llama_slow_interval: Optional[float] = None
    llama_timeout: Optional[float] = None
    ssh_interval: Optional[float] = None
    ssh_keepalive: Optional[int] = None
    ssh_timeout: Optional[float] = None
    key_path: Optional[str] = None
    process_name: Optional[str] = None
    systemd_unit: Optional[str] = None
    log_source: Optional[str] = None
    log_unit: Optional[str] = None
    log_path: Optional[str] = None
    log_follow: Optional[bool] = None
    log_catchup_sec: Optional[int] = None
    # 告警推送（None = 不修改）
    # 推理引擎配置（None = 不修改）
    engine_type: Optional[str] = None
    engine_host: Optional[str] = None
    engine_port: Optional[int] = None
    engine_interval: Optional[float] = None
    engine_slow_interval: Optional[float] = None
    engine_timeout: Optional[float] = None
    engine_api_key: Optional[str] = None
    process_cmdline: Optional[str] = None
    notify_enabled: Optional[bool] = None
    notify_type: Optional[str] = None
    notify_url: Optional[str] = None
    disk_mounts: Optional[list] = None
    thresholds: Optional[dict] = None


class DetectReq(BaseModel):
    """主机表单【检测】：按 (地址, 端口) 探测推理引擎类型（见 engine/detect.py）。
    api_key 不传 = 沿用该主机已保存的 key（只读，不回显）。"""
    engine_host: str = ""
    engine_port: int = 0          # 0 = 用该引擎默认端口（与表单/采集器同一语义）
    engine_type: str = AUTO_TYPE  # 只为解析默认端口；探测结论不受它影响
    engine_api_key: Optional[str] = None
    host_id: Optional[int] = None


class ParseReq(BaseModel):
    content: str


class BuildReq(BaseModel):
    content: str
    args: list
    style: str = "auto"  # auto | multiline | single


class ConfigSaveReq(BaseModel):
    mode: str
    content: Optional[str] = None
    args: Optional[list] = None
    restart: bool = True
    style: str = "auto"  # auto | multiline | single（visual 模式生效）


class ScanRulesReq(BaseModel):
    name_keywords: List[str]
    binary_names: List[str]
    content_markers: List[str]


class ServiceCreateReq(BaseModel):
    name: str
    content: str


class ServiceDuplicateReq(BaseModel):
    new_name: str
    content: Optional[str] = None  # 可选：直接指定新文件内容（前端可编辑）；缺省读取原文件


class ServiceRenameReq(BaseModel):
    new_name: str

class SwitchModelReq(BaseModel):
    model_path: str
    mmproj_path: str = ""

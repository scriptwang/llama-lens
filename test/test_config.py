import dataclasses

import pytest

from backend.config import (DEFAULT_THRESHOLDS, EngineCfg, LlamaCfg, SshCfg, engine_http_base,
                           load_config, merge_thresholds, resolve_env)


def test_engine_http_base_single_source():
    """引擎 URL 只有一个来源：engine.host/port；host 空落 ssh.host，port 0 落规格默认。

    这里旧版断言的是「llama_cpp 以 llama.port 为准」——那正是同一台机器存在两套地址端口的
    体现（采集器一套、网关一套，谁优先还得按引擎类型分支）。2026-11-10 起 llama_cpp 的
    采集器也走 engine_http_base，两边不可能再指向不同端口，断言随之收紧。
    """
    class SshHostWins:              # engine.host 空 = 引擎就在 SSH 那台机器上
        ssh = SshCfg(host="10.0.0.28")
        engine = EngineCfg(type="sglang", host="", port=30000)
    assert engine_http_base(SshHostWins()) == "http://10.0.0.28:30000"

    class EngineHostWins:           # 引擎在别的地址上才填 engine.host
        ssh = SshCfg(host="10.0.0.28")
        engine = EngineCfg(type="ninfer", host="tvai.lan", port=8080)
    assert engine_http_base(EngineHostWins()) == "http://tvai.lan:8080"

    class LlamaDefault:             # port 0 = 该引擎规格的默认端口（llama_cpp 是 8080）
        ssh = SshCfg(host="2080ai.lan")
        engine = EngineCfg(type="llama_cpp", host="", port=0)
    assert engine_http_base(LlamaDefault()) == "http://2080ai.lan:8080"

    class AutoPlaceholder:          # auto：探测前按占位规格（默认引擎）给端口
        ssh = SshCfg(host="tvai.lan")
        engine = EngineCfg(type="auto", host="", port=0)
    assert engine_http_base(AutoPlaceholder()) == "http://tvai.lan:8080"

    class ExplicitWins:             # 显式端口优先于规格默认
        ssh = SshCfg(host="h")
        engine = EngineCfg(type="llama_cpp", host="h", port=9090)
    assert engine_http_base(ExplicitWins()) == "http://h:9090"

    class V6:                       # IPv6 字面量必须加方括号，否则拼出来的 URL 无效
        ssh = SshCfg(host="fe80::1")
        engine = EngineCfg(type="sglang", host="", port=30000)
    assert engine_http_base(V6()) == "http://[fe80::1]:30000"

    class NoAddress:                # 两个地址都为空：不能静默拼个 127.0.0.1 骗自己
        ssh = SshCfg(host="")
        engine = EngineCfg(type="sglang", host="", port=30000)
    with pytest.raises(ValueError):
        engine_http_base(NoAddress())


def test_llama_cfg_carries_no_address():
    """LlamaCfg 只该有采集节奏。再加回 host/port，就等于把两套端口维度重新种回来。"""
    names = {f.name for f in dataclasses.fields(LlamaCfg)}
    assert names == {"interval", "slow_interval", "timeout"}


@pytest.mark.parametrize("etype,port,want", [
    ("llama_cpp", 0, 8080), ("llama_cpp", 9090, 9090),
    ("sglang", 0, 30000), ("sglang", 30001, 30001),
    ("vllm", 0, 8000), ("ninfer", 0, 8080), ("strata", 0, 8080), ("basalt", 0, 8080),
    ("auto", 0, 8080), ("auto", 30000, 30000),     # auto 未探出前先按占位规格给端口
])
def test_collector_and_detector_use_the_same_port(etype, port, want):
    """采集器拼的 URL 端口必须就是【检测】/网关/压测用的那个端口。

    这条不变量就是删掉第二套端口的全部意义：以前 llama_cpp 的采集器读 llama.port、
    网关读 engine.port，同一台主机两个答案，表现是「监控在线、网关 502」。
    """
    from backend.ctl.routers.hosts import resolve_engine_port

    class Cfg:
        ssh = SshCfg(host="h.lan")
        engine = EngineCfg(type=etype, host="", port=port)

    base = engine_http_base(Cfg())
    assert base == "http://h.lan:%d" % want
    assert base.endswith(":%d" % resolve_engine_port(etype, port))


def test_merge_thresholds_layered():
    m = merge_thresholds({"cpu": {"warn": 70}}, {"cpu": {"danger": 95}, "gpu_util": {"warn": 50}})
    assert m["cpu"]["warn"] == 70      # 全局覆盖
    assert m["cpu"]["danger"] == 95    # 主机覆盖
    assert m["gpu_util"]["warn"] == 50
    # gpu_util 默认无 danger（2026-11-17 口径）；用户显式覆盖仍会出现 danger——
    # 「默认无危险级」与「被覆盖出危险级」是两回事，merge 只做字典合并
    assert "danger" not in m["gpu_util"]
    m2 = merge_thresholds(None, {"gpu_util": {"danger": 90}})
    assert m2["gpu_util"]["danger"] == 90
    assert m == {k: dict(v) for k, v in m.items()}  # 不共享默认表引用


def test_merge_thresholds_ignores_unknown_keys():
    m = merge_thresholds({"bogus": {"warn": 1}}, None)
    assert "bogus" not in m


def test_resolve_env(monkeypatch):
    monkeypatch.setenv("FOO", "bar")
    assert resolve_env("${FOO}/x") == "bar/x"
    assert resolve_env("${MISSING_XYZ}") == "${MISSING_XYZ}"  # 未解析原样保留
    assert resolve_env(123) == 123
    assert resolve_env(None) is None


def test_load_config_missing_credentials(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "config.yaml").write_text(
        "hosts:\n  - id: h1\n    llama: {host: 1.2.3.4}\n"
        "    ssh: {host: 1.2.3.4, user: root}\n", encoding="utf-8")
    try:
        load_config(str(tmp_path))
        assert False, "should raise"
    except ValueError as e:
        assert "凭证" in str(e)


def test_load_config_legacy_hosts_yaml_fallback(tmp_path):
    """config.yaml 不存在时回退旧名 hosts.yaml（兼容老部署）。"""
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "hosts.yaml").write_text(
        "global: {push_interval: 3.0}\n", encoding="utf-8")
    cfg = load_config(str(tmp_path))
    assert cfg.global_cfg.push_interval == 3.0


def test_load_config_prefers_config_yaml(tmp_path):
    """config.yaml 与 hosts.yaml 同时存在时优先 config.yaml。"""
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "config.yaml").write_text(
        "global: {push_interval: 2.0}\n", encoding="utf-8")
    (tmp_path / "config" / "hosts.yaml").write_text(
        "global: {push_interval: 9.0}\n", encoding="utf-8")
    cfg = load_config(str(tmp_path))
    assert cfg.global_cfg.push_interval == 2.0


def test_load_config_full(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "config.yaml").write_text(
        "global: {push_interval: 2.0}\n"
        "hosts:\n  - id: h1\n    name: H1\n"
        "    llama: {host: 1.2.3.4, port: 8080}\n"
        "    ssh: {host: 1.2.3.4, user: root, password: pw}\n"
        "    disk_mounts: [/, /share]\n", encoding="utf-8")
    cfg = load_config(str(tmp_path))
    assert cfg.global_cfg.push_interval == 2.0
    assert len(cfg.hosts) == 1
    h = cfg.hosts[0]
    assert h.id == "h1"
    assert h.ssh.password == "pw"
    assert h.disk_mounts == ["/", "/share"]
    assert h.systemd_unit == ""  # 缺省留空 = 按引擎端口在 OS 侧反查 unit（不再回退字面量）
    assert h.thresholds["cpu"]["warn"] == DEFAULT_THRESHOLDS["cpu"]["warn"]

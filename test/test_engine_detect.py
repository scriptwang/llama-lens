"""engine/detect.py：按端口识别推理引擎（engine_type=auto 的判据）。

fixture 全部取自实抓/官方文档面，键名照抄真实响应，不做美化：
- strata / basalt：/health 的 service 字段（2026-11-09 2080ai、2026-11-10 tvai 实抓）
- vllm / ninfer / sglang：/metrics 指标族前缀（文档面，本机无实例）
- llama.cpp：/props + /slots 形状
- 只有 /v1/models：判不出，必须返回 None（不许把未知当 llama.cpp）
- 进程自证（2026-11-12 tvai 实锤后新增）：ninfer-server 照抄 /props+/slots 形状，
  纯 HTTP 分不开；端口反查的 comm/--engine-bin/-m 模块名是唯一能分开的证据
"""
import asyncio

import pytest

from backend.engine.detect import Detection, detect_engine


class _ConnFailHttp:
    """传输层失败（连接被拒 / 超时）：EngineHttp 会把它报成 (False, None, None)。"""

    def __init__(self):
        self.calls = []

    async def get(self, path):
        self.calls.append(path)
        return (False, None, None)

    async def get_text(self, path):
        self.calls.append(path)
        return (False, None)

    async def close(self):
        pass


class FakeHttp:
    """EngineHttp 替身：json_map/text_map 里没列的端点一律 404。"""

    def __init__(self, json_map=None, text_map=None):
        self.json_map = json_map or {}
        self.text_map = text_map or {}
        self.calls = []

    async def get(self, path):
        self.calls.append(path)
        if path in self.json_map:
            status, data = self.json_map[path]
            return (status < 400, status, data)
        return (False, 404, None)

    async def get_text(self, path):
        self.calls.append(path)
        if path in self.text_map:
            return (True, self.text_map[path])
        return (False, None)

    async def close(self):
        pass


def run_detect(http, proc=None):
    return asyncio.run(detect_engine(http, proc))


# 2026-11-10 tvai.lan:8080 实抓（basalt 0.3.0，免鉴权）
BASALT_HEALTH = {"status": "ok", "service": "basalt", "version": "0.3.0"}
# 2026-11-09 2080ai.lan:8080 实抓（strata 0.1.58）
STRATA_HEALTH = {"status": "ok", "service": "strata", "version": "0.1.58"}
# Strata/Basalt 也照抄了 llama-server 的 /props+/slots —— 只有 /health 能把它们和真 llama 分开
STRATA_PROPS = {"total_slots": 1, "model_alias": "gsq-rco", "default_generation_settings": {"n_ctx": 262144}}
STRATA_SLOTS = [{"id": 0, "state": "idle", "n_ctx": 262144}]
# llama.cpp llama-server 实形
LLAMA_HEALTH = {"status": "ok"}
LLAMA_PROPS = {"total_slots": 4, "model_alias": "qwen3", "default_generation_settings": {"n_ctx": 32768}}
LLAMA_SLOTS = [{"id": 0, "state": "idle"}, {"id": 1, "state": "idle"}]


def test_basalt_self_reports_via_health():
    http = FakeHttp({"/health": (200, BASALT_HEALTH)})
    det = run_detect(http)
    assert isinstance(det, Detection) and det.type == "basalt"
    assert "service=basalt" in det.evidence
    # 自证命中就不该再去抓 /metrics（探测也要省）
    assert "/metrics" not in http.calls


def test_strata_self_reports_via_health():
    det = run_detect(FakeHttp({"/health": (200, STRATA_HEALTH)}))
    assert det.type == "strata"


def test_health_service_wins_over_llama_shaped_props():
    """核心回归：同端口今天 Strata 明天 ninfer 时，模仿 /props+/slots 的引擎不能被认成 llama.cpp。"""
    http = FakeHttp({
        "/health": (200, BASALT_HEALTH),
        "/props": (200, STRATA_PROPS),
        "/slots": (200, STRATA_SLOTS),
    })
    assert run_detect(http).type == "basalt"


def test_vllm_by_prometheus_prefix():
    text = "# HELP vllm:gpu_cache_usage_perc GPU KV-cache usage.\nvllm:gpu_cache_usage_perc 0.42\n"
    det = run_detect(FakeHttp({"/health": (200, {"status": "ok"})}, {"/metrics": text}))
    assert det.type == "vllm" and "vllm:" in det.evidence


def test_ninfer_by_prometheus_prefix():
    """tvai 曾经在这个端口上跑 ninfer；换掉之后前缀判据仍能给历史实例用。"""
    text = "ninfer_requests_total 12\nninfer_queue_depth 0\n"
    det = run_detect(FakeHttp({"/health": (200, {"status": "ok"})}, {"/metrics": text}))
    assert det.type == "ninfer"


def test_sglang_by_prometheus_prefix():
    text = "sglang:num_running_reqs 3\n"
    det = run_detect(FakeHttp({}, {"/metrics": text}))
    assert det.type == "sglang"


def test_sglang_by_dedicated_endpoint():
    """SGLang /metrics 被挡掉时，用独有端点定性。"""
    det = run_detect(FakeHttp({
        "/health": (404, None),
        "/get_server_info": (200, {"schedule_policy": "fcfs", "page_size": 1, "max_running_requests": 8}),
    }))
    assert det.type == "sglang" and "/get_server_info" in det.evidence


def test_llama_cpp_by_props_and_slots():
    det = run_detect(FakeHttp({
        "/health": (200, LLAMA_HEALTH),
        "/props": (200, LLAMA_PROPS),
        "/slots": (200, LLAMA_SLOTS),
        "/v1/models": (200, {"object": "list", "data": [{"id": "qwen3"}]}),
    }))
    assert det.type == "llama_cpp"


def test_openai_only_port_is_not_guessed():
    """只有 /v1/models（各家都有）→ 判不出。判不出就别装作是 llama.cpp。"""
    http = FakeHttp({
        "/health": (404, None),
        "/v1/models": (200, {"object": "list", "data": [{"id": "whatever"}]}),
    })
    assert run_detect(http) is None


def test_unknown_service_string_is_not_matched():
    """service 字段存在但不认识（别家 fork）→ 继续走后面的判据，最后 None。"""
    det = run_detect(FakeHttp({"/health": (200, {"status": "ok", "service": "mystery-host"})}))
    assert det is None


def test_dead_port_returns_none_with_trace():
    det = run_detect(FakeHttp())
    assert det is None


def test_unreachable_port_stops_after_first_probe():
    """/health 连不上（status=None）就是端口没人监听，别再拿五个端点各等一遍超时。"""
    probe = _ConnFailHttp()
    assert asyncio.run(detect_engine(probe)) is None
    assert probe.calls == ["/health"]            # 只问一次，不问第二遍


def test_props_alone_is_not_enough_for_llama():
    """只有 /props 没有 /slots 数组 → 不能认定 llama.cpp（形状相似不等于同一个引擎）。"""
    det = run_detect(FakeHttp({
        "/health": (200, LLAMA_HEALTH),
        "/props": (200, LLAMA_PROPS),
    }))
    assert det is None


def test_detection_trace_is_reported_for_debugging():
    """证据链要能给排障看：哪个端点 404、命中在哪一步，都得留下。"""
    det = run_detect(FakeHttp({"/health": (200, STRATA_HEALTH)}))
    assert any("/health" in step for step in det.trace)


# ------------------------------------------------------------------ 接口面（表单【检测】按钮）
def test_detect_api_returns_display_evidence_and_trace(monkeypatch):
    """接口必须把「认成了什么 + 凭什么」都回给前端，只显示结论排不了障。"""
    from backend.ctl.routers.hosts import detect_engine_route
    from backend.ctl.schemas import DetectReq

    async def fake(host, port, api_key=None, timeout=3.0):
        assert (host, port) == ("tvai.lan", 8080)
        return Detection("basalt", "/health 自报 service=basalt", ("/health→200(service=basalt)",))
    monkeypatch.setattr("backend.ctl.routers.hosts.detect_endpoint", fake)

    payload = asyncio.run(detect_engine_route(
        DetectReq(engine_host="tvai.lan", engine_port=8080), None, None))
    data = payload["data"]
    assert data["detected"] == "basalt"
    assert data["display"] == "Basalt"
    assert "service=basalt" in data["evidence"]
    assert data["trace"] and data["latency_ms"] >= 0


def test_detect_api_unidentified_is_not_a_fake_success(monkeypatch):
    from backend.ctl.routers.hosts import detect_engine_route
    from backend.ctl.schemas import DetectReq

    async def none_detect(host, port, api_key=None, timeout=3.0):
        return None
    monkeypatch.setattr("backend.ctl.routers.hosts.detect_endpoint", none_detect)

    data = asyncio.run(detect_engine_route(
        DetectReq(engine_host="10.0.0.9", engine_port=9999), None, None))["data"]
    assert data["detected"] is None
    assert data["display"] == "未识别"


def test_detect_api_rejects_missing_endpoint():
    """地址/端口没填就直接拒，不该拿空串去连。"""
    from backend.ctl.errors import ApiError
    from backend.ctl.routers.hosts import detect_engine_route
    from backend.ctl.schemas import DetectReq

    with pytest.raises(ApiError):
        asyncio.run(detect_engine_route(DetectReq(engine_host="", engine_port=8080), None, None))
    with pytest.raises(ApiError):
        asyncio.run(detect_engine_route(
            DetectReq(engine_host="x.lan", engine_port=8080, engine_type="notanengine"), None, None))


def test_port_zero_means_engine_default_not_invalid_input():
    """表单里 0 = 用该引擎默认端口（tvai/2080ai 存的就是 0），接口必须按采集器同一规则展开。

    口径不一致的现场事故：面板说这台在线，【检测】却回「请先填写合法的引擎端口」。
    """
    from backend.ctl.routers.hosts import resolve_engine_port

    assert resolve_engine_port("auto", 0) == 8080            # auto 兜 llama_cpp 规格（8080）
    assert resolve_engine_port("sglang", 0) == 30000
    assert resolve_engine_port("vllm", 0) == 8000
    assert resolve_engine_port("llama_cpp", 0) == 8080       # 规格默认：不再有第二个端口可覆盖
    assert resolve_engine_port("llama_cpp", 18080) == 18080  # 显式端口优先
    assert resolve_engine_port("strata", 8081) == 8081       # 显式端口优先

    from backend.ctl.routers.hosts import detect_engine_route
    from backend.ctl.schemas import DetectReq

    seen = {}

    async def fake(host, port, api_key=None, timeout=3.0):
        seen["port"] = port
        return Detection("basalt", "/health 自报 service=basalt")
    import backend.ctl.routers.hosts as h
    monkey = _Monkeypatch()
    monkey.setattr(h, "detect_endpoint", fake)
    data = asyncio.run(detect_engine_route(
        DetectReq(engine_host="tvai.lan", engine_port=0, engine_type="auto"), None, None))["data"]
    assert seen["port"] == 8080 and data["port"] == 8080


class _Monkeypatch:
    """最小 setattr 包装（用例里不想为一次替换引入 pytest fixture 依赖）。"""

    def __init__(self):
        self._undo = []

    def setattr(self, target, name, value):
        self._undo.append((target, name, getattr(target, name)))
        setattr(target, name, value)



# ---------------------------------------------------------------------------
# 2026-11-12 tvai 实锤：ninfer 在 8080 上被 HTTP 指纹判成 llama_cpp，
# 而端口反查的进程名 ninfer-serve 早就拿到了。进程自证排第一判据。

NINFER_LIKE_LLAMA_HTTP = {          # ninfer 的 HTTP 面与 llama.cpp 同形（实抓）
    "/health": (200, {"status": "ok"}),
    "/props": (200, dict(LLAMA_PROPS, model_alias="Qwen3.8-27B-GSQ-RCO-IQ3_S-mtp-vision")),
    "/slots": (200, LLAMA_SLOTS),
}


def test_process_comm_beats_llama_shaped_http():
    """comm=ninfer-serve：哪怕 /props+/slots 全副 llama 相，也判 ninfer，且不发 HTTP。"""
    http = FakeHttp(dict(NINFER_LIKE_LLAMA_HTTP))
    det = run_detect(http, {"comm": "ninfer-serve", "psrc": "port"})
    assert det.type == "ninfer"
    assert "进程自证" in det.evidence and "ninfer-serve" in det.evidence
    assert http.calls == []          # 内核证据够硬，五个端点一个都不用问


def test_python_shell_engine_bin_identifies_basalt():
    """basalt 的 python 壳：socket 主是 python，正证在 cmdline 的 --engine-bin=basalt。"""
    proc = {"comm": "python", "argv0": "/share/AI/basalt/.venv/bin/python",
            "exe": "/usr/bin/python3.12", "engine_bin": "basalt", "module": "serve.server"}
    det = run_detect(FakeHttp(dict(NINFER_LIKE_LLAMA_HTTP)), proc)
    assert det.type == "basalt"
    assert "--engine-bin=basalt" in det.evidence


def test_python_module_identifies_sglang():
    proc = {"comm": "python3", "module": "sglang.launch_server"}
    det = run_detect(FakeHttp(dict(NINFER_LIKE_LLAMA_HTTP)), proc)
    assert det.type == "sglang"


def test_unknown_process_falls_through_to_http_chain():
    """进程不自证（裸 python）→ 退回 HTTP 判据链，原有顺序不许坏。"""
    proc = {"comm": "python", "exe": "/usr/bin/python3.12"}
    det = run_detect(FakeHttp({"/health": (200, BASALT_HEALTH)}), proc)
    assert det.type == "basalt" and det.evidence.startswith("/health")


def test_llama_shape_evidence_tells_the_truth_without_self_report():
    """没有任何自证、只有形状：可以报 llama_cpp，但证据串必须写明只是形状判定。"""
    det = run_detect(FakeHttp({
        "/health": (200, LLAMA_HEALTH),
        "/props": (200, LLAMA_PROPS),
        "/slots": (200, LLAMA_SLOTS),
    }))
    assert det.type == "llama_cpp"
    assert "形状" in det.evidence


def test_module_prefix_is_not_loose_substring():
    """-m 模块名只认整段前缀：vllm_bridge 这种不许蹭成 vllm。"""
    from backend.engine.detect import type_from_process
    assert type_from_process({"module": "vllm_bridge.router"}) is None
    assert type_from_process({"module": "vllm.entrypoints.api_server"})[0] == "vllm"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
"""P3：快照块语义字段（前端按能力/语义渲染，不再 if 引擎名）。"""
from backend.engine.base import EngineAdapter


class _FakeSglang(EngineAdapter):
    type_name = "sglang"
    display_name = "SGLang"
    queue_key = "requests"

    def build_block(self, host_metrics, gen, prompt, source):
        return {"type": "sglang", "online": True, "ctx": {"used": 10, "total": 100, "pct": 10.0},
                "speculative": {"draft_length": 4, "accept_length": 3.1},
                "requests": {"waiting": 1}}


class _FakeLlama(EngineAdapter):
    type_name = "llama_cpp"
    display_name = "llama.cpp"
    spec_accept_path = ("log", "mtp", "acceptance")

    def build_block(self, host_metrics, gen, prompt, source):
        return {"type": "llama_cpp", "online": True, "ctx": {"used": 8, "total": 4096},
                "log": {"mtp": {"acceptance": 0.72}}}


class _Cfg:
    process_cmdline = "sglang serve"
    process_name = ""


class _CfgComm:
    process_cmdline = ""
    process_name = "ninfer-serve"


def _block(adapter_cls, cfg=None):
    a = adapter_cls(None, None, None, None)
    if cfg is not None:
        a.cfg = cfg
    return a.snapshot_block({}, 1.0, 2.0, "api")


def test_ctx_kind_marks_kv_vs_ctx():
    assert _block(_FakeSglang)["ctx"]["kind"] == "kv"
    assert _block(_FakeLlama)["ctx"]["kind"] == "ctx"


def test_existing_ctx_not_overwritten():
    b = _block(_FakeSglang)
    assert b["ctx"]["pct"] == 10.0


def test_speculative_kind_distinguishes_rate_and_length():
    assert _block(_FakeSglang)["speculative"]["kind"] == "accept_length"
    assert _block(_FakeLlama)["speculative"]["kind"] == "mtp"


def test_process_match_comes_from_host_config_not_engine_name():
    b = _block(_FakeSglang, _Cfg())
    assert b["process_match"] == "sglang serve"
    assert b["process_match_kind"] == "cmdline"
    b2 = _block(_FakeLlama, _CfgComm())
    assert b2["process_match"] == "ninfer-serve"
    assert b2["process_match_kind"] == "comm"


def test_no_cfg_does_not_crash():
    b = _block(_FakeLlama)
    assert "process_match" not in b

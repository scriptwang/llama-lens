"""默认引擎类型只有一个真相：没写 = auto（按端口探测），不是某个具体引擎。

2026-11-12 清剿「默认 llama_cpp」：yaml/表单/DB 留空的语义统一为 auto；
PLACEHOLDER_ENGINE_TYPE 只是探测结论出来前的占位规格（探活路径+默认端口），
不许再被当成身份兜底。
"""
from backend.config import _build_engine
from backend.ctl.schemas import HostConnectReq
from backend.engine.spec import (AUTO_TYPE, PLACEHOLDER_ENGINE_TYPE, SPECS,
                                 get_spec)


def test_placeholder_spec_is_registered():
    assert PLACEHOLDER_ENGINE_TYPE in SPECS
    assert get_spec(PLACEHOLDER_ENGINE_TYPE).default_port == 8080


def test_empty_engine_config_is_auto_not_llama():
    """yaml 里 engine 段留空/没写 type：按端口探测，不预设 llama.cpp。"""
    assert _build_engine({}, {"host": "1.2.3.4"}).type == AUTO_TYPE
    assert _build_engine({"host": "1.2.3.4"}, {"host": "1.2.3.4"}).type == AUTO_TYPE


def test_request_schema_default_is_auto():
    """表单/接口的新主机默认 auto（按端口探测）。"""
    assert HostConnectReq(host="10.0.0.1", username="root").engine_type == AUTO_TYPE

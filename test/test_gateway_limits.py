"""P3 限额与分价：in/out 单价、每用户覆盖、月度限额、每 key 速率限制、拒绝审计。

口径：单价元/1k tokens；{model: 数字} = 输入输出同价（旧格式），
{model: {"in":x,"out":y}} = 分价。限额 0/缺省 = 不限。
"""
import json
import tempfile
import time

from fastapi.testclient import TestClient

from backend.ctl import config as ctl_config
from backend.gateway import keys as keys_mod
from backend.gateway import router as gwr
from backend.gateway.store import GatewayStore
from backend.main import create_app
from _gwtest import wait_until


# ---------- 单价与覆盖（纯函数） ----------

def test_calc_cost_in_out_and_legacy():
    prices = {"qwen3.8": {"in": 1.0, "out": 4.0}, "llama": 2.0}
    # 分价：3 in + 4 out = 3/1000*1 + 4/1000*4 = 0.019
    assert gwr._calc_cost("qwen3.8", 3, 4, prices) == 0.019
    # 旧格式：同价 2 → (3+4)/1000*2 = 0.014
    assert gwr._calc_cost("llama", 3, 4, prices) == 0.014
    # 未配置 = 0
    assert gwr._calc_cost("nope", 3, 4, prices) == 0.0
    # 半边为零仍算另一边
    assert gwr._calc_cost("qwen3.8", 0, 4, prices) == 0.016


def test_prices_for_user_override():
    gw = {"model_prices": {"a": 1.0, "b": 2.0},
          "model_prices_user": {"bob": {"b": {"in": 0.1, "out": 0.2}}}}
    assert gwr._prices_for(gw, "bob")["b"] == {"in": 0.1, "out": 0.2}
    assert gwr._prices_for(gw, "alice")["b"] == 2.0
    assert gwr._prices_for(gw, "")["a"] == 1.0
    # 覆盖后计费走覆盖价
    assert gwr._calc_cost("b", 1000, 1000, gwr._prices_for(gw, "bob")) == 0.3


def test_buckets_burst_and_refill():
    # 注入固定时钟：真 sleep 在 -n auto 负载下有 >1ms 抖动，补油会偷跑
    b = gwr._Buckets()
    t = 1000.0
    assert b.allow("k", 100.0, 2.0, t) is True     # 初始满桶 burst=2
    assert b.allow("k", 100.0, 2.0, t) is True
    assert b.allow("k", 100.0, 2.0, t) is False    # 同刻无补油，桶空
    # 补油用远超 cap 的时间差——min(cap,…) 后 tokens 是精确的 cap，
    # 不会踩 (t+dt)-t 的 float 抵消把 tokens 卡在 1.0 边界下
    assert b.allow("k", 100.0, 2.0, t + 0.05) is True   # 100/s → 补满 cap=2
    assert b.allow("k", 100.0, 2.0, t + 0.05) is True
    assert b.allow("k", 100.0, 2.0, t + 0.05) is False  # 再耗光
    assert b.allow("k", 0.0, 0.0, t) is True       # rps=0 不限


def test_bump_monthly_store(tmp_path):
    st = GatewayStore(str(tmp_path / "gw.db"))
    try:
        st.bump_monthly("bob", "2026-11", 5, 0.1)
        st.bump_monthly("bob", "2026-11", 5, 0.2)
        st.bump_monthly("bob", "2026-12", 1, 0.0)
        st.bump_monthly("", "2026-11", 9, 9)    # 空 owner 不记
        usage = st.monthly_usage("2026-11")
        assert usage["bob"]["tokens"] == 10 and abs(usage["bob"]["cost"] - 0.3) < 1e-9
        assert "2026-12" not in st.monthly_usage("2026-11")
    finally:
        st.close()


# ---------- E2E：数据面限额 ----------

class _Llama:
    host, port = "127.0.0.1", 9999


class _Engine:
    host, port, api_key = "127.0.0.1", 9999, None


class _Cfg:
    def __init__(self, id):
        self.id, self.name, self.llama, self.engine = id, id, _Llama(), _Engine()


class _Mon:
    def __init__(self, id, model):
        self.cfg = _Cfg(id)
        self._model = model

    def snapshot(self):
        return {"llama": {"online": True, "model": {"name": self._model}}}


class _Reg:
    def __init__(self, mons):
        self.monitors = {m.cfg.id: m for m in mons}


class _JsonResp:
    status_code = 200
    headers = {"content-type": "application/json"}

    async def aread(self):
        return json.dumps({"choices": [{"message": {"content": "ok"}}],
                           "usage": {"prompt_tokens": 3, "completion_tokens": 4}}).encode()


class _JsonCM:
    async def __aenter__(self):
        return _JsonResp()

    async def __aexit__(self, *a):
        return False


class FakeJsonClient:
    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aclose(self):
        pass

    def stream(self, method, url, content=None, headers=None):
        return _JsonCM()


def _app(monkeypatch):
    monkeypatch.setattr(ctl_config.settings, "auth_enabled", False)
    monkeypatch.setattr(gwr.httpx, "AsyncClient", FakeJsonClient)
    app = create_app(tempfile.mkdtemp(prefix="gw-lim-"))
    return app


def _chat(client, headers):
    return client.post("/v1/chat/completions", headers=headers,
                       json={"model": "qwen3.8",
                             "messages": [{"role": "user", "content": "hi"}]})


def test_monthly_limit_rejects_with_audit(monkeypatch):
    app = _app(monkeypatch)
    with TestClient(app) as client:
        app.state.gateway["registry"] = _Reg([_Mon("ai", "qwen3.8")])
        store = app.state.gateway["store"]
        row = keys_mod.create_key(store, "bobkey", owner="bob")
        h = {"Authorization": "Bearer %s" % row["key"]}
        # qwen3.8 分价 in=1 out=2：单次成本 = 3/1000 + 4*2/1000 = 0.011
        assert client.patch("/api/gateway/prices",
                            json={"model_prices": {"qwen3.8": {"in": 1.0, "out": 2.0}}}
                            ).json()["code"] == 0
        assert client.patch("/api/gateway/limits",
                            json={"monthly": {"users": {"bob": {"cost": 0.01}}}}
                            ).json()["code"] == 0
        assert _chat(client, h).status_code == 200

        def bob_usage():   # usage 刷盘 → gateway_monthly（writer 异步，轮询）
            d = client.get("/api/gateway/user_usage").json()["data"]
            return d if d.get("bob", {}).get("tokens") else None
        u = wait_until(bob_usage)
        assert u["bob"]["tokens"] == 7 and abs(u["bob"]["cost"] - 0.011) < 1e-9
        r = _chat(client, h)
        assert r.status_code == 429
        assert "monthly" in r.json()["error"]["message"]
        # 拒绝也进审计（writer 异步落库，轮询等待）
        rows429 = wait_until(lambda: [r for r in store.query_requests(
            limit=5, api_key_id=row["id"]) if r["status"] == 429])
        assert rows429 and "monthly" in (rows429[0]["error"] or "")
        # 空 owner 的 legacy key 不受用户限额约束
        legacy = keys_mod.create_key(store, "legacy")
        r = _chat(client, {"Authorization": "Bearer %s" % legacy["key"]})
        assert r.status_code == 200
        # default 限额对所有有 owner 的 key 生效
        assert client.patch("/api/gateway/limits",
                            json={"monthly": {"users": {}, "default": {"tokens": 5}}}
                            ).json()["code"] == 0
        assert _chat(client, h).status_code == 429   # bob 已 7 tokens ≥ 5


def test_rate_limit_per_key(monkeypatch):
    app = _app(monkeypatch)
    with TestClient(app) as client:
        app.state.gateway["registry"] = _Reg([_Mon("ai", "qwen3.8")])
        store = app.state.gateway["store"]
        row = keys_mod.create_key(store, "fast")
        h = {"Authorization": "Bearer %s" % row["key"]}
        assert client.patch("/api/gateway/limits",
                            json={"rate": {"rps": 50, "burst": 2}}).json()["code"] == 0
        assert _chat(client, h).status_code == 200
        assert _chat(client, h).status_code == 200
        assert _chat(client, h).status_code == 429   # 桶空（burst=2）
        assert client.patch("/api/gateway/limits",
                            json={"rate": {"rps": 0, "burst": 0}}).json()["code"] == 0
        assert _chat(client, h).status_code == 200   # 关掉即放行
        # 审计经 writer 队列（轮询至 429 行落库）
        rejects = wait_until(lambda: [r for r in store.query_requests(
            limit=6, api_key_id=row["id"]) if r["status"] == 429])
        assert rejects and all("rate" in (r["error"] or "") for r in rejects)


def test_limits_roundtrip_persistence(monkeypatch):
    app = _app(monkeypatch)
    with TestClient(app) as client:
        assert client.patch("/api/gateway/limits",
                            json={"monthly": {"default": {"tokens": 100, "cost": 1.5},
                                              "users": {"bob": {"tokens": 10}}},
                                  "rate": {"rps": 3, "burst": 6,
                                          "per_key": {"k9": 10}}}).json()["code"] == 0
        st = client.get("/api/gateway/status").json()["data"]
        assert st["monthly_limits"]["users"]["bob"]["tokens"] == 10
        assert st["rate_limit"]["per_key"]["k9"] == 10
        # 非法值拒
        assert client.patch("/api/gateway/limits",
                            json={"rate": {"rps": -1}}).json()["code"] != 0
        assert client.patch("/api/gateway/prices",
                            json={"model_prices": {"m": {"in": -1, "out": 1}}}
                            ).json()["code"] != 0
        # 覆盖格式非法拒；合法则存 kv
        assert client.patch("/api/gateway/prices",
                            json={"model_prices": {}, "user_overrides": {"bob": {"m": "x"}}}
                            ).json()["code"] != 0
        r = client.patch("/api/gateway/prices",
                         json={"model_prices": {"m": 1},
                               "user_overrides": {"bob": {"m": {"in": 0.5, "out": 0.5}}}})
        assert r.json()["code"] == 0

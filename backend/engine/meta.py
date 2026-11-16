"""引擎模型元数据探针（十一批）。

在被监控主机上经 SSH 读取推理引擎模型路径的基本结构（层数 / 隐藏维度 / 词表 /
量化 / MTP 头 / MoE 专家 / 权重量级）。纯 python3 内联脚本——监控机禁安装是硬约束，
一次往返拿全（adapter 按 path 缓存结果）：
- 目录（HF 形态）：config.json（含 text_config / quantization_config / MoE 键）+
  model.safetensors.index.json 的 metadata.total_size（权重真实字节数）+ 目录递归字节。
- 单文件（GGUF / 自有容器）：只 stat 字节数；头部结构解析未做（另批）。
读不到返回 None，不硬造；字段原样写进引擎块 model dict，前端缺值行不渲染。
兼容 Python 3.9。
"""
import json
import logging
import shlex

log = logging.getLogger("llmlens.engine.meta")

# 远端只输出一行 `META {json}`；仅收原始数值/短字符串，不收整份 config。
_REMOTE = r'''
import json, os, pathlib, sys
p = sys.argv[1]
out = {}
def num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None
try:
    if os.path.isdir(p):
        cfg = json.load(open(os.path.join(p, "config.json")))
        t = cfg.get("text_config") if isinstance(cfg.get("text_config"), dict) else {}
        keys = ("num_hidden_layers", "hidden_size", "vocab_size", "intermediate_size",
                "num_attention_heads", "num_key_value_heads", "num_nextn_predict_layers",
                "mtp_num_hidden_layers",
                "num_local_experts", "num_experts", "n_routed_experts", "num_experts_per_tok",
                "max_position_embeddings")
        for k in keys:
            v = num(cfg.get(k))
            if v is None:
                v = num(t.get(k))
            if v is not None:
                out[k] = v
        mt = cfg.get("model_type")
        if isinstance(mt, str):
            out["model_type"] = mt[:40]
        arch = cfg.get("architectures")
        if isinstance(arch, list) and arch and isinstance(arch[0], str):
            out["arch"] = arch[0][:60]
        q = cfg.get("quantization_config")
        if isinstance(q, dict):
            for key in ("quant_method", "fmt"):
                v = q.get(key)
                if isinstance(v, str) and v:
                    out["quant_" + key] = v[:40]
            b = num(q.get("bits"))
            if b is not None:
                out["quant_bits"] = int(b)
        idx = os.path.join(p, "model.safetensors.index.json")
        if os.path.exists(idx):
            ts = num((json.load(open(idx)).get("metadata") or {}).get("total_size"))
            if ts:
                out["weight_bytes"] = int(ts)
        tot = 0
        for f in pathlib.Path(p).rglob("*"):
            try:
                if f.is_file():
                    tot += f.stat().st_size
            except OSError:
                pass
        out["dir_bytes"] = tot
    else:
        out["file_bytes"] = os.path.getsize(p)
except Exception:
    pass
sys.stdout.write("META " + json.dumps(out))
'''

# 远端键 → model 块键（多来源同键时先到先得）
_FIELDS = (
    ("num_hidden_layers", "n_layers"),
    ("hidden_size", "hidden_size"),
    ("vocab_size", "n_vocab"),
    ("intermediate_size", "intermediate_size"),
    ("num_attention_heads", "n_heads"),
    ("num_key_value_heads", "n_kv_heads"),
    ("num_nextn_predict_layers", "mtp_layers"),
    ("mtp_num_hidden_layers", "mtp_layers"),
    ("num_local_experts", "n_experts"),
    ("num_experts", "n_experts"),
    ("n_routed_experts", "n_experts"),
    ("num_experts_per_tok", "n_experts_active"),
    ("max_position_embeddings", "n_ctx_train"),
    ("model_type", "model_type"),
    ("arch", "arch"),
    ("quant_quant_method", "quantization"),
    ("quant_fmt", "quant_fmt"),
    ("quant_bits", "quant_bits"),
    ("weight_bytes", "weight_bytes"),
    ("dir_bytes", "dir_size"),
    ("file_bytes", "file_size"),
)


def parse_meta(text):
    """解析探针输出；无任何字段/无标记行 → None。"""
    if not text:
        return None
    i = text.find("META ")
    if i < 0:
        return None
    try:
        raw = json.loads(text[i + 5:])
    except ValueError:
        return None
    if not isinstance(raw, dict):
        return None
    out = {}
    for src, dst in _FIELDS:
        v = raw.get(src)
        if v is None or v == "":
            continue
        if dst not in out:
            out[dst] = v
    # 无 quant_method 只有 fmt 时，量化行退回 fmt（NVFP4 类容器常见）
    if "quantization" not in out and "quant_fmt" in out:
        out["quantization"] = out["quant_fmt"]
    # 卡片体积口径统一：目录总字节也充当 file_size
    if "dir_size" in out:
        out.setdefault("file_size", out["dir_size"])
    return out or None


async def probe_model_meta(ssh, path):
    """经 SSH 在监控机跑一次内联探针；失败/缺 python3 → None。"""
    if not path or ssh is None:
        return None
    cmd = "python3 -c %s %s" % (shlex.quote(_REMOTE), shlex.quote(path))
    try:
        text = await ssh.exec_command(cmd, timeout=20.0)
    except Exception:
        log.debug("模型元数据探针执行失败: %s", path)
        return None
    return parse_meta(text)

# -*- coding: utf-8 -*-
"""归档页演示数据：三轮换库造三个归档档（真实在线档 + 两批假报文）。

顺序刻意保持时间线自然：
  1) 现有在线库（真实报文）换出 → gateway-20261128-093000.db
  2) 注入 10 月上旬假批次 → 换出 → gateway-20261018-233000.db
  3) 注入 10 月下旬~11 月中假批次 → 换出 → gateway-20261112-233000.db
必须在 uvicorn 停止时运行（rollover rename 文件，live 连接会踩空）。
回滚：归档页逐档删除（delete_archive），快照缓存自动重建。
"""
import hashlib
import json
import os
import random
import sys
import time
from datetime import datetime

sys_path_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if sys_path_root not in sys.path:
    sys.path.insert(0, sys_path_root)
from backend.gateway.store import GatewayStore

random.seed(20261128)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, "data", "gateway.db")
ARCH = os.path.join(ROOT, "data", "archive")

KEYS = ["36558720f3b9", "e5e7f27a570e", "4ee0d82ef41b", "a1b2c3d4e5f6"]  # 末位是已删 key（孤儿归属演示）
HOSTS = ["2080ai", "tvai", "dev"]
MODELS = ["Kimi-K2.7-Code", "qwen3.8-27b", "5070TI-Qwen3.8", "DeepSeek-R1"]

TOPIC_A = [
    ("ComfyUI 里视频补帧用哪个工作流比较好？", "RIFE 和 FMFormer 两条路：显存 12G 以内建议 RIFE 6.4…"),
    ("wan2.2 采样步数从 30 降到 20，还是爆显存", "开 tiled VAE decode，tile 设 512，再把 fps 降到 16…"),
    ("帮这段产品视频写一个 12 秒分镜脚本", "1-3 秒：产品特写旋转；4-7 秒：使用场景…"),
    ("视频生成后 颜色偏灰 怎么调", "检查 VAE 精度是否 fp16，换 fp16_fixed…"),
    ("把这套工作流做成 批处理 输入是 csv", "用 wildcard loader 读 csv，节点 ComfyUI-WDInput…"),
    ("How to reduce flicker in generated video?", "Lower motion strength and add a consistency seed across keyframes…"),
    ("字幕烧录 用 ffmpeg 还是 视频模型自带", "后期 ffmpeg 烧录可控性强，ass 字幕…"),
    ("生成 4 张关键帧 保持人脸一致", "IPAdapter FaceID 权重 0.7，controlnet openpose 锁姿态…"),
]
TOPIC_B = [
    ("k8s 上部署 vllm 一直 OOMKilled", "把 gpu_memory_utilization 降到 0.85，并给 pod 加 memory limit…"),
    ("写个 python 脚本 批量压缩图片到 200KB", "Pillow 循环降质到 82，超过再二分…"),
    ("网关换库归档 会不会丢数据", "rename 原子换出，新库配置态随迁，只读查询不截断…"),
    ("nginx 反代 SSE 断流 怎么排查", "proxy_buffering off，加 X-Accel-Buffering: no…"),
    ("帮我把 巡检脚本 加上企业微信告警", "webhook 机器人 markdown 消息，限频 20 条/分…"),
    ("docker 容器内 访问宿主 llama-server 连不上", "host.docker.internal 或 --network host…"),
    ("这个 SQL 慢在哪 EXPLAIN QUERY PLAN", "缺 ts 索引走全扫，CREATE INDEX 后 40ms…"),
]


def _sse(text):
    out = []
    for chunk in [text[i:i + 24] for i in range(0, len(text), 24)]:
        out.append("data: " + json.dumps(
            {"choices": [{"delta": {"content": chunk}}]}, ensure_ascii=False))
    out.append("data: [DONE]")
    return "\n".join(out)


def _nonstream(text):
    return json.dumps({"choices": [{"message": {"role": "assistant", "content": text}}]},
                      ensure_ascii=False)


def _inject(st, topics, day_lo, day_hi, n):
    for i in range(n):
        q, a = topics[i % len(topics)]
        dt = datetime(2026, random.choice(range(day_lo, day_hi + 1)),
                      random.randint(1, 28), random.randint(0, 23), random.randint(0, 59))
        ts = dt.timestamp()
        stream = random.random() < 0.8
        bad = random.random()
        status, err, resp = 200, None, ""
        if bad < 0.05:
            status, err, resp = 429, "rate limit exceeded", json.dumps({"error": {"message": "rate limit exceeded"}})
        elif bad < 0.09:
            status, err, resp = 400, "invalid model name", json.dumps({"error": {"message": "invalid model name"}})
        elif bad < 0.11:
            status, err, resp = 500, "upstream reset", json.dumps({"error": {"message": "upstream reset"}})
        else:
            resp = _sse(a) if stream else _nonstream(a)
        pt, ct = random.randint(180, 900), (0 if err else random.randint(60, 500))
        req = json.dumps({"model": random.choice(MODELS), "stream": stream,
                          "messages": [{"role": "system", "content": "你是一个助手"},
                                       {"role": "user", "content": q}]}, ensure_ascii=False)
        st.write_request((
            "demo-%04d-%s" % (int(ts) % 10000, i), random.choice(KEYS), ts,
            "/v1/chat/completions", random.choice(MODELS), random.choice(HOSTS),
            random.choice(HOSTS), 0, status, pt, ct,
            None if err else round(random.uniform(80, 400), 1),
            None if err else round(random.uniform(500, 6000), 1),
            0, round(pt * 0.000002 + ct * 0.000004, 6), err, req, resp))


def _rollover(st, name, created_at):
    path = os.path.join(ARCH, name)
    if not st.rollover(path):
        raise SystemExit("rollover 失败: " + name)
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for blk in iter(lambda: f.read(4 * 1024 * 1024), b""):
            h.update(blk)
    conn = st.archive_conn_for_path(path)
    try:
        n_req, t_min, t_max = conn.execute(
            "SELECT COUNT(*), MIN(ts), MAX(ts) FROM gateway_requests").fetchone()
        n_span = conn.execute("SELECT COUNT(*) FROM gateway_spans").fetchone()[0]
    finally:
        conn.close()
    st.add_archive((name[:-3], path, t_min, t_max, int(n_req or 0), int(n_span or 0),
                    os.path.getsize(path), h.hexdigest(), created_at))
    print("归档 %s: 请求 %d, 范围 %s ~ %s" % (
        name, n_req, time.strftime("%m-%d", time.localtime(t_min)),
        time.strftime("%m-%d", time.localtime(t_max))))


def main():
    os.makedirs(ARCH, exist_ok=True)
    st = GatewayStore(DB, archive_dir=ARCH)
    # 1) 真实在线报文换出（时间真实，created 用当前）
    _rollover(st, "gateway-20261128-093000.db", datetime(2026, 11, 28, 9, 30).timestamp())
    # 2) 假批次 A：10 月上旬~中旬
    _inject(st, TOPIC_A, 10, 10, 55)
    _rollover(st, "gateway-20261018-233000.db", datetime(2026, 10, 18, 23, 30).timestamp())
    # 3) 假批次 B：10 月下旬~11 月中
    _inject(st, TOPIC_B, 10, 11, 38)
    _rollover(st, "gateway-20261112-233000.db", datetime(2026, 11, 12, 23, 30).timestamp())
    # 在线库归零等待新流量
    for a in st.list_archives():
        print("index:", a["id"], a["n_requests"], "file_exists=", a["file_exists"])
    st.close()


if __name__ == "__main__":
    main()

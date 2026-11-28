"""网关审计图片库（2026-11-28 定稿：图片要能看，但绝不存原图字节）。

- 独立 DB（gateway_images.db），不参与审计换库归档——按 sha256 主键去重：
  同一张图被客户端每轮重发只存一份。
- 入库即重编码：**保持原尺寸**，只 JPG 高压缩（q=55，optimize）——不缩成
  小图，看得清细节（BOSS 定口径：别存缩略小图，jpg 压缩高一点就行）。
  PNG/大图重编码后典型降 5–15 倍体积。
- 重编码在 GatewayWriter 后台线程执行，不占事件循环；失败静默降级为
  「只留元数据行」（图片缺失不影响审计文本正确性）。
"""
import base64
import io
import logging
import os
import sqlite3
import threading

log = logging.getLogger("gateway.images")

THUMB_QUALITY = 55          # JPG 高压缩：原尺寸保留，质量压到肉眼可接受下限
_MAX_ORIG_BYTES = 12 * 1024 * 1024      # 超此直接不处理（防单请求塞超大件）

_DDL = """CREATE TABLE IF NOT EXISTS gateway_images(
    sha TEXT PRIMARY KEY,
    mime TEXT,
    orig_bytes INTEGER,
    thumb BLOB,
    w INTEGER, h INTEGER,
    created_at REAL
)"""


class ImageStore:
    """线程模型：save 只从 writer 线程调；get 从 API 线程调（独立只连）。"""

    def __init__(self, db_path: str):
        self._db_path = db_path
        self._lock = threading.Lock()
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
        self._conn = sqlite3.connect(db_path, timeout=15, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(_DDL)
        self._conn.commit()

    def exists(self, sha: str) -> bool:
        with self._lock:
            return self._conn.execute(
                "SELECT 1 FROM gateway_images WHERE sha=?", (sha,)).fetchone() is not None

    def save_thumb(self, sha: str, mime: str, raw: bytes, ts: float) -> bool:
        """原图字节 → 压缩 → 入库（去重）。返回是否新增。任何异常吞掉：
        图片是审计的附属品，坏了只少一张缩略图，绝不反噬主链路。"""
        if not raw or len(raw) > _MAX_ORIG_BYTES:
            return False
        with self._lock:
            if self._conn.execute("SELECT 1 FROM gateway_images WHERE sha=?",
                                  (sha,)).fetchone():
                return False
        try:
            from PIL import Image
            im = Image.open(io.BytesIO(raw))
            im.load()
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")       # RGBA/P/GIF 帧 → RGB（JPEG 无 alpha）
            w, h = im.size                   # 原尺寸保留，不缩放——只重编码压缩
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=THUMB_QUALITY, optimize=True)
            thumb = buf.getvalue()
        except Exception:
            log.debug("图片缩略生成失败（跳过，不影响审计）sha=%s", sha[:16], exc_info=True)
            return False
        try:
            with self._lock:
                self._conn.execute(
                    "INSERT OR IGNORE INTO gateway_images"
                    " (sha,mime,orig_bytes,thumb,w,h,created_at) VALUES (?,?,?,?,?,?,?)",
                    (sha, mime, len(raw), sqlite3.Binary(thumb), w, h, ts))
                self._conn.commit()
            return True
        except Exception:
            log.exception("图片缩略入库失败 sha=%s", sha[:16])
            return False

    def get(self, sha: str):
        """→ (thumb_bytes, mime) | None。接受 16–64 hex（元数据行显示前 16 位，
        按前缀取；全 64 位精确命中）。"""
        s = (sha or "").lower()
        if not (16 <= len(s) <= 64) or any(c not in "0123456789abcdef" for c in s):
            return None
        try:
            with self._lock:
                if len(s) == 64:
                    row = self._conn.execute(
                        "SELECT thumb, mime FROM gateway_images WHERE sha=?", (s,)).fetchone()
                else:
                    row = self._conn.execute(
                        "SELECT thumb, mime FROM gateway_images WHERE sha LIKE ? LIMIT 1",
                        (s + "%",)).fetchone()
            if row and row[0]:
                return bytes(row[0]), "image/jpeg"
        except Exception:
            log.exception("图片读取失败 sha=%s", sha[:16])
        return None

    def stats(self) -> dict:
        try:
            with self._lock:
                n, tb = self._conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(LENGTH(thumb)),0) FROM gateway_images").fetchone()
            size = os.path.getsize(self._db_path) if os.path.exists(self._db_path) else 0
            return {"count": int(n or 0), "thumb_bytes": int(tb or 0), "db_size": size}
        except Exception:
            return {"count": 0, "thumb_bytes": 0, "db_size": 0}

    def close(self) -> None:
        try:
            with self._lock:
                self._conn.close()
        except Exception:
            pass


def images_db_path(gateway_db_path: str) -> str:
    return os.path.join(os.path.dirname(gateway_db_path) or ".", "gateway_images.db")

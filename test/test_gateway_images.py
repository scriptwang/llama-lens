"""审计图片入库：原图不落库——原尺寸 JPG 高压缩重编码 + sha 去重 + API 取图。

2026-11-28 定稿口径（BOSS）：「图片也存，jpg 压缩高一点，别存原图；
缩略小图看不清就别缩尺寸」。
"""
import base64
import hashlib
import io
import json
import sqlite3
import tempfile

import pytest
from PIL import Image

from backend.gateway.images import ImageStore, images_db_path
from backend.gateway import router as gwr


def _noise_png(w=1200, h=900) -> bytes:
    buf = io.BytesIO()
    Image.effect_noise((w, h), 60).convert("RGB").save(buf, "PNG")
    return buf.getvalue()


def test_store_reencodes_jpeg_original_size_dedup(tmp_path):
    st = ImageStore(str(tmp_path / "img.db"))
    raw = _noise_png()
    sha = hashlib.sha256(raw).hexdigest()
    assert st.save_thumb(sha, "image/png", raw, 1.0) is True
    assert st.save_thumb(sha, "image/png", raw, 2.0) is False       # sha 去重
    got, mime = st.get(sha)
    assert mime == "image/jpeg" and got[:2] == b"\xff\xd8"          # JPEG 重编码
    im = Image.open(io.BytesIO(got))
    assert im.size == (1200, 900)                                   # 原尺寸保留，不缩
    assert len(got) < len(raw) // 3                                 # 高压缩：显著变小
    assert st.get(sha[:16])[0] == got                               # 元数据行 16 位前缀可取
    assert st.get("zz") is None and st.get("0" * 64) is None        # 非法/不存在
    st.close()


def test_store_giant_and_undecodable_skipped(tmp_path):
    st = ImageStore(str(tmp_path / "img.db"))
    assert st.save_thumb("a" * 64, "image/png", b"x" * (13 * 1024 * 1024), 1.0) is False
    assert st.save_thumb("b" * 64, "image/png", b"not an image", 1.0) is False
    assert st.get("a" * 64) is None and st.get("b" * 64) is None
    st.close()


def test_collect_images_from_request_parts():
    raw = _noise_png(300, 200)
    sha = hashlib.sha256(raw).hexdigest()
    uri = "data:image/png;base64," + base64.b64encode(raw).decode()
    obj = {"messages": [
        {"role": "user", "content": [
            {"type": "text", "text": "看这张"},
            {"type": "image_url", "image_url": {"url": uri}},
            {"type": "image_url", "image_url": {"url": uri}},   # 重复去重
        ]},
    ]}
    imgs = gwr._collect_images(obj)
    assert len(imgs) == 1
    assert imgs[0][0] == sha                                    # 与元数据行同 sha
    assert imgs[0][2] == raw


def test_media_meta_sha_is_decoded_bytes_sha():
    raw = _noise_png(64, 64)
    uri = "data:image/jpeg;base64," + base64.b64encode(raw).decode()
    meta = gwr._media_meta(uri)
    sha16 = hashlib.sha256(raw).hexdigest()[:16]
    assert "sha256:%s]" % sha16 in meta                         # 前端凭此 sha 取图
    assert "image/jpeg" in meta

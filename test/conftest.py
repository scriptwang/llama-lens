"""pytest 全局配置：测试数据（DB/密钥/临时文件）隔离到临时目录。

必须在导入 backend.ctl.* 之前设置（settings 在 import 时读取环境变量）。
"""
import base64
import os
import secrets
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="llmlens-test-")
os.environ["LLAMACTL_DATA_DIR"] = _TMP
os.environ["LLAMACTL_DB_PATH"] = os.path.join(_TMP, "test_ctl.db")
os.environ["LLAMACTL_JWT_SECRET"] = "unit-test-jwt-secret-0123456789abcdef"
os.environ["LLAMACTL_FERNET_KEY"] = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
# 测试里指向不可达/黑洞 IP 的主机（如 10.9.9.9）每次 SSH 握手都要等满超时；
# 10s × 几十个用例 = 全量套件白等 30+ 分钟。2s 足够区分「连不上」，语义不变。
os.environ["LLAMACTL_SSH_TIMEOUT"] = "2"
# 闸内禁把真实 config.yaml 的主机装进 lifespan（每台起 poller 白等超时，
# 15 个 TestClient 文件 × 一轮 = 400s+）；要主机行的用例都自建，不靠真实清单。
os.environ["LLAMA_TEST_DISABLE_POLLERS"] = "1"

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

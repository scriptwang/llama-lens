"""文件管理新增端点：属性 / 目录大小 / 打包下载 / 重命名 / 权限。

回归重点：
- 下载与打包的 HTTP 头必须对中文文件名安全（旧实现直接拼 filename= 会 latin-1 编码失败）。
- 重命名不得静默覆盖已存在目标。
- chmod 只接受 3–4 位八进制，不能把任意字符串塞给远端。
- tar 在父目录打包（避免成员写入绝对路径 / 触发 tar 警告）。
"""
import asyncio
import shlex
import stat as statmod

import pytest

from backend.ctl import database as ctl_db
from backend.ctl import errors
from backend.ctl.routers import terminal as tm


@pytest.fixture(autouse=True)
def _ctl_db_ready():
    """本文件不建 app，直接用全局连接——自己保证 schema 存在。
    （过去靠全量串行时别的文件先 init_db，单跑/并行必挂。）"""
    ctl_db.init_db()


# ------------------------------------------------------------------ 替身
ATTR_DIR = type("A", (), {"st_mode": statmod.S_IFDIR | 0o755, "st_size": 4096,
                          "st_mtime": 1762000000, "st_uid": 0, "st_gid": 0})()
ATTR_FILE = type("A", (), {"st_mode": statmod.S_IFREG | 0o644, "st_size": 123,
                           "st_mtime": 1762000001, "st_uid": 1000, "st_gid": 1000})()

DIR_STAT_LINE = ("directory\t755\tdrwxr-xr-x\t0\troot\t0\troot\t4096\t"
                 "2026-11-08 15:45:00.123456789 +0800\t2026-11-08 15:45:01.9 +0800\t"
                 "2026-11-08 15:45:02.0 +0800\t2342\t2\t'/data'")


class FakeSFTP:
    def __init__(self, files=None):
        self.files = files or {}
        self.renamed = []
        self.chmodded = []

    def stat(self, path):
        if path in self.files:
            return self.files[path]
        raise IOError(2, "No such file", path)

    def rename(self, src, dst):
        if src not in self.files:
            raise IOError(2, "No such file", src)
        self.renamed.append((src, dst))

    def chmod(self, path, mode):
        self.chmodded.append((path, mode))

    def close(self):
        pass


class FakeChannel:
    def __init__(self, log, payload=b"gzbytes", code=0):
        self.log = log
        self.payload = payload
        self.code = code
        self.sent = ""
        self.given = False
        self.closed = False

    def exec_command(self, cmd):
        self.sent = cmd
        self.log.append(cmd)

    def recv(self, n):
        if self.given:
            return b""
        self.given = True
        return self.payload

    def recv_exit_status(self):
        return self.code

    def close(self):
        self.closed = True


class FakeTransport:
    def __init__(self, log, **kw):
        self.log = log
        self.kw = kw

    def open_session(self):
        return FakeChannel(self.log, **self.kw)


class FakeClient:
    def __init__(self, sftp, stream_log=None, stream_kw=None):
        self._sftp = sftp
        self.closed = False
        self.stream_log = stream_log if stream_log is not None else []
        self.stream_kw = stream_kw or {}

    def open_sftp(self):
        return self._sftp

    def get_transport(self):
        return FakeTransport(self.stream_log, **self.stream_kw)

    def close(self):
        self.closed = True


def patch(monkeypatch, sftp=None, exec_out="", exec_code=0, by_prefix=None,
          stream_log=None, stream_kw=None):
    """把端点用到的外部依赖换成替身。by_prefix: [(命令前缀, (code, out, err))]。"""
    client = FakeClient(sftp or FakeSFTP(), stream_log, stream_kw)
    monkeypatch.setattr(tm, "get_host_row", lambda host_id: {"id": 1, "mid": "h1"})
    monkeypatch.setattr(tm, "host_to_conn_dict", lambda row: {"id": 1})
    monkeypatch.setattr(tm.pool, "checkout", lambda conn: client)
    monkeypatch.setattr(tm.pool, "checkin", lambda c: None)
    monkeypatch.setattr(tm.pool, "create_client", lambda conn: client)
    calls = {"cmds": [], "timeouts": []}

    def _exec_cmd(_client, command, timeout=None):
        calls["cmds"].append(command)
        calls["timeouts"].append(timeout)
        for prefix, res in (by_prefix or []):
            if command.startswith(prefix):
                return res
        return exec_code, exec_out, ""

    monkeypatch.setattr(tm, "exec_cmd", _exec_cmd)
    return client, calls


def api_error(fn, *a, **kw):
    with pytest.raises(errors.ApiError) as ei:
        fn(*a, **kw)
    return ei.value


# ------------------------------------------------------------------ 属性
def test_stat_parses_gnu_stat(monkeypatch):
    _client, calls = patch(monkeypatch, exec_out=DIR_STAT_LINE)
    info = tm.file_stat(1, "/data")["data"]
    assert info["is_dir"] is True
    assert info["user"] == "root" and info["group"] == "root"
    assert info["mode_octal"] == "755" and info["size"] == 4096
    assert info["inode"] == "2342"
    # 纳秒尾巴削掉，属性框里不该出现一排无意义数字
    assert info["mtime"] == "2026-11-08 15:45:00 +0800"
    assert info["stat_source"] == "stat"
    assert calls["timeouts"][0] == 10


def test_stat_symlink_target(monkeypatch):
    line = ("symbolic link\t777\tlrwxrwxrwx\t0\troot\t0\troot\t11\t"
            "2026-11-01 00:00:00.0 +0800\t2026-11-01 00:00:00.0 +0800\t"
            "2026-11-01 00:00:00.0 +0800\t9\t1\t'/current' -> '/models/qwen'")
    patch(monkeypatch, exec_out=line)
    assert tm.file_stat(1, "/current")["data"]["symlink_target"] == "/models/qwen"


def test_stat_falls_back_to_sftp(monkeypatch):
    patch(monkeypatch, sftp=FakeSFTP({"/data": ATTR_DIR}), exec_out="", exec_code=1)
    info = tm.file_stat(1, "/data")["data"]
    assert info["stat_source"] == "sftp" and info["is_dir"] is True
    assert info["mode_octal"] == "755" and info["size"] == 4096


def test_stat_missing(monkeypatch):
    patch(monkeypatch, sftp=FakeSFTP({}), exec_out="", exec_code=1)
    assert api_error(tm.file_stat, 1, "/nope").code == errors.FILE_NOT_FOUND


# ------------------------------------------------------------------ 目录大小
def test_du_returns_bytes(monkeypatch):
    client, calls = patch(monkeypatch, exec_out="2048\t/data\n")
    data = tm.file_du(1, "/data")["data"]
    assert data["size_kb"] == 2048 and data["size"] == 2048 * 1024
    assert calls["timeouts"][0] == tm.DU_TIMEOUT   # 独立连接 + 长超时，不占命令池
    assert client.closed is True


def test_du_failure_is_explicit(monkeypatch):
    patch(monkeypatch, exec_out="", exec_code=1)
    assert api_error(tm.file_du, 1, "/data").code == errors.VALIDATION_FAILED


# ------------------------------------------------------------------ 打包下载
def test_archive_rejects_root(monkeypatch):
    patch(monkeypatch)
    assert "根目录" in api_error(tm.download_archive, 1, "/").msg


def test_archive_requires_directory(monkeypatch):
    line = ("regular file\t644\t-rw-r--r--\t0\troot\t0\troot\t10\t"
            "2026-11-01 00:00:00.0 +0800\t2026-11-01 00:00:00.0 +0800\t"
            "2026-11-01 00:00:00.0 +0800\t5\t1\t'/a.txt'")
    patch(monkeypatch, exec_out=line)
    assert "只有目录" in api_error(tm.download_archive, 1, "/a.txt").msg


def test_archive_missing_target(monkeypatch):
    patch(monkeypatch, sftp=FakeSFTP({}), exec_out="", exec_code=1,
          by_prefix=[("command -v tar", (0, "/usr/bin/tar", ""))])
    assert api_error(tm.download_archive, 1, "/nope").code == errors.FILE_NOT_FOUND


async def _collect(resp):
    out = []
    async for chunk in resp.body_iterator:   # starlette 把同步迭代器包成异步生成器
        out.append(chunk)
    return out


def test_archive_streams_tgz(monkeypatch):
    log = []
    patch(monkeypatch, exec_out=DIR_STAT_LINE, stream_log=log)
    resp = tm.download_archive(1, "/data")
    assert resp.headers["content-disposition"] == (
        'attachment; filename="data.tar.gz"; filename*=UTF-8\'\'data.tar.gz')
    assert list(asyncio.run(_collect(resp))) == [b"gzbytes"]
    assert log == [f"tar -czf - -C / -- {shlex.quote('data')}"]  # 父目录打包，非绝对路径


def test_archive_utf8_name(monkeypatch):
    line = ("directory\t755\tdrwxr-xr-x\t0\troot\t0\troot\t4096\t"
            "2026-11-01 00:00:00.0 +0800\t2026-11-01 00:00:00.0 +0800\t"
            "2026-11-01 00:00:00.0 +0800\t5\t2\t'/模型 目录'")
    log = []
    patch(monkeypatch, exec_out=line, stream_log=log)
    resp = tm.download_archive(1, "/模型 目录")
    disp = resp.headers["content-disposition"]
    assert "filename*=UTF-8''%E6%A8%A1%E5%9E%8B%20%E7%9B%AE%E5%BD%95.tar.gz" in disp
    assert asyncio.run(_collect(resp)) == [b"gzbytes"]
    assert log[-1] == f"tar -czf - -C / -- {shlex.quote('模型 目录')}"


def test_archive_needs_tar(monkeypatch):
    patch(monkeypatch, exec_out=DIR_STAT_LINE,
          by_prefix=[("command -v tar", (1, "", ""))])
    assert "tar" in api_error(tm.download_archive, 1, "/data").msg


# ------------------------------------------------------------------ 重命名 / 移动
def test_rename_refuses_existing_target(monkeypatch):
    sftp = FakeSFTP({"/a": ATTR_FILE, "/b": ATTR_FILE})
    patch(monkeypatch, sftp=sftp)
    err = api_error(tm.rename_file, 1, tm.RenameReq(src="/a", dst="/b"))
    assert "不会被覆盖" in err.msg
    assert sftp.renamed == []


def test_rename_moves(monkeypatch):
    sftp = FakeSFTP({"/home/a.tar": ATTR_FILE})
    patch(monkeypatch, sftp=sftp)
    out = tm.rename_file(1, tm.RenameReq(src="/home/a.tar", dst="/home/archive/a.tar"))["data"]
    assert out["dst"] == "/home/archive/a.tar"
    assert sftp.renamed == [("/home/a.tar", "/home/archive/a.tar")]


def test_rename_rejects_root(monkeypatch):
    patch(monkeypatch)
    assert api_error(tm.rename_file, 1, tm.RenameReq(src="/", dst="/x")).code == errors.VALIDATION_FAILED


def test_rename_same_path_rejected(monkeypatch):
    patch(monkeypatch)
    assert api_error(tm.rename_file, 1, tm.RenameReq(src="/a", dst="/a")).code == errors.VALIDATION_FAILED


# ------------------------------------------------------------------ 权限
def test_chmod_octal_only(monkeypatch):
    sftp = FakeSFTP({"/x": ATTR_FILE})
    patch(monkeypatch, sftp=sftp)
    for bad in ("75x", "999", "12345", "", "u+x"):
        assert api_error(tm.chmod_file, 1, tm.ChmodReq(path="/x", mode=bad)).code == errors.VALIDATION_FAILED
    assert sftp.chmodded == []
    tm.chmod_file(1, tm.ChmodReq(path="/x", mode="755"))
    tm.chmod_file(1, tm.ChmodReq(path="/x", mode="1777"))
    assert sftp.chmodded == [("/x", 0o755), ("/x", 0o1777)]


# ------------------------------------------------------------------ 下载头
def test_disposition_ascii_and_utf8():
    assert tm._disposition("model.gguf") == (
        'attachment; filename="model.gguf"; filename*=UTF-8\'\'model.gguf')
    d = tm._disposition("模型.bin")
    assert 'filename="*.bin"' not in d          # 中文名不能落进 ASCII 回退名
    assert "UTF-8''%E6%A8%A1%E5%9E%8B.bin" in d

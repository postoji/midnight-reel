"""Range + GZip 共存。

不起真 main.app（会拉起摄像头、日程一堆线程），构造最小 Starlette app
只装这两个中间件，测的是同一份中间件类。
"""

import gzip
import re
import tempfile
import unittest
from pathlib import Path

import httpx
from starlette.applications import Starlette
from starlette.middleware.gzip import GZipMiddleware
from starlette.responses import FileResponse
from starlette.routing import Route

from main import _StripAcceptEncodingForMedia

# 可压缩的重复文本：Range 切出的 4096 字节必须超过 minimum_size 才会真触发 gzip，
# 用随机字节的话压不动，测试会因为「压了但变大所以没压」而假过。
PAYLOAD = (b"the quick brown fox jumps over the lazy dog. " * 2000)


def _build_app(*, with_strip: bool, media_file: Path):
    async def stream(request):
        return FileResponse(media_file, media_type="video/mp4")

    app = Starlette(routes=[Route("/api/cinema/stream/{vid}", stream)])
    # 和 main.py 同样的顺序：先 add GZip，再 add Strip，让 Strip 跑在外层
    app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=5)
    if with_strip:
        app.add_middleware(_StripAcceptEncodingForMedia)
    return app


class RangeTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.media = Path(self._tmp.name) / "movie.mp4"
        self.media.write_bytes(PAYLOAD)

    async def _get(self, headers, *, with_strip=True):
        app = _build_app(with_strip=with_strip, media_file=self.media)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            return await c.get("/api/cinema/stream/abc", headers=headers)


class TestRange(RangeTestCase):
    async def test_range_returns_206_with_content_range(self):
        r = await self._get({"Range": "bytes=0-4095"})
        self.assertEqual(r.status_code, 206)
        self.assertEqual(r.headers["content-range"], f"bytes 0-4095/{len(PAYLOAD)}")
        self.assertEqual(len(r.content), 4096)
        self.assertEqual(r.content, PAYLOAD[:4096])

    async def test_accept_ranges_advertised_on_full_request(self):
        """播放器靠这个头判断能不能拖进度条。"""
        r = await self._get({})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers.get("accept-ranges"), "bytes")

    async def test_mid_file_range(self):
        r = await self._get({"Range": "bytes=8192-12287"})
        self.assertEqual(r.status_code, 206)
        self.assertEqual(r.content, PAYLOAD[8192:12288])


class TestGzipInteraction(RangeTestCase):
    async def test_gzip_does_not_corrupt_range(self):
        r = await self._get({"Range": "bytes=0-4095", "Accept-Encoding": "gzip"})
        self.assertEqual(r.status_code, 206)
        self.assertNotIn("content-encoding", {k.lower() for k in r.headers})
        self.assertEqual(r.headers["content-range"], f"bytes 0-4095/{len(PAYLOAD)}")
        self.assertEqual(r.content, PAYLOAD[:4096])

    async def test_without_strip_middleware_gzip_would_corrupt(self):
        """反向对照。没有这条，上一条就是自我验证——它可能只是因为
        body 没到 minimum_size 而通过。

        断言的是那个具体的破坏形态：Content-Encoding: gzip 和
        Content-Range: bytes 0-4095/... 同时出现。播放器拿着描述原始字节的
        Range 去解压缩后的流，直接花屏或 DEMUXER_ERROR。
        """
        r = await self._get({"Range": "bytes=0-4095", "Accept-Encoding": "gzip"},
                            with_strip=False)
        self.assertEqual(r.status_code, 206)
        self.assertEqual(r.headers.get("content-encoding"), "gzip")
        self.assertEqual(r.headers["content-range"], f"bytes 0-4095/{len(PAYLOAD)}")
        # httpx 会自动解 gzip，所以拿 r.content 看不出问题；解出来确实是那 4096 字节，
        # 但播放器不会解——它只看 Content-Range 就按原始字节偏移去 demux。
        raw = await self._raw_body({"Range": "bytes=0-4095", "Accept-Encoding": "gzip"})
        self.assertNotEqual(len(raw), 4096, "没真压缩，这条对照没意义")
        self.assertEqual(gzip.decompress(raw), PAYLOAD[:4096])

    async def _raw_body(self, headers):
        """绕过 httpx 的自动解压，看线上真正发出去的字节。"""
        app = _build_app(with_strip=False, media_file=self.media)
        chunks = []
        scope = {
            "type": "http", "http_version": "1.1", "method": "GET",
            "path": "/api/cinema/stream/abc", "raw_path": b"/api/cinema/stream/abc",
            "query_string": b"", "root_path": "", "scheme": "http",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
            "client": ("127.0.0.1", 1), "server": ("t", 80),
        }

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(msg):
            if msg["type"] == "http.response.body":
                chunks.append(msg.get("body", b""))

        await app(scope, receive, send)
        return b"".join(chunks)

    async def test_strip_only_touches_cinema_stream_paths(self):
        """别把整站的 gzip 关掉——HTML/JS 该压还得压。"""
        async def page(request):
            from starlette.responses import PlainTextResponse
            return PlainTextResponse("x" * 5000)

        app = Starlette(routes=[Route("/page", page)])
        app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=5)
        app.add_middleware(_StripAcceptEncodingForMedia)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            r = await c.get("/page", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(r.headers.get("content-encoding"), "gzip")


class TestMiddlewareSourceOrder(unittest.TestCase):
    """顺序写反了功能静默失效，运行时测不出来（浏览器的 media stack 本来就发
    identity），只能静态查源码行号。"""

    def test_strip_registered_after_gzip(self):
        src = Path(__file__).with_name("main.py").read_text(encoding="utf-8")
        lines = src.splitlines()
        gzip_line = strip_line = None
        for i, line in enumerate(lines, 1):
            if re.search(r"add_middleware\(\s*GZipMiddleware", line):
                gzip_line = i
            if re.search(r"add_middleware\(\s*_StripAcceptEncodingForMedia", line):
                strip_line = i
        self.assertIsNotNone(gzip_line, "main.py 里找不到 GZipMiddleware 注册")
        self.assertIsNotNone(strip_line, "main.py 里找不到 _StripAcceptEncodingForMedia 注册")
        self.assertGreater(
            strip_line, gzip_line,
            "add_middleware 是 insert(0)，最后 add 的最先执行。"
            "Strip 要跑在 GZip 外层，源码里就必须写在 GZip 之后",
        )

    def test_stream_path_in_quiet_log_filter(self):
        """一部电影一次播放上千条 206 access log，不过滤会把日志冲掉。"""
        from main import _QuietCamFilter
        self.assertIn("/api/cinema/stream/", _QuietCamFilter._noisy)


if __name__ == "__main__":
    unittest.main()

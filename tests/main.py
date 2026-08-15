import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware


class _QuietCamFilter(logging.Filter):
    _noisy = {"/api/cinema/stream/"}

    def filter(self, record):  # noqa: A003
        try:
            return not any(path in record.getMessage() for path in self._noisy)
        except Exception:
            return True


class _StripAcceptEncodingForMedia:
    _noisy = ("/api/cinema/stream/",)

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            path = str(scope.get("path") or "")
            if any(path.startswith(prefix) for prefix in self._noisy):
                headers = [
                    (k, v) for k, v in scope.get("headers", [])
                    if k.lower() != b"accept-encoding"
                ]
                scope = dict(scope)
                scope["headers"] = headers
        await self.app(scope, receive, send)


app = FastAPI()
app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=5)
app.add_middleware(_StripAcceptEncodingForMedia)
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r".*",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

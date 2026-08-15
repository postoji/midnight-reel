import base64
import mimetypes
import os
from pathlib import Path

import httpx

from config import MODELS, UPLOADS_DIR

CLI_STATUS_PREFIX = "\x00STATUS"


def resolve_model_key(model_key: str) -> str:
    if model_key in MODELS:
        return model_key
    return "openai-compatible-text"


def _attachment_path(url: str) -> Path | None:
    text = str(url or "")
    if text.startswith("/uploads/"):
        rel = text[len("/uploads/"):].replace("\\", "/")
        path = UPLOADS_DIR / rel
        try:
            path.resolve().relative_to(UPLOADS_DIR.resolve())
        except Exception:
            return None
        return path
    return None


def _resolve_attachment_path(url: str) -> Path | None:
    return _attachment_path(url)


def build_multimodal_messages(history: list, *, include_audio: bool = False):
    messages = []
    for item in history or []:
        role = item.get("role", "user")
        content = item.get("content", "")
        parts = [{"type": "text", "text": str(content)}]
        for att in item.get("attachments") or []:
            path = _attachment_path(att)
            if not path or not path.is_file():
                continue
            mime = mimetypes.guess_type(path.name)[0] or "image/jpeg"
            b64 = base64.b64encode(path.read_bytes()).decode("ascii")
            parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
        messages.append({"role": role, "content": parts if len(parts) > 1 else str(content)})
    return messages


async def stream_ai(messages: list, model_key: str, temperature: float | None = None,
                    max_tokens: int | None = None, meta: dict | None = None):
    model_key = resolve_model_key(model_key)
    cfg = MODELS[model_key]
    base_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    api_key = os.environ.get("OPENAI_API_KEY", "")
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is required")
    payload = {
        "model": cfg.get("model"),
        "messages": messages,
        "temperature": temperature if temperature is not None else 0.7,
    }
    if max_tokens:
        payload["max_tokens"] = max_tokens
    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.post(
            f"{base_url}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json=payload,
        )
        resp.raise_for_status()
        data = resp.json()
    if meta is not None:
        meta.update(data.get("usage") or {})
    yield data["choices"][0]["message"].get("content") or ""


async def simple_ai_call(messages: list, model_key: str, temperature: float | None = None,
                         *, trace_label: str = "simple_ai_call") -> str:
    out = ""
    async for chunk in stream_ai(messages, model_key, temperature=temperature):
        if chunk.startswith(CLI_STATUS_PREFIX):
            continue
        out += chunk
    return out

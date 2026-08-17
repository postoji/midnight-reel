---
name: rose-cinema
description: Install, update, inspect, and explain the rose-cinema cinema module for any frontend/backend integration, including Bilibili/Youku/iQiyi official-page co-watching, floating danmaku, AI replies, and secret-scan checks.
---

# Rose Cinema

Use this skill when the user asks about installing, updating, testing, inspecting, or explaining the
rose-cinema一起看电影模块.

## What This Module Is

- This is a reusable cinema module with a backend service and a web UI.
- It is not tied to one specific host app.
- Frontends can point at the backend with `api_base` or `ROSE_CINEMA_API_BASE`.
- The backend can run standalone from this repository.

## Before Changing Anything

1. Inspect the real target project first. Do not assume the path exists.
2. Do not copy private runtime data:
   - `data/`
   - `settings.json`
   - `auth.json`
   - `chat.db`
   - `*.db`, `*.sqlite`, `*.sqlite3`
   - movies, subtitles, uploads, screenshots, model raw responses, chat logs
3. Do not start or stop any service unless the user explicitly asks.

## Running the Backend

From the repository root:

```powershell
python -m uvicorn main:app --host 0.0.0.0 --port 8080
```

If the user wants a different port or public access, make sure CORS and the frontend API base are
configured together.

## Frontend Integration

- Same-origin frontend: open `/cinema`.
- Split frontend/backend: open `/cinema?api_base=https://backend.example.com`.
- The page can also remember the backend in local storage.
- WebSocket access follows the same backend base unless `ws_base` is set explicitly.

## Official-Page Mode

- Do not bypass platform membership, DRM, anti-hotlinking, or official playback restrictions.
- `BV` and `av` links can use the official iframe/player.
- `ep`, `ss`, Youku, and iQiyi links should open the official page for legitimate playback.
- The floating danmaku window and the small send window provide the private-rose experience.

## Verification

Useful local checks:

```powershell
python -B -m unittest discover -s . -p "test_cinema*.py"
```

Secret/private-data scan before publishing:

```powershell
rg -n --hidden -g "!.git/**" "sk-|AIza|xoxb-|xoxp-|xoxa-|xoxr-|ghp_|Authorization|Bearer|OPENAI_API_KEY|SECRET_KEY|PASSWORD|api_key|apikey|token|auth.json|settings.json|chat.db" .
Get-ChildItem -Recurse -File | Where-Object { $_.Name -match '\.(db|sqlite|sqlite3|mp4|mkv|avi|mov|webm|srt|ass|vtt|jsonl)$' -or $_.FullName -match '\\data\\|settings\.json|auth\.json|chat\.db|model_raw_responses|uploads' } | Select-Object FullName, Length
```

Allowed scan hits include empty placeholders such as `.env.example`, environment variable names,
and code templates like `Authorization: Bearer {api_key}`. Real keys or private runtime files must
block publishing.

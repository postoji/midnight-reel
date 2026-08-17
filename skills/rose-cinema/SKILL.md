---
name: rose-cinema
description: Install, update, inspect, explain, and publish-check rose-cinema, a reusable co-watching cinema module with local library playback, Bilibili/Youku/iQiyi official-page companion mode, floating danmaku, AI replies, visual screen watching, and privacy-safe release checks.
---

# Rose Cinema Skill

Use this skill when the user wants to install, update, connect, explain, test, package, or audit
`rose-cinema` / “一起看电影”.

## Product Summary

`rose-cinema` is a reusable co-watching cinema module. It can run as a standalone FastAPI backend
with its own `/cinema` page, or be copied into another host project.

It provides:

- Local movie library scanning and playback.
- User danmaku, AI replies, and pre-generated companion danmaku.
- Bilibili, Youku, and iQiyi official-page co-watching.
- Floating danmaku and a small floating send window for official platform pages.
- Browser-authorized visual screen watching for no-subtitle scenes.
- Session notes and post-watch impressions for memory systems.

Key boundary: official platform videos remain on the official site. Do not bypass membership,
DRM, anti-hotlinking, platform playback restrictions, or download/proxy external video streams.

## First Response Pattern

When explaining it to a new user, start with this plain-language model:

> Local movies play inside rose-cinema. Bilibili/Youku/iQiyi membership content plays on the
> official page. rose-cinema adds the private danmaku, AI companionship, timing, and post-watch
> memory layer.

Then give the shortest path for their goal:

- Try it locally: run backend, open `/cinema`.
- Connect an existing frontend: use `api_base` or the page's backend setting box.
- Install into a host: run `install.py <host path>`, then include the router.
- Publish: run tests and secret/private-data scans first.

## Safety Rules

Before copying, committing, or publishing:

1. Inspect the real source and target paths.
2. Do not copy private runtime data:
   - `data/`
   - `settings.json`
   - `auth.json`
   - `chat.db`
   - `*.db`, `*.sqlite`, `*.sqlite3`
   - movie files, subtitles, uploads, screenshots, chat logs, model raw responses
3. Do not ask the user to paste API keys into chat.
4. Do not start, stop, or restart the user's service unless they explicitly ask.
5. For static HTML/CSS/JS changes, tell the user a page refresh is enough.
6. For backend routes, Python modules, startup config, DB migrations, or model/tool loading,
   tell the user a backend restart is normally required unless hot reload is confirmed.

## Run Standalone

From the repository root:

```powershell
pip install -r requirements.txt
python -m uvicorn main:app --host 0.0.0.0 --port 8080
```

Open:

```text
http://127.0.0.1:8080/cinema
```

## Connect a Frontend

Same-origin:

```text
/cinema
```

Split frontend/backend:

```text
/cinema?api_base=https://cinema.example.com
```

Explicit WebSocket base:

```text
/cinema?api_base=https://api.example.com&ws_base=wss://api.example.com
```

The page can also save the backend address in local storage through the “接入后端” box.

If cross-origin access is needed, configure `ROSE_CINEMA_CORS_ORIGINS` with the allowed frontend
origins.

## Install into a Host Project

Use:

```powershell
python install.py <path-to-host-project>
```

Then verify the host includes the cinema router. A typical FastAPI integration is:

```python
from routes.cinema import router as cinema_router

app.include_router(cinema_router)
```

Do not assume this exact placement is correct for every host. Match the host's existing route
registration style.

## Explain Official-Page Companion Mode

Use these points:

- Paste a Bilibili, Youku, or iQiyi link into the “官方平台在线陪看” input.
- Bilibili BV/av links can use the official embedded player when available.
- Bilibili ep/ss links, Youku links, and iQiyi links usually open official-page companion mode.
- The user watches on the official platform with their own account and membership.
- rose-cinema keeps local timing, danmaku, AI replies, floating windows, visual screen watching,
  and post-watch impressions.
- The “分P” number is for Bilibili multi-part videos; Youku and iQiyi normally keep it at `1`.

## Visual Screen Watching

When the user clicks “让寒骸看视频”, the browser asks them to choose a tab/window/screen.

Guide them to select only the video area/page they are comfortable sharing. The module sends
authorized frame snapshots to the backend for a vision-capable model. If no vision model is
configured, explain that text-only models cannot understand a no-subtitle picture by themselves.

## Environment Variables

- `AICC_MOVIES_DIR`: local movie library path.
- `AICC_CINEMA_MODEL_KEY`: vision/pre-generated danmaku model key.
- `AICC_CINEMA_TEXT_MODEL_KEY`: real-time text reply model key.
- `AICC_TEXT_MODEL`: default text model fallback.
- `AICC_VISION_MODEL`: default vision model fallback.
- `OPENAI_BASE_URL`: OpenAI-compatible API base.
- `OPENAI_API_KEY`: model API key.
- `ROSE_CINEMA_CORS_ORIGINS`: comma-separated allowed frontend origins.

## Verification

Run cinema tests:

```powershell
python -B -m unittest discover -s tests -p "test_cinema*.py"
```

Validate JSON manifests:

```powershell
python -m json.tool plugin.json
python -m json.tool .codex-plugin/plugin.json
```

Check staged files before committing:

```powershell
git status --short
git diff --cached --stat
git diff --cached --name-only
```

## Secret and Private-Data Scan

Before publishing:

```powershell
rg -n --hidden -g "!.git/**" "sk-|AIza|xoxb-|xoxp-|xoxa-|xoxr-|ghp_|Authorization|Bearer|OPENAI_API_KEY|SECRET_KEY|PASSWORD|api_key|apikey|token|auth.json|settings.json|chat.db" .
git ls-files data movies "*.db" "*.sqlite" "*.sqlite3" "*.jsonl" "*settings*.json" "*auth*.json" "*.mp4" "*.mkv" "*.srt" "*.ass"
```

Allowed hits include `.env.example`, docs mentioning environment variables, and code that reads
environment variables. Block publishing if a real secret, runtime database, media file, subtitle,
chat log, upload, screenshot, or private settings file appears.

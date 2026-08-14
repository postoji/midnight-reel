# rose-cinema

私有玫瑰的「一起看电影」插件。

它提供本地片库扫描、视频播放、铺底弹幕、用户弹幕、AI 实时回应、无字幕视觉主动弹幕、临时剧情摘要和观后感记忆写入。

## 功能

- `/cinema` 观影页面
- `/api/cinema/*` 后端 API
- 本地视频目录扫描，默认 `D:/Movies`
- 支持 `.mp4/.mkv/.avi/.mov/.webm` 等视频格式
- 支持 `.srt/.ass/.vtt` 字幕解析
- 不兼容视频可通过 ffmpeg 转换为 MP4 代理文件
- 支持预生成铺底弹幕
- 支持用户发弹幕后 AI 后台回应
- 无字幕影片可通过视觉模型定期看画面并主动发 `scene` 弹幕
- 观影结束后可写入一段观后感记忆

## 宿主要求

这是 `aion-chat` 功能插件，不是独立服务。宿主项目需要已有这些模块：

- `config`
- `database`
- `ai_providers`
- `ws`

宿主配置建议提供：

- `cinema_root`：片库目录，留空时默认 `D:/Movies`
- `cinema_model_key`：看画面/铺底弹幕用的模型，**无字幕影片必须选择支持视觉的模型**
- `cinema_text_model_key`：文字回应/观后感模型，留空时复用 `cinema_model_key`

## 安装到 aion-chat

在本仓库根目录执行：

```powershell
python install.py C:\Users\Administrator\AionsHome\aion-chat
```

安装脚本会复制电影相关模块和静态资源，但不会修改你的数据库、密钥、影片文件。

然后在宿主 `main.py` 中确认存在：

```python
from routes import cinema as cinema_routes
app.include_router(cinema_routes.router)

@app.get("/cinema")
async def cinema_page():
    return FileResponse(BASE_DIR / "static" / "cinema.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})
```

当前私有玫瑰主项目已经有这两段注册逻辑。

## 测试

在 `aion-chat` 根目录执行：

```powershell
python -B -m unittest discover -s . -p "test_cinema*.py"
```

或者单独验证无字幕主动弹幕：

```powershell
python -B -m unittest test_cinema_scene_comment
```

## 隐私

本仓库不应提交：

- `data/`
- `settings.json`
- `chat.db`
- API key
- 真实影片和字幕文件
- 观影记录、聊天记录、记忆库

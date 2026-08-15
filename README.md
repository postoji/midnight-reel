# rose-cinema

私有玫瑰的「一起看电影」插件。

它提供本地片库扫描、视频播放、铺底弹幕、用户弹幕、AI 实时回应、无字幕视觉主动弹幕、临时剧情摘要和观后感记忆写入。新版还支持 B 站官方页面陪看：不解析、不搬运、不抓取会员视频流，只打开官方页面，并用私有玫瑰的桌面悬浮弹幕和发送浮窗陪看。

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
- B 站 `BV/av` 链接使用官方 iframe 播放器
- B 站 `ep/ss` 影视链接进入官方页面陪看模式，避免外链试看限制
- Windows 透明悬浮弹幕窗显示私有玫瑰弹幕
- 桌面发送浮窗支持在 B 站官方页旁发弹幕
- 悬浮窗可从私有玫瑰页面强制关闭
- 观影结束后可写入一段观后感记忆

## B 站官方页陪看

1. 在 `/cinema` 粘贴 B 站链接。
2. 如果是番剧/影视 `ep` 或 `ss` 链接，页面会进入「官方页面陪看」。
3. 点「打开 B 站并悬浮弹幕」。
4. 在 B 站官方页看正版全片；私有玫瑰会打开一个桌面悬浮弹幕窗和一个小发送条。
5. 要让寒骸看画面，需要回到私有玫瑰页面点「让寒骸看 B 站页」，并在浏览器屏幕共享弹窗里选择正在播放的 B 站页面。

说明：本插件不绕过 B 站会员、DRM 或反盗链，不下载、不转存、不代理 B 站视频流。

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

Windows 悬浮弹幕窗使用标准库 `tkinter`，鼠标穿透能力依赖 `pywin32`。当前默认不启用鼠标穿透，优先保证可关闭、可拖动。

## 安装到 aion-chat

在本仓库根目录执行：

```powershell
python install.py C:\Users\Administrator\AionsHome\aion-chat
```

安装脚本会复制电影相关模块、静态资源、桌面悬浮窗脚本和测试，并会对 `auth.py` 做窄补丁，让本机悬浮窗可以轮询/发送弹幕。它不会复制你的数据库、密钥、影片文件或字幕文件。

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

或者单独验证 B 站和悬浮弹幕：

```powershell
python -B -m unittest test_cinema_bilibili test_cinema_overlay test_cinema_ui
```

## 隐私

本仓库不应提交：

- `data/`
- `settings.json`
- `chat.db`
- API key
- 真实影片和字幕文件
- 观影记录、聊天记录、记忆库

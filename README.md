# rose-cinema｜一起看电影

把“私有玫瑰的一起看电影”接进任意前端或宿主项目：本地片库、官方平台陪看、弹幕、AI 回应、视觉陪看和观后感记忆都在这里。

它适合两种用法：

- 直接作为一个独立影院后端运行，然后打开自带的 `/cinema` 页面。
- 复制到已有 FastAPI/前端项目里，让你自己的页面接入影院能力。

## 你能用它做什么

- **本地电影一起看**：扫描本地片库，播放 MP4/MKV 等影片。
- **官方平台陪看**：粘贴 B 站、优酷、爱奇艺链接，在官方页面合法播放，rose-cinema 负责陪看弹幕和 AI 互动。
- **弹幕和聊天侧栏**：你发的弹幕会飞过画面，也会留在右侧记录里。
- **AI 实时回应**：AI 可以对你的弹幕、当前片段、字幕或画面作轻量回应。
- **无字幕视觉陪看**：没有字幕时，可以授权浏览器共享视频画面，让支持视觉的模型看截图后陪你聊剧情。
- **悬浮弹幕窗**：看官方页面时，用悬浮窗把私有玫瑰弹幕带到官方播放器旁边。
- **观后感记忆**：观影结束后写一段观后感，方便你的宿主项目存进记忆系统。
- **桌面端友好页面**：电脑浏览器里是宽版控制台，手机宽度会自动回到紧凑布局。

## 5 分钟跑起来

准备 Python 环境后，在仓库根目录运行：

```powershell
pip install -r requirements.txt
python -m uvicorn main:app --host 0.0.0.0 --port 8080
```

打开：

```text
http://127.0.0.1:8080/cinema
```

如果你只是在本机试用，打开这个页面就够了。

## 页面怎么用

### 1. 看本地片库

1. 把电影文件放进片库目录。
2. 打开 `/cinema`。
3. 点右侧的“扫描片库”。
4. 在影片卡片上点“开始观影”。

片库目录由环境变量 `AICC_MOVIES_DIR` 控制；不设置时使用项目默认目录。

### 2. 看 B 站、优酷、爱奇艺

1. 在“官方平台在线陪看”输入框粘贴链接。
2. B 站多 P 视频可以调整旁边的“分P”；优酷和爱奇艺保持 `1` 就行。
3. 点“陪看”。
4. 如果进入官方页面陪看模式，点“打开优酷/爱奇艺/B 站并悬浮弹幕”。
5. 在官方页面正常登录、正常播放会员内容。

rose-cinema 不解析会员视频流，不绕过平台限制，不下载、不转存、不代理外链视频。它只做本地陪看、弹幕、计时、AI 回应和观后感。

### 3. 让 AI 看画面

在播放页点“让寒骸看视频”后，浏览器会要求你选择要共享的页面或窗口。

推荐选择：

- 看本地电影：选择当前 rose-cinema 页面。
- 看官方平台：选择正在播放视频的浏览器标签页。

授权后，前端会间隔抽取画面截图发给后端分析。请只共享你愿意让 AI 看到的画面。

## 接入到你的前端

同源部署时直接打开：

```text
/cinema
```

前后端分离时，在 URL 里指定后端：

```text
/cinema?api_base=https://cinema.example.com
```

也可以在页面的“接入后端”输入框里保存地址。保存后会写入浏览器本地存储，下次自动使用。

WebSocket 默认跟随 `api_base`；如果你需要单独指定：

```text
/cinema?api_base=https://api.example.com&ws_base=wss://api.example.com
```

后端跨域来源可用 `ROSE_CINEMA_CORS_ORIGINS` 配置。

## 安装到现有宿主项目

如果你想把影院模块复制进已有 FastAPI 宿主：

```powershell
python install.py <你的宿主项目路径>
```

安装脚本会复制影院后端、静态页面和测试文件，并尝试给悬浮弹幕的本地接口补 auth allow-list。

安装后请确认宿主项目已经 include 影院路由。典型方式是在宿主 `main.py` 里引入并挂载：

```python
from routes.cinema import router as cinema_router

app.include_router(cinema_router)
```

不同宿主的路由组织可能不同，请按你项目原有风格接入。

## 常用环境变量

| 变量 | 用途 |
| --- | --- |
| `AICC_MOVIES_DIR` | 本地片库目录 |
| `AICC_CINEMA_MODEL_KEY` | 视觉/铺底弹幕模型 |
| `AICC_CINEMA_TEXT_MODEL_KEY` | 实时文字回应模型 |
| `AICC_TEXT_MODEL` | 默认文字模型兜底 |
| `AICC_VISION_MODEL` | 默认视觉模型兜底 |
| `OPENAI_BASE_URL` | OpenAI 兼容接口地址 |
| `OPENAI_API_KEY` | 模型 API Key |
| `ROSE_CINEMA_CORS_ORIGINS` | 允许跨域访问的前端来源 |

不要把真实 key 写进仓库。建议用系统环境变量、宿主项目的私有配置或部署平台的 secret 管理。

## 官方平台陪看的边界

这个项目的官方平台陪看是“合法播放 + 本地陪伴层”：

- 不绕过会员权限。
- 不破解 DRM。
- 不抓取受保护视频流。
- 不搬运、不下载、不转存平台内容。
- 用户仍然在 B 站、优酷、爱奇艺官方页面观看。
- rose-cinema 只负责弹幕、计时、视觉授权、AI 陪聊和观后感。

## 隐私和发布前检查

仓库只应该包含代码、静态页面、测试和说明文件。不要提交：

- `data/`
- `settings.json`
- `auth.json`
- `chat.db`
- `*.db`、`*.sqlite`、`*.sqlite3`
- 真实 API key
- 影片、字幕、截图、上传文件
- 观影记录、聊天记录、模型原始响应

发布前建议运行：

```powershell
rg -n --hidden -g "!.git/**" "sk-|AIza|xoxb-|xoxp-|xoxa-|xoxr-|ghp_|Authorization|Bearer|OPENAI_API_KEY|SECRET_KEY|PASSWORD|api_key|apikey|token|auth.json|settings.json|chat.db" .
git ls-files data movies "*.db" "*.sqlite" "*.sqlite3" "*.jsonl" "*settings*.json" "*auth*.json" "*.mp4" "*.mkv" "*.srt" "*.ass"
```

`.env.example`、README 和代码里出现的环境变量名是正常的；真实密钥或私人运行数据必须挡住发布。

## 测试

```powershell
python -B -m unittest discover -s tests -p "test_cinema*.py"
```

如果你把模块安装进宿主项目，也建议在宿主项目里跑一遍对应的 `test_cinema*.py`。

## 一句话记住

本地电影在 rose-cinema 里看；平台会员内容在官方页面看；rose-cinema 把弹幕、AI 陪聊和观后感带过去。

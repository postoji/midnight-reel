# rose-cinema

私有玫瑰的一起看电影模块，前后端都可以独立接入。

它包含：

- 本地片库扫描
- 视频播放
- 铺底弹幕和用户弹幕
- AI 实时回应
- 无字幕视觉主动弹幕
- 临时剧情摘要
- 观后感记忆写入
- B 站官方页陪看
- 优酷官方页陪看
- 爱奇艺官方页陪看
- 桌面悬浮弹幕窗和发送浮窗

## 前端接入

默认同源访问后端。

如果前端和后端分离，直接给页面传后端地址即可：

```text
/cinema?api_base=https://cinema.example.com
```

也可以在页面里的“接入后端”输入框里保存，之后会记住。

## 后端运行

```powershell
python -m uvicorn main:app --host 0.0.0.0 --port 8080
```

或者直接打开：

```text
http://127.0.0.1:8080/cinema
```

## 官方平台陪看

1. 在 `/cinema` 粘贴 B 站、优酷或爱奇艺链接。
2. `BV/av` 链接会走官方播放器。
3. `ep/ss`、优酷、爱奇艺电视剧链接会进入官方页面陪看模式。
4. 私有玫瑰会保留悬浮弹幕、发送浮窗和观后感。

说明：

- 不绕过会员
- 不碰 DRM
- 不抓取视频流
- 不转存外链视频

## 环境变量

- `AICC_MOVIES_DIR`
- `AICC_CINEMA_MODEL_KEY`
- `AICC_CINEMA_TEXT_MODEL_KEY`
- `AICC_TEXT_MODEL`
- `AICC_VISION_MODEL`
- `OPENAI_BASE_URL`
- `OPENAI_API_KEY`
- `ROSE_CINEMA_CORS_ORIGINS`

## 安装到现有项目

`install.py` 仍然保留，用来把影院后端模块复制到现有宿主项目里。

```powershell
python install.py <你的宿主项目路径>
```

如果你只是想独立使用，直接运行本仓库的后端就行，不必安装到别的项目。

## 测试

```powershell
python -B -m unittest discover -s . -p "test_cinema*.py"
```

## 隐私

本仓库不应提交：

- `data/`
- `settings.json`
- `chat.db`
- 真实 API key
- 真实影片文件
- 字幕文件
- 观影记录和聊天记录

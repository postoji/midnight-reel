# AI Cinema Companion

本地 AI 观影伴侣。它扫描本地影片和字幕，在浏览器里播放电影，并支持：

- 本地片库扫描
- SRT/VTT 字幕解析
- AI 铺底弹幕
- 用户弹幕与 AI 实时回应
- AI 有感弹幕
- 会话级临时剧情摘要

临时剧情摘要只写入本地 SQLite，不进入长期记忆。本项目不包含任何影片资源。

## 当前功能

- 扫描本地电影目录
- 识别同名 SRT/VTT 字幕
- 浏览器内播放本地影片
- 保存用户弹幕和 AI 弹幕
- 根据字幕生成 AI 铺底弹幕
- 用户发弹幕后，AI 结合当前台词和临时剧情摘要回复
- AI 根据台词、画面和互动评分，只有“有感觉”时才主动发有感弹幕
- 自动维护本场观影的临时剧情摘要，用于讨论前后剧情
- 通过 WebSocket 实时推送弹幕、生成进度和转码状态
- 对 MKV/AVI 等格式提供 ffmpeg 转 MP4 代理播放能力

## 完整版目标

这个项目最终想做的不只是“AI 生成弹幕”，而是一个真正能陪你看电影的本地观影伙伴：

- 它能看见当前画面，理解台词和镜头变化。
- 它不会定时刷存在感，而是在被剧情、画面或你的反应触动时才说话。
- 它能记住本场电影已经发生过什么，用临时剧情摘要和你讨论伏笔、人物动机和前后呼应。
- 它能区分四种弹幕：影片铺底、用户弹幕、AI 回复、AI 主动有感。
- 它能把剧情摘要控制在当前观影会话里，不污染长期记忆。
- 它能在你重看同一部电影时复用影片级铺底弹幕，同时保留每次观影自己的互动记录。
- 它能根据字幕、抽帧、转码和播放进度，在本地完成一套完整的 AI 观影体验。

更进一步的完整版可以支持：

- 多供应商模型配置
- 更细的场景变化检测
- 人物关系和悬念线索追踪
- 多人同步观影房间
- 移动端/电视端适配
- 可选的长期观影日记
- 插件化 AI provider
- 更完整的隐私控制和数据导出

## 快速开始

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
```

编辑 `.env`，填入 `OPENAI_API_KEY`。把影片放进 `movies/`，然后启动：

```bash
uvicorn main:app --reload
```

打开：

```text
http://127.0.0.1:8000/cinema
```

## 配置

默认使用 OpenAI 兼容接口：

```text
OPENAI_API_KEY=你的 key
OPENAI_BASE_URL=https://api.openai.com/v1
AICC_TEXT_MODEL=gpt-4.1-mini
AICC_VISION_MODEL=gpt-4.1
AICC_MOVIES_DIR=./movies
```

如果你的供应商兼容 `/chat/completions`，修改 `OPENAI_BASE_URL` 和模型名即可。

## 隐私

- 影片文件不会上传到本项目服务器之外。
- 有感弹幕会把抽取的少量画面帧发送给你配置的模型供应商。
- 数据库默认写在 `data/cinema.db`。
- `data/` 和 `movies/` 默认不会提交到 Git。

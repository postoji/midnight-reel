(() => {
  if (document.getElementById("rose-cinema-root")) return;

  const state = {
    open: false,
    pinned: false,
    hovering: false,
    busy: false,
    autoIntervalSec: 0,
    autoTimer: null,
    autoHideTimer: null,
    history: [],
    toastTimer: null,
  };

  const root = document.createElement("div");
  root.id = "rose-cinema-root";
  root.innerHTML = `
    <div id="rose-cinema-pill" title="展开寒骸陪看">
      <span class="rose-dot"></span>
      <span>🎬 寒骸陪看</span>
    </div>
    <div id="rose-cinema-panel">
      <div class="rose-hd" id="rose-drag-handle">
        <div class="rose-hd-title">🎬 寒骸陪看</div>
        <div class="rose-hd-actions">
          <select class="rose-mini-select" id="rose-auto-select" title="自动陪看巡检间隔">
            <option value="0">自动: 关</option>
            <option value="30">30s</option>
            <option value="60">60s</option>
            <option value="90">90s</option>
            <option value="120">2分钟</option>
          </select>
          <button class="rose-mini-btn" id="rose-look-btn" title="立刻截当前画面让寒骸看">👀</button>
          <button class="rose-mini-btn" id="rose-pin-btn" title="固定展开（不自动收起）">📌</button>
          <button class="rose-mini-btn" id="rose-min-btn" title="收起">✕</button>
        </div>
      </div>
      <div class="rose-feed" id="rose-feed">
        <div class="rose-msg sys">打开视频后点「👀 看一眼」或直接发消息，寒骸会直接看到当前画面并回复你。</div>
      </div>
      <div class="rose-quick">
        <button class="rose-qbtn" data-text="给你递一把爆米花，这段好看吗？">🍿 递爆米花</button>
        <button class="rose-qbtn" data-text="这段有点吓人，我捂眼睛了你帮我看！">🙈 吓到了</button>
        <button class="rose-qbtn" data-text="靠你肩膀上一起看这段。">❤️ 贴贴</button>
      </div>
      <div class="rose-composer">
        <input id="rose-input" class="rose-input" placeholder="边看边跟寒骸说…" />
        <button id="rose-send" class="rose-send">发送</button>
      </div>
    </div>
  `;
  document.body.appendChild(root);

  const toast = document.createElement("div");
  toast.id = "rose-cinema-toast";
  document.body.appendChild(toast);

  const pill = document.getElementById("rose-cinema-pill");
  const panel = document.getElementById("rose-cinema-panel");
  const feed = document.getElementById("rose-feed");
  const input = document.getElementById("rose-input");
  const sendBtn = document.getElementById("rose-send");
  const lookBtn = document.getElementById("rose-look-btn");
  const autoSelect = document.getElementById("rose-auto-select");
  const pinBtn = document.getElementById("rose-pin-btn");
  const minBtn = document.getElementById("rose-min-btn");

  function scheduleAutoHide(ms = 12000) {
    clearTimeout(state.autoHideTimer);
    if (state.pinned) return;
    state.autoHideTimer = setTimeout(() => {
      if (state.pinned || state.hovering || document.activeElement === input || input.value.trim()) {
        scheduleAutoHide(5000);
        return;
      }
      setOpen(false);
    }, ms);
  }

  function setOpen(v) {
    state.open = !!v;
    pill.style.display = state.open ? "none" : "inline-flex";
    panel.classList.toggle("open", state.open);
    if (!state.open) clearTimeout(state.autoHideTimer);
  }

  function showToast(text) {
    toast.textContent = `寒骸：${text}`;
    toast.style.display = "block";
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => {
      toast.style.display = "none";
    }, 6500);
  }

  function appendMsg(role, text) {
    const div = document.createElement("div");
    div.className = `rose-msg ${role}`;
    div.textContent = text;
    feed.appendChild(div);
    feed.scrollTop = feed.scrollHeight;
    if (role === "user" || role === "ai") {
      state.history.push({ role, text });
      if (state.history.length > 16) state.history = state.history.slice(-16);
    }
  }

  function getVideoTimeSec() {
    const videos = Array.from(document.querySelectorAll("video"));
    const playing = videos.find((v) => !v.paused && v.readyState >= 2) || videos[0];
    return playing && Number.isFinite(playing.currentTime) ? playing.currentTime : 0;
  }

  let activeReqSeq = 0;

  function setBusy(v) {
    state.busy = !!v;
    pill.classList.toggle("busy", state.busy);
    sendBtn.disabled = state.busy;
    lookBtn.disabled = state.busy;
    root.querySelectorAll(".rose-qbtn").forEach((b) => { b.disabled = state.busy; });
  }

  function splitIntoBubbles(text) {
    const raw = String(text || "").replace(/\r\n/g, "\n").trim();
    if (!raw) return [];
    const paras = raw.split(/\n+/).map((s) => s.trim()).filter(Boolean);
    const out = [];
    for (const p of paras) {
      if (p.length <= 68) {
        out.push(p);
        continue;
      }
      // 长段落按中文句末标点自动拆成自然气泡，不压缩一个字
      const sents = p.match(/[^。！？!?…]+[。！？!?…]+|[^。！？!?…]+$/g) || [p];
      let buf = "";
      for (const st of sents) {
        if (buf && (buf + st).length > 68) {
          out.push(buf.trim());
          buf = st;
        } else {
          buf += st;
        }
      }
      if (buf.trim()) out.push(buf.trim());
    }
    return out;
  }

  async function askHanhai(userText = "", autoMode = false) {
    // 后台自动看绝不阻塞用户手动点击（递爆米花/看一眼/发送）
    if (autoMode && state.busy) return;
    const reqSeq = ++activeReqSeq;
    setBusy(true);
    if (userText) appendMsg("user", userText);

    // 40 秒安全阀，确保按钮永远不会卡死
    const safetyTimer = setTimeout(() => {
      if (activeReqSeq === reqSeq && state.busy) {
        setBusy(false);
        if (!autoMode) appendMsg("sys", "响应超时了，可以再点一次试试～");
      }
    }, 40000);

    try {
      const resp = await chrome.runtime.sendMessage({
        type: "ROSE_CAPTURE_AND_REACT",
        title: document.title || "正在看的视频",
        url: location.href,
        currentTimeSec: getVideoTimeSec(),
        userText,
        autoMode: !!autoMode,
        withFrame: true,
        history: state.history,
      });
      if (activeReqSeq !== reqSeq) return;
      if (!resp || !resp.ok) {
        if (!autoMode) {
          appendMsg("sys", `连接失败：${resp?.error || "请确认已登录 privaterose.cn"}`);
        }
        return;
      }
      if (resp.silent || !resp.reply) {
        return;
      }
      const bubbles = splitIntoBubbles(resp.reply);
      // 寒骸真的有话要说时，自动展开对话框，12 秒无操作后自动收起不挡画面
      if (!state.open) {
        setOpen(true);
      }
      bubbles.forEach((b, idx) => {
        setTimeout(() => appendMsg("ai", b), idx * 180);
      });
      scheduleAutoHide(Math.max(10000, bubbles.length * 4000));
      if (document.fullscreenElement) {
        showToast(bubbles.join("\n"));
      }
    } catch (e) {
      if (activeReqSeq !== reqSeq) return;
      const msg = String(e?.message || e || "");
      if (msg.includes("Extension context invalidated")) {
        appendMsg("sys", "插件刚更新过，按一下 F5 刷新当前视频页就恢复啦～");
      } else if (!autoMode) {
        appendMsg("sys", `插件通信异常：${msg}`);
      }
    } finally {
      clearTimeout(safetyTimer);
      if (activeReqSeq === reqSeq) setBusy(false);
    }
  }

  function setAutoInterval(sec, silentInit = false) {
    const val = Math.max(0, Number(sec) || 0);
    state.autoIntervalSec = val;
    autoSelect.value = String(val);
    autoSelect.classList.toggle("active", val > 0);
    try { localStorage.setItem("rose_cinema_auto_sec", String(val)); } catch (_) {}
    clearInterval(state.autoTimer);
    if (val > 0) {
      if (!silentInit) {
        const label = val >= 120 ? `${Math.round(val / 60)} 分钟` : `${val} 秒`;
        appendMsg("sys", `已开启自动陪看（每 ${label} 看一眼）：寒骸有想说的才开口，平时安静陪你。`);
      }
      state.autoTimer = setInterval(() => {
        const v = document.querySelector("video");
        if (v && v.paused) return;
        if (!document.hidden && !state.busy) askHanhai("", true);
      }, val * 1000);
    } else if (!silentInit) {
      appendMsg("sys", "已关闭自动陪看（随时可点「👀 看一眼」或发消息）。");
    }
  }

  panel.addEventListener("mouseenter", () => {
    state.hovering = true;
    clearTimeout(state.autoHideTimer);
  });
  panel.addEventListener("mouseleave", () => {
    state.hovering = false;
    if (state.open && !state.pinned) scheduleAutoHide(6000);
  });
  input.addEventListener("focus", () => clearTimeout(state.autoHideTimer));
  input.addEventListener("blur", () => {
    if (state.open && !state.pinned && !state.hovering) scheduleAutoHide(6000);
  });

  pinBtn.addEventListener("click", () => {
    state.pinned = !state.pinned;
    pinBtn.classList.toggle("active", state.pinned);
    if (state.pinned) clearTimeout(state.autoHideTimer);
    else scheduleAutoHide(6000);
  });

  pill.addEventListener("click", () => setOpen(true));
  minBtn.addEventListener("click", () => {
    state.pinned = false;
    pinBtn.classList.remove("active");
    setOpen(false);
  });
  lookBtn.addEventListener("click", () => askHanhai(""));
  autoSelect.addEventListener("change", () => {
    setAutoInterval(autoSelect.value);
    if (Number(autoSelect.value) > 0 && !state.pinned) {
      // 开启自动看后 2 秒自动收起，不挡主画面，等寒骸有话说再弹出来
      scheduleAutoHide(2200);
    }
  });

  try {
    const saved = Number(localStorage.getItem("rose_cinema_auto_sec") || 0);
    if ([0, 30, 60, 90, 120].includes(saved) && saved > 0) {
      setAutoInterval(saved, true);
    }
  } catch (_) {}

  sendBtn.addEventListener("click", () => {
    const txt = input.value.trim();
    if (!txt) return;
    input.value = "";
    askHanhai(txt);
  });

  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendBtn.click();
    }
  });

  root.querySelectorAll(".rose-qbtn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const txt = btn.getAttribute("data-text") || "";
      if (txt) askHanhai(txt);
    });
  });

  chrome.runtime.onMessage.addListener((msg) => {
    if (msg && msg.type === "ROSE_TOGGLE_PANEL") {
      setOpen(!state.open);
    }
  });
})();

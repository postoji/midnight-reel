const DEFAULT_BASE_URL = "http://127.0.0.1:8080";

chrome.action.onClicked.addListener(async (tab) => {
  if (!tab?.id) return;
  try {
    await chrome.tabs.sendMessage(tab.id, { type: "ROSE_TOGGLE_PANEL" });
  } catch (e) {
    // 非预设视频站时按需注入
    try {
      await chrome.scripting.insertCSS({ target: { tabId: tab.id }, files: ["overlay.css"] });
      await chrome.scripting.executeScript({ target: { tabId: tab.id }, files: ["content.js"] });
    } catch (_) {}
  }
});

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (!msg || msg.type !== "ROSE_CAPTURE_AND_REACT") return;

  (async () => {
    try {
      const store = await chrome.storage.local.get(["roseBaseUrl"]);
      const baseUrl = (store.roseBaseUrl || DEFAULT_BASE_URL).replace(/\/+$/, "");

      let imageDataUrl = "";
      if (msg.withFrame !== false && sender?.tab?.windowId !== undefined) {
        try {
          imageDataUrl = await chrome.tabs.captureVisibleTab(sender.tab.windowId, {
            format: "jpeg",
            quality: 65,
          });
        } catch (capErr) {
          console.warn("[RoseCinema] captureVisibleTab failed:", capErr);
        }
      }

      const ctrl = new AbortController();
      const timer = setTimeout(() => ctrl.abort(), 35000);
      let resp;
      try {
        resp = await fetch(`${baseUrl}/api/cinema/companion-watch`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          credentials: "include",
          signal: ctrl.signal,
          body: JSON.stringify({
            title: msg.title || "",
            url: msg.url || "",
            current_time_sec: Number(msg.currentTimeSec || 0),
            user_text: msg.userText || "",
            auto_mode: !!msg.autoMode,
            image_data_url: imageDataUrl,
            history: Array.isArray(msg.history) ? msg.history.slice(-8) : [],
          }),
        });
      } finally {
        clearTimeout(timer);
      }

      if (!resp.ok) {
        const errText = await resp.text().catch(() => "");
        throw new Error(`HTTP ${resp.status} ${errText.slice(0, 120)}`);
      }
      const data = await resp.json();
      sendResponse({ ok: true, ...data });
    } catch (err) {
      sendResponse({ ok: false, error: String(err?.message || err || "请求失败") });
    }
  })();

  return true; // keep channel open for async response
});

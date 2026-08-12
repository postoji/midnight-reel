function $(id) {
  return document.getElementById(id);
}

function escHtml(text) {
  return String(text == null ? '' : text)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

async function api(method, url, body, opts) {
  opts = opts || {};
  var controller = new AbortController();
  var timer = setTimeout(function () { controller.abort(); }, opts.timeoutMs || 30000);
  try {
    var res = await fetch(url, {
      method: method,
      headers: body == null ? {} : { 'Content-Type': 'application/json' },
      body: body == null ? undefined : JSON.stringify(body),
      signal: controller.signal
    });
    var text = await res.text();
    var data = text ? JSON.parse(text) : {};
    if (!res.ok) throw new Error(data.detail || data.error || res.statusText);
    return data;
  } finally {
    clearTimeout(timer);
  }
}

function showToast(text) {
  var el = $('toast');
  if (!el) {
    el = document.createElement('div');
    el.id = 'toast';
    el.style.cssText = 'position:fixed;left:50%;bottom:24px;transform:translateX(-50%);z-index:9999;background:rgba(0,0,0,.78);color:#fff;padding:8px 12px;border-radius:8px;font-size:13px;max-width:80vw;';
    document.body.appendChild(el);
  }
  el.textContent = text;
  el.style.display = '';
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(function () { el.style.display = 'none'; }, 2600);
}

function connectCommonWS(onMessage) {
  var proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  var ws = new WebSocket(proto + '//' + location.host + '/ws');
  ws.onmessage = function (ev) {
    try { onMessage(JSON.parse(ev.data)); } catch (e) {}
  };
  ws.onclose = function () {
    setTimeout(function () { connectCommonWS(onMessage); }, 2000);
  };
  return ws;
}

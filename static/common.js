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

function getCinemaApiBase() {
  try {
    var qs = new URLSearchParams(location.search);
    var queryBase = qs.get('api_base') || qs.get('api') || '';
    var stored = localStorage.getItem('rose-cinema.apiBase') || '';
    return String(window.ROSE_CINEMA_API_BASE || queryBase || stored || '').trim().replace(/\/+$/, '');
  } catch (e) {
    return String(window.ROSE_CINEMA_API_BASE || '').trim().replace(/\/+$/, '');
  }
}

function setCinemaApiBase(base) {
  var value = String(base == null ? '' : base).trim().replace(/\/+$/, '');
  if (value) localStorage.setItem('rose-cinema.apiBase', value);
  else localStorage.removeItem('rose-cinema.apiBase');
  window.ROSE_CINEMA_API_BASE = value;
  return value;
}

function resolveCinemaUrl(url) {
  var text = String(url || '');
  if (/^https?:\/\//i.test(text) || /^wss?:\/\//i.test(text) || text.startsWith('blob:')) return text;
  var base = getCinemaApiBase();
  if (!base) return text;
  if (text.startsWith('/')) return base + text;
  return base + '/' + text;
}

async function api(method, url, body, opts) {
  opts = opts || {};
  var controller = new AbortController();
  var timer = setTimeout(function () { controller.abort(); }, opts.timeoutMs || 30000);
  try {
    url = resolveCinemaUrl(url);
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
  var base = getCinemaApiBase();
  var wsBase = String(window.ROSE_CINEMA_WS_BASE || '').trim().replace(/\/+$/, '');
  if (!wsBase && base) {
    if (base.startsWith('https://')) wsBase = 'wss://' + base.slice(8);
    else if (base.startsWith('http://')) wsBase = 'ws://' + base.slice(7);
  }
  if (!wsBase) {
    wsBase = (location.protocol === 'https:' ? 'wss:' : 'ws:') + '//' + location.host;
  }
  var ws = new WebSocket(wsBase.replace(/\/+$/, '') + '/ws');
  ws.onmessage = function (ev) {
    try { onMessage(JSON.parse(ev.data)); } catch (e) {}
  };
  ws.onclose = function () {
    setTimeout(function () { connectCommonWS(onMessage); }, 2000);
  };
  return ws;
}

/* 弹幕渲染引擎。
   核心：弹幕位置只是 video.currentTime 的纯函数，不维护任何自增状态。
   暂停、拖进度条、倍速、切后台再回来——全部自动正确，不需要同步逻辑。 */
(function (global) {
  'use strict';

  var TRAVEL_SEC = 8;        // 一条弹幕从右飞到左的时长
  var MAX_ON_SCREEN = 40;    // 同屏上限，超了优先丢 pregen
  var LANE_HEIGHT = 30;
  var LANE_GAP = 4;

  function CinemaDanmaku(video, layer) {
    this.video = video;
    this.layer = layer;
    this.items = [];          // 全量弹幕，按 t_sec 升序
    this.seen = Object.create(null);
    this.nodes = Object.create(null);   // id -> {el, width, lane}
    this.lanes = [];          // lane -> 该轨道上最后一条的 {t_sec, width}
    this.running = false;
    this._raf = 0;
    this._box = { w: 0, h: 0, left: 0, top: 0 };
    this._onResize = this.measure.bind(this);
  }

  CinemaDanmaku.prototype.measure = function () {
    // 贴视频的实际渲染区，不是容器：竖屏时视频上下有黑边，用容器尺寸弹幕会飞到黑边上
    var vr = this.video.getBoundingClientRect();
    var lr = this.layer.parentElement.getBoundingClientRect();
    this._box = {
      w: Math.round(vr.width),
      h: Math.round(vr.height),
      left: Math.round(vr.left - lr.left),
      top: Math.round(vr.top - lr.top)
    };
    var st = this.layer.style;
    st.left = this._box.left + 'px';
    st.top = this._box.top + 'px';
    st.width = this._box.w + 'px';
    st.height = this._box.h + 'px';
  };

  CinemaDanmaku.prototype.start = function () {
    if (this.running) return;
    this.running = true;
    this.measure();
    global.addEventListener('resize', this._onResize);
    var self = this;
    var tick = function () {
      if (!self.running) return;
      self.render();
      self._raf = global.requestAnimationFrame(tick);
    };
    this._raf = global.requestAnimationFrame(tick);
  };

  CinemaDanmaku.prototype.stop = function () {
    this.running = false;
    if (this._raf) global.cancelAnimationFrame(this._raf);
    this._raf = 0;
    global.removeEventListener('resize', this._onResize);
    this.clearNodes();
  };

  CinemaDanmaku.prototype.reset = function () {
    this.items = [];
    this.seen = Object.create(null);
    this.lanes = [];
    this.clearNodes();
  };

  CinemaDanmaku.prototype.clearNodes = function () {
    this.layer.innerHTML = '';
    this.nodes = Object.create(null);
  };

  /* 按 id 去重：乐观渲染的本地条目和后端广播回来的是同一条 */
  CinemaDanmaku.prototype.push = function (item) {
    if (!item || !item.id || this.seen[item.id]) return false;
    this.seen[item.id] = 1;
    var one = {
      id: String(item.id),
      t_sec: Number(item.t_sec) || 0,
      kind: String(item.kind || 'pregen'),
      text: String(item.text || '')
    };
    if (!one.text) return false;
    // 多数情况是往末尾追加，从后往前找插入点比每次整表排序便宜
    var i = this.items.length;
    while (i > 0 && this.items[i - 1].t_sec > one.t_sec) i--;
    this.items.splice(i, 0, one);
    return true;
  };

  /* 实时到达的弹幕专用：t_sec 已经飞过去了就改成「现在」，别静默丢掉。
     AI 回应的时间戳是按用户发送那一刻算的，但生成要花好几秒，送到时窗口常已过期。
     历史弹幕（列表拉取）必须走 push 保留原时间戳，否则重看时全挤在片头。 */
  CinemaDanmaku.prototype.pushLive = function (item) {
    if (!item || !item.id || this.seen[item.id]) return false;
    var now = this.video.currentTime || 0;
    var t = Number(item.t_sec) || 0;
    if (now - t > TRAVEL_SEC * 0.5) {
      item = Object.assign({}, item, { t_sec: now + 0.3 });
    }
    return this.push(item);
  };

  CinemaDanmaku.prototype.pushMany = function (list) {
    var n = 0;
    (list || []).forEach(function (it) { if (this.push(it)) n++; }, this);
    return n;
  };

  CinemaDanmaku.prototype.has = function (id) {
    return !!this.seen[id];
  };

  /* 乐观渲染时本地已经飞出去一条，把服务端 id 也标记掉，避免广播回来重复 */
  CinemaDanmaku.prototype.markSeen = function (id) {
    if (id) this.seen[String(id)] = 1;
  };

  CinemaDanmaku.prototype._createNode = function (d) {
    var el = document.createElement('span');
    el.className = 'dm dm-' + d.kind;
    el.textContent = d.text;
    this.layer.appendChild(el);
    return el;
  };

  /* 轨道分配：只看同轨上一条会不会追尾。轨道数由视频高度决定 */
  CinemaDanmaku.prototype._pickLane = function (d, width) {
    var laneCount = Math.max(1, Math.floor((this._box.h * 0.75) / (LANE_HEIGHT + LANE_GAP)));
    for (var i = 0; i < laneCount; i++) {
      var last = this.lanes[i];
      if (!last) { this.lanes[i] = { t_sec: d.t_sec, width: width }; return i; }
      // 上一条走完自身宽度所需时间，加一点余量
      var clearAt = last.t_sec + TRAVEL_SEC * (last.width + 20) / (this._box.w + last.width);
      if (d.t_sec >= clearAt) {
        this.lanes[i] = { t_sec: d.t_sec, width: width };
        return i;
      }
    }
    return Math.floor(Math.random() * laneCount);   // 挤爆了就随机塞，宁可重叠也别丢
  };

  CinemaDanmaku.prototype.render = function () {
    var now = this.video.currentTime || 0;
    if (!this._box.w) this.measure();

    // 拖进度条会让轨道记录失效，时间倒退就重置
    if (this._lastTime != null && now < this._lastTime - 0.5) {
      this.lanes = [];
      this.clearNodes();
    }
    this._lastTime = now;

    var visible = [];
    for (var i = 0; i < this.items.length; i++) {
      var d = this.items[i];
      if (d.t_sec > now) break;                 // 升序，后面的都还没到
      if (now - d.t_sec > TRAVEL_SEC) continue; // 已经飞出去了
      visible.push(d);
    }

    // 同屏上限：优先丢 pregen，用户自己发的和 AI 回应的永远不能被铺底挤掉
    if (visible.length > MAX_ON_SCREEN) {
      var keep = visible.filter(function (d) { return d.kind !== 'pregen'; });
      var fill = visible.filter(function (d) { return d.kind === 'pregen'; });
      visible = keep.concat(fill.slice(0, Math.max(0, MAX_ON_SCREEN - keep.length)));
    }

    var alive = Object.create(null);
    for (var j = 0; j < visible.length; j++) {
      var it = visible[j];
      alive[it.id] = 1;
      var node = this.nodes[it.id];
      if (!node) {
        var el = this._createNode(it);
        var w = el.offsetWidth || 100;
        node = { el: el, width: w, lane: this._pickLane(it, w) };
        this.nodes[it.id] = node;
        el.style.top = (node.lane * (LANE_HEIGHT + LANE_GAP) + 6) + 'px';
      }
      var elapsed = now - it.t_sec;
      var x = this._box.w - (this._box.w + node.width) * (elapsed / TRAVEL_SEC);
      node.el.style.transform = 'translateX(' + Math.round(x) + 'px)';
    }

    for (var id in this.nodes) {
      if (!alive[id]) {
        this.layer.removeChild(this.nodes[id].el);
        delete this.nodes[id];
      }
    }
  };

  global.CinemaDanmaku = CinemaDanmaku;
})(window);

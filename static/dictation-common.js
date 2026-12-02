// 听力填空听写的两个页面（templates/listening_dictation.html、listening_dictation_review.html）共用的东西：
// 小工具（esc / toast / api）、逐字母对比、设置面板。样式在 static/dictation.css。
// 这个文件不带 defer，排在页面自己的脚本前面，里面的函数页面脚本直接用。

function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
    return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
  });
}
function toast(msg, type) {
  if (window.IELTSUI && IELTSUI.toast) IELTSUI.toast(msg, type || 'info'); else console.log(msg);
}
async function api(method, url, body) {
  var opts = { method: method, headers: {} };
  if (body !== undefined) { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(body); }
  var data = {};
  try {
    var r = await fetch(url, opts);
    try { data = await r.json(); } catch (e) { data = { error: '服务器没有正常回应（' + r.status + '）' }; }
    if (!r.ok && !data.error) data.error = '请求失败（' + r.status + '）';
  } catch (e) { data = { error: '网络断了，稍后再试' }; }
  return data;
}

// 进页面先确认登录；没登录跳去登录页，返回 false
async function dictRequireLogin() {
  var tk = localStorage.getItem('authToken');
  if (!tk) { location.href = '/login'; return false; }
  var d = null;
  try {
    var r = await fetch('/verify_token', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ token: tk }) });
    d = await r.json();
  } catch (e) { d = null; }
  if (d && d.valid === false) { localStorage.removeItem('authToken'); location.href = '/login'; return false; }
  return true;
}

// ===================================================================
//  单词发音来源：九分（原平台录音）/ 有道英音 / 有道美音。有道只给常规词，四类特殊题一直九分。
// ===================================================================
var VOICES = ['jiufen', 'youdao_uk', 'youdao_us'];
var VOICE_NAME = { jiufen: '九分', youdao_uk: '有道英音', youdao_us: '有道美音' };
var VOICE_SHORT = { jiufen: '九分', youdao_uk: '英音', youdao_us: '美音' };
function dictSources(w, voice) {
  var list = [];
  if (voice !== 'jiufen' && w.category === 'regular') {
    list.push('https://dict.youdao.com/dictvoice?audio=' + encodeURIComponent(w.word) + '&type=' + (voice === 'youdao_uk' ? 1 : 2));
  }
  if (w.audio) list.push(w.audio);
  return list;
}

// ===================================================================
//  词根词缀分块：正确拼写里在块和块之间插浅色「·」（con·ven·ient），悬停看每块的意思。
//  morph 是后端给的 小写单词 → [[块, 类型, 含义], ...]；没拆过的词就没有点。
// ===================================================================
function morphCuts(text, morph) {
  var cuts = {}, tips = [], re = /[A-Za-z]+/g, m;
  if (!morph) return { cuts: cuts, tip: '' };
  while ((m = re.exec(text))) {
    var segs = morph[m[0].toLowerCase()];
    if (!Array.isArray(segs) || !segs.length) continue;
    var at = m.index, joined = '';
    segs.forEach(function (seg, k) { if (k) cuts[at] = true; at += seg[0].length; joined += seg[0]; });
    if (joined !== m[0].toLowerCase()) { cuts = {}; tips = []; break; }   // 对不上就整个不画，宁可没有点也不画错
    tips.push(segs.map(function (seg) { return seg[0] + ' ' + seg[2]; }).join(' · '));
  }
  return { cuts: cuts, tip: tips.length ? ' title="' + esc(tips.join('　')) + '"' : '' };
}

// ===================================================================
//  逐字母对比：按编辑距离对齐（不分大小写）
// ===================================================================
function diff(mine, right, morph) {
  var a = Array.from(mine), b = Array.from(right);
  var la = a.map(function (c) { return c.toLowerCase(); }), lb = b.map(function (c) { return c.toLowerCase(); });
  var n = a.length, m = b.length, dp = [], i, j;
  for (i = 0; i <= n; i++) { dp.push(new Array(m + 1).fill(0)); dp[i][0] = i; }
  for (j = 0; j <= m; j++) dp[0][j] = j;
  for (i = 1; i <= n; i++) for (j = 1; j <= m; j++) {
    dp[i][j] = Math.min(dp[i - 1][j] + 1, dp[i][j - 1] + 1, dp[i - 1][j - 1] + (la[i - 1] === lb[j - 1] ? 0 : 1));
  }
  var ops = [];
  i = n; j = m;
  while (i > 0 || j > 0) {
    if (i > 0 && j > 0 && dp[i][j] === dp[i - 1][j - 1] + (la[i - 1] === lb[j - 1] ? 0 : 1)) {
      ops.push([la[i - 1] === lb[j - 1] ? 'same' : 'sub', a[i - 1], b[j - 1]]); i--; j--;
    } else if (i > 0 && dp[i][j] === dp[i - 1][j] + 1) {
      ops.push(['extra', a[i - 1], null]); i--;
    } else {
      ops.push(['miss', null, b[j - 1]]); j--;
    }
  }
  ops.reverse();
  var vis = function (c) { return c === ' ' ? '␣' : esc(c); };
  var mineHtml = '', rightHtml = '';
  var mc = morphCuts(right, morph), at = 0;
  var dot = '<span class="dt-dot" aria-hidden="true">·</span>';
  ops.forEach(function (op) {
    if (op[0] !== 'extra') { if (mc.cuts[at]) rightHtml += dot; at++; }
    if (op[0] === 'same') { mineHtml += esc(op[1]); rightHtml += esc(op[2]); }
    else if (op[0] === 'sub') { mineHtml += '<span class="bad">' + vis(op[1]) + '</span>'; rightHtml += '<span class="fix">' + vis(op[2]) + '</span>'; }
    else if (op[0] === 'extra') { mineHtml += '<span class="extra">' + vis(op[1]) + '</span>'; }
    else { mineHtml += '<span class="gap"></span>'; rightHtml += '<span class="fix">' + vis(op[2]) + '</span>'; }
  });
  return { mine: mineHtml, right: rightHtml, tip: mc.tip };
}

// ===================================================================
//  设置面板：侧边抽屉，没有保存按钮，改了就存、立刻生效。
//  DictSettings.load() 读一次；.open() 打开；.set({项: 值}) 改；.onChange(fn) 改完以后通知页面；.onClose(fn) 关上以后通知。
//  每日上限的滑动条：50 一格，刻度到现在的未熟练词数为止，再往右一格是「不限」。
// ===================================================================
var DictSettings = (function () {
  var URL = '/api/listening_dictation/settings';
  var values = null;
  var pool = { todo: 0, today: 0, full: 0 };
  var changed = [], closed = [];
  var back = null, lastFocus = null, dirty = false;
  var SEGS = {
    streak: [[1, '1'], [2, '2'], [3, '3'], [4, '4'], [5, '5']],
    days: [[1, '1'], [2, '2'], [3, '3'], [4, '4'], [5, '5'], [6, '6'], [7, '7']],
    gap_mode: [['fixed', '固定'], ['random', '随机']],
    order: [['times', '错次多的先'], ['random', '随机']],
    voice: VOICES.map(function (v) { return [v, VOICE_NAME[v]]; })
  };
  var q = function (sel) { return back.querySelector(sel); };

  function seg(key, label) {
    return '<div class="ui-seg dt-set__seg" role="radiogroup" aria-label="' + label + '" data-seg="' + key + '">' +
      SEGS[key].map(function (o) { return '<button class="ui-seg__btn" type="button" role="radio" data-value="' + o[0] + '">' + o[1] + '</button>'; }).join('') +
      '</div>';
  }
  function build() {
    if (back) return;
    back = document.createElement('div');
    back.id = 'dtDrawerBack';
    back.className = 'dt-drawer-back';
    back.hidden = true;
    back.innerHTML =
      '<aside id="dtDrawer" class="dt-drawer" role="dialog" aria-modal="true" aria-labelledby="dtDrawerTitle">' +
        '<header class="dt-drawer__head"><h2 id="dtDrawerTitle" class="dt-drawer__title">设置</h2>' +
          '<button class="dt-drawer__close" type="button" data-close aria-label="关闭"><svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" aria-hidden="true"><path d="M4 4l8 8M12 4l-8 8"/></svg></button></header>' +
        '<div class="dt-drawer__body">' +
          '<div class="dt-set__group">复习</div>' +
          '<div class="dt-set__row"><span>连对次数</span>' + seg('streak', '当天写错的词要连续答对几次才过关') + '</div>' +
          '<div class="dt-set__row"><span>熟练天数</span>' + seg('days', '连续几天首答正确才算熟练') + '</div>' +
          '<div class="dt-set__block">' +
            '<div class="dt-set__line"><label for="dtsCap">每日上限</label><span><b id="dtsCapText" class="ui-num"></b><span id="dtsCapToday" class="dt-set__note ui-num"></span></span></div>' +
            '<input id="dtsCap" class="dt-range" type="range" min="1" step="1">' +
            '<div class="dt-set__ends" aria-hidden="true"><span>50</span><span>不限</span></div>' +
          '</div>' +
          '<div class="dt-set__block">' +
            '<div class="dt-set__line dt-set__line--mid"><span>重现间隔</span>' + seg('gap_mode', '写错后隔几个词再出现') + '</div>' +
            '<div id="dtsGapFixed">' +
              '<div class="dt-set__line dt-set__line--sub"><label for="dtsGap">隔几个词</label><b id="dtsGapText" class="ui-num"></b></div>' +
              '<input id="dtsGap" class="dt-range" type="range" min="1" max="10" step="1">' +
            '</div>' +
            '<div id="dtsGapRandom">' +
              '<div class="dt-set__line dt-set__line--sub"><span>在这个范围里随机</span><b id="dtsGapRange" class="ui-num"></b></div>' +
              '<div class="dt-dual"><div class="dt-dual__track"></div><div id="dtsGapFill" class="dt-dual__fill"></div>' +
                '<input id="dtsGapMin" type="range" min="1" max="10" step="1" aria-label="最少隔几个词">' +
                '<input id="dtsGapMax" type="range" min="1" max="10" step="1" aria-label="最多隔几个词"></div>' +
            '</div>' +
            '<div class="dt-set__ends" aria-hidden="true"><span>1</span><span>10</span></div>' +
          '</div>' +
          '<div class="dt-set__row"><span>出题顺序</span>' + seg('order', '出题顺序') + '</div>' +
          '<div class="dt-set__group">听写</div>' +
          '<div class="dt-set__block dt-set__block--first">' +
            '<div class="dt-set__line"><label for="dtsOk">答对停留</label><b id="dtsOkText" class="ui-num"></b></div>' +
            '<input id="dtsOk" class="dt-range" type="range" min="0.5" max="5" step="0.1">' +
          '</div>' +
          '<div class="dt-set__block">' +
            '<div class="dt-set__line"><label for="dtsBad">答错停留</label><b id="dtsBadText" class="ui-num"></b></div>' +
            '<input id="dtsBad" class="dt-range" type="range" min="0.5" max="10" step="0.1">' +
          '</div>' +
          '<div class="dt-set__row"><span>发音</span>' + seg('voice', '发音') + '</div>' +
        '</div>' +
      '</aside>';
    document.body.appendChild(back);

    back.addEventListener('click', function (e) {
      if (e.target === back || e.target.closest('[data-close]')) { close(); return; }
      var b = e.target.closest('[data-seg] [data-value]');
      if (!b) return;
      var key = b.parentNode.dataset.seg, raw = b.dataset.value;
      var patch = {}; patch[key] = /^\d+$/.test(raw) ? Number(raw) : raw;
      if (values[key] !== patch[key]) set(patch);
    });
    // 拖的时候只改旁边的字，松手才存
    q('#dtsCap').addEventListener('input', function () { paintCap(capOf(Number(this.value)), true); });
    q('#dtsCap').addEventListener('change', function () { set({ cap: capOf(Number(this.value)) }); });
    q('#dtsGap').addEventListener('input', function () { paintGap(Number(this.value)); });
    q('#dtsGap').addEventListener('change', function () { set({ gap: Number(this.value) }); });
    ['#dtsGapMin', '#dtsGapMax'].forEach(function (id) {
      q(id).addEventListener('input', function () {
        // 两头不能交叉：拖过头时把自己停在对方那里
        var lo = Number(q('#dtsGapMin').value), hi = Number(q('#dtsGapMax').value);
        if (lo > hi) { if (id === '#dtsGapMin') q(id).value = lo = hi; else q(id).value = hi = lo; }
        paintRange(lo, hi);
      });
      q(id).addEventListener('change', function () {
        set({ gap_min: Number(q('#dtsGapMin').value), gap_max: Number(q('#dtsGapMax').value) });
      });
    });
    q('#dtsOk').addEventListener('input', function () { q('#dtsOkText').textContent = secs(this.value); });
    q('#dtsOk').addEventListener('change', function () { set({ ok_pause: Number(this.value) }); });
    q('#dtsBad').addEventListener('input', function () { q('#dtsBadText').textContent = secs(this.value); });
    q('#dtsBad').addEventListener('change', function () { set({ bad_pause: Number(this.value) }); });
    document.addEventListener('keydown', function (e) {
      if (isOpen() && e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); close(); }
    }, true);
  }

  var secs = function (v) { return Number(v).toFixed(1) + ' 秒'; };
  function capSteps() { return Math.max(1, Math.ceil((pool.todo || 0) / 50)); }
  function capOf(idx) { return idx > capSteps() ? 0 : idx * 50; }
  function paintCap(cap, dragging) {
    q('#dtsCapText').textContent = cap ? cap : '不限';
    // 拖着的时候先按词数估一个，松手以后换成服务器算出来的
    var today = dragging ? (cap ? Math.min(cap, pool.full) : pool.full) : pool.today;
    q('#dtsCapToday').textContent = '今天复习 ' + today + ' 个';
  }
  function paintGap(gap) { q('#dtsGapText').textContent = gap + ' → ' + gap * 2 + ' → ' + gap * 4; }
  function paintRange(lo, hi) {
    q('#dtsGapRange').textContent = lo === hi ? String(lo) : lo + ' – ' + hi;
    q('#dtsGapFill').style.left = ((lo - 1) * 100 / 9) + '%';
    q('#dtsGapFill').style.right = ((10 - hi) * 100 / 9) + '%';
  }
  function render() {
    if (!back || !values) return;
    Object.keys(SEGS).forEach(function (key) {
      q('[data-seg="' + key + '"]').querySelectorAll('[data-value]').forEach(function (b) {
        var on = String(values[key]) === b.dataset.value;
        b.classList.toggle('is-on', on);
        b.setAttribute('aria-checked', String(on));
      });
    });
    var steps = capSteps(), cap = q('#dtsCap');
    cap.max = steps + 1;
    cap.value = values.cap ? Math.min(steps, Math.max(1, Math.round(values.cap / 50))) : steps + 1;
    paintCap(values.cap, false);
    q('#dtsGapFixed').hidden = values.gap_mode !== 'fixed';
    q('#dtsGapRandom').hidden = values.gap_mode !== 'random';
    q('#dtsGap').value = values.gap;
    paintGap(values.gap);
    q('#dtsGapMin').value = values.gap_min;
    q('#dtsGapMax').value = values.gap_max;
    paintRange(values.gap_min, values.gap_max);
    q('#dtsOk').value = values.ok_pause; q('#dtsOkText').textContent = secs(values.ok_pause);
    q('#dtsBad').value = values.bad_pause; q('#dtsBadText').textContent = secs(values.bad_pause);
  }

  function take(r) {
    if (r.settings) values = r.settings;
    if (r.pool) pool = r.pool;
  }
  async function load() {
    take(await api('GET', URL));
    return values;
  }
  async function set(patch) {
    if (!values) await load();
    if (!values) return;
    Object.assign(values, patch);   // 先按新的画，再存
    render();
    var r = await api('PUT', URL, patch);
    if (r.error) { toast(r.error, 'error'); await load(); render(); return; }
    take(r);
    dirty = true;
    render();
    changed.forEach(function (fn) { fn(values, patch); });
  }
  function isOpen() { return !!back && !back.hidden; }
  async function open() {
    build();
    lastFocus = document.activeElement;
    await load();   // 未熟练词数随时在变，每次打开都重新读
    if (!values) { toast('设置没读出来，稍后再试', 'error'); return; }
    dirty = false;
    render();
    back.hidden = false;
    q('[data-close]').focus();
  }
  function close() {
    if (!isOpen()) return;
    back.hidden = true;
    if (lastFocus && lastFocus.focus) lastFocus.focus();
    var was = dirty;
    closed.forEach(function (fn) { fn(was); });
  }
  return {
    load: load, open: open, close: close, set: set, isOpen: isOpen,
    get: function () { return values; },
    onChange: function (fn) { changed.push(fn); },
    onClose: function (fn) { closed.push(fn); }
  };
})();

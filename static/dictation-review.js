// 每日错词复习：错词复习页（#reviewView：今日进度 + 词表 / 统计）和今日小结（#sumView）。
// 复习时的听写在 templates/listening_dictation.html 的页面脚本里（和按组听写共用一个听写页）。
// 这里用到页面脚本的 $、state、show、go、Player、sourcesFor、startReview、tint、fill、ICON，都是点了以后才用，
// 所以这个文件排在页面脚本前面也没关系。需求文档 docs/dictation-wrong-review-prd.md。
var Review = (function () {
  var API = '/api/listening_dictation/review';
  var data = null;      // 今日进度 + 错词表
  var stats = null;     // 统计页签的数据
  var words = {};       // 点播放时现取的词（发音地址）
  var bound = false;
  var ui = {
    tab: 'list',
    scope: 'todo',      // todo 未熟练 / mastered 已熟练 / all
    cat: '',            // 题型
    sort: 'times',
    all: false,         // 全部显示拼写
    open: {},           // 点开固定显示的行
    range: '14',
    pick: null          // 从统计图点过来的筛选：{type: 'times' | 'kind', value, label}
  };
  var narrow = function () { return window.matchMedia('(max-width: 640px)').matches; };

  // ---------------------------------------------------------------
  //  进出
  // ---------------------------------------------------------------
  function bind() {
    if (bound) return;
    bound = true;
    $('rvTabs').addEventListener('click', function (e) {
      var b = e.target.closest('[data-tab]');
      if (b && b.dataset.tab !== ui.tab) { go(REVIEW_URL + (b.dataset.tab === 'stats' ? '?tab=stats' : '')); open(b.dataset.tab); }
    });
    $('rvGo').addEventListener('click', function () {
      var t = data && data.today;
      if (!t || !t.total) return;
      if (t.done) { go(REVIEW_URL + '?view=summary'); openSummary(); } else startReview();
    });
    $('rvAll').addEventListener('click', function () { ui.all = !ui.all; ui.open = {}; renderList(); });
    $('rvScope').addEventListener('click', function (e) {
      var b = e.target.closest('[data-scope]');
      if (b) { ui.scope = b.dataset.scope; renderList(); }
    });
    $('rvCat').addEventListener('change', function () { ui.cat = this.value; renderList(); });
    $('rvSort').addEventListener('change', function () { ui.sort = this.value; renderList(); });
    $('rvPick').addEventListener('click', function () { ui.pick = null; renderList(); });
    $('rvTable').addEventListener('click', function (e) {
      var row = e.target.closest('[data-key]');
      if (!row) return;
      if (e.target.closest('[data-play]')) { play(row.dataset.key); return; }
      // 点一行：固定显示拼写，再点遮住（窄屏同时展开上次错写）
      var on = !ui.open[row.dataset.key];
      ui.open[row.dataset.key] = on;
      row.classList.toggle('is-open', on);
    });
    $('rvRange').addEventListener('click', function (e) {
      var b = e.target.closest('[data-range]');
      if (b && b.dataset.range !== ui.range) { ui.range = b.dataset.range; loadStats(); }
    });
    var box = $('rvStats'), tip = $('rvTip');
    var showTip = function (e) {
      var el = e.target.closest('[data-tip]');
      if (!el) { tip.hidden = true; return; }
      var lines = el.dataset.tip.split('\n');
      tip.innerHTML = '<b>' + esc(lines[0]) + '</b>' + lines.slice(1).map(function (l) { return '<span>' + esc(l) + '</span>'; }).join('');
      tip.hidden = false;
      var w = tip.offsetWidth, h = tip.offsetHeight;
      var x = Math.min(Math.max(8, e.clientX + 14), window.innerWidth - w - 8);
      var y = e.clientY - h - 12 < 8 ? e.clientY + 18 : e.clientY - h - 12;
      tip.style.left = x + 'px';
      tip.style.top = y + 'px';
    };
    box.addEventListener('mousemove', showTip);
    box.addEventListener('mouseleave', function () { tip.hidden = true; });
    box.addEventListener('click', function (e) {
      var p = e.target.closest('[data-pick]');
      if (!p) { showTip(e); return; }   // 触屏没有悬停：点一下柱子看数字
      tip.hidden = true;
      ui.pick = { type: p.dataset.pick, value: p.dataset.value, label: p.dataset.label };
      ui.scope = 'all';
      go(REVIEW_URL);
      open('list');
    });
    window.addEventListener('scroll', function () { tip.hidden = true; }, { passive: true });
    var resizeT;
    window.addEventListener('resize', function () {
      clearTimeout(resizeT);
      resizeT = setTimeout(function () { if (stats && ui.tab === 'stats' && !$('reviewView').hidden) renderStats(); }, 150);
    });
  }

  async function open(tab) {
    bind();
    ui.tab = tab === 'stats' ? 'stats' : 'list';
    show('reviewView');
    renderTabs();
    await reload();
  }
  async function reload() {
    var jobs = [load()];
    if (ui.tab === 'stats') jobs.push(loadStats());
    await Promise.all(jobs);
  }
  async function load() {
    var r = await api('GET', API);
    if (r.error) { toast(r.error, 'error'); return; }
    data = r;
    renderToday();
    renderList();
  }

  function renderTabs() {
    var stats = ui.tab === 'stats';
    $('rvTabs').querySelectorAll('[data-tab]').forEach(function (b) {
      var on = b.dataset.tab === ui.tab;
      b.classList.toggle('is-on', on);
      b.setAttribute('aria-selected', String(on));
    });
    $('rvList').hidden = stats;
    $('rvStats').hidden = !stats;
    $('rvAll').hidden = stats;
    $('rvRange').hidden = !stats;
    $('rvTip').hidden = true;
  }

  // ---------------------------------------------------------------
  //  今日进度：整条就是进度条
  // ---------------------------------------------------------------
  function renderToday() {
    var t = data.today, box = $('rvToday');
    box.hidden = !data.counts.all;
    $('rvPassed').textContent = t.passed;
    $('rvTotal').textContent = '/ ' + t.total;
    $('rvRate').textContent = t.rate == null ? '—' : t.rate + '%';
    $('rvNew').textContent = t.new_mastered;
    $('rvRetry').textContent = t.retrying;
    box.style.setProperty('--dt-fill', t.total ? fill([[tint('--w-big', 14), t.passed * 100 / t.total]]) : 'var(--w-surface)');
    $('rvGo').hidden = !t.total;
    $('rvGo').textContent = t.done ? '小结' : (t.first_total ? '继续' : '开始');
  }

  // ---------------------------------------------------------------
  //  词表：中文一直显示，英文和上次错写默认模糊
  // ---------------------------------------------------------------
  function dayOf(at) {
    var d = new Date(String(at).replace(' ', 'T'));
    if (isNaN(d)) return null;
    d = new Date(d.getTime() - 4 * 3600e3);   // 一天从凌晨 4 点算起，和后端一致
    var pad = function (n) { return String(n).padStart(2, '0'); };
    return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate());
  }
  function lastText(at) {
    var day = at && dayOf(at);
    if (!day) return '—';
    var n = Math.round((Date.parse(data.today.day) - Date.parse(day)) / 864e5);
    return n <= 0 ? '今天' : (n === 1 ? '昨天' : n + ' 天前');
  }
  var TODAY = {
    ok: function () { return '<span class="dt-rv-ok" aria-label="首答对">' + ICON.check + '</span>'; },
    retry: function () { return '<span class="ui-tag ui-tag--warn">重练</span>'; },
    pass: function () { return '<span class="dt-rv-pass">过关</span>'; }
  };
  var TODAY_TEXT = { ok: '首答对', retry: '重练中', pass: '过关' };

  function visible() {
    var rows = data.rows.filter(function (r) {
      if (ui.scope === 'todo' && r.mastered) return false;
      if (ui.scope === 'mastered' && !r.mastered) return false;
      if (ui.cat && r.category !== ui.cat) return false;
      if (ui.pick && ui.pick.type === 'times' && Math.min(r.times, 6) !== Number(ui.pick.value)) return false;
      if (ui.pick && ui.pick.type === 'kind' && r.kind !== ui.pick.value) return false;
      return true;
    });
    if (ui.sort === 'recent') rows.sort(function (a, b) { return (b.last_at || '').localeCompare(a.last_at || ''); });
    else if (ui.sort === 'alpha') rows.sort(function (a, b) { return a.word.toLowerCase().localeCompare(b.word.toLowerCase()); });
    return rows;   // 按错次：服务器给的就是错次多的在前、同错次最近作答的在前
  }

  function renderList() {
    if (!data) return;
    var c = data.counts, need = data.settings.days;
    $('rvScope').innerHTML = [['todo', '未熟练', c.todo], ['mastered', '已熟练', c.mastered], ['all', '全部', c.all]].map(function (s) {
      var on = s[0] === ui.scope;
      return '<button class="ui-chip' + (on ? ' is-on' : '') + '" type="button" role="tab" aria-selected="' + on + '" data-scope="' + s[0] + '">' +
        s[1] + ' <span class="ui-chip__count">' + s[2] + '</span></button>';
    }).join('');
    $('rvCat').innerHTML = '<option value="">全部题型</option>' + data.categories.map(function (k) {
      return '<option value="' + k.id + '"' + (k.id === ui.cat ? ' selected' : '') + '>' + esc(k.label) + '</option>';
    }).join('');
    $('rvSort').value = ui.sort;
    $('rvPick').hidden = !ui.pick;
    if (ui.pick) $('rvPick').innerHTML = esc(ui.pick.label) + '<span aria-hidden="true">×</span>';
    $('rvAll').setAttribute('aria-pressed', String(ui.all));
    $('rvAll').classList.toggle('is-on', ui.all);
    $('rvAllText').textContent = ui.all ? '全部遮住' : '全部显示';

    var table = $('rvTable');
    table.classList.toggle('is-all', ui.all);
    if (!c.all) { table.innerHTML = '<div class="ui-empty"><p class="ui-empty__title">还没有错词</p></div>'; return; }
    var rows = visible();
    if (!rows.length) { table.innerHTML = '<div class="ui-empty"><p class="ui-empty__title">这里没有词</p></div>'; return; }
    table.innerHTML =
      '<div class="dt-rv-row dt-rv-cols"><span></span><span>中文</span><span>英文</span><span class="dt-rv-wide">上次错写</span>' +
        '<span class="dt-rv-times">错次</span><span>熟练</span><span class="dt-rv-wide">今日</span><span class="dt-rv-wide">最近</span></div>' +
      rows.map(function (r) {
        var dots = '';
        for (var i = 0; i < need; i++) dots += '<i' + (i < r.progress ? ' class="is-on"' : '') + '></i>';
        var mine = r.mine
          ? '<span class="dt-rv-hide dt-diff dt-diff--sm dt-diff--mine">' + diff(r.mine, r.right || r.word).mine + '</span>'
          : '<span class="dt-rv-none">—</span>';
        var last = lastText(r.last_at);
        return '<div class="dt-rv-row' + (ui.open[r.key] ? ' is-open' : '') + '" data-key="' + esc(r.key) + '">' +
          '<button class="dt-mini-play" type="button" data-play aria-label="播放发音">' + ICON.speaker + '</button>' +
          '<span class="dt-rv-gloss" title="' + esc(r.gloss) + '">' + esc(r.gloss) + '</span>' +
          '<button class="dt-rv-word" type="button" aria-label="显示或遮住拼写"><span class="dt-rv-hide">' + esc(r.word) + '</span></button>' +
          '<span class="dt-rv-mine dt-rv-wide">' + mine + '</span>' +
          '<span class="dt-rv-times ui-num">' + r.times + '</span>' +
          '<span class="dt-rv-dots' + (r.mastered ? ' is-done' : '') + '" role="img" aria-label="熟练进度 ' + r.progress + ' / ' + need + '">' + dots + '</span>' +
          '<span class="dt-rv-today dt-rv-wide">' + (r.today ? TODAY[r.today]() : '') + '</span>' +
          '<span class="dt-rv-last dt-rv-wide">' + last + '</span>' +
          // 窄屏放不下的三列：点开这一行时在下面出现
          '<span class="dt-rv-more"><span>上次错写</span>' + mine + '<span class="dt-rv-more__end">' + last + (r.today ? ' · ' + TODAY_TEXT[r.today] : '') + '</span></span>' +
        '</div>';
      }).join('');
  }

  async function play(key) {
    var w = words[key];
    if (!w) {
      var r = await api('GET', '/api/listening_dictation/word?key=' + encodeURIComponent(key));
      if (r.error) { toast(r.error, 'error'); return; }
      w = words[key] = r.word;
    }
    Player.set(sourcesFor(w), true);
  }

  // ---------------------------------------------------------------
  //  统计：3 个数字 + 6 张图。图都是页面元素拼的（柱子是 div，折线是一条 svg 线），颜色取设计令牌，暗色自动跟随
  // ---------------------------------------------------------------
  async function loadStats() {
    $('rvRange').querySelectorAll('[data-range]').forEach(function (b) {
      var on = b.dataset.range === ui.range;
      b.classList.toggle('is-on', on);
      b.setAttribute('aria-checked', String(on));
    });
    var r = await api('GET', API + '/stats?range=' + ui.range);
    if (r.error) { toast(r.error, 'error'); return; }
    stats = r;
    renderStats();
  }

  // 纵轴上限取一个整的数，四等分以后刻度也是整数
  function nice(v) {
    var small = [4, 8, 12, 20], i;
    for (i = 0; i < small.length; i++) if (v <= small[i]) return small[i];
    var p = Math.pow(10, Math.floor(Math.log10(v))), ms = [1, 2, 4, 6, 8, 10];
    for (i = 0; i < ms.length; i++) if (v <= ms[i] * p) return ms[i] * p;
    return 10 * p;
  }
  function ticks(max, fmt) {
    var html = '';
    for (var i = 0; i <= 4; i++) html += '<div class="dt-chart__tick" style="bottom: ' + i * 25 + '%"><span>' + (fmt ? fmt(max * i / 4) : Math.round(max * i / 4)) + '</span></div>';
    return html;
  }
  function stack(segs, max) {
    return '<div class="dt-chart__stack">' + segs.filter(function (s) { return s[0] > 0; }).map(function (s) {
      return '<i style="height: ' + (s[0] * 100 / max).toFixed(2) + '%; background: ' + s[1] + '"></i>';
    }).join('') + '</div>';
  }
  function legend(items) {
    return '<div class="dt-chart__legend">' + items.map(function (l) { return '<span><i style="background: ' + l[1] + '"></i>' + l[0] + '</span>'; }).join('') + '</div>';
  }
  function card(title, side, body) {
    return '<section class="ui-card dt-chart" aria-label="' + title + '"><div class="dt-chart__head"><h2 class="dt-chart__title">' + title + '</h2>' + side + '</div>' + body + '</section>';
  }
  function minutes(secs) { return secs < 60 ? '不到 1 分钟' : Math.round(secs / 60) + ' 分钟'; }

  function renderStats() {
    var s = stats, box = $('rvStats');
    if (!s.days.length || !s.counts.all) { box.innerHTML = '<div class="ui-card"><div class="ui-empty"><p class="ui-empty__title">还没有数据</p></div></div>'; return; }
    var days = s.days, n = days.length, need = s.need;
    // 日期太多时隔几个标一个，从最近一天往回数
    var every = Math.ceil(n / (narrow() ? 6 : 12));
    var xs = '<div class="dt-chart__x">' + days.map(function (d, i) { return '<span>' + ((n - 1 - i) % every ? '' : d.day.slice(5)) + '</span>'; }).join('') + '</div>';
    var cols = function (fn) { return '<div class="dt-chart__cols">' + days.map(fn).join('') + '</div>'; };

    // 熟练进度是一条由浅到深的蓝，已熟练用绿
    var ramp = [];
    for (var i = 0; i < need; i++) ramp.push(tint('--w-big', need === 1 ? 50 : Math.round(18 + i * 64 / (need - 1))));
    ramp.push('var(--w-ok)');
    var names = ramp.map(function (_, k) { return k === need ? '已熟练' : k + '/' + need; });
    var poolMax = nice(Math.max.apply(null, days.map(function (d) { return d.pool.reduce(function (a, b) { return a + b; }, 0); })));
    var pool = card('错词池走势', legend(names.map(function (nm, k) { return [nm, ramp[k]]; })),
      '<div class="dt-chart__plot">' + ticks(poolMax) + cols(function (d) {
        var total = d.pool.reduce(function (a, b) { return a + b; }, 0);
        var tip = d.day + ' · 共 ' + total + '\n' + d.pool.map(function (v, k) { return names[k] + '　' + v; }).reverse().join('\n');
        return '<div class="dt-chart__col" data-tip="' + esc(tip) + '">' + stack(d.pool.map(function (v, k) { return [v, ramp[k]]; }), poolMax) + '</div>';
      }) + '</div>' + xs);

    var C = { err: 'var(--w-err)', back: tint('--w-err', 45), ok: 'var(--w-ok)', first: 'var(--w-big)', retry: tint('--w-big', 45), group: 'var(--w-ink2)' };
    var flowMax = nice(Math.max.apply(null, days.map(function (d) { return Math.max(d.new + d.back, d.out); })));
    var flowTicks = [flowMax, flowMax / 2, 0, flowMax / 2, flowMax].map(function (v, k) {
      return '<div class="dt-chart__tick' + (k === 2 ? ' is-zero' : '') + '" style="bottom: ' + (4 - k) * 25 + '%"><span>' + Math.round(v) + '</span></div>';
    }).join('');
    var flow = card('每天进出', legend([['第一次错', C.err], ['熟练后又错', C.back], ['新熟练', C.ok]]),
      '<div class="dt-chart__plot">' + flowTicks +
        '<div class="dt-chart__cols dt-chart__cols--up">' + days.map(function (d) {
          var tip = d.day + '\n第一次错　' + d.new + '\n熟练后又错　' + d.back + '\n新熟练　' + d.out;
          return '<div class="dt-chart__col" data-tip="' + esc(tip) + '">' + stack([[d.new, C.err], [d.back, C.back]], flowMax) + '</div>';
        }).join('') + '</div>' +
        '<div class="dt-chart__cols dt-chart__cols--down">' + days.map(function (d) {
          var tip = d.day + '\n第一次错　' + d.new + '\n熟练后又错　' + d.back + '\n新熟练　' + d.out;
          return '<div class="dt-chart__col" data-tip="' + esc(tip) + '"><i class="dt-chart__down" style="height: ' + (d.out * 100 / flowMax).toFixed(2) + '%"></i></div>';
        }).join('') + '</div>' +
        '<span class="dt-chart__side" style="top: 0">进</span><span class="dt-chart__side" style="bottom: 0">出</span>' +
      '</div>' + xs);

    // 首答正确率：没复习的日子断开，不连线
    var runs = [], cur = null, dots = '', lastPt = null;
    days.forEach(function (d, i) {
      if (!d.first) { cur = null; return; }
      var rate = Math.round(d.first_ok * 100 / d.first);
      if (!cur) { cur = []; runs.push(cur); }
      cur.push((i * 10 + 5) + ',' + (100 - rate));
      lastPt = { i: i, rate: rate };
      dots += '<i class="dt-chart__dot" style="left: ' + ((i + 0.5) * 100 / n).toFixed(2) + '%; bottom: ' + rate + '%" data-tip="' +
        esc(d.day + '\n首答正确率　' + rate + '%\n首答对　' + d.first_ok + ' / ' + d.first) + '"></i>';
    });
    var lines = runs.map(function (pts) { return '<polyline points="' + pts.join(' ') + '" vector-effect="non-scaling-stroke"></polyline>'; }).join('');
    var rate = card('首答正确率', s.review_from ? '<span class="dt-chart__note">' + s.review_from.slice(5) + ' 开始复习</span>' : '',
      '<div class="dt-chart__plot">' + ticks(100, function (v) { return v + '%'; }) +
        (lastPt
          ? '<svg class="dt-chart__line" viewBox="0 0 ' + n * 10 + ' 100" preserveAspectRatio="none" aria-hidden="true">' + lines + '</svg>' + dots +
            '<span class="dt-chart__last' + (lastPt.rate > 85 ? ' is-below' : '') + '" style="left: ' + ((lastPt.i + 0.5) * 100 / n).toFixed(2) + '%; bottom: ' + lastPt.rate + '%">' + lastPt.rate + '%</span>'
          : '<span class="dt-chart__empty">开始每日复习以后这里会有一条线</span>') +
      '</div>' + xs);

    var workMax = nice(Math.max.apply(null, days.map(function (d) { return d.first + d.retry + d.group; })));
    var work = card('每天作答量', legend([['复习首答', C.first], ['复习重练', C.retry], ['按组听写', C.group]]),
      '<div class="dt-chart__plot">' + ticks(workMax) + cols(function (d) {
        var tip = d.day + ' · 共 ' + (d.first + d.retry + d.group) + ' 次\n按组听写　' + d.group + '\n复习重练　' + d.retry + '\n复习首答　' + d.first + '\n净用时　' + minutes(d.secs);
        return '<div class="dt-chart__col" data-tip="' + esc(tip) + '">' + stack([[d.first, C.first], [d.retry, C.retry], [d.group, C.group]], workMax) + '</div>';
      }) + '</div>' + xs);

    var timesMax = nice(Math.max.apply(null, s.times.map(function (t) { return t.todo + t.mastered; })) * 1.12);
    var times = card('错次分布', legend([['未熟练', C.first], ['已熟练', C.ok]]),
      '<div class="dt-chart__plot">' + ticks(timesMax) + '<div class="dt-chart__cols">' + s.times.map(function (t, k) {
        var name = t.label === '6+' ? '错 6 次以上' : '错 ' + t.label + ' 次';
        return '<button class="dt-chart__col dt-chart__col--wide" type="button" data-pick="times" data-value="' + (k + 1) + '" data-label="' + name + '"' +
          ' data-tip="' + esc(name + '\n已熟练　' + t.mastered + '\n未熟练　' + t.todo + '\n点一下看这些词') + '">' +
          '<div class="dt-chart__stack">' + [[t.todo, C.first], [t.mastered, C.ok]].filter(function (x) { return x[0] > 0; }).map(function (x) {
            return '<i style="height: ' + (x[0] * 100 / timesMax).toFixed(2) + '%; background: ' + x[1] + '"></i>';
          }).join('') + '<b>' + (t.todo + t.mastered) + '</b></div></button>';
      }).join('') + '</div></div>' +
      '<div class="dt-chart__x">' + s.times.map(function (t) { return '<span>' + (t.label === '6+' ? (narrow() ? '6+' : '6 次以上') : t.label + ' 次') + '</span>'; }).join('') + '</div>');

    var kindMax = Math.max.apply(null, s.kinds.map(function (k) { return k.count; })) || 1;
    var kinds = card('错法分布', '<span class="dt-chart__note">次</span>',
      '<div class="dt-chart__bars">' + s.kinds.map(function (k) {
        return '<button class="dt-chart__bar" type="button" data-pick="kind" data-value="' + k.id + '" data-label="' + esc(k.label) + '"' +
          ' data-tip="' + esc(k.label + '\n' + k.count + ' 次\n点一下看上次这样错的词') + '">' +
          '<span class="dt-chart__bar-name">' + esc(k.label) + '</span><span class="dt-chart__bar-track">' + (k.count ? '<i style="width: ' + (k.count * 100 / kindMax).toFixed(1) + '%"></i>' : '') + '</span>' +
          '<span class="dt-chart__bar-num ui-num">' + k.count + '</span></button>';
      }).join('') + '</div>');

    box.innerHTML =
      '<section class="ui-stats dt-rv-tiles" aria-label="错词池现状">' +
        '<div class="ui-stat"><div class="ui-stat__num">' + s.counts.todo + '<span class="ui-stat__unit">词</span></div><div class="ui-stat__label">未熟练</div></div>' +
        '<div class="ui-stat"><div class="ui-stat__num">' + s.counts.mastered + '<span class="ui-stat__unit">词</span></div><div class="ui-stat__label">已熟练</div></div>' +
        '<div class="ui-stat"><div class="ui-stat__num">' + (s.forecast == null ? '—' : s.forecast + '<span class="ui-stat__unit">天</span>') + '</div><div class="ui-stat__label">预计还要</div></div>' +
      '</section>' +
      '<div class="dt-charts">' + pool + flow + rate + work + times + kinds + '</div>';
  }

  // ---------------------------------------------------------------
  //  今日小结
  // ---------------------------------------------------------------
  async function openSummary() {
    bind();
    show('sumView');
    var r = await api('GET', API + '/summary');
    if (r.error) { toast(r.error, 'error'); return; }
    var t = r.today, rate = t.rate == null ? 0 : t.rate;
    $('sumMeta').textContent = !t.total ? '今天没有要复习的' : (t.done ? t.total + ' 个都过关了' : '还剩 ' + t.left + ' 个');
    $('sumRing').setAttribute('aria-label', '首答正确率 ' + (t.rate == null ? '还没有' : rate + '%'));
    $('sumRate').textContent = t.rate == null ? '—' : rate + '%';
    $('sumRingFg').setAttribute('stroke-dashoffset', 301.6 * (1 - rate / 100));
    $('sumOk').textContent = t.first_ok;
    $('sumOf').textContent = '/ ' + t.first_total;
    var delta = t.rate == null || r.last_rate == null ? null : t.rate - r.last_rate;
    $('sumDelta').textContent = delta == null ? '' : '比上次 ' + (delta > 0 ? '+' : '') + delta + '%';
    $('sumDelta').className = 'dt-sum__delta' + (delta > 0 ? ' is-up' : (delta < 0 ? ' is-down' : ''));
    $('sumNew').textContent = t.new_mastered;
    $('sumReset').textContent = r.reset;
    $('sumNext').textContent = r.tomorrow;
    var top = $('sumTop');
    top.hidden = !r.top.length;
    top.innerHTML =
      '<div class="dt-wrong__head"><span class="ui-card__title">今天错得最多</span><span class="lr-meta ui-num">' + r.top.length + ' 个</span></div>' +
      '<div class="dt-wrong__row dt-sum__row dt-wrong__cols"><span></span><span>正确写法</span><span>你写的</span><span>释义</span><span class="dt-sum__n">错</span></div>' +
      r.top.map(function (w) {
        return '<div class="dt-wrong__row dt-sum__row" data-key="' + esc(w.key) + '">' +
          '<button class="dt-mini-play" type="button" data-play aria-label="听 ' + esc(w.word) + '">' + ICON.speaker + '</button>' +
          '<span class="dt-diff dt-diff--sm dt-diff--right">' + esc(w.word) + '</span>' +
          '<span class="dt-diff dt-diff--sm dt-diff--mine dt-sum__mine">' + w.answers.map(esc).join('<i> · </i>') + '</span>' +
          '<span class="dt-wrong__gloss" title="' + esc(w.gloss) + '">' + esc(w.gloss) + '</span>' +
          '<span class="dt-sum__n ui-num">' + w.wrongs + '</span></div>';
      }).join('');
    top.onclick = function (e) {
      var row = e.target.closest('[data-play]') && e.target.closest('[data-key]');
      if (row) play(row.dataset.key);
    };
  }

  return { open: open, reload: reload, openSummary: openSummary };
})();

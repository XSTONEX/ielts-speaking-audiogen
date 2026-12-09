// 「三击查词 + 题目译文」的浏览器检查（沙盒、编造数据、假 DeepSeek，设计稿：听力 canvas 第 11 行）：
// 导入两份 JSON（填空 + 单选；配对 + 笔记）→ 题目译文：第一次打开「生成中」→ 题干 / 选项 / 选项框 / 笔记每行下面一行中文，
// 空写成带题号的短横线；「显示译文」一起管，错题标注没开原文时也在；重新作答不显示；刷新后不再请求；失败有「重试」→
// 原文三击一个词：念一遍、扫光 +「AI 释义 ···」、存成生词、气泡露释义；同一处再三击不再查 → 划短语点工具条「AI 释义」→
// 题目里（显示答案）三击选项 / 笔记里的词：存到题目上，不展开解析；单击题干照旧展开；划词「写释义」（没有「笔记」）；
// 点题目上的生词看释义（「第几题」）、删除 → 错题标注：三击不放原文，单击照旧放；点生词不放 → 重新作答：不能查 →
// AI 出错：变红、不存 → 本篇笔记里「第 5 题」跳到那题 → 听力笔记本：题目生词写「第 5 题 · 选项 B」，去原文打开那道题 →
// 手机（WebKit 390 / Chromium 360）：题目页签带译文、长按选词底部条「AI 释义」（题目上没有「笔记」）、气泡不出屏幕。
// 用法见 README 第 8 节；每跑一次前先重灌 seed.py 和 jiufen_data.py，服务要带 LR_FAKE_DEEPSEEK 起。
const path = require('path');
const fs = require('fs');
const os = require('os');
const { execFileSync } = require('child_process');
const pw = require(process.env.PLAYWRIGHT_CORE);
const engine = process.argv[2] || 'chromium';
const sb = process.env.LR_SANDBOX;
const fake = path.join(__dirname, 'jiufen_fake_translate.py');
const BASE = (process.env.LR_BASE_URL || 'http://localhost:5073').replace(/\/$/, '');
const OUT = process.env.LR_OUT_DIR || path.join(os.tmpdir(), 'listening-e2e');
fs.mkdirSync(OUT, { recursive: true });
const token = JSON.parse(fs.readFileSync(`${sb}/e2e_tokens.json`, 'utf8')).demo;
let pass = 0, fail = 0;
const check = (name, ok, got) => { ok ? pass++ : fail++; console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${ok ? '' : '  -> ' + JSON.stringify(got)}`); };
const sleep = ms => new Promise(r => setTimeout(r, ms));
const shot = async (page, name) => { await sleep(250); await page.screenshot({ path: path.join(OUT, `lookup-${engine}-${name}.png`), fullPage: false }); };
async function section(name, fn) {
  try { await fn(); } catch (e) { check(`${name} (section crashed)`, false, String(e && e.message || e).split('\n')[0]); }
}
const lr = (...p) => path.join(sb, 'listening_review', ...p);
const readJson = f => JSON.parse(fs.readFileSync(f, 'utf8'));

async function login(ctx) {
  await ctx.addInitScript(t => { if (location.protocol === 'about:') return; localStorage.setItem('authToken', t); localStorage.setItem('ui-theme', 'light'); }, token);
}

async function openByTitle(page, re, opts = {}) {
  await page.evaluate(async ([src, opts]) => {
    if (state.view === 'detail') backToList();
    await loadProjects();
    const p = state.projects.find(p => new RegExp(src).test(p.title));
    await openProject(p.id, opts);
  }, [re.source, opts]);
  await page.waitForFunction(() => state.view === 'detail' && !!state.exam);
  return page.evaluate(() => state.currentProject.id);
}

// 有道发音换成记账，不出声
async function stubSpeak(page) {
  await page.waitForFunction(() => typeof window.playWordPronunciation === 'function');
  await page.evaluate(() => { window.__said = []; window.playWordPronunciation = w => { window.__said.push(w); return Promise.resolve(true); }; });
}

// 某个元素里第 nth 个整词 word 的中心坐标（先滚到屏幕中间）
async function wordAt(page, sel, word, nth = 0) {
  return page.evaluate(([sel, word, nth]) => {
    const re = new RegExp(`(^|[^A-Za-z])(${word.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')})(?![A-Za-z])`);
    let k = 0;
    for (const el of document.querySelectorAll(sel)) {
      if (el.offsetParent === null) continue;
      const w = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
      for (let n = w.nextNode(); n; n = w.nextNode()) {
        if (n.parentElement.closest('.lq-zh, .lr-qx')) continue;
        const m = re.exec(n.data);
        if (!m) continue;
        if (k++ < nth) continue;
        n.parentElement.scrollIntoView({ block: 'center' });
        const r = document.createRange();
        const i = m.index + m[1].length;
        r.setStart(n, i); r.setEnd(n, i + word.length);
        const b = r.getBoundingClientRect();
        return { x: b.left + b.width / 2, y: b.top + b.height / 2 };
      }
    }
    return null;
  }, [sel, word, nth]);
}
async function tripleClick(page, pt) {
  await page.mouse.move(pt.x, pt.y);
  for (const n of [1, 2, 3]) { await page.mouse.down({ clickCount: n }); await page.mouse.up({ clickCount: n }); }
}
// 用 Range 选中一段文字（拖选 / 手机长按），桌面再补一个 mouseup
// 短语可能被九分学长的黄色划线拆成几个文字节点：按整段文字找，再映射回节点
async function selectText(page, sel, phrase, { touch = false } = {}) {
  const ok = await page.evaluate(([sel, phrase, touch]) => {
    for (const el of document.querySelectorAll(sel)) {
      if (el.offsetParent === null) continue;
      const nodes = [];
      const w = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
      for (let n = w.nextNode(); n; n = w.nextNode()) if (!n.parentElement.closest('.lq-zh')) nodes.push(n);
      const full = nodes.map(n => n.data).join('');
      const i = full.indexOf(phrase);
      if (i < 0) continue;
      let pos = 0, r = document.createRange(), started = false;
      for (const n of nodes) {
        const len = n.data.length;
        if (!started && i <= pos + len) { r.setStart(n, i - pos); started = true; }
        if (started && i + phrase.length <= pos + len) { r.setEnd(n, i + phrase.length - pos); break; }
        pos += len;
      }
      el.scrollIntoView({ block: 'center' });
      state.lastPointer = touch ? 'touch' : 'mouse';
      const s = getSelection(); s.removeAllRanges(); s.addRange(r);
      if (!touch) el.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, detail: 1 }));
      return true;
    }
    return false;
  }, [sel, phrase, touch]);
  if (!ok) throw new Error(`没找到「${phrase}」(${sel})`);
  return ok;
}
const vocabs = pid => (readJson(lr(pid, 'data.json')).vocab_annotations || []);

(async () => {
  const browser = await pw[engine].launch();
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  await login(ctx);
  const page = await ctx.newPage();
  const errors = [];
  page.on('pageerror', e => errors.push(e.message));
  const calls = { ai: [], zh: [] };
  page.on('request', r => {
    if (/\/vocab\/ai$/.test(r.url())) calls.ai.push(JSON.parse(r.postData() || '{}'));
    if (/\/question_zh$/.test(r.url())) calls.zh.push(JSON.parse(r.postData() || '{}'));
  });
  await page.goto(`${BASE}/listening_review`);
  await page.waitForFunction(() => typeof state !== 'undefined' && state.projects.length > 0);
  await page.evaluate(() => localStorage.removeItem('listening-redo-script'));

  // ---------- 导入两份 JSON，补上编的字幕译文 ----------
  for (const file of ['e2e_single.json', 'e2e_mixed.json']) {
    await page.evaluate(async (file) => {
      openUploadModal(); switchTab('json');
      const text = await (await fetch('/static/e2e/' + file)).text();
      const dt = new DataTransfer(); dt.setData('text/plain', text);
      document.getElementById('jsonPaste').dispatchEvent(new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true }));
    }, file);
    await page.waitForFunction(() => !document.getElementById('uploadJsonBtn').disabled, null, { timeout: 5000 });
    await page.click('#uploadJsonBtn');
    await page.waitForFunction(() => document.getElementById('uploadModal').hidden, null, { timeout: 5000 });
  }
  await page.waitForFunction(() => state.projects.filter(p => p.source_type === 'jiufen' && p.status === 'error' && p.error_phase === 'polish').length === 3, null, { timeout: 30000 });
  execFileSync('python3', [fake, sb]);
  const srcFiles = fs.existsSync(lr('_jiufen_source')) ? fs.readdirSync(lr('_jiufen_source')) : [];
  const recs = readJson(lr('demo_projects.json')).filter(p => p.source_type === 'jiufen');
  check('import keeps the pasted JSON verbatim (one file per import, recorded on each part)', srcFiles.length === 2 && recs.every(p => srcFiles.includes(p.source_json)), { srcFiles, recs: recs.map(p => p.source_json) });

  let RIVER = null;
  // ---------- 1. 题目译文 ----------
  await section('translations', async () => {
    await page.route('**/question_zh', async r => { await sleep(500); await r.continue().catch(() => {}); });
    RIVER = await openByTitle(page, /Riverside Bike Hire/);
    await sleep(120);
    const t0 = await page.evaluate(() => {
      const s = document.querySelector('#paperPane .lk-zhstate');
      return { mode: state.mode, shown: s && !s.hidden, text: s && s.textContent.trim(), zh: document.querySelectorAll('#paperQs .lq-zh').length, en: document.querySelectorAll('#paperQs [data-qk]').length };
    });
    check('first open: questions show in English at once, the paper bar says 「题目译文生成中」', t0.mode === 'flag' && t0.shown && /题目译文生成中/.test(t0.text) && t0.zh === 0 && t0.en > 5, t0);
    await page.waitForFunction(() => document.querySelectorAll('#paperQs .lq-zh').length > 0, null, { timeout: 8000 });
    await page.unroute('**/question_zh');
    const t1 = await page.evaluate(() => {
      const zh = sel => [...document.querySelectorAll(sel)].map(z => z.textContent.trim());
      const li = [...document.querySelectorAll('#paperQs .lr-qs__content li')].map(l => ({ en: l.dataset.zk, zh: (l.querySelector('.lq-zh') || {}).textContent || '', gap: l.querySelector('.lq-zh .lq-zh__gap') ? l.querySelector('.lq-zh .lq-zh__gap').textContent : null, red: !!l.querySelector('.lq-zh__gap.is-flag') }));
      const s = document.querySelector('#paperPane .lk-zhstate');
      return {
        state: s.hidden, li,
        stem: zh('#paperQs .lq-q__stem .lq-zh'), opts: zh('#paperQs .lq-opt .lq-zh'), title: zh('#paperQs .lq-zh--title'),
        fs: parseFloat(getComputedStyle(document.querySelector('#paperQs .lq-q__stem .lq-zh')).fontSize),
        ofs: parseFloat(getComputedStyle(document.querySelector('#paperQs .lq-opt .lq-zh')).fontSize),
        color: getComputedStyle(document.querySelector('#paperQs .lq-zh')).color,
        inst: !!document.querySelector('#paperQs .lr-qs__inst .lq-zh'),
        trans: !document.getElementById('toggleTransBtn').hidden,
      };
    });
    const li1 = t1.li[0] || {};
    check('notes rows: each line gets its Chinese underneath, the blank written as a numbered short line', t1.li.length === 4 && t1.li.every(l => /^译：/.test(l.zh) && l.gap) && li1.en === 'Half-day hire: £[1], helmet included' && li1.gap === '1', t1.li);
    check('the blank of a question you got wrong is red in the Chinese too (错题标注)', t1.li[2] && t1.li[2].red && !t1.li[0].red, t1.li.map(l => l.red));
    check('title, choice stem and every option have a translation; instructions are not translated', t1.title.length === 1 && t1.stem.length === 1 && /^译：Why does the man/.test(t1.stem[0]) && t1.opts.length === 3 && !t1.inst, t1);
    check('Chinese is one size smaller (stem 14px, options 13px), grey like the transcript translation', t1.fs === 14 && t1.ofs === 13 && t1.color !== 'rgb(31, 31, 31)', t1);
    check('「生成中」 goes away; 显示译文 is in the header even with the transcript hidden', t1.state && t1.trans, t1);
    const stored = readJson(lr(RIVER, 'exam.json')).question_zh || {};
    check('translations are saved with the exam (question_zh)', stored['Half-day hire: £[1], helmet included'] === '译：Half-day hire: £[1], helmet included' && Object.keys(stored).length >= 8, Object.keys(stored));
    await shot(page, 'paper-zh');

    await page.click('#toggleTransBtn');
    const off = await page.evaluate(() => ({ shown: [...document.querySelectorAll('#paperQs .lq-zh')].filter(z => z.offsetParent !== null).length, pressed: document.getElementById('toggleTransBtn').getAttribute('aria-pressed') }));
    await page.click('#toggleTransBtn');
    const on = await page.evaluate(() => [...document.querySelectorAll('#paperQs .lq-zh')].filter(z => z.offsetParent !== null).length);
    check('显示译文 hides / shows the question translations', off.shown === 0 && off.pressed === 'false' && on > 5, { off, on });

    await page.click('.mode-btn[data-mode="answers"]');
    const ans = await page.evaluate(() => ({ zh: document.querySelectorAll('#questionsPane .lq-zh').length, gapsOk: document.querySelectorAll('#questionsPane .lq-gap.is-ok').length }));
    check('显示答案: same translations in the side panel next to the answers', ans.zh >= 9 && ans.gapsOk >= 2, ans);
    await page.click('.mode-btn[data-mode="redo"]');
    const redo = await page.evaluate(() => ({ zh: document.querySelectorAll('.lq-zh').length, qk: document.querySelectorAll('[data-qk]').length, trans: document.getElementById('toggleTransBtn').hidden }));
    check('重新作答: no translations, nothing to look up, 显示译文 hidden (mock exam)', redo.zh === 0 && redo.qk === 0 && redo.trans, redo);
    await page.evaluate(() => clearRedo && (state.redo = null));
    await page.click('.mode-btn[data-mode="flag"]');

    const before = calls.zh.length;
    await page.reload();
    await page.waitForFunction(() => state.view === 'detail' && !!state.exam);
    await page.waitForFunction(() => document.querySelectorAll('.lq-zh').length > 0, null, { timeout: 3000 });
    await sleep(300);
    check('after a refresh the translations are there at once, nothing is asked again', calls.zh.length === before, { before, after: calls.zh.length });
  });

  await section('translation failure', async () => {
    await page.route('**/question_zh', r => r.fulfill({ status: 502, contentType: 'application/json', body: '{"error":"题目译文没生成出来"}' }));
    await openByTitle(page, /^Part 4/);
    await page.waitForFunction(() => { const s = document.querySelector('#paperPane .lk-zhstate'); return s && /没生成出来/.test(s.textContent); }, null, { timeout: 5000 });
    const f = await page.evaluate(() => ({ text: document.querySelector('#paperPane .lk-zhstate').textContent, fail: document.querySelector('#paperPane .lk-zhstate').classList.contains('is-fail'), qs: document.querySelectorAll('#paperQs .lq-gap').length, zh: document.querySelectorAll('.lq-zh').length }));
    check('translation failed: red 「题目译文没生成出来 · 重试」, the questions still work in English', f.fail && /重试/.test(f.text) && f.qs === 2 && f.zh === 0, f);
    await page.unroute('**/question_zh');
    await page.click('#paperPane .lk-zhstate button');
    await page.waitForFunction(() => document.querySelectorAll('#paperQs .lq-zh').length > 0, null, { timeout: 8000 });
    const g = await page.evaluate(() => ({ hidden: document.querySelector('#paperPane .lk-zhstate').hidden, zh: [...document.querySelectorAll('#paperQs .lq-zh')].map(z => z.textContent) }));
    check('重试 fetches them; the bullet notes get one line each', g.hidden && g.zh.length === 3 && g.zh.some(z => /City hives/.test(z)), g);
  });

  // ---------- 2. 原文三击 ----------
  await section('transcript triple-click', async () => {
    await openByTitle(page, /Riverside Bike Hire/, { answers: true });
    await stubSpeak(page);
    await page.route('**/vocab/ai', async r => { await sleep(700); await r.continue().catch(() => {}); });
    // 从 helmet 那句开始放（字幕会滚过去），停稳了再量词的位置
    await page.evaluate(() => { const s = state.currentData.segments.find(x => /helmet/.test(x.text)); audioEl.currentTime = s.start + 0.1; audioEl.play().catch(() => {}); });
    await sleep(900);
    const pt = await wordAt(page, '#lyricsContainer .line-text', 'helmet');
    await tripleClick(page, pt);
    await sleep(150);
    const busy = await page.evaluate(() => ({
      wait: document.querySelectorAll('#lyricsContainer .lk-wait').length, bubble: (document.querySelector('#lyricsContainer .lk-bubble') || {}).textContent,
      toolbar: document.getElementById('selectionToolbar').hidden, sel: String(getSelection()), said: window.__said, paused: audioEl.paused,
      popover: document.getElementById('vocabPopover').hidden,
    }));
    check('triple-click a transcript word: says it, the word shimmers with 「AI 释义 ···」, no box opens, audio pauses', busy.wait >= 1 && /AI 释义/.test(busy.bubble || '') && busy.toolbar && busy.popover && busy.sel === '' && busy.said.includes('helmet') && busy.paused, busy);
    const req = calls.ai[calls.ai.length - 1] || {};
    check('only the word under the mouse is looked up (not the whole line)', req.word === 'helmet' && Number.isInteger(req.segment_id) && !req.qk, req);
    await page.waitForFunction(() => document.querySelector('#lyricsContainer .lr-vocab[data-meaning="e2e 释义 helmet"]'), null, { timeout: 5000 });
    const done = await page.evaluate(() => ({
      bubble: (document.querySelector('#lyricsContainer .lk-bubble.is-done') || {}).textContent, wait: document.querySelectorAll('.lk-wait').length,
      newCls: !!document.querySelector('#lyricsContainer .lr-vocab.lk-new'), playing: !audioEl.paused, count: state.currentData.vocab_annotations.length,
    }));
    check('saved as a vocab: blue underline, the bubble turns into 「helmet | e2e 释义 helmet」, audio goes on', /helmet/.test(done.bubble || '') && /e2e 释义 helmet/.test(done.bubble || '') && done.wait === 0 && done.newCls && done.count === 1, done);
    await sleep(1000);
    check('audio resumes after the lookup', await page.evaluate(() => !audioEl.paused), null);
    await page.evaluate(() => audioEl.pause());
    await shot(page, 'transcript-saved');
    await sleep(2000);
    check('the bubble disappears after ~2.6 s', await page.evaluate(() => !document.querySelector('.lk-bubble')), null);
    const saved = vocabs(RIVER);
    check('data.json: segment_id + word + AI meaning', saved.length === 1 && saved[0].word === 'helmet' && saved[0].meaning === 'e2e 释义 helmet' && saved[0].segment_id !== null && !saved[0].qk, saved);

    const n0 = calls.ai.length;
    await tripleClick(page, await wordAt(page, '#lyricsContainer .line-text', 'helmet'));
    await sleep(600);
    const again = await page.evaluate(() => ({ pop: !document.getElementById('vocabPopover').hidden, meaning: document.getElementById('vpMeaning').textContent, where: document.getElementById('vpWhere').style.display }));
    check('triple-click the same word again: no new lookup, its meaning opens instead', calls.ai.length === n0 && again.pop && again.meaning === 'e2e 释义 helmet' && again.where === 'none', { n: calls.ai.length - n0, again });
    await page.keyboard.press('Escape');
    await page.unroute('**/vocab/ai');

    // 划短语 → 工具条最前面的「AI 释义」
    await selectText(page, '#lyricsContainer .line-text', 'steep hills');
    await sleep(150);
    const tb = await page.evaluate(() => ({ shown: !document.getElementById('selectionToolbar').hidden, btns: [...document.querySelectorAll('#selectionToolbar .lr-pop__btn')].filter(b => b.offsetParent !== null).map(b => b.textContent.trim()) }));
    check('select a phrase in the transcript: toolbar is AI 释义 · 写释义 · 笔记', tb.shown && tb.btns.join('|') === 'AI 释义|写释义|笔记', tb);
    await page.click('#selAiBtn');
    await page.waitForFunction(() => document.querySelector('#lyricsContainer .lr-vocab[data-meaning="e2e 释义 steep hills"]'), null, { timeout: 5000 });
    check('AI 释义 on a phrase saves the whole phrase', vocabs(RIVER).some(v => v.word === 'steep hills' && v.meaning === 'e2e 释义 steep hills'), vocabs(RIVER));

    // 写一条笔记以后，三击题目栏里夹着的译文行：不能拿笔记那个词去查
    await page.waitForFunction(() => !document.querySelector('.lk-bubble'), null, { timeout: 4000 }).catch(() => {});
    await selectText(page, '#lyricsContainer .line-text', 'seven');
    await sleep(150);
    await page.click('#selNoteBtn');
    await page.fill('#npInput', 'e2e note');
    await page.keyboard.press(process.platform === 'darwin' ? 'Meta+Enter' : 'Control+Enter');
    await page.waitForFunction(() => document.querySelector('#lyricsContainer .lr-note'), null, { timeout: 4000 });
    const n1 = calls.ai.length, v1 = vocabs(RIVER).length;
    const zhPt = await page.evaluate(() => { const z = document.querySelector('#questionsPane .lr-qs__content .lq-zh'); z.scrollIntoView({ block: 'center' }); const r = z.getBoundingClientRect(); return { x: r.left + 30, y: r.top + r.height / 2 }; });
    await tripleClick(page, zhPt);
    await sleep(600);
    check('after writing a note, triple-clicking a translation line looks nothing up (no leftover selection)', calls.ai.length === n1 && vocabs(RIVER).length === v1, { n: calls.ai.length - n1 });
    await page.mouse.click(5, 300);

    // 三击笔记划线里的词：查这个词，不弹笔记面板
    await tripleClick(page, await wordAt(page, '#lyricsContainer .lr-note', 'seven'));
    await page.waitForFunction(() => document.querySelector('#lyricsContainer .lr-vocab[data-meaning="e2e 释义 seven"]'), null, { timeout: 5000 });
    const np = await page.evaluate(() => document.getElementById('notePopover').hidden);
    check('triple-click a word inside a note highlight: looks the word up, the note panel stays closed', np, np);
  });

  // ---------- 3. 题目里（显示答案）----------
  await section('questions (answers)', async () => {
    await page.waitForFunction(() => !document.querySelector('.lk-bubble'), null, { timeout: 4000 }).catch(() => {});
    const pt = await wordAt(page, '#questionsPane .lq-opt__t', 'route');
    await tripleClick(page, pt);
    await page.waitForFunction(() => document.querySelector('#questionsPane .lq-opt .lr-vocab[data-meaning="e2e 释义 route"]'), null, { timeout: 5000 });
    await sleep(400);
    const q = await page.evaluate(() => ({ selQ: state.selQ, qx: document.querySelectorAll('#questionsPane .lr-qx').length, bubble: !!document.querySelector('#questionsPane .lk-bubble.is-done') }));
    const v = vocabs(RIVER).find(x => x.word === 'route');
    check('triple-click a word in an option: saved on the question (qk g1.q5.B), the explanation does not open', v && v.qk === 'g1.q5.B' && v.segment_id === null && q.selQ === null && q.qx === 0 && q.bubble, { v, q });

    await tripleClick(page, await wordAt(page, '#questionsPane .lr-qs__content', 'helmet'));
    await page.waitForFunction(() => document.querySelector('#questionsPane .lr-qs__content .lr-vocab[data-meaning="e2e 释义 helmet"]'), null, { timeout: 5000 });
    const lay = vocabs(RIVER).find(x => x.qk === 'g0.layout');
    check('triple-click a word in the notes: saved on the layout (qk g0.layout), drawn in that line', lay && lay.word === 'helmet' && await page.evaluate(() => state.selQ === null), lay);

    await page.waitForFunction(() => !document.querySelector('.lk-bubble'), null, { timeout: 4000 }).catch(() => {});
    const st = await wordAt(page, '#questionsPane .lq-q__stem', 'electric');
    await page.mouse.click(st.x, st.y);
    await sleep(450);
    check('a single click on the stem still opens its explanation (after a short wait)', await page.evaluate(() => state.selQ === '5' && document.querySelectorAll('#questionsPane .lr-qx').length === 1), null);
    await page.evaluate(() => selectQuestion(null));

    await selectText(page, '#questionsPane .lq-q__stem', 'electric bike');
    await sleep(150);
    const tb = await page.evaluate(() => ({ shown: !document.getElementById('selectionToolbar').hidden, btns: [...document.querySelectorAll('#selectionToolbar .lr-pop__btn')].filter(b => b.offsetParent !== null).map(b => b.textContent.trim()), pv: state.pendingVocab }));
    check('select a phrase in a question: toolbar is AI 释义 · 写释义 (no 笔记)', tb.shown && tb.btns.join('|') === 'AI 释义|写释义' && tb.pv && tb.pv.qk === 'g1.q5', tb);
    await page.click('#selVocabBtn');
    const pop = await page.evaluate(() => ({ where: document.getElementById('vpWhere').textContent, shown: document.getElementById('vpWhere').style.display !== 'none' }));
    check('写释义 on a question: the panel says 「第 5 题 · 题目里的词」', pop.shown && /第 5 题 · 题目里的词/.test(pop.where), pop);
    await page.fill('#vpInput', 'n. 电动自行车');
    await page.press('#vpInput', 'Enter');
    await page.waitForFunction(() => document.querySelector('#questionsPane .lq-q__stem .lr-vocab[data-meaning="n. 电动自行车"]'), null, { timeout: 4000 });
    const man = vocabs(RIVER).find(x => x.word === 'electric bike');
    check('the hand-written meaning is saved on the stem and drawn there', man && man.qk === 'g1.q5' && man.meaning === 'n. 电动自行车', man);

    const vp = await wordAt(page, '#questionsPane .lq-q__stem .lr-vocab', 'electric');
    await page.mouse.click(vp.x, vp.y);
    await sleep(450);
    const view = await page.evaluate(() => ({ pop: !document.getElementById('vocabPopover').hidden, m: document.getElementById('vpMeaning').textContent, where: document.getElementById('vpWhere').textContent, selQ: state.selQ }));
    check('click a vocab on a question: its meaning + 「第 5 题」, the explanation does not open', view.pop && view.m === 'n. 电动自行车' && /第 5 题/.test(view.where) && view.selQ === null, view);
    await page.click('#vpViewMode .lr-panel__del');
    await page.waitForFunction(() => !document.querySelector('#questionsPane .lq-q__stem .lr-vocab[data-meaning="n. 电动自行车"]'), null, { timeout: 4000 });
    check('删除 removes it from the question and data.json', !vocabs(RIVER).some(x => x.word === 'electric bike'), vocabs(RIVER).map(x => x.word));
    await shot(page, 'answers-vocab');
  });

  // ---------- 4. 错题标注 ----------
  await section('questions (flag)', async () => {
    await page.click('.mode-btn[data-mode="flag"]');
    await stubSpeak(page);
    await page.evaluate(() => { audioEl.pause(); audioEl.currentTime = 1; state.flagOn = null; });
    await tripleClick(page, await wordAt(page, '#paperQs .lq-opt__t', 'children'));
    await page.waitForFunction(() => document.querySelector('#paperQs .lr-vocab[data-meaning="e2e 释义 children"]'), null, { timeout: 5000 });
    await sleep(400);
    const f = await page.evaluate(() => ({ t: audioEl.currentTime, on: state.flagOn, paused: audioEl.paused }));
    check('错题标注: triple-click a word in an option looks it up and does not jump the audio', f.on === null && f.t < 2 && f.paused, f);
    const s = await wordAt(page, '#paperQs .lq-q__stem', 'electric');
    await page.mouse.click(s.x, s.y);
    await sleep(500);
    const f2 = await page.evaluate(() => ({ on: state.flagOn, t: audioEl.currentTime }));
    check('错题标注: a single click on the question still plays its evidence', f2.on === '5' && f2.t > 50, f2);
    await page.evaluate(() => { audioEl.pause(); audioEl.currentTime = 1; state.flagOn = null; markFlagOn(); });
    const vp = await wordAt(page, '#paperQs .lr-vocab', 'children');
    await page.mouse.click(vp.x, vp.y);
    await sleep(500);
    const f3 = await page.evaluate(() => ({ pop: !document.getElementById('vocabPopover').hidden, on: state.flagOn, t: audioEl.currentTime }));
    check('错题标注: clicking a vocab opens its meaning instead of playing', f3.pop && f3.on === null && f3.t < 2, f3);
    await page.keyboard.press('Escape');
    await shot(page, 'flag-vocab');
  });

  // ---------- 5. 重新作答：不能查 ----------
  await section('redo', async () => {
    await page.click('.mode-btn[data-mode="redo"]');
    const n0 = calls.ai.length;
    const pt = await wordAt(page, '#paperQs .lq-opt__t', 'injury');
    await tripleClick(page, pt);
    await sleep(500);
    const r = await page.evaluate(() => ({ tb: document.getElementById('selectionToolbar').hidden, vocab: document.querySelectorAll('#paperQs .lr-vocab').length }));
    check('重新作答: triple-click does not look anything up, no toolbar, no vocab drawn', calls.ai.length === n0 && r.tb && r.vocab === 0, { n: calls.ai.length - n0, r });
    await page.evaluate(() => { state.redo = null; try { localStorage.removeItem('listening-redo:' + state.currentProject.id); } catch {} });
    await page.click('.mode-btn[data-mode="answers"]');
  });

  // ---------- 6. AI 出错 ----------
  await section('lookup failure', async () => {
    await page.route('**/vocab/ai', r => r.fulfill({ status: 502, contentType: 'application/json', body: '{"error":"AI 释义暂时取不到"}' }));
    const before = vocabs(RIVER).length;
    await tripleClick(page, await wordAt(page, '#lyricsContainer .line-text', 'passport'));
    await page.waitForFunction(() => document.querySelector('.lk-bubble.is-fail'), null, { timeout: 4000 });
    const f = await page.evaluate(() => ({ text: document.querySelector('.lk-bubble.is-fail').textContent, wait: document.querySelectorAll('.lk-wait.is-fail').length }));
    check('AI fails: the shimmer turns red 「没取到释义，划词后可以自己写」, nothing saved', /没取到释义/.test(f.text) && f.wait >= 1 && vocabs(RIVER).length === before, f);
    await sleep(2000);
    check('the red bubble goes away', await page.evaluate(() => !document.querySelector('.lk-bubble, .lk-wait')), null);
    await page.unroute('**/vocab/ai');
  });

  // ---------- 7. 本篇笔记 / 听力笔记本 ----------
  await section('notes', async () => {
    await page.evaluate(() => { setSideTab('notes'); });
    const n = await page.evaluate(() => [...document.querySelectorAll('#notesViewBody .lr-entry')].map(e => ({ t: e.querySelector('.lr-entry__time').textContent, en: e.querySelector('.lr-entry__en').textContent, v: (e.querySelector('.lr-entry__en .lr-vocab') || {}).textContent })));
    const q = n.find(e => e.v === 'route');
    check('本篇笔记: a question vocab shows 「第 5 题」 and its option text', q && q.t === '第 5 题' && q.en === 'The route has some steep hills.', n);
    await page.click('#notesViewBody [data-act="qjump"][data-q="5"]');
    await sleep(500);
    check('「第 5 题」 jumps to the question (显示答案: opens its explanation)', await page.evaluate(() => state.selQ === '5' && state.sideTab === 'questions'), null);

    const nb = await ctx.newPage();
    nb.on('pageerror', e => errors.push('notes: ' + e.message));
    await nb.goto(`${BASE}/listening_review/notes`);
    await nb.waitForFunction(() => document.querySelectorAll('.np-card').length > 0);
    const card = await nb.evaluate(() => {
      const c = [...document.querySelectorAll('.np-card')].find(x => /The route has some steep hills/.test(x.textContent));
      return c ? { top: c.querySelector('.lr-card__top').textContent, href: c.querySelector('a.lr-link').getAttribute('href'), play: !!c.querySelector('.lr-card__play') } : null;
    });
    check('听力笔记本: the card says 「第 5 题 · 选项 B」, can play that question\'s evidence, 去原文 opens ?q=5', card && /第 5 题 · 选项 B/.test(card.top) && card.play && /&q=5$/.test(card.href), card);
    await nb.goto(`${BASE}${card.href}`);
    await nb.waitForFunction(() => typeof state !== 'undefined' && state.view === 'detail' && !!state.exam);
    await sleep(500);
    check('去原文 opens the article on 显示答案 with question 5 open', await nb.evaluate(() => state.mode === 'answers' && state.selQ === '5'), await nb.evaluate(() => ({ mode: state.mode, selQ: state.selQ })));
    await nb.close();
  });

  // ---------- 8. 暗色 ----------
  await section('dark', async () => {
    await page.evaluate(() => { localStorage.setItem('ui-theme', 'dark'); document.documentElement.setAttribute('data-theme', 'dark'); setSideTab('questions'); selectQuestion(null); });
    await page.route('**/vocab/ai', async r => { await sleep(1500); await r.continue().catch(() => {}); });
    await stubSpeak(page);
    await tripleClick(page, await wordAt(page, '#questionsPane .lq-opt__t', 'knee'));
    await sleep(300);
    const d = await page.evaluate(() => ({ bg: getComputedStyle(document.querySelector('.lk-bubble')).backgroundColor, zh: getComputedStyle(document.querySelector('#questionsPane .lq-zh')).color }));
    check('dark: the bubble is light on dark, translations stay readable grey', d.bg === 'rgb(233, 233, 230)' && d.zh !== 'rgb(85, 85, 85)', d);
    await shot(page, 'dark-pending');
    await page.unroute('**/vocab/ai');
    await page.waitForFunction(() => document.querySelector('.lr-vocab[data-meaning="e2e 释义 knee"]'), null, { timeout: 6000 });
    await page.evaluate(() => { localStorage.setItem('ui-theme', 'light'); document.documentElement.setAttribute('data-theme', 'light'); });
  });

  check('no page errors (desktop)', errors.length === 0, errors);

  // ---------- 9. 手机 ----------
  await section('phone', async () => {
    const W = engine === 'webkit' ? 390 : 360, H = engine === 'webkit' ? 844 : 780;
    const opts = { viewport: { width: W, height: H }, hasTouch: true, deviceScaleFactor: 2 };
    if (engine === 'chromium') opts.isMobile = true;
    const phone = await browser.newContext(opts);
    await login(phone);
    const pp = await phone.newPage();
    const perr = [];
    pp.on('pageerror', e => perr.push(e.message));
    // 第一次打开、译文还在生成：卷子顶上的条不被「生成中」撑出屏幕；切到重新作答就收起
    await pp.route('**/question_zh', async r => { await sleep(1500); await r.continue().catch(() => {}); });
    await pp.goto(`${BASE}/listening_review`);
    await pp.waitForFunction(() => typeof state !== 'undefined' && state.projects.length > 0);
    await openByTitle(pp, /^Part 2$/);
    await sleep(200);
    const ld = await pp.evaluate(() => { const s = document.querySelector('#paperPane .lk-zhstate'); const bar = document.querySelector('#paperPane .lr-paper__bar').getBoundingClientRect(); return { shown: s && !s.hidden, overflow: document.documentElement.scrollWidth - innerWidth, barR: Math.round(bar.right), W: innerWidth }; });
    await pp.evaluate(() => setMode('redo'));
    const ld2 = await pp.evaluate(() => ({ hidden: document.querySelector('#paperPane .lk-zhstate').hidden, overflow: document.documentElement.scrollWidth - innerWidth }));
    check('phone: 「题目译文生成中」 fits (own row in the bar, no sideways scroll); hidden in 重新作答', ld.shown && ld.overflow <= 0 && ld.barR <= ld.W && ld2.hidden && ld2.overflow <= 0, { ld, ld2 });
    await pp.evaluate(() => { state.redo = null; try { localStorage.removeItem('listening-redo:' + state.currentProject.id); } catch {} setMode('flag'); });
    await pp.waitForFunction(() => document.querySelectorAll('#paperQs .lq-zh').length > 0, null, { timeout: 8000 });
    await pp.unroute('**/question_zh');
    await pp.goto(`${BASE}/listening_review?project=${encodeURIComponent(RIVER)}`);
    await pp.waitForFunction(() => typeof state !== 'undefined' && state.view === 'detail' && !!state.exam);
    await stubSpeak(pp);
    const p0 = await pp.evaluate(() => ({ ptab: state.ptab, zh: [...document.querySelectorAll('#paperQs .lq-zh')].filter(z => z.offsetParent !== null).length, fs: parseFloat(getComputedStyle(document.querySelector('#paperQs .lq-zh')).fontSize), trans: document.getElementById('ptabTrans').classList.contains('is-on'), overflow: document.documentElement.scrollWidth - innerWidth }));
    check('phone: 题目 tab shows the translations (14.5px), 「译」 is on, no sideways scroll', p0.ptab === 'questions' && p0.zh > 5 && p0.fs === 14.5 && p0.trans && p0.overflow <= 0, p0);
    await pp.tap('#ptabTrans');
    const offN = await pp.evaluate(() => [...document.querySelectorAll('#paperQs .lq-zh')].filter(z => z.offsetParent !== null).length);
    await pp.tap('#ptabTrans');
    check('phone: 「译」 hides the question translations too', offN === 0, offN);

    await selectText(pp, '#paperQs .lq-opt__t', 'steep', { touch: true });
    await sleep(900);
    const tb = await pp.evaluate(() => {
      const t = document.getElementById('selectionToolbar'); const p = document.getElementById('lrPlayer').getBoundingClientRect(); const r = t.getBoundingClientRect();
      const btns = [...t.querySelectorAll('.lr-pop__btn')].filter(b => b.offsetParent !== null);
      const ai = document.getElementById('selAiBtn');
      return { shown: !t.hidden, quote: document.getElementById('selQuote').textContent, btns: btns.map(b => b.textContent.trim() || b.getAttribute('aria-label')), h: btns.map(b => Math.round(b.getBoundingClientRect().height)), bottom: Math.round(r.bottom), top: Math.round(p.top), l: Math.round(r.left), r: Math.round(r.right), aiBg: getComputedStyle(ai).backgroundColor };
    });
    check('phone: long-press a word in a question → bottom bar 「steep · AI 释义 · 写释义 · ×」 above the player (no 笔记)', tb.shown && tb.quote === 'steep' && tb.btns.join('|') === 'AI 释义|写释义|取消选中' && tb.h.every(h => h >= 40) && tb.bottom <= tb.top && tb.l >= 0 && tb.r <= W, tb);
    check('phone: AI 释义 is the solid blue button', tb.aiBg === 'rgb(47, 93, 158)', tb.aiBg);
    await pp.screenshot({ path: path.join(OUT, `lookup-${engine}-phone-select.png`) });
    await pp.tap('#selAiBtn');
    await pp.waitForFunction(() => document.querySelector('#paperQs .lr-vocab[data-meaning="e2e 释义 steep"]'), null, { timeout: 5000 });
    await sleep(150);
    const b = await pp.evaluate(() => { const x = document.querySelector('.lk-bubble.is-done'); if (!x) return null; const r = x.getBoundingClientRect(); return { l: Math.round(r.left), r: Math.round(r.right), text: x.textContent }; });
    check('phone: saved; the meaning bubble stays inside the screen', b && b.l >= 0 && b.r <= W && /e2e 释义 steep/.test(b.text), b);
    await pp.screenshot({ path: path.join(OUT, `lookup-${engine}-phone-saved.png`) });

    await pp.evaluate(() => { setMode('answers'); setPtab('script'); });
    await sleep(300);
    await selectText(pp, '#lyricsContainer .line-text', 'mill', { touch: true });
    await sleep(900);
    const tb2 = await pp.evaluate(() => [...document.querySelectorAll('#selectionToolbar .lr-pop__btn')].filter(b => b.offsetParent !== null).map(b => b.textContent.trim() || b.getAttribute('aria-label')));
    check('phone: long-press in the transcript → AI 释义 · 写释义 · 笔记 · ×', tb2.join('|') === 'AI 释义|写释义|笔记|取消选中', tb2);
    await pp.tap('#selAiBtn');
    await pp.waitForFunction(() => document.querySelector('#lyricsContainer .lr-vocab[data-meaning="e2e 释义 mill"]'), null, { timeout: 5000 });
    check('phone: transcript word saved', vocabs(RIVER).some(v => v.word === 'mill' && v.segment_id !== null), null);
    const ov = await pp.evaluate(() => document.documentElement.scrollWidth - innerWidth);
    check('phone: no sideways scroll, no page errors', ov <= 0 && perr.length === 0, { ov, perr });
    await phone.close();
  });

  console.log(`${engine}: ${pass}/${pass + fail} passed`);
  await browser.close();
  process.exit(fail ? 1 : 0);
})().catch(e => { console.error(e); process.exit(1); });

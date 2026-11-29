// /intensive/new 导入九分学长 JSON → 文章页：原文、题目栏（对错、解析、定位原文）、成绩、做题时的划线；
// 再看一篇带译文的导入文章、一篇普通旧文章，以及粘贴文本模式和手机上的题目面板（只露一题 / 展开列表 / 定位原文）。
// 导入用的是 tests/fixtures/jiufen_reading_attempt.json（编的「The Glass Bridge」，3 段 8 句 5 题，对 2/5，用时 10:00）。
const fs = require('fs');
const path = require('path');

const FIXTURE = path.join(__dirname, '..', '..', 'fixtures', 'jiufen_reading_attempt.json');

module.exports = async function suiteImport({ cfg, browser, engine, t, lib }) {
  const { IDS } = lib;
  const BASE = cfg.baseUrl;
  // 粘贴时前后多带了几个引号也要认得出来
  const RAW = '“”“\n' + fs.readFileSync(FIXTURE, 'utf8') + '\n”“”';
  const TITLE = `The Glass Bridge（${engine}）`;
  const ok = (c, w) => t.ok(c, w);
  const errs = [];
  // 预期内的：故意贴乱码时预览返回 400、翻译失败返回 502；WebKit 在跳页时会把没回来的 fetch 记成 Load failed
  const expected = s => /status of (400|502)/.test(s) || /Load failed/.test(s);

  const ctx = await lib.newContext(cfg, browser, { viewport: { width: 1440, height: 900 } });
  const p = await lib.newPage(ctx, 10000);
  p.on('pageerror', e => { if (!expected(String(e))) errs.push(String(e)); });
  p.on('console', m => { if (m.type() === 'error' && !expected(m.text())) errs.push('console ' + m.text()); });
  let pc = null;
  try {
    // ---- 添加页：先预览 ----
    await lib.settle(p); await p.goto(BASE + '/intensive/new');
    await p.evaluate(() => { try { localStorage.removeItem('intensiveNewMode'); } catch (e) {} });
    await lib.settle(p); await p.reload();
    ok(await p.isVisible('#pane-json') && !(await p.isVisible('#pane-text')), 'json mode by default');
    await p.fill('#raw', 'hello there');
    await p.waitForSelector('#preview .ir-error');
    ok((await p.textContent('#preview .ir-error')).includes('没找到 JSON') && await p.isDisabled('#importBtn'), 'garbage → explained, import disabled');
    await p.fill('#raw', RAW);
    await p.waitForSelector('#preview .ir-part');
    const pv = await p.evaluate(() => ({ title: document.querySelector('#preview .ir-input').value, facts: document.querySelector('#preview .ir-facts').textContent, chips: [...document.querySelectorAll('#preview .ir-chip')].map(c => c.textContent), enabled: !document.getElementById('importBtn').disabled }));
    ok(pv.title === 'The Glass Bridge' && /3 段（A–C）/.test(pv.facts) && /8 句/.test(pv.facts) && /5 题/.test(pv.facts) && /划线 5 处/.test(pv.facts) && /2\/5/.test(pv.facts) && /10:00/.test(pv.facts) && pv.enabled, `preview ${JSON.stringify(pv)}`);
    ok(JSON.stringify(pv.chips) === JSON.stringify(['判断 1–3', '填空 4–5']), `group chips ${JSON.stringify(pv.chips)}`);
    await p.fill('#preview .ir-input', TITLE);

    // ---- 带翻译导入：沙盒没有 API key → 说明失败原因，给「不翻译，直接导入」 ----
    await p.click('#importBtn');
    await p.waitForSelector('#importNoZhBtn', { state: 'visible' });
    const failMsg = await p.textContent('#importMsg');
    ok(/翻译没成功/.test(failMsg) && !(await p.isDisabled('#importBtn')), `translate failure explained: ${failMsg}`);
    const count = () => p.evaluate(() => fetch('/intensive_list').then(r => r.json()).then(d => d.items.length));
    const before = await count();
    await p.click('#importNoZhBtn');
    await p.waitForURL(/\/intensive#article-/);
    await p.waitForFunction(() => document.querySelectorAll('#examPane .ir-q').length && currentArticle);
    await p.waitForTimeout(400);
    const after = await count();
    const v = await p.evaluate(() => ({ title: document.getElementById('vTitle').textContent, qs: document.querySelectorAll('#examPane .ir-q').length, right: document.querySelectorAll('#examPane .ir-q.is-right').length, wrong: document.querySelectorAll('#examPane .ir-q.is-wrong').length, blank: document.querySelectorAll('#examPane .ir-q.is-blank').length, zh: document.querySelectorAll('#vContent .reader p.zh').length, en: document.querySelectorAll('#vContent .reader p.en').length, hd: [...document.querySelectorAll('#vContent .reader p.hd')].map(p => p.textContent).join(''), score: document.querySelector('.ir-exam-score').textContent, marks: (window.CSS && CSS.highlights && CSS.highlights.get('jiufen')) ? CSS.highlights.get('jiufen').size : -1, ptitle: document.querySelector('.ir-ptitle').textContent }));
    ok(after === before + 1, `one article created (${before}→${after})`);
    ok(v.title === TITLE && v.qs === 5 && v.right === 2 && v.wrong === 2 && v.blank === 1 && v.zh === 0 && v.en === 8 && v.hd === 'ABC' && /对 2 \/ 5/.test(v.score) && /用时 10:00/.test(v.score) && v.ptitle === 'The Glass Bridge', `exam view ${JSON.stringify(v)}`);
    ok(v.marks === 5, `exam-time underlines painted: ${v.marks}`);

    // ---- 原始 JSON：⋯ →「原始 JSON」打开导入时贴的那段，复制出来和当初贴的一字不差；Esc 关 ----
    await p.click('#moreBtn');
    ok(await p.isVisible('#sourceJsonBtn'), 'more menu offers 原始 JSON');
    await p.click('#sourceJsonBtn');
    await p.waitForFunction(() => !document.getElementById('srcCopy').disabled, null, { timeout: 5000 });
    const src = await p.evaluate(raw => ({ same: sourceRaw === raw, shown: document.getElementById('srcBody').textContent.includes('"annotationSnapshot"'), sub: document.getElementById('srcSub').textContent, visible: !document.getElementById('sourceDialog').hidden }), RAW);
    ok(src.same && src.shown && src.visible && /KB/.test(src.sub), `source JSON dialog shows the pasted text ${JSON.stringify(src)}`);
    if (engine === 'chromium') {
      await ctx.grantPermissions(['clipboard-read', 'clipboard-write'], { origin: BASE });
      await p.click('#srcCopy'); await p.waitForTimeout(200);
      const clip = await p.evaluate(() => navigator.clipboard.readText().catch(e => 'ERR ' + e));
      ok(clip === RAW && (await p.textContent('#srcCopy span')) === '已复制', `复制 puts the exact pasted text on the clipboard (${clip.length} chars)`);
    }
    await p.keyboard.press('Escape'); await p.waitForTimeout(150);
    ok(await p.evaluate(() => document.getElementById('sourceDialog').hidden), 'Esc closes the source dialog');

    // ---- 段落：每段包成一个 .ir-para，段标是实心字母块；段的划分和导入的 exam.paragraphs 一一对应 ----
    const pa = await p.evaluate(() => {
      const secs = [...document.querySelectorAll('#vContent .reader > section.ir-para')];
      return {
        labels: secs.map(s => (s.querySelector(':scope > p.hd .ir-plabel') || {}).textContent || '').join(''),
        counts: secs.map(s => s.querySelectorAll(':scope > p.en').length).join(','),
        want: currentArticle.exam.paragraphs.map(x => x.sentences.length).join(','),
        loose: document.querySelectorAll('#vContent .reader > p.en, #vContent .reader > p.zh').length,
        border: secs.slice(1).every(s => getComputedStyle(s).borderTopStyle === 'solid'),
        chip: (() => { const c = document.querySelector('#vContent .ir-plabel'); const cs = c && getComputedStyle(c); return !!cs && cs.backgroundColor !== 'rgba(0, 0, 0, 0)' && c.offsetHeight >= 28; })(),
      };
    });
    ok(pa.labels === 'ABC' && pa.counts === pa.want && pa.loose === 0 && pa.border && pa.chip, `passage grouped into lettered paragraphs ${JSON.stringify(pa)}`);
    // 没有字母段标的九分文章：段首自动编号（空心块、不进原文）；只有一句、很短、没句末标点的段当小标题，不编号
    const un = await p.evaluate(() => {
      const L = ['A Short Heading', 'First sentence of one.', 'Second sentence of one.', '', 'Only sentence of two.'];
      let o = 0; const at = L.map(l => { const x = o; o += l.length + 1; return x; });
      const art = { title: 't', content_text: L.join('\n'), exam: { title: 'Unlabelled', paragraphs: [
        { label: null, sentences: [{ i: 0, en: L[0], o: at[0] }] },
        { label: null, sentences: [{ i: 1, en: L[1], o: at[1] }, { i: 2, en: L[2], o: at[2] }] },
        { label: null, sentences: [{ i: 3, en: L[4], o: at[4] }] } ] } };
      const box = document.createElement('div'); box.className = 'reader'; document.getElementById('vContent').appendChild(box);
      renderReader(box, art);
      const secs = [...box.querySelectorAll(':scope > section.ir-para')];
      const r = { n: secs.map(s => s.dataset.n).join(','), sub: !!box.querySelector(':scope > p.en.sub'), before: secs.length ? getComputedStyle(secs[0], '::before').content : '', text: [...box.querySelectorAll('p[data-o]')].map(p => p.textContent).join('|'), firstSecNoBorder: secs.length ? getComputedStyle(secs[0]).borderTopStyle : '' };
      box.remove(); return r;
    });
    ok(un.n === '1,2' && un.sub && /^("1"|attr\(data-n\))$/.test(un.before), `unlabelled paragraphs numbered, subheading kept apart ${JSON.stringify(un)}`);
    ok(un.text === 'A Short Heading|First sentence of one.|Second sentence of one.|Only sentence of two.' && un.firstSecNoBorder === 'none', `auto numbers stay out of the passage text ${JSON.stringify(un)}`);
    // 线上一半的九分文章段标写在句首「(A) …」（导入时 label 为空），还有的把「(B) 小标题」和下面的正文切成两段：
    // 段标照样画成实心块、原文文字和下标不变、译文开头抄的「(A) 」藏起来、小标题下的正文接在同一个字母里、不自动编号
    const pl = await p.evaluate(() => {
      const rows = [
        ['(A) Kites were first flown for signalling.', '(A) 风筝最早用于传信号。'], ['They were later used in science.', '后来用于科学。'], null,
        ['(B) The Age of Experiments', '（B）实验时代'], null,
        ['Early researchers lifted thermometers on them.', '早期研究者用它们升起温度计。'], null,
        ['(C) Today kites are mostly a hobby.', '(C) 如今风筝多是爱好。'],
      ];
      const L = []; rows.forEach(r => { if (r) L.push(r[0], r[1]); else L.push(''); });
      let o = 0; const at = L.map(l => { const x = o; o += l.length + 1; return x; });
      const S = (li, i) => ({ i, en: L[li], o: at[li], zh: L[li + 1], zo: at[li + 1] });
      const art = { title: 't', content_text: L.join('\n'), exam: { title: 'Lead letters', paragraphs: [
        { label: null, sentences: [S(0, 0), S(2, 1)] }, { label: null, sentences: [S(5, 2)] },
        { label: null, sentences: [S(8, 3)] }, { label: null, sentences: [S(11, 4)] } ] } };
      const box = document.createElement('div'); box.className = 'reader'; document.getElementById('vContent').appendChild(box);
      renderReader(box, art);
      const secs = [...box.querySelectorAll(':scope > section.ir-para')];
      const chip = box.querySelector('.ir-plead'); const cs = chip && getComputedStyle(chip);
      const text = [...box.querySelectorAll('p[data-o]')].every(p => art.content_text.slice(+p.dataset.o, +p.dataset.o + p.textContent.length) === p.textContent);
      const r = { secs: secs.map(s => s.querySelector('.ir-plabel').innerText.replace(/[()\s]/g, '') + ':' + s.querySelectorAll('p.en').length + (s.querySelector('.ir-pcont') ? '+cont' : '') + (s.querySelector('p.en.sub') ? '+sub' : '')).join(' '),
        nums: box.querySelectorAll('section[data-n]').length, chipBlock: !!cs && cs.display === 'block' && chip.offsetHeight >= 28 && chip.offsetHeight <= 32 && chip.innerText.trim() === '(A)' && cs.backgroundColor !== 'rgba(0, 0, 0, 0)', text,
        zhShown: [...box.querySelectorAll('p.zh')].map(p => p.innerText.trim().slice(0, 3)).join('|'), loose: box.querySelectorAll(':scope > p').length };
      box.remove(); return r;
    });
    ok(pl.secs === 'A:2 B:2+cont+sub C:1' && pl.nums === 0 && pl.chipBlock && pl.text && pl.loose === 0, `"(A) …" leads become paragraph blocks, (B) heading + body stay one paragraph ${JSON.stringify(pl)}`);
    ok(!/[(（][A-C][)）]/.test(pl.zhShown), `translation lines don't repeat the (A) label ${JSON.stringify(pl.zhShown)}`);

    // ---- 原文照样能划词（行首的词、穿过划线层；第 6 句开头的 Visitors 本身就有划线） ----
    for (const s of [0, 2, 5, 6]) {
      await p.evaluate(() => { try { cancelFloat(); } catch (e) {} });
      await p.mouse.click(5, 450);
      const w = await p.evaluate(s => { const pp = document.querySelector(`#vContent p[data-s="${s}"]`); pp.scrollIntoView({ block: 'center' }); const t = pp.firstChild; const m = /^[A-Za-z’']+/.exec(t.nodeValue); const r = document.createRange(); r.setStart(t, 0); r.setEnd(t, m[0].length); const rc = r.getBoundingClientRect(); return { word: m[0], x: rc.left + rc.width / 2, y: rc.top + rc.height / 2 }; }, s);
      await p.mouse.dblclick(w.x, w.y); await p.waitForTimeout(120);
      const st = await p.evaluate(() => ({ f: document.getElementById('floatBox').style.display, t: selectionRange && selectionRange.text }));
      ok(st.f === 'block' && st.t === w.word, `line-initial "${w.word}" (sentence ${s}) → ${JSON.stringify(st)}`);
    }
    // 自己的高亮盖住一条划线（"first glass bridge" 包含划线 "glass bridge"）：两样都要还在
    await p.evaluate(() => { try { cancelFloat(); } catch (e) {} });
    const sel = await p.evaluate(() => { const pp = document.querySelector('#vContent p[data-s="0"]'); pp.scrollIntoView({ block: 'center' }); const t = pp.firstChild; const i = t.nodeValue.indexOf('first glass bridge'); const r = document.createRange(); r.setStart(t, i); r.setEnd(t, i + 'first glass bridge'.length); getSelection().removeAllRanges(); getSelection().addRange(r); document.getElementById('vContent').dispatchEvent(new MouseEvent('mouseup', { bubbles: true })); return selectionRange && selectionRange.text; });
    await p.evaluate(() => confirmHighlight()); await p.fill('#meaningInput', '第一座玻璃桥'); await p.click('#meaningBox .ir-pop-main');
    await p.waitForFunction(() => (highlights || []).some(h => h.meaning === '第一座玻璃桥'));
    await p.waitForTimeout(200);
    const hm = await p.evaluate(() => ({ mark: document.querySelector('#vContent mark.hl:not(.hl-echo)') && document.querySelector('#vContent mark.hl:not(.hl-echo)').firstChild.nodeValue, marks: CSS.highlights.get('jiufen').size, under: [...CSS.highlights.get('jiufen')].some(r => r.toString() === 'glass bridge') }));
    ok(sel === 'first glass bridge' && hm.mark === 'first glass bridge' && hm.marks === 5 && hm.under, `own highlight over an underline ${JSON.stringify({ sel, ...hm })}`);

    // ---- 题目栏 ----
    const evS = () => p.evaluate(() => [...document.querySelectorAll('#vContent p.ir-ev')].map(p => p.dataset.s).join());
    await p.click('#examPane .ir-q[data-num="4"] [data-act="locate"]'); await p.waitForTimeout(700);
    const loc = await p.evaluate(() => { const ev = [...document.querySelectorAll('#vContent p.ir-ev')]; const r = ev[0] && ev[0].getBoundingClientRect(); return { s: ev.map(p => p.dataset.s), inView: !!r && r.top > 56 && r.bottom < innerHeight, active: document.querySelector('#examPane .ir-q.is-active').dataset.num }; });
    ok(JSON.stringify(loc.s) === '["1"]' && loc.inView && loc.active === '4', `locate Q4 → sentence 1 ${JSON.stringify(loc)}`);
    await p.click('#examPane .ir-q[data-num="2"] [data-act="locate"]'); await p.waitForTimeout(500);
    ok((await evS()) === '2,3', 'locate Q2 → sentences 2–3, previous cleared');
    // 解析：九分学长带的解析不再显示，统一换成自己生成的 AI 讲解。这篇还没生成 → 切到「AI 讲解」页签，给出「生成」
    await p.click('#examPane .ir-q[data-num="2"] [data-act="analysis"]'); await p.waitForTimeout(300);
    const ai = await p.evaluate(() => ({ x: document.getElementById('examPane').dataset.x, tabs: [...document.querySelectorAll('#examXtabs button')].map(b => b.textContent).join(), status: document.getElementById('xpStatus').textContent, gen: !!document.querySelector('#xpStatus [data-act="xp-gen"]'), old: !!document.querySelector('#examPane .ir-analysis'), jiufen: /worried at first/.test(document.getElementById('examPane').textContent) }));
    ok(ai.x === 'ai' && ai.tabs === '题目,AI 讲解,同替,词汇,段落' && /还没有 AI 讲解/.test(ai.status) && ai.gen && !ai.old && !ai.jiufen, `解析 opens the AI 讲解 tab and offers to generate; the 九分 analysis is gone ${JSON.stringify(ai)}`);
    await p.click('#examXtabs [data-x="q"]'); await p.waitForTimeout(150);
    ok((await p.evaluate(() => document.getElementById('examPane').dataset.x)) === 'q', 'back to 题目');
    // 填空：答错的写出你的和正确答案；没作答的写「（空）」
    const ans4 = await p.textContent('#examPane .ir-q[data-num="4"] .ir-ans');
    ok(/你的答案\s*water/.test(ans4) && /正确答案\s*river \/ river below/.test(ans4), `Q4 answers ${ans4}`);
    const ans5 = await p.textContent('#examPane .ir-q[data-num="5"] .ir-ans');
    ok(/（空）/.test(ans5) && /正确答案\s*north bank/.test(ans5), `Q5 unanswered ${ans5}`);
    // 判断题：答对的只标一个选项（又是你选的又是正确答案），答错的你选的和正确的分开标
    const opts = await p.evaluate(() => Object.fromEntries(['1', '2'].map(n => [n, [...document.querySelectorAll(`#examPane .ir-q[data-num="${n}"] .ir-opt`)].map(o => o.textContent + (o.classList.contains('is-answer') ? '+ans' : '') + (o.classList.contains('is-mine') ? '+mine' : ''))])));
    const hasAns1 = await p.evaluate(() => !!document.querySelector('#examPane .ir-q[data-num="1"] .ir-ans'));
    ok(JSON.stringify(opts['1']) === '["TRUE","FALSE","NOT GIVEN+ans+mine"]' && !hasAns1, `right judge Q1 marks only your answer ${JSON.stringify(opts['1'])} ans=${hasAns1}`);
    ok(JSON.stringify(opts['2']) === '["TRUE+mine","FALSE+ans","NOT GIVEN"]', `wrong judge Q2 marks yours and the right one ${JSON.stringify(opts['2'])}`);
    ok(/只看错题 3/.test(await p.textContent('[data-act="only-wrong"]')), 'only-wrong button counts wrong + unanswered');
    await p.click('[data-act="only-wrong"]');
    ok((await p.evaluate(() => [...document.querySelectorAll('#examPane .ir-q')].filter(q => getComputedStyle(q).display !== 'none').map(q => q.dataset.num).join())) === '2,4,5', 'only wrong: 2,4,5');
    await p.click('[data-act="only-wrong"]');
    ok((await p.evaluate(() => [...document.querySelectorAll('#examPane .ir-q')].filter(q => getComputedStyle(q).display !== 'none').length)) === 5, 'only wrong off: all 5 back');
    // 隐藏答案：对错、解析、定位都藏起来，正确选项也不再标颜色
    const optColors = () => p.evaluate(() => { const os = [...document.querySelectorAll('#examPane .ir-q[data-num="2"] .ir-opt')]; return os.map(o => getComputedStyle(o).color); });
    const shownColors = await optColors();
    await p.click('[data-act="answers"]');
    const hidden = await p.evaluate(() => ({ ans: [...document.querySelectorAll('#examPane .ir-ans')].every(a => getComputedStyle(a).display === 'none'), acts: [...document.querySelectorAll('#examPane .ir-q-actions')].every(a => getComputedStyle(a).display === 'none') }));
    const hiddenColors = await optColors();
    ok(hidden.ans && hidden.acts && new Set(hiddenColors).size === 1 && new Set(shownColors).size > 1, `answers hidden ${JSON.stringify({ ...hidden, shownColors, hiddenColors })}`);
    await lib.settle(p); await p.reload(); await p.waitForFunction(() => document.querySelectorAll('#examPane .ir-q').length && currentArticle); await p.waitForTimeout(300);
    ok(await p.evaluate(() => document.getElementById('examPane').classList.contains('hide-ans')), 'hidden answers survive reload');
    await p.click('[data-act="answers"]');
    ok(!(await p.evaluate(() => document.getElementById('examPane').classList.contains('hide-ans'))), 'answers back');
    // 原题版式里的空格编号 → 跳到那道题
    await p.click('#examPane .ir-layout summary');
    await p.click('#examPane .ir-blank[data-q="5"]'); await p.waitForTimeout(500);
    ok((await p.evaluate(() => document.querySelector('#examPane .ir-q.is-active').dataset.num)) === '5', 'blank chip → question 5');
    // ⋯ 菜单里的「做题时的划线」开关
    const jiufenSize = () => p.evaluate(() => CSS.highlights.get('jiufen') ? CSS.highlights.get('jiufen').size : 0);
    await p.click('#moreBtn'); await p.click('#jiufenMarksBtn');
    const off = await jiufenSize();
    await p.click('#moreBtn'); await p.click('#jiufenMarksBtn');
    const on = await jiufenSize();
    ok(off === 0 && on === 5, `underline toggle ${off} → ${on}`);
    await p.keyboard.press('Escape');

    // ---- 带译文的导入文章：原文和题目下面都有中文，「译文」开关两边一起藏 ----
    await lib.openArticle(p, IDS.glassBridge);
    await p.waitForFunction(() => document.querySelector('#examPane .ir-q'));
    const tz = await p.evaluate(() => ({ zh: document.querySelectorAll('#vContent .reader p.zh').length, qzh: document.querySelectorAll('#examPane .ir-q > .ir-q-zh').length, first: document.querySelector('#vContent p[data-s="0"] + p').textContent }));
    ok(tz.zh === 8 && tz.qzh === 5 && tz.first === '马洛镇在 1998 年建了第一座玻璃桥。', `translated article ${JSON.stringify(tz)}`);
    await p.click('#zhToggle');
    const hz = await p.evaluate(() => ({ p: [...document.querySelectorAll('#vContent .reader p.zh')].every(x => getComputedStyle(x).display === 'none'), q: [...document.querySelectorAll('#examPane .ir-q-zh')].every(x => getComputedStyle(x).display === 'none'), en: getComputedStyle(document.querySelector('#vContent .reader p.en')).display !== 'none' }));
    await p.click('#zhToggle');
    ok(hz.p && hz.q && hz.en, `译文 toggle hides passage + question Chinese ${JSON.stringify(hz)}`);
    await p.click('#zhToggle');
    const flow = await p.evaluate(() => { const sec = document.querySelector('#vContent .reader section.ir-para'); const ens = [...sec.querySelectorAll(':scope > p.en')]; return { inline: ens.every(x => getComputedStyle(x).display === 'inline'), sec: getComputedStyle(sec).display, n: ens.length }; });
    await p.click('#zhToggle');
    ok(flow.inline && flow.sec === 'block' && flow.n >= 2, `译文 hidden → a paragraph's sentences run on as one block ${JSON.stringify(flow)}`);

    // ---- 普通旧文章没有题目栏、没有划线，自己的高亮照常 ----
    await lib.openArticle(p, IDS.lighthouse);
    const old = await p.evaluate(() => ({ exam: document.querySelector('#viewer .ir-body').classList.contains('has-exam'), pane: getComputedStyle(document.getElementById('examPane')).display, tabs: getComputedStyle(document.getElementById('examTabs')).display, marks: CSS.highlights.get('jiufen') ? CSS.highlights.get('jiufen').size : 0, hl: document.querySelectorAll('#vContent mark.hl:not(.hl-echo)').length, menu: document.getElementById('jiufenMarksBtn').style.display }));
    ok(!old.exam && old.pane === 'none' && old.tabs === 'none' && old.marks === 0 && old.hl === 8 && old.menu === 'none', `old article unchanged ${JSON.stringify(old)}`);
    // 普通文章里的「第1段」「Paragraph C」也开一段、做成段标块；没有段标的普通文章不包段
    await lib.openArticle(p, IDS.coldChain);
    const cc = await p.evaluate(() => [...document.querySelectorAll('#vContent .reader > section.ir-para')].map(s => s.querySelector('.ir-plabel').textContent + ':' + s.querySelectorAll('p.en').length).join(','));
    await lib.openArticle(p, IDS.lighthouse);
    const lh = await p.evaluate(() => document.querySelectorAll('#vContent .reader section.ir-para').length);
    const noSrc = await p.evaluate(() => getComputedStyle(document.getElementById('sourceJsonBtn')).display === 'none');
    ok(noSrc, 'plain article has no 原始 JSON item');
    ok(cc === '第1段:2,第2段:2,Paragraph C:2' && lh === 0, `plain-article paragraph labels ${cc}; unlabelled plain article sections=${lh}`);

    // ---- 列表卡片显示成绩；粘贴文本模式照样能建、能打开 ----
    await p.evaluate(() => closeViewer()); await p.evaluate(() => loadList()); await p.waitForTimeout(400);
    const cardText = await p.evaluate(title => { const c = [...document.querySelectorAll('.ir-card')].find(c => c.querySelector('h3').textContent === title); return c ? c.textContent : null; }, TITLE);
    ok(/对 2\/5/.test(cardText || ''), `list card shows 对 2/5: ${cardText}`);
    await lib.settle(p); await p.goto(BASE + '/intensive/new'); await p.click('#tab-text');
    await p.fill('#title', `Plain ${engine}`); await p.fill('#content', 'First line in English.\n第一行中文。\nSecond line.');
    await p.click('#createBtn'); await p.waitForURL(/\/intensive#article-/); await p.waitForFunction(() => currentArticle && document.querySelector('#vContent .reader p'));
    const plain = await p.evaluate(() => ({ t: document.getElementById('vTitle').textContent, ps: [...document.querySelectorAll('#vContent .reader p')].map(p => p.className), exam: document.querySelector('#viewer .ir-body').classList.contains('has-exam') }));
    ok(plain.t === `Plain ${engine}` && JSON.stringify(plain.ps) === '["en","zh","en"]' && !plain.exam, `plain article ${JSON.stringify(plain)}`);
    await lib.settle(p); await p.goto(BASE + '/intensive/new');
    ok(await p.isVisible('#pane-text') && !(await p.isVisible('#pane-json')), 'remembers last mode');
    await p.click('#tab-json');

    // ---- 手机：题目是底部面板，平时只露当前一题；定位原文时面板收成一题、原文滚到面板上方，展开列表还在原来的位置 ----
    pc = await lib.newContext(cfg, browser, { viewport: { width: 390, height: 844 }, hasTouch: true });
    const m = await lib.newPage(pc, 10000); m.on('pageerror', e => errs.push('phone ' + e));
    await m.goto(BASE + '/intensive#article-' + encodeURIComponent(IDS.glassBridge));
    await m.waitForFunction(() => currentArticle && document.querySelector('#examPane .ir-q')); await m.waitForTimeout(400);
    const t0 = await m.evaluate(() => ({ tabs: getComputedStyle(document.getElementById('examTabs')).display, pane: getComputedStyle(document.getElementById('examPane')).display, btn: getComputedStyle(document.getElementById('examSheetBtn')).display }));
    ok(t0.tabs === 'none' && t0.pane === 'none' && t0.btn !== 'none', `phone opens on passage, 题目 in the toolbar ${JSON.stringify(t0)}`);
    await m.tap('#examSheetBtn'); await m.waitForTimeout(300);
    const peek = await m.evaluate(() => ({ shown: [...document.querySelectorAll('#examPane .ir-q')].filter(q => getComputedStyle(q).display !== 'none').map(q => q.dataset.num), title: document.getElementById('qsTitle').textContent }));
    ok(JSON.stringify(peek.shown) === '["1"]' && /第 1 题/.test(peek.title), `peek shows only the current question ${JSON.stringify(peek)}`);
    await m.tap('#examPane .ir-qs-head .ir-qs-more'); await m.waitForTimeout(300);
    await m.evaluate(() => document.querySelector('#examPane .ir-q[data-num="5"]').scrollIntoView({ block: 'center' }));
    const sc = await m.evaluate(() => document.getElementById('examPane').scrollTop);
    await m.tap('#examPane .ir-q[data-num="5"] [data-act="locate"]'); await m.waitForTimeout(900);
    const ph = await m.evaluate(() => { const ev = [...document.querySelectorAll('#vContent p.ir-ev')]; const r = ev[0].getBoundingClientRect(); const pane = document.getElementById('examPane'); const top = pane.getBoundingClientRect().top; return { peek: pane.classList.contains('is-peek'), cur: document.querySelector('#examPane .ir-q.is-cur').dataset.num, s: ev.map(p => p.dataset.s).join(), inView: r.top > 52 && r.bottom < top }; });
    ok(ph.peek && ph.cur === '5' && ph.s === '7' && ph.inView, `phone locate → sheet shrinks to Q5, sentence 7 visible above it ${JSON.stringify(ph)}`);
    await m.tap('#examPane .ir-qs-head .ir-qs-more'); await m.waitForTimeout(300);
    const sc2 = await m.evaluate(() => document.getElementById('examPane').scrollTop);
    ok(sc > 200 && Math.abs(sc2 - sc) < 2, `back to the full list keeps position ${sc} → ${sc2}`);

    ok(errs.length === 0, `page errors ${errs.join(' | ')}`);
  } catch (e) {
    await p.screenshot({ path: `${cfg.out}/import-crash-${engine}.png` }).catch(() => {});
    throw e;
  } finally {
    if (pc) await pc.close();
    await ctx.close();
  }
};

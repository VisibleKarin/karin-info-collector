// ==UserScript==
// @name         北航云盘预览保存
// @namespace    local.buaa.notice-archive
// @version      0.1.1
// @description  手动保存已打开的 Foxit 预览，自动翻页、补齐画布并合成截图 PDF。
// @match        https://bhpan.buaa.edu.cn/anyshare/*
// @grant        GM_registerMenuCommand
// @noframes
// @run-at       document-idle
// ==/UserScript==

(() => {
  'use strict';
  if (window.top !== window.self || !location.pathname.includes('/foxitreader')) return;
  if (document.getElementById('buaa-preview-export')) return;

  const VERSION = '0.1.1';
  const PAGE = '.fv__pdf-page-layout[data-index]';
  const NAV = 'input[name="gotopage-input"]';
  const state = { running: false, stop: false, pages: [], directory: null, report: null };
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  const checkStop = () => { if (state.stop) throw new Error('已停止；可以保存已经完成的页面。'); };
  const safeName = s => s.replace(/[<>:"/\\|?*\x00-\x1f]/g, '_').replace(/[. ]+$/g, '').slice(0, 145);
  const stamp = () => new Date().toLocaleString('sv-SE').replace(/\D/g, '');
  const title = () => new URL(location.href).searchParams.get('name') || document.title.replace(/ - AnyShare$/, '');

  const host = document.createElement('div');
  host.id = 'buaa-preview-export';
  host.style.cssText = 'position:fixed;right:18px;bottom:18px;z-index:2147483647';
  const ui = host.attachShadow({ mode: 'open' });
  ui.innerHTML = `<style>
    :host{all:initial} section{width:290px;background:#fff;color:#202733;border:1px solid #b7c9dc;border-radius:10px;box-shadow:0 4px 24px #0003;padding:14px;font:14px/1.5 system-ui,"Microsoft YaHei",sans-serif}
    strong{font-size:16px} p{margin:7px 0} .hint{font-size:12px;color:#586577} input[type=number]{width:52px;padding:4px;border:1px solid #bbc6d3;border-radius:4px}
    button{cursor:pointer;border:1px solid #b8c8d9;border-radius:5px;background:#f3f7fc;color:#183d64;padding:6px 9px;margin:3px 3px 3px 0;font:inherit} button:disabled{opacity:.5;cursor:default}
    #start{background:#1769b5;color:white;border-color:#1769b5} #status{white-space:pre-wrap;overflow-wrap:anywhere;max-height:150px;overflow:auto;font-size:12px}
    #close{float:right;padding:0 5px;border:0;background:white;color:#64748b} label{display:inline-block;margin:3px 0}
  </style><section>
    <button id="close" aria-label="关闭面板">×</button><strong>保存预览 PDF</strong>
    <p>第 <input id="from" type="number" min="1" value="1"> 至 <input id="to" type="number" min="1" value="1"> 页 <span id="total"></span></p>
    <label><input id="pictures" type="checkbox"> 同时保存每页 JPG（需选目录）</label>
    <p><button id="directory">选择保存目录</button><span id="dir" class="hint">默认下载目录</span></p>
    <p><button id="start" disabled>开始保存</button><button id="stop" disabled>停止</button><button id="partial" disabled>保存已完成页</button></p>
    <p id="status">等待文档加载……</p>
    <p class="hint">保存的是预览截图，不是原始 Excel。运行期间请保持此标签页打开，勿手动翻页或缩放。</p>
  </section>`;
  document.documentElement.append(host);
  if (typeof GM_registerMenuCommand === 'function') {
    GM_registerMenuCommand('打开保存预览 PDF', () => { host.style.display = 'block'; });
  }
  const $ = id => ui.getElementById(id);
  const status = s => { $('status').textContent = s; };

  function navigation() {
    const input = document.querySelector(NAV);
    const nums = input?.value.match(/(\d+)\s*\/\s*(\d+)/);
    if (!input || !nums) return null;
    return { input, current: Number(nums[1]), total: Number(nums[2]) };
  }

  async function until(fn, message, timeout = 18000) {
    const start = Date.now();
    while (Date.now() - start < timeout) {
      checkStop();
      const result = fn();
      if (result) return result;
      await sleep(100);
    }
    throw new Error(message);
  }

  function setInput(input, value) {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, String(value));
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.dispatchEvent(new Event('change', { bubbles: true }));
  }

  async function goTo(number) {
    const nav = navigation();
    if (!nav) throw new Error('找不到页码输入框。请先打开文件的 Foxit 预览。');
    nav.input.focus();
    nav.input.select();
    setInput(nav.input, number);
    for (const type of ['keydown', 'keypress', 'keyup']) {
      nav.input.dispatchEvent(new KeyboardEvent(type, { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true }));
    }
    return until(() => {
      const page = document.querySelector(`${PAGE}[data-index="${number - 1}"]`);
      const r = page?.getBoundingClientRect();
      return navigation()?.current === number && r?.width > 0 && r?.bottom > 0 && r?.top < innerHeight && page;
    }, `第 ${number} 页未能打开。停止保存，避免把上一页误当成这一页。`);
  }

  function scrollPort(page) {
    for (let e = page.parentElement; e && e !== document.documentElement; e = e.parentElement) {
      const css = getComputedStyle(e);
      if (/auto|scroll/.test(css.overflow + css.overflowX + css.overflowY) &&
          (e.scrollHeight > e.clientHeight + 2 || e.scrollWidth > e.clientWidth + 2)) return e;
    }
    throw new Error('未识别出预览滚动区域。没有生成不完整的截图，请把此提示反馈给我。');
  }

  function portRect(port) {
    const r = port.getBoundingClientRect();
    return { left: Math.max(0, r.left + port.clientLeft), top: Math.max(0, r.top + port.clientTop),
      right: Math.min(innerWidth, r.left + port.clientLeft + port.clientWidth),
      bottom: Math.min(innerHeight, r.top + port.clientTop + port.clientHeight) };
  }

  // Recompute from the actual canvas pixels as well as DOM geometry: a stable
  // width/height alone does not prove that a worker finished painting a tile.
  function signature(page) {
    return Array.from(page.querySelectorAll('canvas[id="pdfcanvas"]')).filter(c => c.width && c.height).map(c => {
      const r = c.getBoundingClientRect();
      if (r.width < 1 || r.height < 1) return '';
      const probe = document.createElement('canvas'); probe.width = 48; probe.height = 32;
      const context = probe.getContext('2d', { willReadFrequently: true });
      context.drawImage(c, 0, 0, 48, 32);
      const data = context.getImageData(0, 0, 48, 32).data;
      let hash = 2166136261;
      for (let i = 0; i < data.length; i++) hash = Math.imul(hash ^ data[i], 16777619);
      return [c.width, c.height, Math.round(r.x), Math.round(r.y), hash >>> 0].join(':');
    }).join('|');
  }

  async function settled(page) {
    let previous = '', stable = 0;
    const started = Date.now();
    while (Date.now() - started < 18000) {
      checkStop(); await sleep(130);
      const loading = page.querySelector('.fv__pdf-page-rendering:not(.rendered)');
      const current = signature(page);
      stable = current && current === previous && !loading ? stable + 1 : 0;
      previous = current;
      if (stable >= 5 && Date.now() - started >= 700) return;
    }
    throw new Error('页面绘制没有稳定下来，请稍后重试。');
  }

  function stops(length, view) {
    const out = [0];
    const last = Math.max(0, length - view);
    for (let n = Math.max(32, view * .78); n < last; n += Math.max(32, view * .78)) out.push(n);
    if (last > 1) out.push(last);
    return out;
  }

  function intersection(a, b) {
    const left = Math.max(a.left, b.left), top = Math.max(a.top, b.top);
    const right = Math.min(a.right, b.right), bottom = Math.min(a.bottom, b.bottom);
    return right > left && bottom > top ? { left, top, right, bottom } : null;
  }

  function coveredArea(rectangles) {
    const xs = [...new Set(rectangles.flatMap(r => [r.left, r.right]))].sort((a, b) => a - b);
    let area = 0;
    for (let i = 1; i < xs.length; i++) {
      const intervals = rectangles.filter(r => r.left <= xs[i - 1] && r.right >= xs[i]).map(r => [r.top, r.bottom]).sort((a, b) => a[0] - b[0]);
      let height = 0, end = -Infinity;
      for (const [a, b] of intervals) { height += Math.max(0, b - Math.max(a, end)); end = Math.max(end, b); }
      area += (xs[i] - xs[i - 1]) * height;
    }
    return area;
  }

  async function capture(number) {
    const page = await goTo(number), port = scrollPort(page);
    const oldBehavior = port.style.scrollBehavior; port.style.scrollBehavior = 'auto';
    const initial = page.getBoundingClientRect(), pr = portRect(port);
    if (pr.right - pr.left < 150 || pr.bottom - pr.top < 150) throw new Error('预览区域太小，请先把浏览器窗口展开。');
    const scale = Math.min(2, Math.max(1.5, devicePixelRatio));
    const output = document.createElement('canvas');
    output.width = Math.ceil(initial.width * scale); output.height = Math.ceil(initial.height * scale);
    if (output.width * output.height > 45000000) throw new Error('单页太大，请先降低预览器的缩放比例再运行。');
    const ctx = output.getContext('2d'); ctx.fillStyle = 'white'; ctx.fillRect(0, 0, output.width, output.height);
    const coverage = []; let tile = 0;
    const xs = stops(initial.width, pr.right - pr.left - 4), ys = stops(initial.height, pr.bottom - pr.top - 4);
    try {
      for (const y of ys) for (const x of xs) {
        checkStop();
        const before = page.getBoundingClientRect(), view = portRect(port);
        port.scrollLeft += before.left - view.left + x;
        port.scrollTop += before.top - view.top + y;
        status(`正在保存第 ${number} 页\n补齐画布 ${++tile}/${xs.length * ys.length}；已完成 ${state.pages.length} 页。`);
        await settled(page);
        const pageR = page.getBoundingClientRect(), viewport = portRect(port);
        if (Math.abs(pageR.width - initial.width) > 2 || Math.abs(pageR.height - initial.height) > 2) throw new Error('运行时页面尺寸发生变化，请保持缩放和窗口尺寸不变后重试。');
        for (const source of page.querySelectorAll('canvas[id="pdfcanvas"]')) {
          if (!source.width || !source.height) continue;
          const sourceR = source.getBoundingClientRect();
          const visible = intersection(sourceR, viewport);
          const r = visible && intersection(visible, pageR);
          if (!r || sourceR.width < 1 || sourceR.height < 1) continue;
          ctx.drawImage(source,
            (r.left - sourceR.left) * source.width / sourceR.width, (r.top - sourceR.top) * source.height / sourceR.height,
            (r.right - r.left) * source.width / sourceR.width, (r.bottom - r.top) * source.height / sourceR.height,
            (r.left - pageR.left) * scale, (r.top - pageR.top) * scale, (r.right - r.left) * scale, (r.bottom - r.top) * scale);
          coverage.push({ left: r.left - pageR.left, top: r.top - pageR.top, right: r.right - pageR.left, bottom: r.bottom - pageR.top });
        }
      }
      const ratio = coveredArea(coverage) / (initial.width * initial.height);
      // A one-pixel edge tolerance is allowed. Missing columns or rows are not.
      if (ratio < .995) throw new Error(`第 ${number} 页画布仅覆盖 ${(100 * ratio).toFixed(1)}%，已停止，未把该页标记为完成。`);
      const sample = document.createElement('canvas'); sample.width = 240; sample.height = 160;
      const sampleContext = sample.getContext('2d', { willReadFrequently: true });
      sampleContext.drawImage(output, 0, 0, 240, 160);
      const pixels = sampleContext.getImageData(0, 0, 240, 160).data;
      let ink = 0;
      for (let i = 0; i < pixels.length; i += 4) if (Math.min(pixels[i], pixels[i + 1], pixels[i + 2]) < 235) ink++;
      if (ink < 20) throw new Error(`第 ${number} 页看起来是空白页，已停止，请确认页面加载完成后重试。`);
      const blob = await new Promise((resolve, reject) => output.toBlob(b => b ? resolve(b) : reject(new Error('无法导出画布。')), 'image/jpeg', .95));
      const bytes = new Uint8Array(await blob.arrayBuffer());
      const digest = Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', bytes))).map(x => x.toString(16).padStart(2, '0')).join('');
      const previous = state.pages.find(p => p.sha256 === digest);
      if (previous) throw new Error(`第 ${number} 页与第 ${previous.number} 页图像完全相同，已停止，请核对翻页。`);
      return { number, bytes, blob, width: output.width, height: output.height, cssWidth: initial.width, cssHeight: initial.height, coverage: ratio, sha256: digest };
    } finally { port.style.scrollBehavior = oldBehavior; output.width = 0; output.height = 0; }
  }

  // Minimal image-only PDF writer: UTF-8 lengths and binary stream offsets are
  // counted as bytes. No third-party script or external service is required.
  function pdf(pages) {
    const enc = new TextEncoder(), objects = new Map();
    const text = s => enc.encode(s);
    objects.set(1, [text('<< /Type /Catalog /Pages 2 0 R >>')]);
    objects.set(2, [text(`<< /Type /Pages /Count ${pages.length} /Kids [${pages.map((_, i) => `${3 + i * 3} 0 R`).join(' ')}] >>`)]);
    pages.forEach((p, i) => {
      const id = 3 + i * 3, w = +(p.cssWidth * .75).toFixed(3), h = +(p.cssHeight * .75).toFixed(3);
      objects.set(id, [text(`<< /Type /Page /Parent 2 0 R /MediaBox [0 0 ${w} ${h}] /Resources << /XObject << /Im0 ${id + 1} 0 R >> >> /Contents ${id + 2} 0 R >>`)]);
      objects.set(id + 1, [text(`<< /Type /XObject /Subtype /Image /Width ${p.width} /Height ${p.height} /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode /Length ${p.bytes.length} >>\nstream\n`), p.bytes, text('\nendstream')]);
      const commands = text(`q\n${w} 0 0 ${h} 0 0 cm\n/Im0 Do\nQ\n`);
      objects.set(id + 2, [text(`<< /Length ${commands.length} >>\nstream\n`), commands, text('endstream')]);
    });
    const chunks = [text('%PDF-1.4\n% Buaa preview screenshots\n')], offsets = [0];
    let length = chunks[0].length;
    for (let id = 1; id <= objects.size; id++) {
      offsets[id] = length;
      const parts = [text(`${id} 0 obj\n`), ...objects.get(id), text('\nendobj\n')];
      chunks.push(...parts); length += parts.reduce((sum, b) => sum + b.length, 0);
    }
    const xref = length;
    chunks.push(text(`xref\n0 ${objects.size + 1}\n0000000000 65535 f \n${offsets.slice(1).map(x => String(x).padStart(10, '0') + ' 00000 n \n').join('')}trailer\n<< /Size ${objects.size + 1} /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF\n`));
    return new Blob(chunks, { type: 'application/pdf' });
  }

  async function save(name, blob) {
    if (state.directory) {
      let fileName = name;
      try { await state.directory.getFileHandle(fileName); fileName = name.replace(/(\.[^.]+)$/, '_' + crypto.randomUUID().slice(0, 6) + '$1'); }
      catch (e) { if (e.name !== 'NotFoundError') throw e; }
      const handle = await state.directory.getFileHandle(fileName, { create: true });
      const stream = await handle.createWritable(); await stream.write(blob); await stream.close();
    } else {
      const link = document.createElement('a'), url = URL.createObjectURL(blob);
      link.href = url; link.download = name; link.click(); setTimeout(() => URL.revokeObjectURL(url), 60000);
    }
  }

  async function savePdf(partial = false) {
    if (!state.pages.length) throw new Error('还没有保存完整页面。');
    const label = partial ? `_未完成_${state.pages.length}页` : '';
    const stem = `${safeName(title().replace(/\.[^.]+$/, ''))}_预览截图${label}_${state.report.started}`;
    await save(stem + '.pdf', pdf(state.pages));
  }

  $('directory').onclick = async () => {
    if (!window.showDirectoryPicker) { status('这个浏览器不能直接选择目录；完成后会下载 PDF，再由你移动到公示目录。'); return; }
    try { state.directory = await window.showDirectoryPicker({ mode: 'readwrite' }); $('dir').textContent = state.directory.name; }
    catch (e) { if (e.name !== 'AbortError') status('目录未能打开：' + e.message); }
  };
  $('stop').onclick = () => { state.stop = true; status('正在停止，保留已完成页……'); };
  $('close').onclick = () => { if (!state.running) host.style.display = 'none'; else status('请先停止保存，再关闭面板。'); };
  $('partial').onclick = () => savePdf(true).then(() => status('已保存未完成版 PDF；文件名已标明不完整。')).catch(e => status(e.message));
  $('start').onclick = async () => {
    if (state.running) return;
    const nav = navigation(), from = Number($('from').value), to = Number($('to').value);
    if (!nav || !Number.isInteger(from) || !Number.isInteger(to) || from < 1 || to < from || to > nav.total) { status('页码范围不正确。'); return; }
    if ($('pictures').checked && !state.directory) { status('同时保存图片时，请先选择保存目录，避免浏览器拦截连续下载。'); return; }
    if (state.pages.length && !confirm('重新开始会清空面板中暂存的页面，已经写入磁盘的文件会保留。继续吗？')) return;
    let port;
    try { port = scrollPort(document.querySelector(PAGE)); }
    catch (e) { status(e.message); return; }
    const original = nav.current;
    const oldScroll = port && { left: port.scrollLeft, top: port.scrollTop };
    state.running = true; state.stop = false; state.pages = [];
    state.report = { version: VERSION, sourceUrl: location.href, title: title(), totalPagesInViewer: nav.total, requestedRange: [from, to], started: stamp(), startedAt: new Date().toISOString(), method: '读取并拼合当前预览器的可见画布；自动翻页；截图 PDF；未取得原始 Excel', errors: [] };
    for (const id of ['start', 'directory', 'from', 'to', 'pictures', 'partial']) $(id).disabled = true;
    $('stop').disabled = false;
    try {
      for (let number = from; number <= to; number++) {
        const page = await capture(number); state.pages.push(page);
        if ($('pictures').checked) await save(`${safeName(title())}_${state.report.started}_第${String(number).padStart(3, '0')}页.jpg`, page.blob);
      }
      await savePdf(false);
      status(`已保存 ${state.pages.length} 页 PDF。\n请打开 PDF 检查表格、页序和清晰度。`);
    } catch (e) {
      state.report.errors.push(e.name === 'SecurityError' ? '浏览器限制读取画布；需要改用截图工具。' : e.message);
      status(`未完成：${state.report.errors.at(-1)}\n已完成 ${state.pages.length}/${to - from + 1} 页。${state.pages.length ? '可点“保存已完成页”。' : ''}`);
      console.error('[北航预览保存]', e);
    } finally {
      state.stop = false;
      try { await goTo(original); if (port && oldScroll) { port.scrollLeft = oldScroll.left; port.scrollTop = oldScroll.top; } } catch (_) { /* do not hide the original capture error */ }
      state.running = false;
      for (const id of ['start', 'directory', 'from', 'to', 'pictures']) $(id).disabled = false;
      $('stop').disabled = true; $('partial').disabled = !state.pages.length;
    }
  };

  const ready = setInterval(() => {
    if (!host.isConnected) { clearInterval(ready); return; }
    const nav = navigation();
    if (!nav || !document.querySelector(`${PAGE} canvas[id="pdfcanvas"]`)) return;
    $('to').value = nav.total; $('from').max = nav.total; $('to').max = nav.total;
    $('total').textContent = `共 ${nav.total} 页`; $('start').disabled = false;
    status(`已识别 ${nav.total} 页。点击“开始保存”。`); clearInterval(ready);
  }, 700);
})();

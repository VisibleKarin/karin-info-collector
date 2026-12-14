/* Local fixture tests only. This never connects to the university website. */
const fs = require('node:fs/promises');
const path = require('node:path');
const http = require('node:http');
const assert = require('node:assert/strict');
const config = require('../运行环境.json');
const { chromium } = require(config.playwright);
const HERE = __dirname;
const OUTPUT = path.resolve(HERE, '../缓存/浏览器脚本验证');

const fixture = `<!doctype html><html><meta charset="utf-8"><style>
body{margin:0;font-family:Arial} #toolbar{height:58px} #viewer{width:100vw;height:calc(100vh - 58px);overflow:auto;position:relative}
#pages{width:1500px} .fv__pdf-page-layout{position:relative;width:1500px;height:800px;margin-bottom:12px;background:white}
canvas{position:absolute} input{width:100px}
</style><div id="toolbar"><input name="gotopage-input" value="1 / 3"></div><div id="viewer"><div id="pages"></div></div><script>
const port=document.getElementById('viewer'), nav=document.querySelector('input');
for(let n=1;n<=3;n++){
 const full=document.createElement('canvas');full.width=1500;full.height=800;const c=full.getContext('2d');
 c.fillStyle='white';c.fillRect(0,0,1500,800);c.fillStyle='black';c.font='30px Arial';c.fillText('PAGE '+n,100,70);
 for(let x=0;x<1500;x+=100)for(let y=100;y<760;y+=40){c.strokeStyle='#333';c.strokeRect(x,y,100,40);c.font='14px Arial';c.fillText(n+':'+x+','+y,x+5,y+25);}
 [['#ff0000',0,0],['#00ff00',1460,0],['#0000ff',0,760],['#ffff00',1460,760]].forEach(([v,x,y])=>{c.fillStyle=v;c.fillRect(x,y,40,40)});
 const p=document.createElement('div');p.className='fv__pdf-page-layout';p.dataset.index=n-1;p._full=full;
 p.innerHTML='<div class="fv__pdf-page-rendering rendered"></div><canvas id="pdfcanvas"></canvas>';
 document.getElementById('pages').append(p);
}
function paint(){
 const vr=port.getBoundingClientRect();
 document.querySelectorAll('.fv__pdf-page-layout').forEach(p=>{
  const r=p.getBoundingClientRect(), c=p.querySelector('canvas');
  if(r.bottom<vr.top||r.top>vr.bottom){c.width=0;return}
  const x=Math.max(0,Math.floor(vr.left-r.left-24)),y=Math.max(0,Math.floor(vr.top-r.top-24));
  const w=Math.max(1,Math.min(1500-x,port.clientWidth+48)),h=Math.max(1,Math.min(800-y,port.clientHeight+48));
  c.width=w*2;c.height=h*2;c.style.cssText='left:'+x+'px;top:'+y+'px;width:'+w+'px;height:'+h+'px';
  c.getContext('2d').drawImage(p._full,x,y,w,h,0,0,c.width,c.height);
 });
}
port.addEventListener('scroll',()=>setTimeout(paint,35));
nav.addEventListener('keydown',e=>{if(e.key==='Enter'){const n=Math.max(1,Math.min(3,parseInt(nav.value)));nav.value=n+' / 3';port.scrollTop=(n-1)*812;paint();}});
paint();window.addEventListener('resize',paint);
</script></html>`;

(async () => {
  await fs.mkdir(OUTPUT, { recursive: true });
  const server = http.createServer((req, res) => { res.writeHead(200, { 'content-type': 'text/html; charset=utf-8' }); res.end(fixture); });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  let browser;
  const report = { liveSiteTested: false, tests: [], errors: [] };
  try {
    browser = await chromium.launch({ executablePath: config.browser_executable, headless: true });
    const context = await browser.newContext({ viewport: { width: 520, height: 420 }, acceptDownloads: true });
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', e => errors.push(e.message));
    page.on('dialog', d => d.accept());
    await page.goto(`http://127.0.0.1:${server.address().port}/anyshare/zh-cn/foxitreader?name=fixture.xlsx`);
    const folderWrites = [];
    // Exercise the real directory-saving branch without granting any real directory permission.
    await page.exposeFunction('fixtureWrite', async (name, bytes) => {
      const safe = path.basename(name);
      await fs.writeFile(path.join(OUTPUT, safe), Buffer.from(bytes)); folderWrites.push(safe);
    });
    await page.evaluate(() => {
      const existing = new Set();
      window.GM_registerMenuCommand = (label, callback) => { window.fixtureMenu = { label, callback }; return 1; };
      window.showDirectoryPicker = async () => ({
        name: 'local-test',
        getFileHandle: async (name, options) => {
          if (!options?.create && !existing.has(name)) throw new DOMException('Not found', 'NotFoundError');
          existing.add(name);
          return { createWritable: async () => ({ write: async blob => window.fixtureWrite(name, Array.from(new Uint8Array(await blob.arrayBuffer()))), close: async () => {} }) };
        }
      });
    });
    await page.addScriptTag({ path: path.join(HERE, '北航云盘预览保存.user.js') });
    const ui = page.locator('#buaa-preview-export');
    await ui.locator('#start').waitFor();
    await page.waitForFunction(() => !document.getElementById('buaa-preview-export').shadowRoot.getElementById('start').disabled);
    await ui.locator('#directory').click();
    await ui.locator('#pictures').check();
    await ui.locator('#close').click();
    assert.equal(await ui.isVisible(), false);
    assert.equal(await page.evaluate(() => window.fixtureMenu.label), '打开保存预览 PDF');
    await page.evaluate(() => window.fixtureMenu.callback());
    assert.equal(await ui.isVisible(), true);
    assert.equal(await ui.locator('#pictures').isChecked(), true);
    assert.equal(await ui.locator('#dir').textContent(), 'local-test');
    report.tests.push('Tampermonkey menu registration and close/reopen preserve settings');
    await ui.locator('#start').click();
    await page.waitForFunction(() => /已保存 3 页 PDF/.test(document.getElementById('buaa-preview-export').shadowRoot.getElementById('status').textContent), null, { timeout: 90000 });
    assert(!folderWrites.some(x => x.endsWith('.json')));
    assert.equal(folderWrites.filter(x => x.endsWith('.pdf')).length, 1);
    const pictures = folderWrites.filter(x => x.endsWith('.jpg'));
    assert.equal(pictures.length, 3);
    for (const file of pictures) {
      const colors = await page.evaluate(async jpeg => {
        const image = new Image(); image.src = 'data:image/jpeg;base64,' + jpeg; await image.decode();
        const canvas = document.createElement('canvas'); canvas.width = image.width; canvas.height = image.height;
        const c = canvas.getContext('2d'); c.drawImage(image, 0, 0);
        return [[10,10],[canvas.width-10,10],[10,canvas.height-10],[canvas.width-10,canvas.height-10]].map(([x,y]) => Array.from(c.getImageData(x,y,1,1).data).slice(0,3));
      }, (await fs.readFile(path.join(OUTPUT, file))).toString('base64'));
      const targets = [[255,0,0],[0,255,0],[0,0,255],[255,255,0]];
      colors.forEach((rgb, i) => rgb.forEach((v,j) => assert(Math.abs(v-targets[i][j])<18, `Missing edge in ${file}: ${colors}`)));
    }
    report.tests.push('520x420 narrow viewport: all 3 wide pages and all four corner markers retained');
    report.tests.push('3 complete page images plus PDF saved; no JSON exported');
    report.pdf = path.join(OUTPUT, folderWrites.find(x => x.endsWith('.pdf')));
    // Stop after one page, explicitly save a clearly labelled partial PDF.
    await ui.locator('#start').click();
    await page.waitForFunction(() => /已完成 1 页/.test(document.getElementById('buaa-preview-export').shadowRoot.getElementById('status').textContent), null, { timeout: 30000 });
    await ui.locator('#stop').click();
    await page.waitForFunction(() => !document.getElementById('buaa-preview-export').shadowRoot.getElementById('partial').disabled);
    await ui.locator('#partial').click();
    await page.waitForFunction(() => /已保存未完成版/.test(document.getElementById('buaa-preview-export').shadowRoot.getElementById('status').textContent));
    const partialName = folderWrites.find(x => x.includes('未完成_1页') && x.endsWith('.pdf'));
    assert(partialName);
    assert(!folderWrites.some(x => x.endsWith('.json')));
    await ui.locator('#close').click();
    await page.evaluate(() => window.fixtureMenu.callback());
    assert.equal(await ui.locator('#partial').isEnabled(), true);
    report.tests.push('stop, save partial PDF without JSON, close/reopen retains completed pages');
    assert.deepEqual(errors, []);
    report.tests.push('no browser script errors');
  } catch (e) { report.errors.push(e.stack); process.exitCode = 1; }
  finally {
    if (browser) await browser.close(); server.close();
    await fs.writeFile(path.join(HERE, '验证结果.json'), JSON.stringify(report, null, 2));
    console.log(JSON.stringify(report, null, 2));
  }
})();

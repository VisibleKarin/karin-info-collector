// Selected notices only. Public pages use an isolated headless browser.
const fs = require('node:fs');
const path = require('node:path');
const manifest = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const { chromium } = require(manifest.runtime.playwright || 'playwright');

(async () => {
  const browser = await chromium.launch({headless:true, executablePath:manifest.runtime.browser_executable || undefined});
  const results = [];
  try {
    const context = await browser.newContext({viewport:{width:1600,height:1000}, deviceScaleFactor:1, locale:'zh-CN', timezoneId:'Asia/Shanghai'});
    for (const job of manifest.jobs) {
      const page = await context.newPage();
      try {
        const response = await page.goto(job.url, {waitUntil:'networkidle', timeout:65000});
        if (!response || response.status() >= 400) throw new Error('页面返回异常状态 '+response?.status());
        const bodyText = await page.locator('body').innerText();
        if (/访问验证|人机验证|验证码/.test(await page.title()) || bodyText.length < 50) throw new Error('页面可能要求人工验证');
        if (job.expectedTitle && !bodyText.replace(/\s/g,'').includes(job.expectedTitle.replace(/\s/g,''))) throw new Error('页面标题与所选公示不一致');
        await page.evaluate(async () => {
          await document.fonts.ready;
          for(let y=0;y<document.documentElement.scrollHeight;y+=800) window.scrollTo(0,y);
          await Promise.all(Array.from(document.images).map(img=>img.decode?.().catch(()=>{})));
          window.scrollTo(0,0);
        });
        // Allow scroll-triggered display animations to settle without changing page content.
        await page.waitForTimeout(1200);
        fs.mkdirSync(path.dirname(job.path), {recursive:true});
        await page.screenshot({path:job.path, fullPage:true, animations:'disabled', timeout:45000});
        const dimensions = await page.evaluate(()=>({width:document.documentElement.scrollWidth,height:document.documentElement.scrollHeight}));
        results.push({id:job.id,path:job.path,full_page:true,format:'PNG',captured_at:new Date().toISOString(),...dimensions});
      } catch(error) {
        results.push({id:job.id,error:String(error)});
      } finally { await page.close(); }
    }
  } finally { await browser.close(); }
  process.stdout.write(JSON.stringify(results));
})().catch(error=>{console.error(error);process.exitCode=1;});

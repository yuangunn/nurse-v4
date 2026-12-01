// 설명서 PDF 만들기 — 페이지 넘침·바닥글 겹침을 먼저 검사하고 A4 로 출력한다.
//   node docs/manual/build.mjs            (그림은 미리 docs/manual/shots/ 에 있어야 한다 → shots.mjs)
//   PW_CHROMIUM=/path/to/chrome node docs/manual/build.mjs
import { chromium } from 'playwright-core';
import path from 'node:path';
import fs from 'node:fs';
import { fileURLToPath } from 'node:url';

// 본앱 설명서도 같은 스크립트로 만든다:  node docs/manual/build.mjs app
//   app → docs/manual-app/manual.html 을 읽어 PDF 와 frontend/assets/manual.html(서버가 /assets/ 로 내보낸다)을 만든다
const BASE = path.dirname(fileURLToPath(import.meta.url));
const APP  = process.argv[2] === 'app';
const HERE = APP ? path.resolve(BASE, '../manual-app') : BASE;
const SRC  = path.join(HERE, 'manual.html');
const OUT  = path.join(HERE, APP ? '간호사_근무표_사용설명서.pdf' : '어싸인_배정표_사용설명서.pdf');
const EXE  = process.env.PW_CHROMIUM || '/opt/pw-browsers/chromium-1194/chrome-linux/chrome';

if (!fs.existsSync(path.join(HERE, 'shots'))) {
  console.error(`그림이 없다 — 먼저 node ${APP ? 'docs/manual-app' : 'docs/manual'}/shots.mjs 로 캡처할 것`);
  process.exit(1);
}

const browser = await chromium.launch({ executablePath: EXE, args: ['--no-sandbox'] });
const page = await browser.newPage({ viewport: { width: 900, height: 1300 } });
await page.goto('file://' + SRC, { waitUntil: 'load' });
await page.evaluate(() => document.fonts.ready);
await page.waitForTimeout(1200);

// 한 쪽에 다 들어가는지 — 스크롤 넘침 + 바닥글(쪽 번호) 겹침
const bad = await page.evaluate(() => {
  const out = [];
  document.querySelectorAll('.pg').forEach((pg, i) => {
    const ft = pg.querySelector('.pgft');
    const ftTop = ft ? ft.getBoundingClientRect().top : pg.getBoundingClientRect().bottom;
    let maxB = -1e9, who = '';
    pg.querySelectorAll(':scope > *').forEach(el => {
      if (el.classList.contains('pgft') || el.classList.contains('pgnum') || el.classList.contains('foot')) return;
      const r = el.getBoundingClientRect();
      if (r.bottom > maxB) { maxB = r.bottom; who = el.tagName + '.' + el.className; }
    });
    const gap = Math.round(ftTop - maxB);
    const over = pg.scrollHeight > pg.clientHeight + 2;
    if (gap < 8 || over) out.push({ pg: i + 1, gap, over, who });
  });
  return out;
});
if (bad.length) {
  console.error('넘치는 쪽:', JSON.stringify(bad));
  await browser.close();
  process.exit(1);
}

await page.pdf({ path: OUT, format: 'A4', printBackground: true, preferCSSPageSize: true,
                 margin: { top: '0mm', right: '0mm', bottom: '0mm', left: '0mm' } });
// 프로그램 안에서 보는 설명서(manual.embed.html) — 그림을 WebP 로 줄여 문서 안에 넣은 한 파일.
// standalone 빌드(scripts/build-assign-standalone.mjs)가 이 파일을 assign.html 에 싣는다. shots/ 는 커밋하지 않으므로 이 파일을 커밋한다.
// 서체는 싣지 않는다 — assign.html 에 이미 들어 있는 Pretendard 를 열 때 끼운다(/*APP_FONT*/ 자리).
const EMBED = APP ? path.resolve(BASE, '../../frontend/assets/manual.html') : path.join(HERE, 'manual.embed.html');
fs.mkdirSync(path.dirname(EMBED), { recursive: true });
// 파일에서 읽은 그림은 캔버스에서 꺼낼 수 없다(file:// 은 남의 출처로 친다) — 그림 바이트를 여기서 읽어 data URL 로 건넨다
for (const src of await page.evaluate(() => [...new Set([...document.querySelectorAll('img')].map(i => i.getAttribute('src')))])) {
  const png = 'data:image/png;base64,' + fs.readFileSync(path.join(HERE, src)).toString('base64');
  await page.evaluate(async ([src, png]) => {
    const im = new Image(); im.src = png; await im.decode();
    const w = Math.min(im.naturalWidth, 1400), h = Math.round(im.naturalHeight * w / im.naturalWidth);
    const cv = document.createElement('canvas'); cv.width = w; cv.height = h;
    const cx = cv.getContext('2d'); cx.imageSmoothingQuality = 'high'; cx.drawImage(im, 0, 0, w, h);
    const url = cv.toDataURL('image/webp', 0.82);
    for (const img of document.querySelectorAll('img')) if (img.getAttribute('src') === src) img.setAttribute('src', url);
  }, [src, png]);
}
const embed = await page.evaluate(() => {
  document.querySelectorAll('.pg').forEach((pg, i) => { pg.id = 'mp' + (i + 1); const h1 = pg.querySelector('h1');
    pg.dataset.t = h1 ? [...h1.childNodes].filter(n => n.nodeType === 3).map(n => n.textContent).join('').trim() : (i ? '' : '표지'); });
  return '<!doctype html>' + document.documentElement.outerHTML;
});
// 본앱은 서버가 서체 파일을 내보내므로 그 주소를 적고, 배정표(단일 파일)는 열 때 끼울 자리만 남긴다
fs.writeFileSync(EMBED, embed.replace(/@font-face\{[^}]*\}/, APP
  ? "@font-face{font-family:'Pretendard';src:url(../fonts/PretendardVariable.woff2) format('woff2-variations');font-weight:45 920;font-display:swap}"
  : '/*APP_FONT*/'));
await browser.close();
console.log(`프로그램용 ${path.basename(EMBED)} — ${Math.round(fs.statSync(EMBED).size / 1024)} KB`);
const n = (fs.readFileSync(SRC, 'utf8').match(/class="pg[ "]/g) || []).length;
console.log(`PDF ${path.basename(OUT)} — ${n}쪽 · ${Math.round(fs.statSync(OUT).size / 1024)} KB`);

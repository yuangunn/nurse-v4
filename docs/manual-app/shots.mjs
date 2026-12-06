// 본앱 사용설명서용 실제 화면 캡처 — 빈 자료 폴더로 서버를 따로 띄우고 **예시 병동**(가상의 간호사 18명)에서 찍는다.
//   PW_CHROMIUM=/path/to/chrome node docs/manual-app/shots.mjs
// 근무표를 실제로 한 번 만든다(초안까지 2~3분). 병동 자료·실제 이름은 쓰지 않는다 — 예시 병동의 이름은 앱이 지어낸 것이다(*김지현 …).
import { chromium } from 'playwright-core';
import { spawn } from 'node:child_process';
import { mkdirSync, mkdtempSync, rmSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
const HERE = path.dirname(fileURLToPath(import.meta.url)), ROOT = path.resolve(HERE, '../..');
const OUT = path.join(HERE, 'shots') + path.sep; mkdirSync(OUT, { recursive: true });
const PORT = process.env.MANUAL_PORT || '5793', URL0 = `http://127.0.0.1:${PORT}/`;
const DATA = mkdtempSync(path.join(os.tmpdir(), 'manual-app-'));
const srv = spawn('python3', ['main.py'], { cwd: ROOT, env: { ...process.env, APPDATA: DATA, NURSE_NO_BROWSER: '1', NURSE_PORT: PORT }, stdio: 'ignore' });
const stop = () => { try { srv.kill(); } catch {} try { rmSync(DATA, { recursive: true, force: true }); } catch {} };
process.on('exit', stop);
for (let i = 0; i < 60; i++) { try { if ((await fetch(URL0)).ok) break; } catch {} await new Promise(r => setTimeout(r, 500)); }

const browser = await chromium.launch({ executablePath: process.env.PW_CHROMIUM || '/opt/pw-browsers/chromium-1194/chrome-linux/chrome', args: ['--no-sandbox', '--lang=ko-KR'] });
const page = await (await browser.newContext({ viewport: { width: 1920, height: 1080 }, deviceScaleFactor: 2, locale: 'ko-KR' })).newPage();
const errs = []; page.on('pageerror', e => errs.push(String(e)));
const wait = ms => page.waitForTimeout(ms);
const app = fn => page.evaluate(fn);
const shot = async (name, clip) => { await wait(300); await page.screenshot({ path: OUT + name + '.png', ...(clip ? { clip } : {}) }); console.log('  ' + name); };
const el = async (name, sel, pad = 0) => { const h = await page.$(sel); if (!h || !(await h.isVisible())) { console.log('  !! 없음 ' + sel); return; }
  const b = await h.boundingBox(); await shot(name, { x: Math.max(0, b.x - pad), y: Math.max(0, b.y - pad), width: Math.min(1920, b.width + pad * 2), height: Math.min(1080, b.height + pad * 2) }); };
const quiet = () => app(() => { const a = Alpine.$data(document.querySelector('[x-data]')); a.toasts = []; document.querySelectorAll('.rtip,[role=tooltip]').forEach(x => x.remove()); });
const away = async () => { await page.mouse.move(960, 1060); await wait(250); };

await page.goto(URL0); await wait(2500);
// ── 시작 방법 고르기 ──
await el('01-start', '[data-rd="start"] .rstart-card, [data-rd="start-choose"]', 24);
await page.click('[data-rd="start-paste"]'); await wait(400); await el('02-start-name', '[data-rd="start"] .rstart-card, [data-rd="start-name-form"]', 24);
await app(() => Alpine.$data(document.querySelector('[x-data]')).startBack()); await wait(300);
// ── 예시 병동 ──
await page.click('[data-rd="start-demo"]'); await wait(4500); await away();
await shot('03-top', { x: 0, y: 0, width: 1920, height: 136 });
await shot('04-preinput', { x: 0, y: 0, width: 1920, height: 800 });
// 칸 창 · 가져오기 메뉴
await page.mouse.click(609, 278); await wait(600); await el('05-cell', '[data-rd="cell-popup"]', 8); await page.keyboard.press('Escape'); await wait(300);
await page.click('[data-rd="btn-import"]'); await wait(400); await shot('06-import', { x: 980, y: 136, width: 940, height: 190 }); await page.keyboard.press('Escape'); await page.mouse.click(960, 1000); await wait(300);
// ── 설정 ──
await page.click('[data-rd="step-gear"]'); await wait(1200); await away(); await shot('07-roster', { x: 0, y: 90, width: 1400, height: 620 });
await page.click('button:has-text("간호사 추가")'); await wait(700); await el('08-nurse', '[data-rd="nurse-modal"] .rmodal, [data-rd="nurse-modal"]', 0); await page.keyboard.press('Escape'); await wait(300);
await page.click('button:has-text("필요 인원")'); await wait(900); await away(); await shot('09-reqs', { x: 0, y: 90, width: 1400, height: 560 });
await page.click('button:has-text("규칙")'); await wait(900); await away(); await shot('10-rules', { x: 0, y: 90, width: 1400, height: 900 });
// ── 분석 ──
await page.click('[data-rd="step-2"]'); await wait(1800); await away(); await shot('11-analysis', { x: 0, y: 90, width: 1300, height: 830 });
// ── 근무표 만들기 ──
await page.click('[data-rd="step-3"]'); await wait(1200); await away(); await shot('12-empty', { x: 0, y: 90, width: 1920, height: 640 });
await page.click('[data-rd="btn-make"]'); await wait(700); await el('13-make-count', '[data-rd="make"] .rmodal');
await page.click('[data-rd="make-one"]'); await wait(600); await el('14-make-dir', '[data-rd="make"] .rmodal');
await page.click('[data-rd="make-next"]'); await wait(600); await el('15-make-time', '[data-rd="make"] .rmodal');
await page.click('[data-rd="make-start"]'); await wait(9000); await quiet(); await shot('16-running', { x: 0, y: 90, width: 1920, height: 560 });
// 첫 표가 나올 때까지 (초안 1분 30초쯤)
for (let i = 0; i < 150; i++) { const has = await app(() => Object.keys(Alpine.$data(document.querySelector('[x-data]')).schedule || {}).length); if (has) break; await wait(2000); }
await wait(2500); await quiet(); await shot('17-first-table', { x: 0, y: 90, width: 1920, height: 900 });
// 멈추기 → 결과 요약
if (await page.$('[data-rd="btn-stop"]') && await page.isVisible('[data-rd="btn-stop"]')) { await page.click('[data-rd="btn-stop"]'); }
for (let i = 0; i < 60; i++) { if (!(await app(() => Alpine.$data(document.querySelector('[x-data]')).generating))) break; await wait(1500); }
await wait(2500); await quiet();
if (await page.$('[data-rd="story"]') && await page.isVisible('[data-rd="story"]')) { await el('18-story', '[data-rd="story"] .rmodal'); await app(() => { const a = Alpine.$data(document.querySelector('[x-data]')); if (a.story) a.story.open = false; }); await wait(400); }
await away(); await quiet(); await shot('19-schedule', { x: 0, y: 90, width: 1920, height: 900 });
await el('20-verbar', '[data-rd="ver-bar"]', 6);
for (const [name, sel] of [['21-view', '[data-rd="btn-view"]'], ['22-export', '[data-rd="btn-export"]']]) { await page.click(sel); await wait(500); await shot(name, { x: 1100, y: 136, width: 820, height: 560 }); await page.keyboard.press('Escape'); await page.mouse.click(300, 1040); await wait(300); }
// 칸을 눌러 손으로 고치기
{ // 표의 첫 사람 줄에서 이 달 첫 주 화요일쯤의 칸 — 이름으로 줄을 찾고 그 줄의 아홉째 칸을 누른다
  const pt = await app(() => { const tds = [...document.querySelectorAll('td,th')].filter(e => /^\*/.test((e.innerText || '').trim()) && e.getBoundingClientRect().width > 60);
    const r = tds[0] && tds[0].getBoundingClientRect(); return r ? { x: r.right + 38 * 9 - 18, y: r.top + r.height / 2 } : null; });
  if (pt) { await page.mouse.click(pt.x, pt.y); await wait(800); await el('23-edit-cell', '[data-rd="cell-popup"]', 8); await page.keyboard.press('Escape'); await wait(300); } }
// 저장 · 불러오기
await page.click('[data-rd="btn-load"]'); await wait(500); await shot('24-load', { x: 1100, y: 136, width: 820, height: 420 }); await page.keyboard.press('Escape'); await page.mouse.click(300, 1040); await wait(300);
// 병동 바꾸기
await app(() => Alpine.$data(document.querySelector('[x-data]')).switchProfile()); await wait(800); await shot('25-switch', { x: 460, y: 200, width: 1000, height: 640 });
console.log(errs.length ? '오류: ' + errs.join(' / ') : '오류: 없음');
await browser.close(); stop(); process.exit(0);

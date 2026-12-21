// 본앱 '버전마다 바뀐 점' 자료 만들기 — 태그마다 그때의 RELEASE_NOTES.md 맨 위 묶음을 모아 frontend/js/news-data.js 로 쓴다.
// 지금 버전(electron/package.json)은 작업 폴더의 RELEASE_NOTES.md 에서 읽는다 — 릴리스 커밋을 만들기 전에 돌린다.
// 사용: node scripts/build-news.mjs   (태그가 있어야 하므로 얕은 복제에서는 돌리지 않는다)
import { readFileSync, writeFileSync } from 'node:fs';
import { execFileSync } from 'node:child_process';
const git = (...a) => { try { return execFileSync('git', a, { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] }); } catch { return ''; } };
const esc = s => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
const inline = s => esc(s).replace(/\*\*(.+?)\*\*/g, '<b>$1</b>').replace(/`([^`]+)`/g, '<code>$1</code>');
// 맨 위 묶음(첫 '---' 앞)만. 첫 '## ' 줄이 버전 번호가 아니면 그 판의 제목이다.
function parse(md) {
  const lines = md.split('\n'); let title = '', html = '', inList = false, started = false;
  const close = () => { if (inList) { html += '</ul>'; inList = false; } };
  for (const raw of lines) {
    const l = raw.trimEnd();
    if (/^---+$/.test(l)) { if (started) break; continue; }
    if (/^## /.test(l)) { if (started && html) break; started = true; const t = l.slice(3).trim(); if (!/^v?\d+\.\d+/.test(t)) title = t; continue; }
    if (!l.trim()) { continue; }
    started = true;
    if (/^#{3,} /.test(l)) { close(); html += `<h4>${inline(l.replace(/^#+ /, ''))}</h4>`; continue; }
    const m = l.match(/^\s*[-*] (.*)$/);
    if (m) { if (!inList) { html += '<ul>'; inList = true; } html += `<li>${inline(m[1])}</li>`; continue; }
    if (inList && /^\s+\S/.test(raw)) { html = html.replace(/<\/li>$/, ' ' + inline(l.trim()) + '</li>'); continue; }
    close(); html += `<p>${inline(l.trim())}</p>`;
  }
  close(); return { t: title, h: html };
}
const cur = 'v' + JSON.parse(readFileSync('electron/package.json', 'utf8')).version;
const key = v => v.slice(1).split('.').map(Number);
const cmp = (a, b) => { const x = key(a), y = key(b); return (y[0] - x[0]) || (y[1] - x[1]) || (y[2] - x[2]); };
const tags = git('tag').split('\n').filter(t => /^v\d+\.\d+\.\d+$/.test(t) && t !== cur).sort(cmp);
const today = new Date(Date.now() + 9 * 3600e3).toISOString().slice(0, 10);
const curDate = (readFileSync('CHANGELOG.md', 'utf8').match(new RegExp('^## ' + cur.replace(/\./g, '\\.') + ' — (\\d{4}-\\d{2}-\\d{2})', 'm')) || [])[1] || today;
const out = [{ v: cur, d: curDate, ...parse(readFileSync('RELEASE_NOTES.md', 'utf8')) }];
for (const t of tags) {
  const md = git('show', `${t}:RELEASE_NOTES.md`); if (!md) continue;      // 본문 파일이 없던 옛 판은 건너뛴다
  const p = parse(md); if (!p.h) continue;
  out.push({ v: t, d: git('log', '-1', '--format=%ad', '--date=short', t).trim(), ...p });
}
writeFileSync('frontend/js/news-data.js',
  '/* 버전마다 바뀐 점 — scripts/build-news.mjs 가 릴리스 본문에서 만든다. 손으로 고치지 않는다. */\nwindow.NEWS=' +
  JSON.stringify(out).replace(/</g, '\\u003c') + ';\n');
console.log(`frontend/js/news-data.js — ${out.length}판 (${out[out.length - 1].v} ~ ${cur})`);

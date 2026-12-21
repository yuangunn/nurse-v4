// 버전마다 바뀐 점 자료(frontend/js/news-data.js)가 지금 버전으로 다시 만들어졌는지 — 릴리스 때 scripts/build-news.mjs 를 빠뜨리면 실패한다.
import { readFileSync } from 'node:fs';
import assert from 'node:assert/strict';
const src = readFileSync('frontend/js/news-data.js', 'utf8');
const NEWS = JSON.parse(src.slice(src.indexOf('window.NEWS=') + 12, src.lastIndexOf(';')));
const ver = 'v' + JSON.parse(readFileSync('electron/package.json', 'utf8')).version;
assert.equal(NEWS[0].v, ver, `news-data.js 맨 위가 ${NEWS[0].v} — node scripts/build-news.mjs 를 돌려 ${ver} 로 맞춘다`);
const notes = readFileSync('RELEASE_NOTES.md', 'utf8');
assert.ok(notes.startsWith('## ' + ver), 'RELEASE_NOTES.md 맨 위 묶음이 지금 버전이 아니다');
for (const n of NEWS) { assert.match(n.v, /^v\d+\.\d+\.\d+$/); assert.match(n.d, /^\d{4}-\d{2}-\d{2}$/); assert.ok(n.h.length > 10, n.v + ' 본문이 비었다'); assert.ok(!/<script|on\w+=/i.test(n.h), n.v + ' 본문에 스크립트'); }
assert.ok(new Set(NEWS.map(n => n.v)).size === NEWS.length, '같은 버전이 두 번');
const html = readFileSync('frontend/index.html', 'utf8');
assert.ok(html.includes('js/news-data.js') && html.includes('@click="newsShow()"'), '버전 번호가 새 소식을 열지 않는다');
console.log(`news-data OK — ${NEWS.length}판, 맨 위 ${ver}`);

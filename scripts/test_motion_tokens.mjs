/* 움직임 토큰 — 본앱(redesign-tokens.css)과 배정표(assign.html)가 같은 값을 쓰는지, 동작 줄이기 전체 규칙이 둘 다에 있는지.
 * 배정표는 파일 하나라 토큰 파일을 불러올 수 없어 :root 에 같은 값을 적어 둔다. 한쪽만 고치면 여기서 걸린다. */
import { readFileSync } from 'node:fs';
import { resolve, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const app = readFileSync(resolve(ROOT, 'frontend/css/redesign-tokens.css'), 'utf8');
const asg = readFileSync(resolve(ROOT, 'standalone/assign.html'), 'utf8');
const val = (src, name) => (src.match(new RegExp(`--${name}\\s*:\\s*([^;]+);`)) || [])[1]?.trim();
let fail = 0;
for (const n of ['dur-press', 'dur-fast', 'dur-move', 'ease-out']) {
  const a = val(app, n), b = val(asg, n);
  if (!a || a !== b) { fail++; console.log(`FAIL --${n}: 본앱 ${a} · 배정표 ${b}`); }
}
const reduce = /prefers-reduced-motion:\s*reduce\)\s*\{\s*\*,\s*\*::before,\s*\*::after\s*\{[^}]*transition-duration/;
if (!reduce.test(app)) { fail++; console.log('FAIL 본앱에 동작 줄이기 전체 규칙이 없습니다'); }
if (!reduce.test(asg)) { fail++; console.log('FAIL 배정표에 동작 줄이기 전체 규칙이 없습니다'); }
// 시간·곡선을 숫자로 박아 둔 transition 이 새 디자인 CSS · 배정표 화면 CSS 에 다시 생기지 않게
const css = asg.slice(asg.indexOf('<style'), asg.indexOf('</style>'));
const hard = s => (s.match(/transition:[^;}]*\d(\.\d+)?m?s/g) || []);
for (const [name, src] of [['배정표', css], ['redesign-bridge.css', readFileSync(resolve(ROOT, 'frontend/css/redesign-bridge.css'), 'utf8')], ['redesign-components.css', readFileSync(resolve(ROOT, 'frontend/css/redesign-components.css'), 'utf8')]])
  for (const h of hard(src)) { fail++; console.log(`FAIL ${name}: 토큰 없이 적은 전환 — ${h}`); }
console.log(fail ? `motion tokens — ${fail}건 실패` : 'motion tokens — 통과');
process.exit(fail ? 1 : 0);

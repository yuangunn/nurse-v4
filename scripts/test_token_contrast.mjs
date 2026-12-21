/* 색 토큰의 글자 대비 — 이름이 -bg / -fg 로 짝지어진 토큰을 밝은 화면·어두운 화면 모두 계산해 4.5:1 에 못 미치면 실패.
 * 본앱(redesign-tokens.css)과 배정표(assign.html). 비활성(disabled)은 읽히지 않아도 되는 색이라 뺀다. */
import { readFileSync } from 'node:fs';
import { resolve, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const lum = h => { const [r, g, b] = [1, 3, 5].map(i => parseInt(h.slice(i, i + 2), 16) / 255).map(c => c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4); return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
const ratio = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05); };
let fail = 0, n = 0;
for (const [name, file] of [['본앱', 'frontend/css/redesign-tokens.css'], ['배정표', 'standalone/assign.html']]) {
  const src = readFileSync(resolve(ROOT, file), 'utf8');
  for (const m of src.matchAll(/(:root(?:\[data-theme=dark\])?|html\.dark)\s*\{([^}]*)\}/g)) {
    const v = Object.fromEntries([...m[2].matchAll(/--([\w가-힣-]+)\s*:\s*(#[0-9A-Fa-f]{6})\b/g)].map(x => [x[1], x[2]]));
    for (const k of Object.keys(v)) {
      if (!k.endsWith('-bg') || k.startsWith('disabled')) continue;
      const fg = v[k.slice(0, -3) + '-fg']; if (!fg) continue;
      n++; const c = ratio(v[k], fg);
      if (c < 4.5) { fail++; console.log(`FAIL ${name} ${m[1]} --${k.slice(0, -3)}: ${fg} on ${v[k]} = ${c.toFixed(2)}:1`); }
    }
  }
}
if (n < 80) { fail++; console.log(`FAIL 토큰 쌍을 ${n}개밖에 못 읽었습니다 — 파일 모양이 바뀌었는지 보세요`); }
console.log(fail ? `token contrast — ${fail}건 실패` : `token contrast — ${n}쌍 모두 4.5:1 이상`);
process.exit(fail ? 1 : 0);

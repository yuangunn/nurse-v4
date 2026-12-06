// 처음 시작 화면 · 예시 병동 · 팀 필수 (결정 1-128 · 1-129) — node scripts/test_start_screen.mjs
// 병동이 없으면 시작 방법을 고르고, 하나뿐이면 바로 열고, 둘 이상이면 고른다. 예시 병동은 채워서 열고 닫을 때 고친 것이 있으면 묻는다.
// 병동을 연 뒤의 초기화(_initApp)가 없는 함수를 부르지 않는다 — 한 줄이 멈추면 그 뒤(처음 시작 안내 · 글자 크기 · 공정성 원장)가 다 빠진다.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { createRequire } from 'node:module';
const require = createRequire(import.meta.url);
global.window = {};
const store = new Map();
global.localStorage = { getItem: (k) => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, String(v)), removeItem: (k) => store.delete(k) };
Object.defineProperty(global.localStorage, 'keys', { value: () => [...store.keys()] });
global.document = { addEventListener() {}, querySelector: () => null, querySelectorAll: () => [], getElementById: () => null };
global.EventSource = class { close() {} };
for (const f of ['undo-redo', 'drag-select', 'analysis', 'paste-import', 'profiles', 'dev-tools', 'nurse-manage',
  'settings-defs', 'solver', 'view-helpers', 'preinput-io', 'grid-interactions', 'schedule-features',
  'misc-features', 'redesign']) require(`../frontend/js/modules/${f}.js`);
const src = fs.readFileSync(new URL('../frontend/js/app.js', import.meta.url), 'utf8');
const app = new Function(src + '\nreturn app;')();
const GUEST = { id: 'guest', name: '게스트', is_guest: true }, W1 = { id: 'w1', name: '71병동', is_guest: false }, W2 = { id: 'w2', name: '72병동', is_guest: false, has_password: true };
function make() { const a = app(); a.toast = () => {}; a.api = async () => ({}); a.year = 2026; a.month = 12; return a; }

// ① 병동을 연 뒤의 초기화가 부르는 함수는 모두 있다
{
  const a = make(), body = src.slice(src.indexOf('async _initApp(){'), src.indexOf('// 글자 크기'));
  const calls = [...body.matchAll(/this\.([A-Za-z_]\w*)\(/g)].map(m => m[1]);
  assert.ok(calls.length > 10);
  for (const c of calls) assert.equal(typeof a[c], 'function', `_initApp 이 부르는 ${c} 가 없습니다`);
}
// ② 어느 화면을 보이나 — 병동 없음: 시작 방법 · 있음: 병동 고르기 · 하나뿐이고 비밀번호가 없으면 바로 연다
{
  const a = make(); a.profileScreen = true;
  a.profiles = [GUEST]; assert.equal(a.startView, 'choose'); assert.deepEqual(a.startWards, []);
  a.profiles = [GUEST, W1]; assert.equal(a.startView, 'pick');
  const opened = []; a.selectProfile = async (p) => { opened.push(p.id); };
  await a.startAuto(); assert.deepEqual(opened, ['w1'], '하나뿐이면 바로 연다');
  a.profiles = [GUEST, W1, W2]; await a.startAuto(); assert.equal(opened.length, 1, '둘 이상이면 고르게 한다');
  a.profiles = [GUEST, W2]; await a.startAuto(); assert.equal(opened.length, 1, '비밀번호가 있으면 묻는다');
  a.profiles = [GUEST, W1]; a.hasMasterPassword = true; await a.startAuto(); assert.equal(opened.length, 1, '마스터 비밀번호가 있으면 묻는다');
  a.startPick('paste'); assert.deepEqual([a.startView, a.start.kind], ['name', 'paste']); a.startBack(); assert.equal(a.startView, 'choose');
  a.startBack(); assert.equal(a.startView, 'pick'); assert.equal(a.profileScreen, true, '병동을 열지 않은 채면 시작 화면에 남는다');
  a.startOpened = true; a.start.view = 'choose'; a.startBack(); assert.equal(a.profileScreen, false, '병동을 연 채 들어왔으면 그 병동으로 돌아간다');
}
// ③ 새 병동 만들기 — 이름만 묻고 아이디는 앱이 붙인다. 번표로 시작하면 붙여넣기부터
{
  const a = make(), calls = []; a.profiles = [GUEST]; a.profileScreen = true;
  a.api = async (m, path, body) => { calls.push([m, path, body]); return {}; };
  a._loadProfiles = async () => { const c = calls.find(x => x[1] === '/api/profiles/create'); a.profiles = [GUEST, { id: c[2].id, name: c[2].name, is_guest: false }]; };
  a.selectProfile = async (p) => { a.currentProfile = p.id; a.profileScreen = false; a.startOpened = true; };
  let did = ''; a.rdOnbDo = (id) => { did = id; };
  a.startPick('paste'); a.start.name = ' 71병동 '; await a.startCreate();
  const c = calls.find(x => x[1] === '/api/profiles/create')[2];
  assert.equal(c.name, '71병동'); assert.match(c.id, /^w[a-z0-9]+$/); assert.equal(c.from_guest, false);
  assert.equal(a.currentProfile, c.id); assert.equal(did, 'last', '지난달 번표 붙여넣기 창을 연다'); assert.equal(a.rdOnbActive, true, '순서 안내가 켜진다');
}
// ④ 예시 병동 — 주휴 · 원티드 · 지난달 며칠을 채우고, 닫을 때 고친 것이 있으면 묻는다. 직접 넣은 명부만 내 병동으로 가져간다
{
  const a = make(); a.profiles = [GUEST, W1]; a.currentProfile = 'guest'; a.profileScreen = false;
  a.nurses = Array.from({ length: 18 }, (_, i) => ({ id: 'a' + i, name: '*예시' + i, group: 'ABC'[i % 3] }));
  a.demoFill();
  const rows = Object.values(a.prevSchedule); assert.equal(rows.length, 18);
  assert.ok(rows.every(r => Object.values(r).filter(c => c === '주').length >= 4), '사람마다 주휴');
  assert.ok(rows.every(r => Object.values(r).includes('OF')), '사람마다 쉬는 날 원티드'); assert.ok(rows.some(r => Object.values(r).includes('V')));
  assert.ok(!rows.some(r => Object.values(r).includes('N')), '풀어야 하는 원티드는 넣지 않는다');
  assert.equal(a.rules.maxVPerMonth, 3, '예시 병동은 남는 인원을 연차로 흡수할 수 있게 월 3회까지');
  // 어느 달이든 하루에 쉬는 사람(주휴 + 쉬는 원티드)이 '사람 수 − 필요 인원 − 2'를 넘지 않는다 — 넘으면 예시의 첫 표부터 '만들 수 없어요'가 된다
  for (const [y, m] of [[2026, 12], [2027, 1], [2027, 2], [2027, 3], [2027, 5], [2027, 8], [2028, 2]]) {
    const d = make(); d.year = y; d.month = m; d.profiles = [GUEST]; d.currentProfile = 'guest'; d.profileScreen = false;
    d.nurses = Array.from({ length: 18 }, (_, i) => ({ id: 'a' + i, name: '*예시' + i, group: 'ABC'[i % 3] }));
    // 예시 병동의 필요 인원 — 평일 D5·E5·N3, 토 D4·E3·N2, 일 D3·E4·N3 (서버가 새 자료에 넣는 기본값)
    const wd = { D: 5, E: 5, N: 3 }; d.requirements = { mon: wd, tue: wd, wed: wd, thu: wd, fri: wd, sat: { D: 4, E: 3, N: 2 }, sun: { D: 3, E: 4, N: 3 } };
    d.demoFill();
    const WK = ['sun', 'mon', 'tue', 'wed', 'thu', 'fri', 'sat'], first = new Date(y, m - 1, 1);
    for (const day of d.scheduleDays.filter(x => x >= first)) {
      const k = d.dayKey(day), off = Object.values(d.prevSchedule).filter(r => ['주', 'OF', 'V'].includes(r[k])).length;
      const need = Object.values(d.requirements[WK[day.getDay()]]).reduce((s, v) => s + v, 0);
      assert.ok(18 - off >= need + 2, `${y}-${m} ${k}: 쉬는 사람 ${off}명 — 나올 수 있는 사람이 필요 ${need}명보다 둘은 많아야 한다`);
    }
    assert.ok(Object.values(d.prevSchedule).every(r => Object.values(r).includes('OF')), `${y}-${m} 사람마다 쉬는 날 원티드`);
  }
  assert.equal(a.isDemo, true); assert.equal(a.demoDirty(), false); assert.equal(a.demoHasOwnData(), false);
  let closed = 0; a._closeCurrentProfile = async () => { closed++; }; global.location = { reload() {} };
  a.prevSchedule = { ...a.prevSchedule, a0: { ...a.prevSchedule.a0, '2026-12-15': 'D' } };
  await a.demoClose(); assert.deepEqual([a.demoAsk, closed], [true, 0], '고친 칸이 있으면 말없이 닫지 않는다');
  await a.demoClose(true); assert.equal(closed, 1);
  a.currentProfile = 'guest'; a.nurses = [{ id: 'n1', name: '간호01', group: 'A' }]; assert.equal(a.demoHasOwnData(), true);
  a.demoKeep(); assert.deepEqual([a.startView, a.start.from, a.profileScreen], ['name', 'demo', true]);
  assert.equal(a._basePayload().solver, 'cpsat', '예시 병동은 표가 빨리 나오는 엔진으로');
  a.currentProfile = 'w1'; assert.equal(a._basePayload().solver, 'cpsat', '기본 풀이 방식도 같다 (결정 1-130)'); a.solver = 'highs'; assert.equal(a._basePayload().solver, 'highs', '오래 · 정밀을 고르면 그 방식으로');
}
// ⑤ 명부 — 팀은 꼭 넣는다
{
  const a = make(), posts = []; a.api = async (m, p, b) => { posts.push([m, p]); return {}; }; a.loadNurses = async () => {};
  a.nurseModal = { open: true, data: { id: 'n1', name: '간호01', group: ' ' } };
  await a.saveNurse(); assert.deepEqual([posts.length, a.nurseModal.open], [0, true], '팀이 없으면 저장하지 않는다');
  a.nurseModal.data.group = ' A '; await a.saveNurse(); assert.deepEqual([posts.length, a.nurseModal.open, a.nurseModal.data.group], [1, false, 'A']);
  const n = { id: 'n1', name: '간호01', group: 'A' }; a.nurses = [n]; let saved = 0; a._saveNurseInline = async () => { saved++; };
  await a.inlineSetGroup(n, '  '); assert.equal(saved, 0, '명부 표에서도 팀은 비울 수 없다');
}
// ⑨ 사용설명서 (결정 1-131) — 화면마다 여는 쪽의 제목이 설명서에 실제로 있다. 제목을 바꾸거나 쪽을 지우면 여기서 걸린다
{
  const man = fs.readFileSync(new URL('../frontend/assets/manual.html', import.meta.url), 'utf8');
  const titles = [...man.matchAll(/id="mp\d+" data-t="([^"]*)"/g)].map(m => m[1]);
  assert.ok(titles.length >= 15, '설명서 쪽이 들어 있다'); assert.ok(/data:image\/webp/.test(man), '그림은 문서 안에'); assert.ok(/\.\.\/fonts\/PretendardVariable\.woff2/.test(man), '서체는 서버의 것');
  const a = make(), seen = [];
  const at = (set) => { Object.assign(a, { profileScreen: false, activeTab: 'preinput', settingsSection: 'roster', schedule: {} }, set); const t = a.manualPageFor(); seen.push(t); return t; };
  assert.equal(at({ profileScreen: true }), '처음 켰을 때');
  assert.equal(at({ activeTab: 'settings' }), '설정 (1) 간호사 명부'); assert.equal(at({ activeTab: 'settings', settingsSection: 'rules' }), '설정 (2) 필요 인원 · 규칙');
  assert.equal(at({ activeTab: 'preinput' }), '사전입력 (1) 표에 넣기'); assert.equal(at({ activeTab: 'analysis' }), '분석 — 만들 수 있는지 미리 보기');
  assert.equal(at({ activeTab: 'schedule' }), '근무표 만들기 (1) 고르기');
  assert.equal(at({ activeTab: 'schedule', schedule: { n1: { '2026-12-10': 'D' } } }), '근무표 만들기 (2) 찾는 동안 · 결과');
  at({ activeTab: 'saved' }); at({ activeTab: 'today' });
  for (const t of [...seen, '이 프로그램이 하는 일']) assert.ok(titles.includes(t), `설명서에 '${t}' 쪽이 없습니다`);
  const html = fs.readFileSync(new URL('../frontend/index.html', import.meta.url), 'utf8');
  for (const id of ['btn-manual', 'help-manual', 'start-manual', 'onb-manual', 'manual-toc', 'manual-close']) assert.ok(html.includes(`data-rd="${id}"`), `${id} 단추`);
}
console.log('test_start_screen: OK');

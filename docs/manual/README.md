# 어싸인 배정표 사용설명서

병동에 나눠 줄 인쇄용 설명서. **A4 28쪽**, 화면 캡처는 전부 `standalone/assign.html` 을
예시 데이터(홍길동·김영숙 등 14명, 2026-09-13 주, 그룹 '신규 독립' = 장영실·허준)로 실제로 띄워 찍은 것이다.
배정 원칙의 그룹 그림(`22-rules`)만 창 폭 1280 으로 찍는다 — 1920 에서는 줄이 늘어나 A4 에서 글자가 너무 작다.
'예시로 눌러 보기' 쪽의 그림(`25-example`)만 앱의 예시(`makeExample('101')`, 옛이야기 이름)로 찍는다 — 사용자가 실제로 보게 될 화면이라서.

| 파일 | 내용 |
|---|---|
| `어싸인_배정표_사용설명서.pdf` | 배포물. 그대로 인쇄하거나 메일에 첨부한다 |
| `manual.html` | 설명서 원본. 글자·차례를 고칠 곳 |
| `shots.mjs` | 캡처 생성 — `standalone/assign.html` 을 띄워 `shots/*.png` 를 만든다 |
| `build.mjs` | 검사 + PDF 출력 + 프로그램용 한 파일 |
| `manual.embed.html` | 프로그램 안에서 보는 설명서 — 그림을 WebP 로 줄여 넣은 한 파일. `scripts/build-assign-standalone.mjs` 가 `assign.html` 에 싣는다. **커밋한다**(그림 폴더가 없는 CI 에서도 빌드가 같아야 한다) |

`shots/` 는 커밋하지 않는다 (PDF 안에 이미 들어 있고, 언제든 다시 찍을 수 있다).

## 다시 만들기

```bash
npm i playwright-core            # 리포 루트에 없으면
node docs/manual/shots.mjs       # 그림 다시 찍기 (화면이 바뀌었을 때만)
node docs/manual/build.mjs       # 검사 + PDF + manual.embed.html
node scripts/build-assign-standalone.mjs   # 고친 설명서를 assign.html 에 싣기
```

`build.mjs` 는 쪽마다 **내용이 넘치는지 · 쪽 번호와 겹치는지**를 먼저 보고
걸리면 PDF 를 쓰지 않고 그 쪽 번호를 알려 준다. 캡처가 커서 걸릴 때는
그 `<figure>` 의 `<img style="max-height:…">` 를 줄인다.

`PW_CHROMIUM` 으로 크로미움 경로를 줄 수 있다. `shots.mjs` 는 크로미움을 `LANG=ko_KR.UTF-8` 로 띄운다 —
날짜 칸(`<input type=date>`)의 모양은 브라우저 locale 이 아니라 이 값을 따른다(안 주면 `09/16/2026`).

## 고칠 때

- 글씨는 **화면 그대로**. 버튼 이름을 설명서에서 의역하면 사용자가 못 찾는다.
- 한 쪽 = `<section class="pg">` 하나. 쪽을 넘기지 말고 쪽을 새로 만든다.
- 서체는 `frontend/fonts/PretendardVariable.woff2` 를 상대 경로로 읽는다 —
  PDF 로 뽑을 때 크로미움이 쓴 글자만 파일 안에 넣으므로 받는 쪽에 서체가 없어도 된다.
- 화면을 바꿨으면 `shots.mjs` 부터 다시 돌린다. 캡처가 옛 화면이면 설명서가 거짓말이 된다.

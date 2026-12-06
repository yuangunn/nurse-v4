# 간호사 근무표 사용설명서 (본앱)

본앱(근무표 만들기) 설명서. **A4 17쪽**, 화면 캡처는 전부 앱의 **예시 병동**(가상의 간호사 18명 — 이름은 앱이 지어낸 것)을 실제로 띄워 찍은 것이다.
병동 자료나 실제 이름은 쓰지 않는다.

| 파일 | 내용 |
|---|---|
| `간호사_근무표_사용설명서.pdf` | 배포물. 그대로 인쇄하거나 메일에 첨부한다 |
| `manual.html` | 설명서 원본. 글자·차례를 고칠 곳 |
| `shots.mjs` | 캡처 생성 — 빈 자료 폴더로 서버를 따로 띄우고 예시 병동에서 근무표를 한 번 만들며 `shots/*.png` 를 찍는다(3~4분) |
| `../../frontend/assets/manual.html` | **프로그램 안에서 보는 설명서** — 그림을 WebP 로 줄여 넣은 한 파일. 서버가 `/assets/manual.html` 로 내보내고 앱의 [사용설명서]가 띄운다. 커밋한다 |

`shots/` 는 커밋하지 않는다. 빌드 스크립트는 배정표 설명서와 같은 것(`docs/manual/build.mjs`)에 `app` 을 붙여 쓴다.

## 다시 만들기

```bash
node docs/manual-app/shots.mjs        # 그림 다시 찍기 (화면이 바뀌었을 때만)
node docs/manual/build.mjs app        # 넘침 검사 + PDF + frontend/assets/manual.html
```

`PW_CHROMIUM` 으로 크로미움 경로를, `MANUAL_PORT` 로 임시 서버 포트(기본 5793)를 줄 수 있다.

## 고칠 때

- 글씨는 **화면 그대로**. 단추 이름을 의역하면 사용자가 못 찾는다.
- 한 쪽 = `<div class="pg">` 하나. 쪽 제목(`<h1>`)을 바꾸면 앱의 `manualPageFor`(화면 → 쪽 제목)도 같이 고친다 — `scripts/test_start_screen.mjs` 가 없는 제목을 잡는다.
- 화면을 바꿨으면 `shots.mjs` 부터 다시 돌린다.

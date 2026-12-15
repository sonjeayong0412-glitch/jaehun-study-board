# 재훈이 공부 보드 (웹 배포용)

피클 앱이 없는 기기에서도 크롬/사파리로 접속해 실시간 동기화할 수 있는 Flask + SQLite 웹앱 패키지입니다.
`DATABASE_URL`이 있으면 PostgreSQL, 없으면 로컬 `study.db`(SQLite)를 씁니다.

## 로컬 실행
```bash
pip install -r requirements.txt
python app.py
```
브라우저에서 `http://localhost:5000` 접속 (형 관리자 모드: `?admin=true` 또는 별 아이콘 5번 클릭 + 비밀번호 `0409`).

## 무료 웹 배포 (Render.com 추천)
1. 이 폴더의 파일들을 GitHub 새 저장소에 업로드
2. Render.com 로그인 → **New +** → **Web Service** → 저장소 연결
3. Build Command: `pip install -r requirements.txt`
4. Start Command: `gunicorn app:app`
5. 생성된 `https://xxx.onrender.com` 주소를 재훈이에게 공유!
   (관리자 접속은 `https://xxx.onrender.com/?admin=true`, 비밀번호 `0409`)

관리자 비밀번호는 Render의 `ADMIN_PIN` 환경변수로 바꿀 수 있습니다.

## 디스코드 봇으로 바로 답장하기
웹훅은 보드 → 디스코드로 보내기만 하니, 디코에서 답장을 쓰려면 봇을 붙입니다.

1. https://discord.com/developers/applications 에서 **New Application** → **Bot** 메뉴에서 토큰을 복사
2. 같은 앱의 **General Information**에서 **Public Key**를 복사
3. 질문을 받을 디스코드 채널 ID를 확인 (채널 우클릭 → ID 복사, 개발자 모드 필요)
4. 봇을 서버에 초대 (OAuth2 → URL Generator → `bot` 스코프, `Send Messages` 권한)
5. Render의 **Environment**에 아래 3개를 넣고 저장(자동 재배포)

| 환경변수 | 값 |
| --- | --- |
| `DISCORD_BOT_TOKEN` | 봇 토큰 |
| `DISCORD_CHANNEL_ID` | 질문 알림을 받을 채널 ID |
| `DISCORD_PUBLIC_KEY` | 앱 Public Key (64자리 hex) |

6. 디스코드 개발자 포털 → **General Information** → **Interactions Endpoint URL** 에
   `https://<서버주소>/api/discord/interactions` 를 넣고 저장 (PING 검증이 자동으로 통과해야 저장됩니다)

그다음부터는 재훈이가 질문을 보내면 디코 알림에 `💬 답장하기` 버튼이 달리고,
누르면 뜨는 모달에 답을 적으면 바로 `help_questions`에 저장되어 재훈이 화면에 나타납니다.
(봇이 설정되지 않았거나 봇 전송이 실패하면 기존 웹훅으로 그대로 보냅니다.)

> Render 무료 플랜은 15분 놀면 잠들어서 첫 버튼 클릭이 "상호작용 실패"로 보일 수 있습니다.
> `/ping` 을 주기적으로 호출하는 무료 모니터(UptimeRobot 등)를 걸어 두면 안정적입니다.

## 질문 · 답변
재훈이가 할 일의 `질문` 버튼으로 질문(문구 + 문제 사진)을 보내면 서버에 저장되고,
디스코드 웹훅(또는 봇)으로 관리자 모드 링크와 함께 전송됩니다.
형은 `?admin=true` 관리자 모드의 **1. 질문 & 답변 관리**에서 답변(문구 + 해설 사진)을 남기고,
재훈이 화면에는 5초 안에 할 일 아래 `형 답변`으로 표시되며 알림음과 배너로 알려 줍니다.
질문 · 답변은 전체 데이터 백업(JSON)에도 함께 담깁니다.

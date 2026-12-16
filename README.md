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
모달에는 **풀이 사진 (선택)** 업로드 칸(File Upload, 이미지 1장)도 있어서, 직접 쓴 풀이를 사진으로 찍어
글없이 사진만으로도 답할 수 있습니다. 사진은 곧 만료되는 디스코드 첨부 URL 대신 서버가 바로 내려받아
긴 변 1000px 이하 JPEG로 줄여 `help_questions.answer_photo`에 저장합니다(Pillow 사용).
(봇이 설정되지 않았거나 봇 전송이 실패하면 기존 웹훅으로 그대로 보냅니다.)

> Render 무료 플랜은 15분 놀면 잠들어서 첫 버튼 클릭이 "상호작용 실패"로 보일 수 있습니다.
> `/ping` 을 주기적으로 호출하는 무료 모니터(UptimeRobot 등)를 걸어 두면 안정적입니다.

## 질문 · 답변
재훈이가 할 일의 `질문` 버튼으로 질문(문구 + 문제 사진)을 보내면 서버에 저장되고,
디스코드 웹훅(또는 봇)으로 관리자 모드 링크와 함께 전송됩니다.
형은 `?admin=true` 관리자 모드의 **1. 질문 & 답변 관리**에서 답변(문구 + 해설 사진)을 남기고,
재훈이 화면에는 5초 안에 할 일 아래 `형 답변`으로 표시되며 알림음과 배너로 알려 줍니다.
질문 · 답변은 전체 데이터 백업(JSON)에도 함께 담깁니다.

## 과목별 공부 시간 · 오늘 공부 총시간
과목 타이머는 고른 과목의 **오늘 누적 시간**을 그대로 이어서 잽니다(00:00부터 다시 시작하지 않음).
다른 과목 버튼을 누르면 그때까지 잰 시간이 `subject_study_times`(날짜·과목별 초)에 더해지고,
새 과목은 그 과목의 오늘 누적에서 이어집니다. 그 밖에 20초마다, 잠시 멈출 때, 초기화할 때,
뽀모도로로 넘어갈 때, 화면을 닫거나 다른 앱으로 갈 때(`pagehide`/`visibilitychange`)에도 저장합니다.

- `POST /api/timer/subject_save` — `{subject, seconds, date}`: 이번에 잰 초만 더하기
- `POST /api/timer/subject_reset` — `{subject}`: 초기화를 두 번 누르면 그 과목의 오늘 기록을 지움
- `/api/state` 응답: `subject_times`(과목→초), `subject_total_sec`, `study_total_sec`(= 과목별 합계 + 명시적 집중 기록), `study_date`
- 할 일 완료만으로는 공부 시간이 더해지지 않습니다. 과목 타이머로 잰 시간만 `subject_study_times`에 쌓입니다. `focus_sec_{날짜}`(`focus_today_sec`)는 명시적으로 집중 시간을 보낸 경우에만 늘어납니다.
- 자정이 지나면 `study_date`가 바뀌며 오늘 기록이 새로 시작합니다. 전체 백업(JSON, version 3)에 `subject_study_times`가 들어갑니다.

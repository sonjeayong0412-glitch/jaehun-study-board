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

## 질문 · 답변
재훈이가 할 일의 `질문` 버튼으로 질문(문구 + 문제 사진)을 보내면 서버에 저장되고,
디스코드 웹훅에도 관리자 모드 링크와 함께 전송됩니다.
형은 `?admin=true` 관리자 모드의 **1. 질문 & 답변 관리**에서 답변(문구 + 해설 사진)을 남기고,
재훈이 화면에는 5초 안에 할 일 아래 `형 답변`으로 표시되며 알림음과 배너로 알려 줍니다.
질문 · 답변은 전체 데이터 백업(JSON)에도 함께 담깁니다.

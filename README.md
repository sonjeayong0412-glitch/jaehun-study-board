# 재훈이 공부 보드 (웹 배포용)

피클 앱이 없는 기기에서도 크롬/사파리로 접속해 실시간 동기화할 수 있는 Flask + SQLite 웹앱 패키지입니다.

## 로컬 실행
```bash
pip install -r requirements.txt
python app.py
```
브라우저에서 `http://localhost:5000` 접속 (형 관리자 모드: `?admin=true` 또는 별 아이콘 5번 클릭 + 비밀번호 `1234`).

## 무료 웹 배포 (Render.com 추천)
1. 이 폴더의 파일들을 GitHub 새 저장소에 업로드
2. Render.com 로그인 → **New +** → **Web Service** → 저장소 연결
3. Build Command: `pip install -r requirements.txt`
4. Start Command: `gunicorn app:app`
5. 생성된 `https://xxx.onrender.com` 주소를 재훈이에게 공유!
   (관리자 접속은 `https://xxx.onrender.com/?admin=true`, 비밀번호 `1234`)

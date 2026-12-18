import base64
import gzip
import io
import json
import os
import random
import sqlite3
import threading
import time
import urllib.request
import uuid
from datetime import datetime, timezone, timedelta
from flask import Flask, jsonify, request, send_from_directory

try:
    import psycopg2
    from psycopg2.extras import RealDictCursor
except ImportError:
    psycopg2 = None
    RealDictCursor = None

try:
    from nacl.signing import VerifyKey
    from nacl.exceptions import BadSignatureError
except ImportError:  # PyNaCl이 없으면 디스코드 인터랙션 서명 검증을 할 수 없다(401로 안전하게 거절).
    VerifyKey = None
    BadSignatureError = Exception

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__)

KST = timezone(timedelta(hours=9))
DATA_DIR = os.environ.get("DATA_DIR", BASE_DIR)
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "study.db")
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
ADMIN_PIN = os.environ.get("ADMIN_PIN", "0409")

DISCORD_API_BASE = "https://discord.com/api/v10"
DISCORD_USER_AGENT = "DiscordBot (https://github.com/sonjeayong0412-glitch/jaehun-study-board, 1.0)"
DISCORD_REPLY_BUTTON_LABEL = "💬 답장하기"
DISCORD_MODAL_TITLE = "재훈이 질문에 답장하기"
PHOTO_DATA_MAX_LEN = 450000  # data URL 문자열 길이 상한 (다른 사진과 같은 기준)
DISCORD_ATTACHMENT_MAX_BYTES = 8 * 1024 * 1024  # 모달로 올라온 풀이 사진 다운로드 상한
PHOTO_MAX_SIDE = 1000  # 보드에 저장할 때 긴 변 기준 리사이즈 크기(px)


def discord_bot_token():
    return os.environ.get("DISCORD_BOT_TOKEN", "").strip()


def discord_channel_id():
    return os.environ.get("DISCORD_CHANNEL_ID", "").strip()


def discord_public_key():
    return os.environ.get("DISCORD_PUBLIC_KEY", "").strip()


def discord_bot_configured():
    """봇 토큰과 채널 ID가 둘 다 있어야 봇으로 보낸다. 없으면 기존 웹훅을 그대로 쓴다."""
    return bool(discord_bot_token() and discord_channel_id())


def now_kst():
    return datetime.now(KST)


def today_kst():
    return now_kst().strftime("%Y-%m-%d")


def yesterday_kst():
    return (now_kst() - timedelta(days=1)).strftime("%Y-%m-%d")


def short_date_kst():
    now = now_kst()
    return f"{now.month}/{now.day}"


def time_hm_kst():
    return now_kst().strftime("%H:%M")


OFF_DAY_WEEKDAY = 4  # 금요일: 눈높이 수업이 있어 공부 보드는 쉬어가는 날
OFF_DAY_NOTE = "눈높이 수업"


def _parse_date_key(date_key):
    try:
        return datetime.strptime(str(date_key), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def is_off_day_kst(date_key):
    """date_key(YYYY-MM-DD)가 쉬는 날(금요일, 눈높이 수업)인지."""
    d = _parse_date_key(date_key)
    return d is not None and d.weekday() == OFF_DAY_WEEKDAY


def prev_study_day_kst(date_key):
    """date_key 바로 전의 공부 가능일. 금요일(쉬는 날)은 건너뛴다."""
    d = _parse_date_key(date_key)
    if d is None:
        return ""
    d -= timedelta(days=1)
    while d.weekday() == OFF_DAY_WEEKDAY:
        d -= timedelta(days=1)
    return d.strftime("%Y-%m-%d")


def streak_continues_from(last_streak, today_key, yesterday_key):
    """last_streak 날짜에 이어서 오늘 streak를 이어 갈 수 있는지.

    - 어제 공부했으면 이어진다(금요일에 예외적으로 공부한 경우 포함).
    - 어제가 쉬는 날(금요일)이면 그 전날(목요일)에 공부했어도 이어진다.
    """
    if last_streak in (today_key, yesterday_key):
        return True
    if is_off_day_kst(yesterday_key) and last_streak == prev_study_day_kst(today_key):
        return True
    return False


def current_week_kst():
    today = now_kst().date()
    monday = today - timedelta(days=today.weekday())
    labels = ["월", "화", "수", "목", "금", "토", "일"]
    return [
        {
            "date": (monday + timedelta(days=i)).strftime("%Y-%m-%d"),
            "label": labels[i],
            "is_today": (monday + timedelta(days=i)) == today,
            "off_day": i == OFF_DAY_WEEKDAY,
            "off_note": OFF_DAY_NOTE if i == OFF_DAY_WEEKDAY else "",
        }
        for i in range(7)
    ]


_pg_lock = threading.Lock()
_pg_conn = None
_pg_last_used = 0.0
_db_initialized = False
PG_HEALTHCHECK_IDLE_SEC = 30  # 이 시간 안에 쓴 연결은 살아 있다고 보고 SELECT 1 확인을 건너뛴다(왕복 1번 = 약 0.18초 절약)


def _pg_connect():
    # Neon의 풀러는 시작 옵션(options=...)을 거부한다(예: statement_timeout).
    # 연결 시간만 제한하고, 오래 걸리는 쿼리는 DB 쪽 기본값에 맡긴다.
    return psycopg2.connect(
        DATABASE_URL,
        cursor_factory=RealDictCursor,
        connect_timeout=10,
    )


def _touch_pg():
    global _pg_last_used
    _pg_last_used = time.time()


def reset_pg_connection():
    """캐시해 둔 PostgreSQL 연결을 버린다. 다음 요청에서 새로 연결한다."""
    global _pg_conn, _pg_last_used
    with _pg_lock:
        if _pg_conn is not None:
            try:
                _pg_conn.close()
            except Exception:
                pass
        _pg_conn = None
        _pg_last_used = 0.0


class DBConn:
    def __init__(self):
        global _pg_conn, _pg_last_used
        if DATABASE_URL and psycopg2 is not None:
            self.is_pg = True
            with _pg_lock:
                if _pg_conn is None or _pg_conn.closed:
                    _pg_conn = _pg_connect()
                elif time.time() - _pg_last_used > PG_HEALTHCHECK_IDLE_SEC:
                    try:
                        with _pg_conn.cursor() as cur:
                            cur.execute("SELECT 1")
                    except Exception:
                        try:
                            _pg_conn.close()
                        except Exception:
                            pass
                        _pg_conn = _pg_connect()
                _pg_last_used = time.time()
                self.conn = _pg_conn
        else:
            self.is_pg = False
            self.conn = sqlite3.connect(DB_PATH, timeout=10)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA journal_mode=WAL")

    def execute(self, sql, params=()):
        if self.is_pg:
            cur = self.conn.cursor()
            cur.execute(sql.replace("?", "%s"), params)
            _touch_pg()
            return cur
        return self.conn.execute(sql, params)

    def batch_fetch(self, queries):
        """여러 SELECT를 한 번에 실행해 결과 행 목록들을 돌려준다.

        Render(미국)에서 Neon(싱가포르)까지 왕복이 한 번에 약 0.18초라서,
        상태를 만들 때처럼 읽을 것이 많으면 쿼리마다 따로 보내는 대신
        PostgreSQL에서는 한 번의 요청으로 묶어 보낸다(왕복 11번 → 1번).
        psycopg2는 한 번에 여러 결과 집합을 꺼낼 수 없어서(nextset 미지원),
        각 쿼리 결과를 JSON 한 줄씩으로 바꿔 UNION ALL로 이어 붙인다.
        로컬 SQLite에서는 왕복 비용이 없으니 그대로 순서대로 실행한다.
        """
        if not queries:
            return []
        if not self.is_pg:
            return [self.conn.execute(sql, params).fetchall() for sql, params in queries]
        try:
            cur = self.conn.cursor()
            parts = []
            for idx, (sql, params) in enumerate(queries):
                pg_sql = sql.replace("?", "%s")
                if params:
                    bound = cur.mogrify(pg_sql, tuple(params))
                    if isinstance(bound, bytes):
                        bound = bound.decode("utf-8")
                else:
                    bound = pg_sql
                parts.append(
                    f"SELECT {idx} AS src, row_number() OVER () AS rn, to_jsonb(q) AS row "
                    f"FROM (\n{bound}\n) q"
                )
            cur.execute(" UNION ALL ".join(parts) + " ORDER BY src, rn")
            grouped = [[] for _ in queries]
            for r in cur.fetchall():
                grouped[int(r["src"])].append(dict(r["row"]))
            _touch_pg()
            return grouped
        except Exception as exc:
            # 묶어 보내기가 안 되면(드라이버·프록시 문제 등) 예전처럼 하나씩 읽는다. 화면은 절대 비지 않는다.
            try:
                self.conn.rollback()
            except Exception:
                pass
            app.logger.warning("batch_fetch fallback: %s", exc)
            return [self.execute(sql, params).fetchall() for sql, params in queries]

    def executemany(self, sql, seq_of_params):
        if self.is_pg:
            cur = self.conn.cursor()
            cur.executemany(sql.replace("?", "%s"), seq_of_params)
            return cur
        return self.conn.executemany(sql, seq_of_params)

    def commit(self):
        self.conn.commit()

    def rollback(self):
        self.conn.rollback()

    def close(self):
        if not self.is_pg:
            self.conn.close()


    def execute_script(self, script):
        """여러 SQL 문을 한 번에 실행한다(결과 행은 돌려주지 않는다)."""
        if self.is_pg:
            cur = self.conn.cursor()
            cur.execute(script)
            _touch_pg()
            return cur
        return self.conn.executescript(script)


def get_db():
    return DBConn()


def set_meta(conn, key, value):
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )


# ── 공부 세션 기록 (study_sessions: 날짜·과목·시작 시각·종료 시각·시간) ──
# 과목 타이머가 켜진 동안의 한 덩어리를 세션으로 남긴다. 오늘의 과목별 누적은
# 기존 subject_study_times(study_date, subject, seconds)에 그대로 쌓이고,
# 여기에는 시작·종료 시각 패턴을 보여 줄 세션만 따로 기록한다.
STUDY_SESSION_META_KEY = "active_study_session"
STUDY_SESSION_RECENT_SEC = 300  # 마지막 확인이 이 안이면 지금까지 달린 것으로 보고 종료 시각을 늘린다


def _kst_iso(dt=None):
    d = dt or now_kst()
    if d.tzinfo is None:
        d = d.replace(tzinfo=KST)
    return d.astimezone(KST).isoformat(timespec="seconds")


def _parse_kst_iso(value):
    s = str(value or "").strip()
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=KST)
    return d.astimezone(KST)


def _ms_to_kst_dt(ms):
    try:
        v = int(ms or 0)
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    try:
        return datetime.fromtimestamp(v / 1000.0, tz=KST)
    except (OverflowError, OSError, ValueError):
        return None


def _get_active_session(conn):
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (STUDY_SESSION_META_KEY,)).fetchone()
    sid = (row["value"] if row else "") or ""
    if not sid:
        return None
    return conn.execute(
        "SELECT id, study_date, subject, started_at, ended_at, seconds, task_id FROM study_sessions WHERE id = ?",
        (sid,),
    ).fetchone()


def _touch_active_session(conn, subject=None, end_dt=None):
    """진행 중인 세션의 종료 시각·시간을 지금(또는 end_dt)까지 늘린다."""
    row = _get_active_session(conn)
    if row is None:
        return None
    if subject and (row["subject"] or "").strip() != subject.strip():
        return None
    started = _parse_kst_iso(row["started_at"])
    if started is None:
        return None
    ended = end_dt or now_kst()
    if ended.tzinfo is None:
        ended = ended.replace(tzinfo=KST)
    ended = ended.astimezone(KST)
    if ended < started:
        ended = started
    seconds = max(0, int((ended - started).total_seconds()))
    conn.execute(
        "UPDATE study_sessions SET ended_at = ?, seconds = ? WHERE id = ?",
        (_kst_iso(ended), seconds, row["id"]),
    )
    return row["id"]


def _create_study_session(conn, subject, started_dt, end_dt=None, task_id=""):
    subject = (subject or "").strip()[:20]
    if not subject:
        return None
    started = started_dt or now_kst()
    ended = end_dt or started
    if started.tzinfo is None:
        started = started.replace(tzinfo=KST)
    if ended.tzinfo is None:
        ended = ended.replace(tzinfo=KST)
    started = started.astimezone(KST)
    ended = ended.astimezone(KST)
    if ended < started:
        ended = started
    seconds = max(0, int((ended - started).total_seconds()))
    sid = f"s_{int(started.timestamp() * 1000)}_{uuid.uuid4().hex[:8]}"
    conn.execute(
        "INSERT INTO study_sessions (id, study_date, subject, started_at, ended_at, seconds, task_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (sid, started.strftime("%Y-%m-%d"), subject, _kst_iso(started), _kst_iso(ended), seconds, task_id or ""),
    )
    set_meta(conn, STUDY_SESSION_META_KEY, sid)
    return sid


def _finalize_active_session(conn, subject=None, end_dt=None, extend=True, force_end=False):
    """진행 중인 세션을 닫는다. 마지막 확인이 오래전이면 그 시각에서 멈춘 것으로 본다.

    force_end=True 는 정지·할 일 완료처럼 '지금 막 끝났다'고 클라이언트가 알려 온 경우다.
    """
    row = _get_active_session(conn)
    if row is None:
        return None
    if subject and (row["subject"] or "").strip() != subject.strip():
        return None
    started = _parse_kst_iso(row["started_at"])
    last_end = _parse_kst_iso(row["ended_at"]) or started
    ended = end_dt or now_kst()
    if ended.tzinfo is None:
        ended = ended.replace(tzinfo=KST)
    ended = ended.astimezone(KST)
    if started and ended < started:
        ended = started
    if force_end:
        pass
    elif not extend and last_end:
        ended = last_end
    elif last_end and (ended - last_end).total_seconds() > STUDY_SESSION_RECENT_SEC:
        # 브라우저를 닫아 동기화가 끊긴 세션이 몇 시간짜리로 부풀지 않게 마지막으로 확인된 시각에 닫는다
        ended = last_end
    seconds = max(0, int((ended - started).total_seconds())) if started else 0
    conn.execute(
        "UPDATE study_sessions SET ended_at = ?, seconds = ? WHERE id = ?",
        (_kst_iso(ended), seconds, row["id"]),
    )
    conn.execute("DELETE FROM meta WHERE key = ?", (STUDY_SESSION_META_KEY,))
    return row["id"]


_last_checked_date = None


PG_SCHEMA_STATEMENTS = [
    "CREATE TABLE IF NOT EXISTS tasks (\nid TEXT PRIMARY KEY,\nsubject TEXT NOT NULL,\ntitle TEXT NOT NULL,\nminutes INTEGER NOT NULL DEFAULT 20,\ndone INTEGER NOT NULL DEFAULT 0,\nmemo TEXT NOT NULL DEFAULT '',\nquestion TEXT NOT NULL DEFAULT '',\nfocus_added_sec INTEGER NOT NULL DEFAULT 0,\nsort_order INTEGER NOT NULL DEFAULT 0,\ntarget_date TEXT NOT NULL DEFAULT '',\nphoto_data TEXT NOT NULL DEFAULT '',\ncompletion_mode TEXT NOT NULL DEFAULT 'question',\nvocab_list TEXT NOT NULL DEFAULT ''\n)",
    'CREATE TABLE IF NOT EXISTS stamps (\nslot INTEGER PRIMARY KEY,\nstamped_date TEXT NOT NULL\n)',
    'CREATE TABLE IF NOT EXISTS meta (\nkey TEXT PRIMARY KEY,\nvalue TEXT NOT NULL\n)',
    'CREATE TABLE IF NOT EXISTS daily_awards (\naward_date TEXT PRIMARY KEY\n)',
    'CREATE TABLE IF NOT EXISTS shop_items (\nid TEXT PRIMARY KEY,\ntitle TEXT NOT NULL,\ncost INTEGER NOT NULL DEFAULT 5,\nsort_order INTEGER NOT NULL DEFAULT 0\n)',
    "CREATE TABLE IF NOT EXISTS shop_redemptions (\nid TEXT PRIMARY KEY,\nitem_id TEXT NOT NULL,\nitem_title TEXT NOT NULL,\ncost INTEGER NOT NULL,\nstatus TEXT NOT NULL DEFAULT 'pending',\nrequested_at TEXT NOT NULL,\nresolved_at TEXT NOT NULL DEFAULT ''\n)",
    "CREATE TABLE IF NOT EXISTS routine_tasks (\nid TEXT PRIMARY KEY,\nsubject TEXT NOT NULL,\ntitle TEXT NOT NULL,\nminutes INTEGER NOT NULL DEFAULT 20,\nquestion TEXT NOT NULL DEFAULT '',\nsort_order INTEGER NOT NULL DEFAULT 0,\ncompletion_mode TEXT NOT NULL DEFAULT 'question',\nvocab_list TEXT NOT NULL DEFAULT ''\n)",
    "CREATE TABLE IF NOT EXISTS coupons (\nid TEXT PRIMARY KEY,\ntitle TEXT NOT NULL,\nsource TEXT NOT NULL DEFAULT 'lucky',\nstatus TEXT NOT NULL DEFAULT 'active',\nacquired_at TEXT NOT NULL,\nused_at TEXT NOT NULL DEFAULT ''\n)",
    "CREATE TABLE IF NOT EXISTS help_questions (\nid TEXT PRIMARY KEY,\ntask_id TEXT NOT NULL DEFAULT '',\ntask_title TEXT NOT NULL DEFAULT '',\nsubject TEXT NOT NULL DEFAULT '',\nquestion_text TEXT NOT NULL DEFAULT '',\nquestion_photo TEXT NOT NULL DEFAULT '',\nanswer_text TEXT NOT NULL DEFAULT '',\nanswer_photo TEXT NOT NULL DEFAULT '',\nstatus TEXT NOT NULL DEFAULT 'pending',\ncreated_at TEXT NOT NULL,\nanswered_at TEXT NOT NULL DEFAULT '',\ndate_kst TEXT NOT NULL\n)",
    "CREATE TABLE IF NOT EXISTS subject_study_times (\nstudy_date TEXT NOT NULL,\nsubject TEXT NOT NULL,\nseconds INTEGER NOT NULL DEFAULT 0,\nupdated_at TEXT NOT NULL DEFAULT '',\nPRIMARY KEY (study_date, subject)\n)",
    "CREATE TABLE IF NOT EXISTS task_history (\nrecord_date TEXT NOT NULL,\ntask_id TEXT NOT NULL,\nsubject TEXT NOT NULL,\ntitle TEXT NOT NULL,\nminutes INTEGER NOT NULL DEFAULT 20,\nmemo TEXT NOT NULL DEFAULT '',\nquestion TEXT NOT NULL DEFAULT '',\ncompleted_at TEXT NOT NULL,\nphoto_data TEXT NOT NULL DEFAULT '',\nPRIMARY KEY (record_date, task_id)\n)",
    "CREATE TABLE IF NOT EXISTS study_sessions (\nid TEXT PRIMARY KEY,\nstudy_date TEXT NOT NULL,\nsubject TEXT NOT NULL,\nstarted_at TEXT NOT NULL,\nended_at TEXT NOT NULL DEFAULT '',\nseconds INTEGER NOT NULL DEFAULT 0,\ntask_id TEXT NOT NULL DEFAULT ''\n)",
    "CREATE INDEX IF NOT EXISTS idx_study_sessions_date ON study_sessions (study_date)",
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS memo TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS question TEXT NOT NULL DEFAULT ''",
    'ALTER TABLE tasks ADD COLUMN IF NOT EXISTS focus_added_sec INTEGER NOT NULL DEFAULT 0',
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS target_date TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS photo_data TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS completion_mode TEXT NOT NULL DEFAULT 'question'",
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS vocab_list TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE routine_tasks ADD COLUMN IF NOT EXISTS completion_mode TEXT NOT NULL DEFAULT 'question'",
    "ALTER TABLE routine_tasks ADD COLUMN IF NOT EXISTS vocab_list TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE task_history ADD COLUMN IF NOT EXISTS photo_data TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE help_questions ADD COLUMN IF NOT EXISTS answer_photo TEXT NOT NULL DEFAULT ''"
]


def init_db(conn):
    global _db_initialized, _last_checked_date
    t_key = today_kst()
    if _db_initialized and _last_checked_date == t_key:
        return

    if not _db_initialized:
        if conn.is_pg:
            # PostgreSQL은 왕복이 비싸서(Neon 싱가포르까지 한 번에 ~0.18초) 스키마 준비를 한 방에 보낸다.
            try:
                conn.execute_script(";\n".join(PG_SCHEMA_STATEMENTS))
                conn.commit()
            except Exception as exc:
                app.logger.warning("schema batch failed, running one by one: %s", exc)
                try:
                    conn.rollback()
                except Exception:
                    pass
                for stmt in PG_SCHEMA_STATEMENTS:
                    conn.execute(stmt)
                conn.commit()
        else:
            conn.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
            id TEXT PRIMARY KEY,
            subject TEXT NOT NULL,
            title TEXT NOT NULL,
            minutes INTEGER NOT NULL DEFAULT 20,
            done INTEGER NOT NULL DEFAULT 0,
            memo TEXT NOT NULL DEFAULT '',
            question TEXT NOT NULL DEFAULT '',
            focus_added_sec INTEGER NOT NULL DEFAULT 0,
            sort_order INTEGER NOT NULL DEFAULT 0,
            target_date TEXT NOT NULL DEFAULT '',
            photo_data TEXT NOT NULL DEFAULT '',
            completion_mode TEXT NOT NULL DEFAULT 'question',
            vocab_list TEXT NOT NULL DEFAULT ''
            )
            """)
            conn.execute("""
            CREATE TABLE IF NOT EXISTS stamps (
            slot INTEGER PRIMARY KEY,
            stamped_date TEXT NOT NULL
            )
            """)
            conn.execute("""
            CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
            )
            """)
            conn.execute("""
            CREATE TABLE IF NOT EXISTS daily_awards (
            award_date TEXT PRIMARY KEY
            )
            """)
            conn.execute("""
            CREATE TABLE IF NOT EXISTS shop_items (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            cost INTEGER NOT NULL DEFAULT 5,
            sort_order INTEGER NOT NULL DEFAULT 0
            )
            """)
            conn.execute("""
            CREATE TABLE IF NOT EXISTS shop_redemptions (
            id TEXT PRIMARY KEY,
            item_id TEXT NOT NULL,
            item_title TEXT NOT NULL,
            cost INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            requested_at TEXT NOT NULL,
            resolved_at TEXT NOT NULL DEFAULT ''
            )
            """)
            conn.execute("""
            CREATE TABLE IF NOT EXISTS routine_tasks (
            id TEXT PRIMARY KEY,
            subject TEXT NOT NULL,
            title TEXT NOT NULL,
            minutes INTEGER NOT NULL DEFAULT 20,
            question TEXT NOT NULL DEFAULT '',
            sort_order INTEGER NOT NULL DEFAULT 0,
            completion_mode TEXT NOT NULL DEFAULT 'question',
            vocab_list TEXT NOT NULL DEFAULT ''
            )
            """)
            conn.execute("""
            CREATE TABLE IF NOT EXISTS coupons (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'lucky',
            status TEXT NOT NULL DEFAULT 'active',
            acquired_at TEXT NOT NULL,
            used_at TEXT NOT NULL DEFAULT ''
            )
            """)
            conn.execute("""
            CREATE TABLE IF NOT EXISTS help_questions (
            id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL DEFAULT '',
            task_title TEXT NOT NULL DEFAULT '',
            subject TEXT NOT NULL DEFAULT '',
            question_text TEXT NOT NULL DEFAULT '',
            question_photo TEXT NOT NULL DEFAULT '',
            answer_text TEXT NOT NULL DEFAULT '',
            answer_photo TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL,
            answered_at TEXT NOT NULL DEFAULT '',
            date_kst TEXT NOT NULL
            )
            """)
            conn.execute("""
            CREATE TABLE IF NOT EXISTS subject_study_times (
            study_date TEXT NOT NULL,
            subject TEXT NOT NULL,
            seconds INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (study_date, subject)
            )
            """)
            conn.execute("""
            CREATE TABLE IF NOT EXISTS task_history (
            record_date TEXT NOT NULL,
            task_id TEXT NOT NULL,
            subject TEXT NOT NULL,
            title TEXT NOT NULL,
            minutes INTEGER NOT NULL DEFAULT 20,
            memo TEXT NOT NULL DEFAULT '',
            question TEXT NOT NULL DEFAULT '',
            completed_at TEXT NOT NULL,
            photo_data TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (record_date, task_id)
            )
            """)
            conn.execute("""
            CREATE TABLE IF NOT EXISTS study_sessions (
            id TEXT PRIMARY KEY,
            study_date TEXT NOT NULL,
            subject TEXT NOT NULL,
            started_at TEXT NOT NULL,
            ended_at TEXT NOT NULL DEFAULT '',
            seconds INTEGER NOT NULL DEFAULT 0,
            task_id TEXT NOT NULL DEFAULT ''
            )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_study_sessions_date ON study_sessions (study_date)")
            conn.commit()
            for col_sql in (
                "ALTER TABLE tasks ADD COLUMN memo TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE tasks ADD COLUMN question TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE tasks ADD COLUMN focus_added_sec INTEGER NOT NULL DEFAULT 0",
                "ALTER TABLE tasks ADD COLUMN target_date TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE tasks ADD COLUMN photo_data TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE tasks ADD COLUMN completion_mode TEXT NOT NULL DEFAULT 'question'",
                "ALTER TABLE tasks ADD COLUMN vocab_list TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE routine_tasks ADD COLUMN completion_mode TEXT NOT NULL DEFAULT 'question'",
                "ALTER TABLE routine_tasks ADD COLUMN vocab_list TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE task_history ADD COLUMN photo_data TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE help_questions ADD COLUMN answer_photo TEXT NOT NULL DEFAULT ''",
            ):
                try:
                    conn.execute(col_sql)
                    conn.commit()
                except sqlite3.OperationalError:
                    pass
        conn.execute("UPDATE tasks SET target_date = ? WHERE target_date = ''", (t_key,))
        conn.commit()
        _db_initialized = True

    y_key = yesterday_kst()
    row = conn.execute("SELECT value FROM meta WHERE key = 'seeded_v1'").fetchone()
    if row is None:
        starter_tasks = [
            ("1", "수학", "수학 문제집 2쪽 풀기", 20, 0, "", "오늘 푼 문제 중 가장 어려웠던 번호나 개념은?", 0, 1, t_key),
            ("2", "영어", "영어 단어 10개 소리 내어 읽기", 15, 0, "", "오늘 외운 영어 단어 1개와 뜻을 적어줘!", 0, 2, t_key),
            ("3", "독서", "책 20분 읽기", 20, 0, "", "오늘 읽은 내용 중 가장 기억에 남는 장면은?", 0, 3, t_key),
        ]
        conn.executemany(
            "INSERT INTO tasks (id, subject, title, minutes, done, memo, question, focus_added_sec, sort_order, target_date) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO NOTHING",
            starter_tasks,
        )
        set_meta(conn, "cheer_msg", "재훈아 오늘도 화이팅! 다 끝내면 형이 도장 꾹 찍어 줄게 👍")
        set_meta(conn, "reward_goal", "도장 50개 모으면: 멋진 선물 & 특별 외식!")
        set_meta(conn, "boards_done", "0")
        set_meta(conn, "streak_days", "0")
        set_meta(conn, "last_streak_date", "")
        set_meta(conn, "bonus_requested", "0")
        set_meta(conn, "today_stamp_awarded", "0")
        set_meta(conn, "last_active_date", t_key)
        set_meta(conn, "seeded_v1", "1")
        conn.commit()
    else:
        last_row = conn.execute("SELECT value FROM meta WHERE key = 'last_active_date'").fetchone()
        if last_row is None:
            set_meta(conn, "last_active_date", t_key)
            conn.commit()
        elif last_row["value"] != t_key:
            # Unfinished tasks from previous days ALWAYS carry over to today
            conn.execute(
                "UPDATE tasks SET target_date = ? WHERE done = 0 AND (target_date = '' OR target_date < ?)",
                (t_key, t_key),
            )
            # Completed tasks from previous days are already in task_history; always remove them
            # so a new day stays blank unless tasks were pre-scheduled or left unfinished
            # (no resetting yesterday's completed tasks back to today's to-do).
            conn.execute("DELETE FROM tasks WHERE done = 1 AND (target_date = '' OR target_date < ?)", (t_key,))
            streak_row = conn.execute("SELECT value FROM meta WHERE key = 'last_streak_date'").fetchone()
            last_streak = streak_row["value"] if streak_row else ""
            # 금요일(눈높이 수업)은 쉬는 날이라 토요일에 넘어갈 때 목요일 기록을 그대로 잇는다
            if not streak_continues_from(last_streak, t_key, y_key):
                set_meta(conn, "streak_days", "0")
            set_meta(conn, "today_stamp_awarded", "0")
            set_meta(conn, "last_active_date", t_key)
            conn.commit()

    shop_seeded = conn.execute("SELECT value FROM meta WHERE key = 'shop_seeded_v1'").fetchone()
    if shop_seeded is None:
        conn.executemany(
            "INSERT INTO shop_items (id, title, cost, sort_order) VALUES (?, ?, ?, ?) ON CONFLICT(id) DO NOTHING",
            [
                ("s1", "유튜브 20분 추가권", 5, 1),
                ("s2", "편의점 간식권", 10, 2),
            ],
        )
        set_meta(conn, "shop_seeded_v1", "1")
        conn.commit()
    _last_checked_date = t_key


def add_one_stamp(conn):
    existing = {r["slot"] for r in conn.execute("SELECT slot FROM stamps").fetchall()}
    target = next((i for i in range(1, 51) if i not in existing), None)
    if target is None:
        return {"stamped_slot": None, "board_completed": None}

    conn.execute("INSERT INTO stamps (slot, stamped_date) VALUES (?, ?)", (target, short_date_kst()))
    board_completed = None

    if target == 50:
        row = conn.execute("SELECT value FROM meta WHERE key = 'boards_done'").fetchone()
        boards = int(row["value"] if row else 0) + 1
        set_meta(conn, "boards_done", str(boards))
        conn.execute("DELETE FROM stamps")
        board_completed = boards

    return {
        "stamped_slot": target,
        "board_completed": board_completed,
    }


def _board_queries(t_key):
    """보드 상태를 만드는 데 필요한 SELECT 목록. (이름, SQL, 파라미터) 순서가 결과 순서와 같다."""
    week = current_week_kst()
    week_start, week_end = week[0]["date"], week[-1]["date"]
    return week, [
        (
            "tasks",
            "SELECT id, subject, title, minutes, done, memo, question, sort_order, target_date, photo_data, completion_mode, vocab_list FROM tasks WHERE target_date = '' OR target_date <= ? ORDER BY sort_order ASC, id ASC",
            (t_key,),
        ),
        (
            "upcoming",
            "SELECT id, subject, title, minutes, done, memo, question, sort_order, target_date, completion_mode, vocab_list FROM tasks WHERE target_date > ? ORDER BY target_date ASC, sort_order ASC, id ASC",
            (t_key,),
        ),
        ("stamps", "SELECT slot, stamped_date FROM stamps ORDER BY slot ASC", ()),
        ("meta", "SELECT key, value FROM meta", ()),
        (
            "subject_times",
            "SELECT subject, seconds FROM subject_study_times WHERE study_date = ? ORDER BY seconds DESC, subject ASC",
            (t_key,),
        ),
        (
            "awards",
            "SELECT award_date FROM daily_awards WHERE award_date >= ? AND award_date <= ?",
            (week_start, week_end),
        ),
        ("shop_items", "SELECT id, title, cost, sort_order FROM shop_items ORDER BY sort_order ASC, id ASC", ()),
        (
            "redemptions",
            "SELECT id, item_id, item_title, cost, status, requested_at, resolved_at FROM shop_redemptions ORDER BY requested_at DESC, id DESC LIMIT 25",
            (),
        ),
        ("routine_count", "SELECT COUNT(*) AS c FROM routine_tasks", ()),
        (
            "coupons",
            "SELECT id, title, source, status, acquired_at, used_at FROM coupons ORDER BY CASE WHEN status = 'active' THEN 0 ELSE 1 END, acquired_at DESC, id DESC LIMIT 30",
            (),
        ),
        (
            "help",
            """
            SELECT id, task_id, task_title, subject, question_text, question_photo,
                   answer_text, answer_photo, status, created_at, answered_at, date_kst
            FROM help_questions
            WHERE status = 'pending'
               OR date_kst = ?
               OR task_id IN (SELECT id FROM tasks WHERE target_date = '' OR target_date <= ?)
            ORDER BY CASE WHEN status = 'pending' THEN 0 ELSE 1 END, created_at DESC, id DESC
            LIMIT 30
            """,
            (t_key, t_key),
        ),
    ]


def read_board(conn, light=False):
    """보드 전체 상태를 읽는다.

    light=True 이면 사진(base64) 원문 대신 has_photo 같은 참/거짓 표시만 내려보낸다.
    재훈이 화면이 주기적으로 상태를 확인할 때 응답을 가볍게 유지하려는 것이다.
    """
    t_key = today_kst()
    week, queries = _board_queries(t_key)
    rows = conn.batch_fetch([(sql, params) for _, sql, params in queries])
    by_key = {name: result for (name, _, _), result in zip(queries, rows)}

    tasks = []
    for r in by_key["tasks"]:
        item = {
            "id": r["id"],
            "subject": r["subject"],
            "title": r["title"],
            "minutes": r["minutes"],
            "done": bool(r["done"]),
            "memo": r["memo"] or "",
            "question": r["question"] or "",
            "order": r["sort_order"],
            "target_date": r["target_date"] or t_key,
            "photo_data": "" if light else (r["photo_data"] or ""),
            "completion_mode": r["completion_mode"] or "question",
            "vocab_list": r["vocab_list"] or "",
        }
        if light:
            item["has_photo"] = bool(r["photo_data"])
        tasks.append(item)
    upcoming_tasks = [
        {
            "id": r["id"],
            "subject": r["subject"],
            "title": r["title"],
            "minutes": r["minutes"],
            "done": bool(r["done"]),
            "memo": r["memo"] or "",
            "question": r["question"] or "",
            "order": r["sort_order"],
            "target_date": r["target_date"],
            "completion_mode": r["completion_mode"] or "question",
            "vocab_list": r["vocab_list"] or "",
        }
        for r in by_key["upcoming"]
    ]
    stamps = {}
    for r in by_key["stamps"]:
        stamps[str(r["slot"])] = {"date": r["stamped_date"]}

    meta = {r["key"]: r["value"] for r in by_key["meta"]}
    focus_sec = int(meta.get(f"focus_sec_{t_key}", "0") or "0")

    # 과목별 오늘 공부 시간(초). 과목 타이머가 저장한 값이며, 명시적 집중 기록(focus_sec)과 따로 쌓인다.
    subject_times = {}
    for r in by_key["subject_times"]:
        subj_name = (r["subject"] or "").strip()
        if not subj_name:
            continue
        subject_times[subj_name] = int(r["seconds"] or 0)
    subject_total_sec = sum(subject_times.values())

    awarded_set = {r["award_date"] for r in by_key["awards"]}
    weekly_days = [
        {**d, "awarded": d["date"] in awarded_set}
        for d in week
    ]

    shop_items = [
        {"id": r["id"], "title": r["title"], "cost": r["cost"], "order": r["sort_order"]}
        for r in by_key["shop_items"]
    ]
    shop_redemptions = [
        {
            "id": r["id"],
            "item_id": r["item_id"],
            "item_title": r["item_title"],
            "cost": r["cost"],
            "status": r["status"],
            "requested_at": r["requested_at"],
            "resolved_at": r["resolved_at"],
        }
        for r in by_key["redemptions"]
    ]
    routine_count_row = by_key["routine_count"][0] if by_key["routine_count"] else None
    routine_count = int(routine_count_row["c"] if routine_count_row else 0)
    coupons = [
        {
            "id": r["id"],
            "title": r["title"],
            "source": r["source"],
            "status": r["status"],
            "acquired_at": r["acquired_at"],
            "used_at": r["used_at"],
        }
        for r in by_key["coupons"]
    ]
    lucky_avail = meta.get("lucky_box_available_date", "") == t_key
    lucky_drawn = meta.get("lucky_box_drawn_date", "") == t_key
    lucky_last = meta.get("lucky_box_last_result", "") if lucky_drawn else ""
    try:
        live_timer = json.loads(meta.get("live_timer", "{}") or "{}")
    except Exception:
        live_timer = {}

    # 형에게 보낸 질문: 아직 답하지 않은 것과, 오늘 보드에 남아 있는 할 일의 질문을 보여 준다.
    # (답변을 기다리거나 답을 다시 보려는 질문이 자정을 넘겼다고 사라지지 않게)
    help_questions = []
    for r in by_key["help"]:
        q = {
            "id": r["id"],
            "task_id": r["task_id"] or "",
            "task_title": r["task_title"] or "",
            "subject": r["subject"] or "",
            "question_text": r["question_text"] or "",
            "question_photo": "" if light else (r["question_photo"] or ""),
            "answer_text": r["answer_text"] or "",
            "answer_photo": "" if light else (r["answer_photo"] or ""),
            "status": r["status"] or "pending",
            "created_at": r["created_at"] or "",
            "answered_at": r["answered_at"] or "",
            "date_kst": r["date_kst"] or "",
        }
        if light:
            q["has_question_photo"] = bool(r["question_photo"])
            q["has_answer_photo"] = bool(r["answer_photo"])
        help_questions.append(q)

    return {
        "tasks": tasks,
        "upcoming_tasks": upcoming_tasks,
        "today_date": t_key,
        "stamps": stamps,
        "weekly_days": weekly_days,
        "weekly_success_count": sum(1 for d in weekly_days if d["awarded"]),
        "shop_items": shop_items,
        "shop_redemptions": shop_redemptions,
        "coupons": coupons,
        "lucky_box": {
            "available": lucky_avail and not lucky_drawn,
            "drawn_today": lucky_drawn,
            "last_result": lucky_last,
        },
        "praise": {
            "sticker": meta.get("praise_sticker", ""),
            "comment": meta.get("praise_comment", ""),
            "date": meta.get("praise_date", ""),
        },
        "routine_count": routine_count,
        "help_questions": help_questions,
        "live_timer": live_timer,
        "cheer_msg": meta.get("cheer_msg", "재훈아 오늘도 화이팅! 다 끝내면 형이 도장 꾹 찍어 줄게 👍"),
        "reward_goal": meta.get("reward_goal", "도장 50개 모으면: 멋진 선물 & 특별 외식!"),
        "boards_done": int(meta.get("boards_done", "0") or "0"),
        "streak_days": int(meta.get("streak_days", "0") or "0"),
        "bonus_requested": meta.get("bonus_requested", "0") == "1",
        "today_stamp_awarded": meta.get("today_stamp_awarded", "0") == "1",
        "focus_today_sec": focus_sec,
        "focus_date": t_key,
        "subject_times": subject_times,
        "subject_total_sec": subject_total_sec,
        "study_total_sec": subject_total_sec + focus_sec,
        "study_date": t_key,
        "today_is_off_day": is_off_day_kst(t_key),
        "off_day_note": OFF_DAY_NOTE,
    }


# ── 공부 통계 ──
STATS_PERIODS = ("week", "month", "28d")
WEEKDAY_LABELS = ["월", "화", "수", "목", "금", "토", "일"]
LEGACY_FOCUS_SUBJECT = "기타"  # 과목 기록 없이 focus_sec_* 로만 남은 옛 집중 기록


def stats_date_range(period, today=None):
    """통계 기간의 시작·끝 날짜. week=이번 주 월~일, month=이번 달, 28d=오늘 포함 최근 28일."""
    day = today or now_kst().date()
    if period == "week":
        start = day - timedelta(days=day.weekday())
        return start, start + timedelta(days=6)
    if period == "month":
        start = day.replace(day=1)
        nxt = (start + timedelta(days=32)).replace(day=1)
        return start, nxt - timedelta(days=1)
    return day - timedelta(days=27), day


def _allocate_seconds(weights, total):
    """옛 focus_sec_* 총시간을 과목별 할일 분(minutes) 비율로 나눠 배분한다(합은 정확히 total)."""
    items = [(str(k), int(v)) for k, v in (weights or {}).items() if int(v or 0) > 0]
    items.sort(key=lambda kv: (-kv[1], kv[0]))
    weight_sum = sum(v for _, v in items)
    if not items or weight_sum <= 0 or total <= 0:
        return {}
    out = {}
    remaining = int(total)
    for idx, (name, weight) in enumerate(items):
        if idx == len(items) - 1:
            share = remaining
        else:
            share = min(remaining, int(round(total * weight / weight_sum)))
        if share > 0:
            out[name] = share
            remaining -= share
    if remaining > 0:
        out[items[0][0]] = out.get(items[0][0], 0) + remaining
    return out


def _build_stats(conn, period):
    now_dt = now_kst()
    today = now_dt.date()
    start_d, end_d = stats_date_range(period, today)
    start_s, end_s = start_d.strftime("%Y-%m-%d"), end_d.strftime("%Y-%m-%d")
    today_s = today.strftime("%Y-%m-%d")

    queries = [
        (
            "subjects",
            "SELECT study_date, subject, seconds FROM subject_study_times WHERE study_date >= ? AND study_date <= ?",
            (start_s, end_s),
        ),
        (
            "awards",
            "SELECT award_date FROM daily_awards WHERE award_date >= ? AND award_date <= ?",
            (start_s, end_s),
        ),
        ("focus", "SELECT key, value FROM meta WHERE key LIKE 'focus_sec_%'", ()),
        (
            "history",
            "SELECT record_date, subject, minutes FROM task_history WHERE record_date >= ? AND record_date <= ?",
            (start_s, end_s),
        ),
        (
            "sessions",
            "SELECT id, study_date, subject, started_at, ended_at, seconds FROM study_sessions "
            "WHERE study_date >= ? AND study_date <= ? ORDER BY study_date ASC, started_at ASC, id ASC",
            (start_s, end_s),
        ),
        (
            "state_meta",
            "SELECT key, value FROM meta WHERE key IN ('active_study_session', 'live_timer')",
            (),
        ),
    ]
    results = conn.batch_fetch([(sql, params) for _, sql, params in queries])
    by_key = {name: rows for (name, _, _), rows in zip(queries, results)}

    subjects_by_day = {}
    for r in by_key["subjects"]:
        dkey = str(r["study_date"] or "")
        name = str(r["subject"] or "").strip()
        sec = int(r["seconds"] or 0)
        if not dkey or not name or sec <= 0:
            continue
        bucket = subjects_by_day.setdefault(dkey, {})
        bucket[name] = bucket.get(name, 0) + sec

    awards_set = {str(r["award_date"] or "") for r in by_key["awards"]}

    focus_by_day = {}
    for r in by_key["focus"]:
        key = str(r["key"] or "")
        if not key.startswith("focus_sec_"):
            continue
        dkey = key[len("focus_sec_"):]
        try:
            sec = int(r["value"] or 0)
        except (TypeError, ValueError):
            sec = 0
        if sec > 0:
            focus_by_day[dkey] = focus_by_day.get(dkey, 0) + sec

    history_by_day = {}
    for r in by_key["history"]:
        dkey = str(r["record_date"] or "")
        name = str(r["subject"] or "").strip() or LEGACY_FOCUS_SUBJECT
        mins = int(r["minutes"] or 0)
        if dkey and mins > 0:
            bucket = history_by_day.setdefault(dkey, {})
            bucket[name] = bucket.get(name, 0) + mins

    calendar_days = []
    bars = []
    cumulative = []
    running_totals = {}
    cum_total = 0
    day = start_d
    while day <= end_d:
        dkey = day.strftime("%Y-%m-%d")
        subjects = dict(subjects_by_day.get(dkey, {}))
        focus_sec = int(focus_by_day.get(dkey, 0) or 0)
        estimated = False
        if focus_sec > 0:
            if not subjects:
                # 타이머 기능 이전 날은 과목별 저장이 없다: 남아 있는 총 집중 시간을
                # 그날 완료한 할 일의 과목 분량 비율로 나눠 최대한 실제에 가깝게 보여 준다.
                allocated = _allocate_seconds(history_by_day.get(dkey) or {}, focus_sec)
                if allocated:
                    subjects = allocated
                    estimated = True
                else:
                    subjects = {LEGACY_FOCUS_SUBJECT: focus_sec}
                    estimated = True
            else:
                subjects[LEGACY_FOCUS_SUBJECT] = subjects.get(LEGACY_FOCUS_SUBJECT, 0) + focus_sec
        total_sec = sum(subjects.values())
        awarded = dkey in awards_set
        off_day = day.weekday() == OFF_DAY_WEEKDAY
        is_future = day > today
        date_label = f"{day.month}/{day.day}"
        item = {
            "date": dkey,
            "date_label": date_label,
            "day": day.day,
            "weekday": WEEKDAY_LABELS[day.weekday()],
            "total_sec": total_sec,
            "subjects": subjects,
            "awarded": awarded,
            "off_day": off_day,
            "off_note": OFF_DAY_NOTE if off_day else "",
            "studied": total_sec > 0,
            "estimated": estimated,
            "is_today": dkey == today_s,
            "is_future": is_future,
        }
        calendar_days.append(item)
        bars.append({
            "date": dkey,
            "date_label": date_label,
            "day": day.day,
            "weekday": item["weekday"],
            "total_sec": total_sec,
            "subjects": subjects,
            "off_day": off_day,
            "is_today": item["is_today"],
            "is_future": is_future,
        })
        cum_total += total_sec
        for name, sec in subjects.items():
            running_totals[name] = running_totals.get(name, 0) + sec
        cumulative.append({
            "date": dkey,
            "date_label": date_label,
            "daily_sec": total_sec,
            "cumulative_sec": cum_total,
            "cumulative_subjects": dict(running_totals),
            "is_today": item["is_today"],
            "is_future": is_future,
        })
        day += timedelta(days=1)

    total_sec = sum(d["total_sec"] for d in calendar_days)
    studied_days = sum(1 for d in calendar_days if d["studied"])
    awarded_days = sum(1 for d in calendar_days if d["awarded"])
    daily_avg = int(round(total_sec / studied_days)) if studied_days else 0

    subject_totals = {}
    for d in calendar_days:
        for name, sec in d["subjects"].items():
            subject_totals[name] = subject_totals.get(name, 0) + sec
    ordered = sorted(subject_totals.items(), key=lambda kv: (-kv[1], kv[0]))
    subject_breakdown = [
        {
            "subject": name,
            "seconds": sec,
            "pct": round(sec * 100.0 / total_sec, 1) if total_sec else 0.0,
        }
        for name, sec in ordered
    ]

    active_id = ""
    running = False
    for r in by_key["state_meta"]:
        if r["key"] == STUDY_SESSION_META_KEY:
            active_id = str(r["value"] or "")
        elif r["key"] == "live_timer":
            try:
                running = bool(json.loads(r["value"] or "{}").get("running"))
            except Exception:
                running = False

    session_patterns = []
    sessions_by_date = {}
    session_count = 0
    for r in by_key["sessions"]:
        dkey = str(r["study_date"] or "")
        started = _parse_kst_iso(r["started_at"])
        ended = _parse_kst_iso(r["ended_at"])
        if started is None:
            continue
        if ended is None or ended < started:
            ended = started
        # 지금 달리고 있는 세션은 끝 시각을 지금으로 보여 준다
        if running and dkey == today_s and str(r["id"]) == active_id:
            ended = now_dt
        seconds = max(0, int((ended - started).total_seconds()))
        if seconds <= 0:
            continue
        start_min = int(round(started.hour * 60 + started.minute + started.second / 60.0))
        end_min = min(1440, max(start_min, int(round(start_min + seconds / 60.0))))
        session = {
            "subject": str(r["subject"] or "").strip(),
            "start": started.strftime("%H:%M"),
            "end": ended.strftime("%H:%M"),
            "start_min": start_min,
            "end_min": end_min,
            "seconds": seconds,
        }
        session_count += 1
        bucket = sessions_by_date.get(dkey)
        if bucket is None:
            day_obj = _parse_date_key(dkey)
            bucket = {
                "date": dkey,
                "date_label": f"{day_obj.month}/{day_obj.day}" if day_obj else dkey,
                "weekday": WEEKDAY_LABELS[day_obj.weekday()] if day_obj else "",
                "off_day": is_off_day_kst(dkey),
                "sessions": [],
                "first_start": session["start"],
                "last_end": session["end"],
                "total_sec": 0,
            }
            sessions_by_date[dkey] = bucket
            session_patterns.append(bucket)
        bucket["sessions"].append(session)
        bucket["total_sec"] += seconds
        if session["start"] < bucket["first_start"]:
            bucket["first_start"] = session["start"]
        if session["end"] > bucket["last_end"]:
            bucket["last_end"] = session["end"]

    return {
        "ok": True,
        "period": period,
        "today": today_s,
        "range": {"start": start_s, "end": end_s},
        "total_sec": total_sec,
        "daily_avg_sec": daily_avg,
        "studied_days_count": studied_days,
        "awarded_days_count": awarded_days,
        "calendar_days": calendar_days,
        "subject_breakdown": subject_breakdown,
        "daily_subject_bars": bars,
        "cumulative_series": cumulative,
        "session_patterns": session_patterns,
        "session_count": session_count,
        "has_sessions": session_count > 0,
    }


def send_discord_text(webhook_url, content, photo_data_url=""):
    if not webhook_url or not webhook_url.startswith("http"):
        return False, "웹훅 URL이 올바르지 않아요."
    text_str = str(content)[:1900]
    if photo_data_url and photo_data_url.startswith("data:image/") and ";base64," in photo_data_url:
        try:
            header, b64 = photo_data_url.split(";base64,", 1)
            img_bytes = base64.b64decode(b64)
            ext = "png" if "png" in header else "jpg"
            mime = "image/png" if ext == "png" else "image/jpeg"
            boundary = f"----JaehunBoard{uuid.uuid4().hex}"
            parts = []
            parts.append(
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"payload_json\"\r\nContent-Type: application/json\r\n\r\n".encode("utf-8")
                + json.dumps({"content": text_str}).encode("utf-8")
                + b"\r\n"
            )
            parts.append(
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"study.{ext}\"\r\nContent-Type: {mime}\r\n\r\n".encode("utf-8")
                + img_bytes
                + b"\r\n"
            )
            parts.append(f"--{boundary}--\r\n".encode("utf-8"))
            body_bytes = b"".join(parts)
            req = urllib.request.Request(
                webhook_url,
                data=body_bytes,
                headers={
                    "Content-Type": f"multipart/form-data; boundary={boundary}",
                    "User-Agent": "JaehunStudyBoard/1.0",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=8):
                return True, "ok"
        except Exception:
            pass

    payload = json.dumps({"content": text_str}).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "JaehunStudyBoard/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5):
            return True, "ok"
    except Exception as e:
        return False, str(e)


def _decode_photo_data(photo_data_url):
    """data:image/... base64 문자열을 (bytes, 확장자, MIME) 로 바꿉니다. 아니면 None."""
    if not photo_data_url or not photo_data_url.startswith("data:image/") or ";base64," not in photo_data_url:
        return None
    try:
        header, b64 = photo_data_url.split(";base64,", 1)
        img_bytes = base64.b64decode(b64)
    except Exception:
        return None
    if not img_bytes:
        return None
    ext = "png" if "png" in header else "jpg"
    mime = "image/png" if ext == "png" else "image/jpeg"
    return img_bytes, ext, mime


def send_discord_bot_message(content, photo_data_url="", components=None):
    """디스코드 봇 토큰으로 채널에 메시지를 보냅니다. components로 버튼을 달 수 있습니다."""
    token = discord_bot_token()
    channel_id = discord_channel_id()
    if not token or not channel_id:
        return False, "봇 토큰이나 채널 ID가 설정되지 않았어요."

    payload = {"content": str(content)[:1900]}
    if components:
        payload["components"] = components

    url = f"{DISCORD_API_BASE}/channels/{channel_id}/messages"
    headers = {
        "Authorization": f"Bot {token}",
        "User-Agent": DISCORD_USER_AGENT,
    }
    photo = _decode_photo_data(photo_data_url)
    if photo:
        img_bytes, ext, mime = photo
        boundary = f"----JaehunBoard{uuid.uuid4().hex}"
        parts = []
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"payload_json\"\r\nContent-Type: application/json\r\n\r\n".encode("utf-8")
            + json.dumps(payload, ensure_ascii=False).encode("utf-8")
            + b"\r\n"
        )
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"files[0]\"; filename=\"question.{ext}\"\r\nContent-Type: {mime}\r\n\r\n".encode("utf-8")
            + img_bytes
            + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        body_bytes = b"".join(parts)
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    else:
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            resp.read()
        return True, "ok"
    except Exception as e:
        app.logger.warning("discord bot message failed: %s", e)
        return False, str(e)


def notify_new_question(content, photo_data_url, qid, webhook_url=""):
    """새 질문 알림. 봇이 설정돼 있으면 답장 버튼이 달린 메시지를 보내고,
    봇이 없거나 전송에 실패하면 기존 웹훅으로 보냅니다."""
    if discord_bot_configured():
        components = [
            {
                "type": 1,
                "components": [
                    {
                        "type": 2,
                        "style": 1,
                        "label": DISCORD_REPLY_BUTTON_LABEL,
                        "custom_id": f"reply_q:{qid}",
                    }
                ],
            }
        ]
        ok, err = send_discord_bot_message(content, photo_data_url, components)
        if ok:
            return True, "ok"
        if webhook_url:
            return send_discord_text(webhook_url, content, photo_data_url)
        return False, err
    if webhook_url:
        return send_discord_text(webhook_url, content, photo_data_url)
    return False, "디스코드 알림이 설정되지 않았어요."


def verify_discord_signature(signature, timestamp, body_bytes):
    """디스코드 인터랙션 요청의 Ed25519 서명을 검증합니다. (X-Signature-Ed25519 / X-Signature-Timestamp)"""
    public_key = discord_public_key()
    if not public_key or not signature or not timestamp:
        return False
    if VerifyKey is None:
        app.logger.warning("PyNaCl이 설치돼 있지 않아 디스코드 서명을 검증할 수 없어요.")
        return False
    try:
        VerifyKey(bytes.fromhex(public_key)).verify(
            timestamp.encode("utf-8") + body_bytes,
            bytes.fromhex(signature),
        )
        return True
    except Exception:
        return False


def ephemeral_message(text):
    """버튼을 누른 사람에게만 보이는 응답(type 4, flags 64)."""
    return {"type": 4, "data": {"content": str(text)[:1900], "flags": 64}}


def build_reply_modal(qid):
    """💬 답장하기 버튼을 눌렀을 때 띄우는 답변 입력 모달(type 9).

    Discord 모달에서는 입력 요소를 Label(type 18) 안에 넣는다(예전 ActionRow 방식은 폐기됨).
    답변 글과 풀이 사진(type 19, File Upload) 중 하나만으로도 답할 수 있게 둘 다 필수를 끈다.
    File Upload는 Label 안에 넣을 때만 쓸 수 있다.
    """
    return {
        "type": 9,
        "data": {
            "custom_id": f"modal_q:{qid}",
            "title": DISCORD_MODAL_TITLE[:45],
            "components": [
                {
                    "type": 18,
                    "label": "답변 내용",
                    "description": "재훈이에게 보낼 설명 (사진만 보낼 땐 비워도 돼요)",
                    "component": {
                        "type": 4,
                        "custom_id": "answer_text",
                        "style": 2,
                        "placeholder": "재훈이에게 보낼 설명을 적어 주세요",
                        "required": False,
                        "max_length": 1000,
                    },
                },
                {
                    "type": 18,
                    "label": "풀이 사진 (선택)",
                    "description": "직접 푼 풀이를 사진 한 장으로 찍어 올려 주세요",
                    "component": {
                        "type": 19,
                        "custom_id": "answer_photo",
                        "file_types": ["image"],
                        "min_values": 0,
                        "max_values": 1,
                        "required": False,
                    },
                },
            ],
        },
    }


def _iter_modal_inputs(components):
    """모달 제출의 components에서 입력 요소를 꺼낸다.

    새 형식: [{"type": 18(Label), "component": {...}}]
    예전 형식: [{"type": 1(ActionRow), "components": [{...}]}]
    """
    for row in components or []:
        if not isinstance(row, dict):
            continue
        nested = row.get("component")
        if isinstance(nested, dict):
            yield nested
        for comp in row.get("components") or []:
            if isinstance(comp, dict):
                yield comp


def extract_modal_component(components, target_custom_id):
    for comp in _iter_modal_inputs(components):
        if str(comp.get("custom_id", "")) == target_custom_id:
            return comp
    return None


def extract_modal_text(components, target_custom_id):
    comp = extract_modal_component(components, target_custom_id)
    if not comp:
        return ""
    return str(comp.get("value", "") or "")


def extract_modal_attachment_ids(components, target_custom_id):
    """File Upload(type 19) 컴포넌트의 values(첨부 ID 목록)를 꺼낸다."""
    comp = extract_modal_component(components, target_custom_id)
    if not comp:
        return []
    values = comp.get("values")
    if not isinstance(values, list):
        return []
    return [str(v) for v in values if str(v or "").strip()]


def _sniff_image_mime(raw):
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return ""


def optimize_answer_photo(image_bytes, max_side=PHOTO_MAX_SIDE, max_data_len=PHOTO_DATA_MAX_LEN):
    """풀이 사진 바이트를 보드에 저장할 JPEG data URL로 줄인다. 저장할 수 없으면 "".

    Discord 사진은 휴대폰 카메라 원본이라 몇 MB씩 되므로, 보드 응답(/api/state)이 커지지 않게
    긴 변 max_side 이하로 줄이고 JPEG로 다시 저장한다. Pillow가 없으면 원본이 한도 안일 때만 그대로 쓴다.
    """
    if not image_bytes:
        return ""
    try:
        from PIL import Image, ImageOps
    except Exception:
        Image = None
        ImageOps = None
    if Image is not None:
        try:
            img = Image.open(io.BytesIO(image_bytes))
            try:
                img.seek(0)
            except Exception:
                pass
            if ImageOps is not None:
                try:
                    img = ImageOps.exif_transpose(img)
                except Exception:
                    pass
            if img.mode in ("RGBA", "LA", "P"):
                rgba = img.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[-1])
                img = bg
            else:
                img = img.convert("RGB")
            plan = ((max_side, 80), (max_side, 72), (800, 68), (640, 58))
            for side, quality in plan:
                w, h = img.size
                if w > side or h > side:
                    if w >= h:
                        h = max(1, round(h * side / w))
                        w = side
                    else:
                        w = max(1, round(w * side / h))
                        h = side
                    resized = img.resize((w, h), Image.LANCZOS)
                else:
                    resized = img
                buf = io.BytesIO()
                resized.save(buf, format="JPEG", quality=quality, optimize=True)
                data_url = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
                if len(data_url) <= max_data_len:
                    return data_url
            return ""
        except Exception:
            pass
    mime = _sniff_image_mime(image_bytes)
    if not mime:
        return ""
    data_url = f"data:{mime};base64," + base64.b64encode(image_bytes).decode("ascii")
    if len(data_url) > max_data_len:
        return ""
    return data_url


def download_discord_attachment(attachment, timeout=5.0):
    """모달로 올라온 디스코드 첨부를 내려받아 저장용 data URL로 바꾼다.

    모달 첨부의 CDN URL(ephemeral-attachments)은 곧 만료되므로 반드시 지금 서버에 저장해야 한다.
    """
    if not isinstance(attachment, dict):
        return ""
    url = str(attachment.get("url") or attachment.get("proxy_url") or "")
    if not url.startswith("https://"):
        return ""
    content_type = str(attachment.get("content_type") or "")
    if content_type and not content_type.startswith("image/"):
        return ""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": DISCORD_USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(DISCORD_ATTACHMENT_MAX_BYTES + 1)
    except Exception as e:
        app.logger.warning("discord attachment download failed: %s", e)
        return ""
    if not raw or len(raw) > DISCORD_ATTACHMENT_MAX_BYTES:
        return ""
    return optimize_answer_photo(raw)


def save_discord_answer(qid, answer_text, answer_photo=""):
    """모달로 받은 답변(글·풀이 사진)을 help_questions에 저장한다. 질문이 없으면 None."""
    if len(answer_photo) > PHOTO_DATA_MAX_LEN or (answer_photo and not answer_photo.startswith("data:image/")):
        answer_photo = ""
    conn = get_db()
    try:
        init_db(conn)
        row = conn.execute("SELECT id FROM help_questions WHERE id = ?", (qid,)).fetchone()
        if row is None:
            return None
        answered_at = now_kst().strftime("%Y-%m-%d %H:%M")
        conn.execute(
            "UPDATE help_questions SET answer_text = ?, answer_photo = ?, status = 'answered', answered_at = ? WHERE id = ?",
            (answer_text, answer_photo, answered_at, qid),
        )
        conn.commit()
        return answered_at
    finally:
        conn.close()


def send_discord_webhook(webhook_url, tasks, completed_task=None, photo_data_url=""):
    if not webhook_url or not webhook_url.startswith("http"):
        return False, "웹훅 URL이 올바르지 않아요."
    done_count = sum(1 for t in tasks if t["done"])
    total_count = len(tasks)
    if total_count > 0 and done_count == total_count:
        lines = [f"🎉 재훈이가 오늘 할 일을 모두 완료했습니다! ({done_count}/{total_count}) 답변을 확인하고 칭찬 도장을 찍어주세요.\n"]
        for t in tasks:
            memo_text = t["memo"] or "(답변 없음)"
            lines.append(f"- **[{t['subject']}] {t['title']}**: {memo_text}")
    elif completed_task is not None:
        memo_text = completed_task.get("memo") or "(답변 없음)"
        lines = [
            f"✅ 재훈이가 할 일을 완료했어요! ({done_count}/{total_count})",
            f"- **[{completed_task['subject']}] {completed_task['title']}**",
            f"📝 답변: {memo_text}",
        ]
    else:
        return False, "보낼 내용이 없어요."
    return send_discord_text(webhook_url, "\n".join(lines), photo_data_url)


def require_admin():
    pin = request.headers.get("X-Admin-Pin", "")
    if pin != ADMIN_PIN:
        return jsonify(ok=False, error="형 전용 관리자 비밀번호가 필요해요."), 403
    return None


STATIC_CACHE_SEC = 7 * 24 * 60 * 60  # 아이콘·매니페스트는 일주일 캐시 (주소에 ?v=2 로 버전을 붙여 바꾼다)
_INDEX_HTML_CACHE = {"mtime": None, "html": ""}


def _index_html():
    path = os.path.join(BASE_DIR, "index.html")
    mtime = os.path.getmtime(path)
    if _INDEX_HTML_CACHE["mtime"] != mtime:
        with open(path, "r", encoding="utf-8") as f:
            _INDEX_HTML_CACHE["html"] = f.read()
        _INDEX_HTML_CACHE["mtime"] = mtime
    return _INDEX_HTML_CACHE["html"], mtime


def _page_build():
    """화면을 구운 index.html 버전. 오래 열어 둔 화면(홈 화면 앱 등)이 옛 계산으로 남지 않게 /api/state와 HTML이 같이 나른다."""
    return f"idx-{int(_index_html()[1])}"


from werkzeug.exceptions import HTTPException


@app.errorhandler(Exception)
def _json_error(exc):
    """오류를 HTML 대신 JSON으로 돌려주고, ?debug=1 이면 원인(traceback)까지 보여 준다."""
    if isinstance(exc, HTTPException):
        return exc
    app.logger.exception("unhandled error on %s", request.path)
    payload = {"ok": False, "error": f"{exc.__class__.__name__}: {exc}"[:500]}
    # 원인(traceback)은 형이 비밀번호를 넣었을 때만 보여 준다(외부에 서버 정보가 새지 않게)
    if request.args.get("debug") == "1" and request.headers.get("X-Admin-Pin", "") == ADMIN_PIN:
        import traceback
        payload["trace"] = traceback.format_exc()[-4000:]
    return jsonify(payload), 500


@app.get("/")
def home():
    html, mtime = _index_html()
    html = html.replace(
        '<meta charset="UTF-8" />',
        f'<meta charset="UTF-8" />\n  <meta name="board-build" content="{_page_build()}" />',
        1,
    )
    is_admin = request.args.get("admin") == "true"
    if is_admin:
        html = (
            html.replace("<title>재훈이 공부 보드</title>", "<title>재훈이 공부 관리</title>")
            .replace("/icon.png?v=2", "/admin-icon.png?v=2")
            .replace("/apple-touch-icon.png?v=2", "/admin-apple-touch-icon.png?v=2")
            .replace("/manifest.json", "/admin-manifest.json")
            .replace('content="재훈이 공부"', 'content="공부 관리"')
        )
    etag = f'W/"idx-{int(mtime)}-{"a" if is_admin else "u"}"'
    headers = {"ETag": etag, "Cache-Control": "no-cache"}
    inm = request.headers.get("If-None-Match", "")
    if etag in [part.strip() for part in inm.split(",")]:
        return "", 304, headers
    return html, 200, {"Content-Type": "text/html; charset=utf-8", **headers}


@app.get("/admin-icon.png")
def admin_icon():
    return send_from_directory(BASE_DIR, "admin-icon.png", max_age=STATIC_CACHE_SEC)


@app.get("/admin-icon-192.png")
def admin_icon_192():
    return send_from_directory(BASE_DIR, "admin-icon-192.png", max_age=STATIC_CACHE_SEC)


@app.get("/admin-icon-512.png")
def admin_icon_512():
    return send_from_directory(BASE_DIR, "admin-icon-512.png", max_age=STATIC_CACHE_SEC)


@app.get("/admin-apple-touch-icon.png")
def admin_apple_touch_icon():
    return send_from_directory(BASE_DIR, "admin-apple-touch-icon.png", max_age=STATIC_CACHE_SEC)


@app.get("/admin-manifest.json")
def admin_manifest():
    return send_from_directory(BASE_DIR, "admin-manifest.json", mimetype="application/manifest+json", max_age=STATIC_CACHE_SEC)


@app.get("/icon.png")
def app_icon():
    return send_from_directory(BASE_DIR, "icon.png", max_age=STATIC_CACHE_SEC)


@app.get("/icon-192.png")
def app_icon_192():
    return send_from_directory(BASE_DIR, "icon-192.png", max_age=STATIC_CACHE_SEC)


@app.get("/icon-512.png")
def app_icon_512():
    return send_from_directory(BASE_DIR, "icon-512.png", max_age=STATIC_CACHE_SEC)


@app.get("/apple-touch-icon.png")
def apple_touch_icon():
    return send_from_directory(BASE_DIR, "apple-touch-icon.png", max_age=STATIC_CACHE_SEC)


@app.get("/favicon.ico")
def favicon():
    return send_from_directory(BASE_DIR, "icon-192.png", max_age=STATIC_CACHE_SEC)


@app.get("/manifest.json")
def manifest():
    return send_from_directory(BASE_DIR, "manifest.json", mimetype="application/manifest+json", max_age=STATIC_CACHE_SEC)


@app.get("/ping")
def ping():
    # Render 무료 플랜의 슬립을 막는 keep-alive(GitHub Actions)가 5분마다 부르는 가장 가벼운 주소.
    # DB를 건드리지 않고 바로 pong을 돌려준다. 캐시에 가로채이지 않게 no-store.
    return "pong", 200, {"Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store"}


_GZIP_TEXT_TYPES = (
    "application/json",
    "text/html",
    "text/css",
    "text/javascript",
    "application/javascript",
    "text/plain",
    "image/svg+xml",
    "application/manifest+json",
)
_html_gzip_cache = {}


@app.after_request
def _speed_up_response(resp):
    """응답 캐시 규칙과 gzip 압축을 한곳에서 맞춘다."""
    path = request.path or ""
    if path.startswith("/api/"):
        # 상태·동작 응답은 사파리가 임의로 저장해 두면 안 된다(항상 서버 최신 값).
        resp.headers["Cache-Control"] = "no-store"
    if resp.status_code != 200 or request.method == "HEAD":
        return resp
    accept = (request.headers.get("Accept-Encoding") or "").lower()
    if "gzip" not in accept or "Content-Encoding" in resp.headers:
        return resp
    ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if ctype not in _GZIP_TEXT_TYPES:
        return resp
    try:
        resp.direct_passthrough = False
        raw = resp.get_data()
    except Exception:
        return resp
    if len(raw) < 600:
        return resp
    cache_key = None
    if ctype == "text/html":
        cache_key = (path, resp.headers.get("ETag", ""), request.query_string.decode("latin1"))
    body = _html_gzip_cache.get(cache_key) if cache_key else None
    if body is None:
        body = gzip.compress(raw, 6)
        if cache_key:
            _html_gzip_cache.clear()
            _html_gzip_cache[cache_key] = body
    resp.set_data(body)
    resp.headers["Content-Encoding"] = "gzip"
    resp.headers["Content-Length"] = str(len(body))
    vary = resp.headers.get("Vary", "")
    if "Accept-Encoding" not in vary:
        resp.headers["Vary"] = f"{vary}, Accept-Encoding" if vary else "Accept-Encoding"
    return resp


def _state_light_flag():
    return str(request.args.get("light", "")).strip().lower() in ("1", "true", "yes")


def _build_state(light):
    conn = get_db()
    try:
        init_db(conn)
        data = read_board(conn, light=light)
        data["build"] = _page_build()
        return data
    finally:
        conn.close()


def _state_with_retry(light):
    try:
        return _build_state(light)
    except Exception as exc:
        if DATABASE_URL and psycopg2 is not None and isinstance(exc, psycopg2.Error):
            # 오래 쉬어 끊긴 DB 연결이면 한 번 새로 연결해서 다시 읽는다.
            reset_pg_connection()
            return _build_state(light)
        raise


@app.get("/api/load")
def api_load():
    return jsonify(_state_with_retry(_state_light_flag()))


@app.get("/api/state")
def api_state():
    # ?light=1 이면 사진 데이터를 빼고 has_photo 표시만 내려 가볍게 주기 동기화에 쓴다.
    return jsonify(_state_with_retry(_state_light_flag()))


@app.get("/api/stats")
def api_stats():
    period = str(request.args.get("period", "week") or "week").strip().lower()
    if period not in STATS_PERIODS:
        return jsonify(ok=False, error="기간은 week, month, 28d 중 하나여야 해요."), 400

    def run():
        conn = get_db()
        try:
            init_db(conn)
            return _build_stats(conn, period)
        finally:
            conn.close()

    try:
        data = run()
    except Exception as exc:
        if DATABASE_URL and psycopg2 is not None and isinstance(exc, psycopg2.Error):
            # 오래 쉬어 끊긴 DB 연결이면 한 번 새로 연결해서 다시 읽는다.
            reset_pg_connection()
            data = run()
        else:
            raise
    return jsonify(data)


@app.post("/api/admin/verify")
def api_admin_verify():
    body = request.get_json(silent=True) or {}
    pin = str(body.get("pin", "")).strip()
    if pin != ADMIN_PIN:
        return jsonify(ok=False, error="비밀번호가 틀렸어요."), 403
    return jsonify(ok=True)


@app.get("/api/admin/settings")
def api_admin_get_settings():
    err = require_admin()
    if err:
        return err
    conn = get_db()
    try:
        init_db(conn)
        rows = conn.execute("SELECT key, value FROM meta WHERE key IN ('discord_webhook', 'brother_phone')").fetchall()
        meta = {r["key"]: r["value"] for r in rows}
        return jsonify(
            ok=True,
            discord_webhook=meta.get("discord_webhook", ""),
            brother_phone=meta.get("brother_phone", ""),
        )
    finally:
        conn.close()


@app.post("/api/admin/settings")
def api_admin_save_settings():
    err = require_admin()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    webhook = str(body.get("discord_webhook", "")).strip()[:300]
    phone = str(body.get("brother_phone", "")).strip()[:30]
    conn = get_db()
    try:
        init_db(conn)
        set_meta(conn, "discord_webhook", webhook)
        set_meta(conn, "brother_phone", phone)
        conn.commit()
        return jsonify(ok=True, discord_webhook=webhook, brother_phone=phone)
    finally:
        conn.close()


@app.post("/api/admin/test_webhook")
def api_admin_test_webhook():
    err = require_admin()
    if err:
        return err
    conn = get_db()
    try:
        init_db(conn)
        wh_row = conn.execute("SELECT value FROM meta WHERE key = 'discord_webhook'").fetchone()
        webhook = wh_row["value"] if wh_row else ""
        if not webhook:
            return jsonify(ok=False, error="디스코드 웹훅 URL을 먼저 저장해 주세요!"), 400
        payload = json.dumps({"content": "✅ [테스트] 재훈이 공부 보드와 디스코드 알림이 정상 연결되었습니다!"}).encode("utf-8")
        req = urllib.request.Request(
            webhook,
            data=payload,
            headers={"Content-Type": "application/json", "User-Agent": "JaehunStudyBoard/1.0"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5):
                return jsonify(ok=True)
        except Exception as e:
            return jsonify(ok=False, error=f"전송 실패: {e}"), 502
    finally:
        conn.close()


@app.post("/api/tasks")
def api_add_task():
    err = require_admin()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    title = str(body.get("title", "")).strip()[:60]
    if not title:
        return jsonify(ok=False, error="할 일 내용을 입력해 주세요."), 400
    subject = str(body.get("subject", "기타")).strip() or "기타"
    minutes = max(1, min(180, int(body.get("minutes", 20) or 20)))
    question = str(body.get("question", "")).strip()[:100]
    completion_mode = "vocab" if body.get("completion_mode") == "vocab" else "question"
    vocab_list = str(body.get("vocab_list", "")).strip()[:3000]
    target_date = str(body.get("target_date", "")).strip()[:10] or today_kst()
    task_id = str(int(time.time() * 1000))

    conn = get_db()
    try:
        init_db(conn)
        max_row = conn.execute("SELECT COALESCE(MAX(sort_order), 0) AS m FROM tasks").fetchone()
        max_order = int(max_row["m"] if max_row else 0)
        conn.execute(
            "INSERT INTO tasks (id, subject, title, minutes, done, memo, question, focus_added_sec, sort_order, target_date, completion_mode, vocab_list) VALUES (?, ?, ?, ?, 0, '', ?, 0, ?, ?, ?, ?)",
            (task_id, subject, title, minutes, question, max_order + 1, target_date, completion_mode, vocab_list),
        )
        conn.commit()
        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.put("/api/tasks/<task_id>")
def api_edit_task(task_id):
    err = require_admin()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    title = str(body.get("title", "")).strip()[:60]
    if not title:
        return jsonify(ok=False, error="할 일 내용을 입력해 주세요."), 400
    subject = str(body.get("subject", "기타")).strip() or "기타"
    # 할 일별 시간(minutes)은 화면에서 사라졌다. 보내지 않으면 저장된 값을 그대로 둔다.
    minutes_raw = body.get("minutes")
    minutes = max(1, min(180, int(minutes_raw))) if minutes_raw not in (None, "") else None
    question = str(body.get("question", "")).strip()[:100]
    completion_mode = "vocab" if body.get("completion_mode") == "vocab" else "question"
    vocab_list = str(body.get("vocab_list", "")).strip()[:3000]
    target_date = str(body.get("target_date", "")).strip()[:10] or today_kst()

    conn = get_db()
    try:
        init_db(conn)
        if minutes is None:
            row = conn.execute("SELECT minutes FROM tasks WHERE id = ?", (task_id,)).fetchone()
            minutes = int(row["minutes"] or 20) if row else 20
        conn.execute(
            "UPDATE tasks SET subject = ?, title = ?, minutes = ?, question = ?, target_date = ?, completion_mode = ?, vocab_list = ? WHERE id = ?",
            (subject, title, minutes, question, target_date, completion_mode, vocab_list, task_id),
        )
        conn.commit()
        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.post("/api/tasks/<task_id>/complete")
def api_complete_task(task_id):
    body = request.get_json(silent=True) or {}
    memo = str(body.get("memo", "")).strip()[:120]
    if not memo:
        return jsonify(ok=False, error="답변을 꼭 적어 주세요!"), 400
    photo_data = str(body.get("photo_data", "")).strip()
    if len(photo_data) > 450000 or (photo_data and not photo_data.startswith("data:image/")):
        photo_data = ""

    conn = get_db()
    try:
        init_db(conn)
        row = conn.execute("SELECT id, subject, title, minutes, question, done FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            return jsonify(ok=False, error="할 일을 찾지 못했어요."), 404

        if not row["done"]:
            # 할 일 완료만으로는 공부 시간을 더하지 않는다. 과목 타이머로 잰 시간만 집계한다.
            # (명시적으로 add_focus_sec를 보내는 예전 호출만 그 값을 더한다)
            add_sec = body.get("add_focus_sec")
            if add_sec is None:
                add_sec = 0
            else:
                add_sec = max(0, min(14400, int(add_sec)))

            conn.execute(
                "UPDATE tasks SET done = 1, memo = ?, focus_added_sec = ?, photo_data = ? WHERE id = ?",
                (memo, add_sec, photo_data, task_id),
            )

            t_key = today_kst()
            y_key = yesterday_kst()

            conn.execute(
                """
                INSERT INTO task_history (record_date, task_id, subject, title, minutes, memo, question, completed_at, photo_data)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(record_date, task_id) DO UPDATE SET
                    subject = excluded.subject,
                    title = excluded.title,
                    minutes = excluded.minutes,
                    memo = excluded.memo,
                    question = excluded.question,
                    completed_at = excluded.completed_at,
                    photo_data = excluded.photo_data
                """,
                (t_key, task_id, row["subject"], row["title"], int(row["minutes"] or 20), memo, row["question"] or "", time_hm_kst(), photo_data),
            )

            if add_sec > 0:
                meta_key = f"focus_sec_{t_key}"
                prev_row = conn.execute("SELECT value FROM meta WHERE key = ?", (meta_key,)).fetchone()
                prev = int(prev_row["value"] if prev_row else 0)
                set_meta(conn, meta_key, str(prev + add_sec))

            last_streak_row = conn.execute("SELECT value FROM meta WHERE key = 'last_streak_date'").fetchone()
            last_streak = last_streak_row["value"] if last_streak_row else ""
            if last_streak != t_key:
                streak_row = conn.execute("SELECT value FROM meta WHERE key = 'streak_days'").fetchone()
                cur_streak = int(streak_row["value"] if streak_row else 0)
                continues = streak_continues_from(last_streak, t_key, y_key)
                new_streak = (cur_streak + 1) if continues else 1
                set_meta(conn, "streak_days", str(new_streak))
                set_meta(conn, "last_streak_date", t_key)

            # 타이머가 이 과목으로 달리는 중이면 완료 시점에서 세션을 끊어 기록한다
            _finalize_active_session(conn, subject=row["subject"], end_dt=now_kst(), force_end=True)

            conn.commit()

            all_rows = conn.execute(
                "SELECT id, subject, title, done, memo FROM tasks WHERE target_date = '' OR target_date <= ? ORDER BY sort_order ASC, id ASC",
                (t_key,),
            ).fetchall()
            wh_row = conn.execute("SELECT value FROM meta WHERE key = 'discord_webhook'").fetchone()
            if wh_row and wh_row["value"]:
                wh_url = wh_row["value"]
                tasks_copy = [dict(r) for r in all_rows]
                completed_copy = next((t for t in tasks_copy if t["id"] == task_id), None)
                threading.Thread(
                    target=send_discord_webhook,
                    args=(wh_url, tasks_copy, completed_copy, photo_data),
                    daemon=True,
                ).start()

        return jsonify(read_board(conn))
    finally:
        conn.close()


def public_admin_url():
    """디스코드 메시지에 넣을 관리자 모드 주소 (Render 같은 프록시 뒤에서도 https 유지)."""
    try:
        proto = request.headers.get("X-Forwarded-Proto") or request.scheme or "http"
        host = request.headers.get("X-Forwarded-Host") or request.host or ""
        if not host:
            return ""
        return f"{proto.split(',')[0].strip()}://{host.split(',')[0].strip()}/?admin=true"
    except Exception:
        return ""


@app.post("/api/tasks/<task_id>/help")
def api_help_task(task_id):
    body = request.get_json(silent=True) or {}
    message = str(body.get("message", "")).strip()[:200]
    photo_data = str(body.get("photo_data", "")).strip()
    if len(photo_data) > 450000 or (photo_data and not photo_data.startswith("data:image/")):
        photo_data = ""
    if not message and not photo_data:
        return jsonify(ok=False, error="어느 부분이 막혔는지 적거나 문제 사진을 올려 주세요."), 400

    conn = get_db()
    try:
        init_db(conn)
        row = conn.execute("SELECT subject, title FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            return jsonify(ok=False, error="할 일을 찾지 못했어요."), 404

        qid = f"q_{int(time.time() * 1000)}"
        created_at = now_kst().strftime("%Y-%m-%d %H:%M")
        subject = row["subject"] or ""
        task_title = row["title"] or ""
        conn.execute(
            "INSERT INTO help_questions (id, task_id, task_title, subject, question_text, question_photo, answer_text, answer_photo, status, created_at, answered_at, date_kst) VALUES (?, ?, ?, ?, ?, ?, '', '', 'pending', ?, '', ?)",
            (qid, task_id, task_title, subject, message, photo_data, created_at, today_kst()),
        )
        conn.commit()

        wh_row = conn.execute("SELECT value FROM meta WHERE key = 'discord_webhook'").fetchone()
        webhook_url = wh_row["value"] if wh_row and wh_row["value"] else ""
        if discord_bot_configured() or webhook_url:
            lines = [
                "🙋 재훈이 질문이 도착했어요.",
                f"- **[{subject}] {task_title}**",
            ]
            if message:
                lines.append(f"💬 질문: {message}")
            else:
                lines.append("💬 질문: (문제 사진으로 보냈어요)")
            admin_url = public_admin_url()
            if admin_url:
                lines.append(f"👉 관리자 모드에서 바로 답하기: {admin_url}")
            threading.Thread(
                target=notify_new_question,
                args=("\n".join(lines), photo_data, qid, webhook_url),
                daemon=True,
            ).start()

        data = read_board(conn)
        data["question"] = {
            "id": qid,
            "task_id": task_id,
            "task_title": task_title,
            "subject": subject,
            "question_text": message,
            "question_photo": photo_data,
            "status": "pending",
            "created_at": created_at,
        }
        return jsonify(data)
    finally:
        conn.close()


@app.post("/api/admin/questions/<qid>/answer")
def api_admin_answer_question(qid):
    err = require_admin()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    answer_text = str(body.get("answer_text", "")).strip()[:2000]
    answer_photo = str(body.get("answer_photo", "")).strip()
    if len(answer_photo) > 450000 or (answer_photo and not answer_photo.startswith("data:image/")):
        answer_photo = ""

    conn = get_db()
    try:
        init_db(conn)
        row = conn.execute(
            "SELECT id, answer_photo FROM help_questions WHERE id = ?", (qid,)
        ).fetchone()
        if row is None:
            return jsonify(ok=False, error="질문을 찾지 못했어요."), 404

        # 사진을 새로 올리지 않았으면 원래 답변 사진은 그대로 둔다.
        if "answer_photo" not in body:
            answer_photo = row["answer_photo"] or ""
        if not answer_text and not answer_photo:
            return jsonify(ok=False, error="답변 내용을 적거나 해설 사진을 올려 주세요."), 400

        answered_at = now_kst().strftime("%Y-%m-%d %H:%M")
        conn.execute(
            "UPDATE help_questions SET answer_text = ?, answer_photo = ?, status = 'answered', answered_at = ? WHERE id = ?",
            (answer_text, answer_photo, answered_at, qid),
        )
        conn.commit()
        data = read_board(conn)
        data["answered_question"] = qid
        return jsonify(data)
    finally:
        conn.close()


@app.delete("/api/admin/questions/<qid>")
def api_admin_delete_question(qid):
    err = require_admin()
    if err:
        return err
    conn = get_db()
    try:
        init_db(conn)
        conn.execute("DELETE FROM help_questions WHERE id = ?", (qid,))
        conn.commit()
        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.post("/api/tasks/<task_id>/uncomplete")
def api_uncomplete_task(task_id):
    conn = get_db()
    try:
        init_db(conn)
        awarded_row = conn.execute("SELECT value FROM meta WHERE key = 'today_stamp_awarded'").fetchone()
        if awarded_row and awarded_row["value"] == "1":
            return jsonify(ok=False, error="형이 오늘의 도장을 이미 지급해서 완료를 취소할 수 없어요!"), 403

        row = conn.execute("SELECT done, focus_added_sec FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            return jsonify(ok=False, error="할 일을 찾지 못했어요."), 404

        if row["done"]:
            deduct = int(row["focus_added_sec"] or 0)
            conn.execute("UPDATE tasks SET done = 0, memo = '', focus_added_sec = 0, photo_data = '' WHERE id = ?", (task_id,))
            conn.execute("DELETE FROM task_history WHERE record_date = ? AND task_id = ?", (today_kst(), task_id))
            if deduct > 0:
                meta_key = f"focus_sec_{today_kst()}"
                prev_row = conn.execute("SELECT value FROM meta WHERE key = ?", (meta_key,)).fetchone()
                prev = int(prev_row["value"] if prev_row else 0)
                set_meta(conn, meta_key, str(max(0, prev - deduct)))
            conn.commit()

        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.delete("/api/tasks/<task_id>")
def api_delete_task(task_id):
    err = require_admin()
    if err:
        return err
    conn = get_db()
    try:
        init_db(conn)
        conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        conn.commit()
        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.post("/api/tasks/reset")
def api_reset_tasks():
    err = require_admin()
    if err:
        return err
    conn = get_db()
    try:
        init_db(conn)
        t_key = today_kst()
        conn.execute("UPDATE tasks SET done = 0, memo = '', focus_added_sec = 0 WHERE target_date = '' OR target_date <= ?", (t_key,))
        set_meta(conn, "today_stamp_awarded", "0")
        conn.commit()
        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.post("/api/cheer")
def api_cheer():
    err = require_admin()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    msg = str(body.get("cheer_msg", "")).strip()[:80]
    if not msg:
        return jsonify(ok=False, error="응원 한마디를 입력해 주세요."), 400
    conn = get_db()
    try:
        init_db(conn)
        set_meta(conn, "cheer_msg", msg)
        conn.commit()
        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.post("/api/reward")
def api_reward():
    err = require_admin()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    goal = str(body.get("reward_goal", "")).strip()[:60]
    if not goal:
        return jsonify(ok=False, error="보상 목표를 입력해 주세요."), 400
    conn = get_db()
    try:
        init_db(conn)
        set_meta(conn, "reward_goal", goal)
        conn.commit()
        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.post("/api/stamps/award_today")
def api_award_today():
    err = require_admin()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    sticker = str(body.get("praise_sticker", "")).strip()[:20]
    comment = str(body.get("praise_comment", "")).strip()[:160]
    conn = get_db()
    try:
        init_db(conn)
        t_key = today_kst()
        set_meta(conn, "today_stamp_awarded", "1")
        set_meta(conn, "lucky_box_available_date", t_key)
        if sticker or comment:
            set_meta(conn, "praise_sticker", sticker)
            set_meta(conn, "praise_comment", comment)
            set_meta(conn, "praise_date", t_key)
        conn.execute(
            "INSERT INTO daily_awards (award_date) VALUES (?) ON CONFLICT(award_date) DO NOTHING",
            (t_key,),
        )
        stamp_res = add_one_stamp(conn)
        conn.commit()
        data = read_board(conn)
        data.update(stamp_res)
        return jsonify(data)
    finally:
        conn.close()


@app.post("/api/praise")
def api_praise():
    err = require_admin()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    sticker = str(body.get("praise_sticker", "")).strip()[:20]
    comment = str(body.get("praise_comment", "")).strip()[:160]
    conn = get_db()
    try:
        init_db(conn)
        set_meta(conn, "praise_sticker", sticker)
        set_meta(conn, "praise_comment", comment)
        set_meta(conn, "praise_date", today_kst())
        conn.commit()
        return jsonify(read_board(conn))
    finally:
        conn.close()


LUCKY_POOL = [
    ("꽝 (다음 기회에!)", 45, "miss"),
    ("보너스 도장 +1개", 25, "stamp"),
    ("단어 재시험 패스권", 12, "coupon"),
    ("내일 단어시험 면제권", 10, "coupon"),
    ("수학 숙제 면제권", 8, "coupon"),
]


@app.post("/api/lucky/draw")
def api_lucky_draw():
    conn = get_db()
    try:
        init_db(conn)
        t_key = today_kst()
        avail_row = conn.execute("SELECT value FROM meta WHERE key = 'lucky_box_available_date'").fetchone()
        drawn_row = conn.execute("SELECT value FROM meta WHERE key = 'lucky_box_drawn_date'").fetchone()
        if not avail_row or avail_row["value"] != t_key:
            return jsonify(ok=False, error="오늘의 칭찬 도장을 받은 뒤에 뽑을 수 있어요!"), 400
        if drawn_row and drawn_row["value"] == t_key:
            return jsonify(ok=False, error="오늘의 행운 뽑기는 이미 사용했어요!"), 400

        weights = [x[1] for x in LUCKY_POOL]
        picked_title, _, picked_kind = random.choices(LUCKY_POOL, weights=weights, k=1)[0]

        set_meta(conn, "lucky_box_drawn_date", t_key)
        set_meta(conn, "lucky_box_last_result", picked_title)

        stamp_res = {}
        if picked_kind == "stamp":
            stamp_res = add_one_stamp(conn)
        elif picked_kind == "coupon":
            cid = f"cp_{int(time.time() * 1000)}"
            conn.execute(
                "INSERT INTO coupons (id, title, source, status, acquired_at, used_at) VALUES (?, ?, 'lucky', 'active', ?, '')",
                (cid, picked_title, f"{t_key} {time_hm_kst()}"),
            )

        conn.commit()

        wh_row = conn.execute("SELECT value FROM meta WHERE key = 'discord_webhook'").fetchone()
        if wh_row and wh_row["value"]:
            wh_url = wh_row["value"]
            threading.Thread(
                target=send_discord_text,
                args=(wh_url, f"🎁 재훈이가 오늘의 행운 뽑기에서 **{picked_title}**에 당첨됐어요!"),
                daemon=True,
            ).start()

        data = read_board(conn)
        data.update(stamp_res)
        data["lucky_result"] = {"title": picked_title, "kind": picked_kind}
        return jsonify(data)
    finally:
        conn.close()


@app.post("/api/coupons/<coupon_id>/use")
def api_use_coupon(coupon_id):
    conn = get_db()
    try:
        init_db(conn)
        row = conn.execute("SELECT id, title, status FROM coupons WHERE id = ?", (coupon_id,)).fetchone()
        if row is None:
            return jsonify(ok=False, error="쿠폰을 찾지 못했어요."), 404
        if row["status"] == "used":
            return jsonify(ok=False, error="이미 사용한 쿠폰이에요."), 400
        conn.execute(
            "UPDATE coupons SET status = 'used', used_at = ? WHERE id = ?",
            (f"{today_kst()} {time_hm_kst()}", coupon_id),
        )
        conn.commit()
        wh_row = conn.execute("SELECT value FROM meta WHERE key = 'discord_webhook'").fetchone()
        if wh_row and wh_row["value"]:
            wh_url = wh_row["value"]
            threading.Thread(
                target=send_discord_text,
                args=(wh_url, f"🎫 재훈이가 보유 아이템 **{row['title']}**을(를) 사용했어요!"),
                daemon=True,
            ).start()
        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.post("/api/bonus/request")
def api_bonus_request():
    conn = get_db()
    try:
        init_db(conn)
        set_meta(conn, "bonus_requested", "1")
        conn.commit()
        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.post("/api/bonus/approve")
def api_bonus_approve():
    err = require_admin()
    if err:
        return err
    conn = get_db()
    try:
        init_db(conn)
        set_meta(conn, "bonus_requested", "0")
        stamp_res = add_one_stamp(conn)
        conn.commit()
        data = read_board(conn)
        data.update(stamp_res)
        return jsonify(data)
    finally:
        conn.close()


@app.post("/api/bonus/reject")
def api_bonus_reject():
    err = require_admin()
    if err:
        return err
    conn = get_db()
    try:
        init_db(conn)
        set_meta(conn, "bonus_requested", "0")
        conn.commit()
        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.post("/api/stamps/adjust")
def api_stamps_adjust():
    err = require_admin()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    conn = get_db()
    try:
        init_db(conn)
        cnt_row = conn.execute("SELECT COUNT(*) AS c FROM stamps").fetchone()
        current_count = int(cnt_row["c"] if cnt_row else 0)
        if "count" in body:
            target_count = max(0, min(50, int(body["count"])))
        else:
            delta = int(body.get("delta", 0))
            target_count = max(0, min(50, current_count + delta))

        conn.execute("DELETE FROM stamps")
        d_str = short_date_kst()
        board_completed = None

        if target_count == 50:
            row = conn.execute("SELECT value FROM meta WHERE key = 'boards_done'").fetchone()
            boards = int(row["value"] if row else 0) + 1
            set_meta(conn, "boards_done", str(boards))
            board_completed = boards
        else:
            for i in range(1, target_count + 1):
                conn.execute("INSERT INTO stamps (slot, stamped_date) VALUES (?, ?)", (i, d_str))

        conn.commit()
        data = read_board(conn)
        data["board_completed"] = board_completed
        return jsonify(data)
    finally:
        conn.close()


@app.post("/api/focus")
def api_focus():
    body = request.get_json(silent=True) or {}
    add_sec = int(body.get("seconds", 0) or 0)
    if add_sec <= 0 or add_sec > 14400:
        return jsonify(ok=False, error="기록할 시간이 올바르지 않아요."), 400
    t_key = today_kst()
    meta_key = f"focus_sec_{t_key}"
    conn = get_db()
    try:
        init_db(conn)
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (meta_key,)).fetchone()
        prev = int(row["value"] if row else 0)
        set_meta(conn, meta_key, str(prev + add_sec))
        conn.commit()
        return jsonify(read_board(conn))
    finally:
        conn.close()


SUBJECT_SECONDS_LIMIT = 12 * 60 * 60  # 하루 한 과목 기록 상한 (초)


def add_subject_seconds(conn, date_key, subject, seconds):
    """과목별 오늘 누적 시간을 더합니다. 행이 없으면 만들고, 있으면 더합니다."""
    updated_at = now_kst().strftime("%Y-%m-%d %H:%M:%S")
    cur = conn.execute(
        "UPDATE subject_study_times SET seconds = seconds + ?, updated_at = ? WHERE study_date = ? AND subject = ?",
        (seconds, updated_at, date_key, subject),
    )
    if not cur.rowcount:
        conn.execute(
            "INSERT INTO subject_study_times (study_date, subject, seconds, updated_at) VALUES (?, ?, ?, ?)",
            (date_key, subject, seconds, updated_at),
        )


@app.post("/api/timer/subject_save")
def api_timer_subject_save():
    """과목 타이머가 잰 시간을 과목별로 더합니다.

    다른 과목으로 넘어가거나·잠시 멈추거나·주기적으로 부를 때 이번에 잰 초만 보냅니다.
    자정을 넘겨 도착한 기록만 '어제'로 남기고, 그 밖의 날짜는 오늘로 본다.
    """
    body = request.get_json(silent=True) or {}
    subject = str(body.get("subject", "")).strip()[:20]
    if not subject:
        return jsonify(ok=False, error="과목을 먼저 골라 주세요."), 400
    try:
        seconds = int(body.get("seconds", 0) or 0)
    except Exception:
        return jsonify(ok=False, error="기록할 시간이 올바르지 않아요."), 400
    if seconds < 0 or seconds > SUBJECT_SECONDS_LIMIT:
        return jsonify(ok=False, error="기록할 시간이 올바르지 않아요."), 400

    t_key = today_kst()
    date_key = str(body.get("date", "")).strip()[:10]
    if date_key != yesterday_kst():
        date_key = t_key

    conn = get_db()
    try:
        init_db(conn)
        if seconds > 0:
            add_subject_seconds(conn, date_key, subject, seconds)
            # 달리는 중인 세션의 종료 시각도 같이 늘린다(20초마다 오는 저장 · 정지 직전 저장)
            _touch_active_session(conn, subject=subject, end_dt=now_kst())
            conn.commit()
        data = read_board(conn)
        data["saved_subject"] = subject
        data["saved_seconds"] = seconds
        return jsonify(data)
    finally:
        conn.close()


@app.post("/api/timer/subject_reset")
def api_timer_subject_reset():
    """오늘 그 과목의 누적 시간을 0으로 되돌립니다(재훈이가 초기화를 두 번 눌렀을 때)."""
    body = request.get_json(silent=True) or {}
    subject = str(body.get("subject", "")).strip()[:20]
    if not subject:
        return jsonify(ok=False, error="과목을 먼저 골라 주세요."), 400
    conn = get_db()
    try:
        init_db(conn)
        t_key = today_kst()
        active_row = _get_active_session(conn)
        conn.execute(
            "DELETE FROM subject_study_times WHERE study_date = ? AND subject = ?",
            (t_key, subject),
        )
        # 오늘 이 과목의 세션 기록도 함께 지워 통계의 시간과 누적 시간이 어긋나지 않게 한다
        conn.execute(
            "DELETE FROM study_sessions WHERE study_date = ? AND subject = ?",
            (t_key, subject),
        )
        if active_row is not None and (active_row["subject"] or "").strip() == subject:
            conn.execute("DELETE FROM meta WHERE key = ?", (STUDY_SESSION_META_KEY,))
        conn.commit()
        data = read_board(conn)
        data["reset_subject"] = subject
        return jsonify(data)
    finally:
        conn.close()


@app.post("/api/shop/items")
def api_shop_add_item():
    err = require_admin()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    title = str(body.get("title", "")).strip()[:40]
    cost = max(1, min(50, int(body.get("cost", 5) or 5)))
    if not title:
        return jsonify(ok=False, error="보상 이름을 입력해 주세요."), 400
    item_id = f"s_{int(time.time() * 1000)}"
    conn = get_db()
    try:
        init_db(conn)
        max_row = conn.execute("SELECT COALESCE(MAX(sort_order), 0) AS m FROM shop_items").fetchone()
        max_order = int(max_row["m"] if max_row else 0)
        conn.execute(
            "INSERT INTO shop_items (id, title, cost, sort_order) VALUES (?, ?, ?, ?)",
            (item_id, title, cost, max_order + 1),
        )
        conn.commit()
        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.put("/api/shop/items/<item_id>")
def api_shop_edit_item(item_id):
    err = require_admin()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    title = str(body.get("title", "")).strip()[:40]
    cost = max(1, min(50, int(body.get("cost", 5) or 5)))
    if not title:
        return jsonify(ok=False, error="보상 이름을 입력해 주세요."), 400
    conn = get_db()
    try:
        init_db(conn)
        conn.execute("UPDATE shop_items SET title = ?, cost = ? WHERE id = ?", (title, cost, item_id))
        conn.commit()
        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.delete("/api/shop/items/<item_id>")
def api_shop_delete_item(item_id):
    err = require_admin()
    if err:
        return err
    conn = get_db()
    try:
        init_db(conn)
        conn.execute("DELETE FROM shop_items WHERE id = ?", (item_id,))
        conn.commit()
        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.post("/api/shop/redeem/<item_id>")
def api_shop_redeem(item_id):
    conn = get_db()
    try:
        init_db(conn)
        item = conn.execute("SELECT id, title, cost FROM shop_items WHERE id = ?", (item_id,)).fetchone()
        if item is None:
            return jsonify(ok=False, error="보상 아이템을 찾지 못했어요."), 404
        cnt_row = conn.execute("SELECT COUNT(*) AS c FROM stamps").fetchone()
        have = int(cnt_row["c"] if cnt_row else 0)
        cost = int(item["cost"])
        if have < cost:
            return jsonify(ok=False, error=f"도장이 부족해요! ({have}/{cost}개)"), 400
        req_id = f"r_{int(time.time() * 1000)}"
        conn.execute(
            "INSERT INTO shop_redemptions (id, item_id, item_title, cost, status, requested_at, resolved_at) VALUES (?, ?, ?, ?, 'pending', ?, '')",
            (req_id, item["id"], item["title"], cost, now_kst().strftime("%Y-%m-%d %H:%M")),
        )
        conn.commit()

        wh_row = conn.execute("SELECT value FROM meta WHERE key = 'discord_webhook'").fetchone()
        if wh_row and wh_row["value"]:
            msg = f"🎁 재훈이가 [{item['title']}] 교환을 신청했습니다! (도장 {cost}개 차감 요청)"
            threading.Thread(
                target=send_discord_text,
                args=(wh_row["value"], msg),
                daemon=True,
            ).start()

        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.post("/api/shop/redemptions/<req_id>/approve")
def api_shop_approve(req_id):
    err = require_admin()
    if err:
        return err
    conn = get_db()
    try:
        init_db(conn)
        req_row = conn.execute(
            "SELECT id, item_title, cost, status FROM shop_redemptions WHERE id = ?",
            (req_id,),
        ).fetchone()
        if req_row is None:
            return jsonify(ok=False, error="교환 신청을 찾지 못했어요."), 404
        if req_row["status"] != "pending":
            return jsonify(read_board(conn))

        cost = int(req_row["cost"])
        slots = [r["slot"] for r in conn.execute("SELECT slot FROM stamps ORDER BY slot DESC").fetchall()]
        if len(slots) < cost:
            return jsonify(ok=False, error=f"현재 보유 도장({len(slots)}개)이 {cost}개보다 부족해요."), 400

        to_remove = slots[:cost]
        for s in to_remove:
            conn.execute("DELETE FROM stamps WHERE slot = ?", (s,))
        conn.execute(
            "UPDATE shop_redemptions SET status = 'approved', resolved_at = ? WHERE id = ?",
            (now_kst().strftime("%Y-%m-%d %H:%M"), req_id),
        )
        conn.commit()
        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.post("/api/shop/redemptions/<req_id>/reject")
def api_shop_reject(req_id):
    err = require_admin()
    if err:
        return err
    conn = get_db()
    try:
        init_db(conn)
        conn.execute(
            "UPDATE shop_redemptions SET status = 'rejected', resolved_at = ? WHERE id = ? AND status = 'pending'",
            (now_kst().strftime("%Y-%m-%d %H:%M"), req_id),
        )
        conn.commit()
        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.post("/api/routine/save")
def api_routine_save():
    err = require_admin()
    if err:
        return err
    conn = get_db()
    try:
        init_db(conn)
        t_key = today_kst()
        rows = conn.execute(
            "SELECT id, subject, title, minutes, question, sort_order FROM tasks WHERE target_date = '' OR target_date <= ? ORDER BY sort_order ASC, id ASC",
            (t_key,),
        ).fetchall()
        conn.execute("DELETE FROM routine_tasks")
        for idx, r in enumerate(rows, start=1):
            conn.execute(
                "INSERT INTO routine_tasks (id, subject, title, minutes, question, sort_order) VALUES (?, ?, ?, ?, ?, ?)",
                (f"rt_{idx}", r["subject"], r["title"], int(r["minutes"] or 20), r["question"] or "", idx),
            )
        conn.commit()
        data = read_board(conn)
        data["saved_routine_count"] = len(rows)
        return jsonify(data)
    finally:
        conn.close()


@app.post("/api/routine/load")
def api_routine_load():
    err = require_admin()
    if err:
        return err
    conn = get_db()
    try:
        init_db(conn)
        rows = conn.execute(
            "SELECT subject, title, minutes, question, sort_order FROM routine_tasks ORDER BY sort_order ASC, id ASC"
        ).fetchall()
        if not rows:
            return jsonify(ok=False, error="저장된 기본 루틴이 아직 없어요!"), 400
        t_key = today_kst()
        conn.execute("DELETE FROM tasks WHERE target_date = '' OR target_date <= ?", (t_key,))
        base_ts = int(time.time() * 1000)
        for idx, r in enumerate(rows, start=1):
            conn.execute(
                "INSERT INTO tasks (id, subject, title, minutes, done, memo, question, focus_added_sec, sort_order, target_date) VALUES (?, ?, ?, ?, 0, '', ?, 0, ?, ?)",
                (f"{base_ts}_{idx}", r["subject"], r["title"], int(r["minutes"] or 20), r["question"] or "", idx, t_key),
            )
        set_meta(conn, "today_stamp_awarded", "0")
        conn.commit()
        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.get("/api/admin/history")
def api_admin_history():
    err = require_admin()
    if err:
        return err
    conn = get_db()
    try:
        init_db(conn)
        rows = conn.execute(
            "SELECT record_date, task_id, subject, title, minutes, memo, question, completed_at, photo_data FROM task_history ORDER BY record_date DESC, completed_at DESC LIMIT 200"
        ).fetchall()
        grouped = {}
        for r in rows:
            d = r["record_date"]
            grouped.setdefault(d, []).append({
                "task_id": r["task_id"],
                "subject": r["subject"],
                "title": r["title"],
                "minutes": r["minutes"],
                "memo": r["memo"],
                "question": r["question"],
                "completed_at": r["completed_at"],
                "photo_data": r["photo_data"] or "",
            })
        days = [{"date": d, "items": items} for d, items in sorted(grouped.items(), reverse=True)]
        return jsonify(ok=True, days=days)
    finally:
        conn.close()


@app.get("/api/admin/backup")
def api_admin_backup():
    err = require_admin()
    if err:
        return err
    conn = get_db()
    try:
        init_db(conn)
        backup = {
            "version": 3,
            "exported_at": now_kst().strftime("%Y-%m-%d %H:%M:%S"),
            "tasks": [dict(r) for r in conn.execute("SELECT * FROM tasks ORDER BY sort_order ASC, id ASC").fetchall()],
            "stamps": [dict(r) for r in conn.execute("SELECT * FROM stamps ORDER BY slot ASC").fetchall()],
            "meta": [dict(r) for r in conn.execute("SELECT * FROM meta ORDER BY key ASC").fetchall()],
            "daily_awards": [dict(r) for r in conn.execute("SELECT * FROM daily_awards ORDER BY award_date ASC").fetchall()],
            "shop_items": [dict(r) for r in conn.execute("SELECT * FROM shop_items ORDER BY sort_order ASC, id ASC").fetchall()],
            "shop_redemptions": [dict(r) for r in conn.execute("SELECT * FROM shop_redemptions ORDER BY requested_at DESC, id DESC").fetchall()],
            "routine_tasks": [dict(r) for r in conn.execute("SELECT * FROM routine_tasks ORDER BY sort_order ASC, id ASC").fetchall()],
            "task_history": [dict(r) for r in conn.execute("SELECT * FROM task_history ORDER BY record_date DESC, completed_at DESC").fetchall()],
            "subject_study_times": [dict(r) for r in conn.execute("SELECT * FROM subject_study_times ORDER BY study_date DESC, subject ASC").fetchall()],
            "study_sessions": [dict(r) for r in conn.execute("SELECT * FROM study_sessions ORDER BY study_date ASC, started_at ASC").fetchall()],
            "coupons": [dict(r) for r in conn.execute("SELECT * FROM coupons ORDER BY acquired_at DESC, id DESC").fetchall()],
            "help_questions": [dict(r) for r in conn.execute("SELECT * FROM help_questions ORDER BY created_at DESC, id DESC").fetchall()],
        }
        return jsonify(ok=True, backup=backup)
    finally:
        conn.close()


@app.post("/api/admin/restore")
def api_admin_restore():
    global _last_checked_date
    err = require_admin()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    backup = body.get("backup") if isinstance(body.get("backup"), dict) else body
    if not isinstance(backup, dict) or "tasks" not in backup or "meta" not in backup:
        return jsonify(ok=False, error="올바른 백업 JSON 파일이 아니에요."), 400

    conn = get_db()
    try:
        init_db(conn)
        for tbl in ("tasks", "stamps", "meta", "daily_awards", "shop_items", "shop_redemptions", "routine_tasks", "task_history", "coupons", "help_questions", "subject_study_times", "study_sessions"):
            conn.execute(f"DELETE FROM {tbl}")

        for r in backup.get("tasks", []):
            conn.execute(
                "INSERT INTO tasks (id, subject, title, minutes, done, memo, question, focus_added_sec, sort_order, target_date, photo_data, completion_mode, vocab_list) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(r.get("id", "")),
                    str(r.get("subject", "기타")),
                    str(r.get("title", "")),
                    int(r.get("minutes", 20) or 20),
                    int(r.get("done", 0) or 0),
                    str(r.get("memo", "")),
                    str(r.get("question", "")),
                    int(r.get("focus_added_sec", 0) or 0),
                    int(r.get("sort_order", 0) or 0),
                    str(r.get("target_date", "")),
                    str(r.get("photo_data", "")),
                    str(r.get("completion_mode", "question")),
                    str(r.get("vocab_list", "")),
                ),
            )
        for r in backup.get("stamps", []):
            conn.execute(
                "INSERT INTO stamps (slot, stamped_date) VALUES (?, ?)",
                (int(r["slot"]), str(r.get("stamped_date", ""))),
            )
        for r in backup.get("meta", []):
            set_meta(conn, str(r["key"]), str(r.get("value", "")))
        for r in backup.get("daily_awards", []):
            conn.execute("INSERT INTO daily_awards (award_date) VALUES (?)", (str(r["award_date"]),))
        for r in backup.get("shop_items", []):
            conn.execute(
                "INSERT INTO shop_items (id, title, cost, sort_order) VALUES (?, ?, ?, ?)",
                (str(r["id"]), str(r["title"]), int(r.get("cost", 5) or 5), int(r.get("sort_order", 0) or 0)),
            )
        for r in backup.get("shop_redemptions", []):
            conn.execute(
                "INSERT INTO shop_redemptions (id, item_id, item_title, cost, status, requested_at, resolved_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    str(r["id"]),
                    str(r.get("item_id", "")),
                    str(r.get("item_title", "")),
                    int(r.get("cost", 5) or 5),
                    str(r.get("status", "pending")),
                    str(r.get("requested_at", "")),
                    str(r.get("resolved_at", "")),
                ),
            )
        for r in backup.get("routine_tasks", []):
            conn.execute(
                "INSERT INTO routine_tasks (id, subject, title, minutes, question, sort_order) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    str(r["id"]),
                    str(r.get("subject", "기타")),
                    str(r.get("title", "")),
                    int(r.get("minutes", 20) or 20),
                    str(r.get("question", "")),
                    int(r.get("sort_order", 0) or 0),
                ),
            )
        for r in backup.get("task_history", []):
            conn.execute(
                "INSERT INTO task_history (record_date, task_id, subject, title, minutes, memo, question, completed_at, photo_data) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(r["record_date"]),
                    str(r["task_id"]),
                    str(r.get("subject", "기타")),
                    str(r.get("title", "")),
                    int(r.get("minutes", 20) or 20),
                    str(r.get("memo", "")),
                    str(r.get("question", "")),
                    str(r.get("completed_at", "")),
                    str(r.get("photo_data", "")),
                ),
            )

        for r in backup.get("coupons", []):
            conn.execute(
                "INSERT INTO coupons (id, title, source, status, acquired_at, used_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    str(r["id"]),
                    str(r.get("title", "")),
                    str(r.get("source", "lucky")),
                    str(r.get("status", "active")),
                    str(r.get("acquired_at", "")),
                    str(r.get("used_at", "")),
                ),
            )

        for r in backup.get("help_questions", []):
            conn.execute(
                "INSERT INTO help_questions (id, task_id, task_title, subject, question_text, question_photo, answer_text, answer_photo, status, created_at, answered_at, date_kst) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(r["id"]),
                    str(r.get("task_id", "")),
                    str(r.get("task_title", "")),
                    str(r.get("subject", "")),
                    str(r.get("question_text", "")),
                    str(r.get("question_photo", "")),
                    str(r.get("answer_text", "")),
                    str(r.get("answer_photo", "")),
                    str(r.get("status", "pending")),
                    str(r.get("created_at", "")),
                    str(r.get("answered_at", "")),
                    str(r.get("date_kst", "")),
                ),
            )

        for r in backup.get("subject_study_times", []):
            conn.execute(
                "INSERT INTO subject_study_times (study_date, subject, seconds, updated_at) VALUES (?, ?, ?, ?)",
                (
                    str(r.get("study_date", "")),
                    str(r.get("subject", "")),
                    int(r.get("seconds", 0) or 0),
                    str(r.get("updated_at", "")),
                ),
            )

        for r in backup.get("study_sessions", []):
            conn.execute(
                "INSERT INTO study_sessions (id, study_date, subject, started_at, ended_at, seconds, task_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    str(r.get("id", "")),
                    str(r.get("study_date", "")),
                    str(r.get("subject", "")),
                    str(r.get("started_at", "")),
                    str(r.get("ended_at", "")),
                    int(r.get("seconds", 0) or 0),
                    str(r.get("task_id", "")),
                ),
            )

        _last_checked_date = None
        conn.commit()
        return jsonify(read_board(conn))
    except Exception as e:
        conn.rollback()
        return jsonify(ok=False, error=f"복원 실패: {e}"), 400
    finally:
        conn.close()


STUDY_START_COOLDOWN_SEC = 300  # 같은 과목을 다시 시작한 알림은 5분에 한 번만 보낸다
STUDY_START_GLOBAL_GAP_SEC = 20  # 과목을 빠르게 바꿔 눌러도 알림이 쏟아지지 않게 최소 간격
STUDY_START_NOTIFY_KEY = "study_start_notify"


def _load_json_dict(raw):
    try:
        value = json.loads(raw or "{}")
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def notify_study_start(subject, webhook_url=""):
    """재훈이가 과목 타이머를 시작하면 디스코드 채널에 알린다. 봇 토큰 우선, 없으면 저장된 웹훅."""
    content = f"📚 재훈이가 [{subject}] 공부를 시작했어요!"
    try:
        if discord_bot_configured():
            ok, err = send_discord_bot_message(content)
            if ok:
                return True
            app.logger.warning("study start bot message failed: %s", err)
        if webhook_url:
            ok, err = send_discord_text(webhook_url, content)
            if ok:
                return True
            app.logger.warning("study start webhook failed: %s", err)
    except Exception as exc:  # 알림 실패가 앱 동작에 영향을 주면 안 된다
        app.logger.warning("study start notify failed: %s", exc)
    return False


@app.post("/api/timer/sync")
def api_timer_sync():
    body = request.get_json(silent=True) or {}
    payload = {
        "running": bool(body.get("running", False)),
        "end_at_ms": int(body.get("end_at_ms", 0) or 0),
        "start_at_ms": int(body.get("start_at_ms", 0) or 0),
        "remaining_sec": max(0, int(body.get("remaining_sec", 0) or 0)),
        "total_sec": max(0, int(body.get("total_sec", 0) or 0)),
        "label": str(body.get("label", "자유 집중 모드")).strip()[:40],
        "is_break": bool(body.get("is_break", False)),
        "is_stopwatch": bool(body.get("is_stopwatch", False)),
        "subject": str(body.get("subject", "")).strip()[:20],
        "subject_sec": max(0, int(body.get("subject_sec", 0) or 0)),
        "run_sec": max(0, int(body.get("run_sec", 0) or 0)),
        "updated_at": int(time.time() * 1000),
    }
    now_ts = time.time()
    conn = get_db()
    try:
        init_db(conn)
        prev_rows = conn.execute(
            "SELECT key, value FROM meta WHERE key IN ('live_timer', 'discord_webhook', ?)",
            (STUDY_START_NOTIFY_KEY,),
        ).fetchall()
        prev_meta = {r["key"]: r["value"] for r in prev_rows}
        prev_timer = _load_json_dict(prev_meta.get("live_timer"))
        notify_state = _load_json_dict(prev_meta.get(STUDY_START_NOTIFY_KEY))
        webhook_url = prev_meta.get("discord_webhook", "") or ""
        cooldowns = notify_state.get("subjects") if isinstance(notify_state.get("subjects"), dict) else {}

        subject = payload["subject"]
        prev_running = bool(prev_timer.get("running"))
        prev_subject = str(prev_timer.get("subject", "") or "")
        # 달리던 중 20초마다 오는 동기화가 아니라, '멈춤→시작' 또는 '다른 과목 시작'일 때만 알린다.
        # 관리자 화면에서 직접 누른 시작은 notify=false로 와서 알림을 보내지 않는다.
        is_start = (
            payload["running"]
            and not payload["is_break"]
            and bool(subject)
            and bool(body.get("notify", True))
            and (not prev_running or prev_subject != subject)
        )
        should_notify = False
        if is_start:
            last_same = float(cooldowns.get(subject, 0) or 0)
            last_any = float(notify_state.get("last_any", 0) or 0)
            if now_ts - last_same >= STUDY_START_COOLDOWN_SEC and now_ts - last_any >= STUDY_START_GLOBAL_GAP_SEC:
                should_notify = True

        set_meta(conn, "live_timer", json.dumps(payload, ensure_ascii=False))

        # 타이머 시작/정지/과목 전환/초기화에 맞춰 study_sessions(날짜·과목·시작·종료·시간)를 기록한다
        now_dt = now_kst()
        is_studying = payload["running"] and not payload["is_break"] and bool(subject)
        if is_studying:
            start_dt = _ms_to_kst_dt(body.get("session_started_at_ms"))
            if start_dt is not None and (
                start_dt > now_dt + timedelta(seconds=10) or now_dt - start_dt > timedelta(minutes=2)
            ):
                # 시계가 어긋났거나 오래된 시작 시각은 새 세션 시작으로 쓰지 않는다
                start_dt = None
            active = _get_active_session(conn)
            same_session = False
            if active is not None and (active["subject"] or "").strip() == subject:
                active_start = _parse_kst_iso(active["started_at"])
                if start_dt is None:
                    same_session = True
                elif active_start is not None and abs((active_start - start_dt).total_seconds()) <= 2:
                    same_session = True
            if same_session:
                _touch_active_session(conn, subject=subject, end_dt=now_dt)
            else:
                if active is not None:
                    fresh_stop = bool(prev_running) and prev_subject == (active["subject"] or "").strip() \
                        and str(active["study_date"] or "") == now_dt.strftime("%Y-%m-%d")
                    _finalize_active_session(conn, end_dt=now_dt, force_end=fresh_stop)
                started = start_dt or now_dt
                if started > now_dt:
                    started = now_dt
                _create_study_session(conn, subject, started, now_dt)
        else:
            active = _get_active_session(conn)
            if prev_running or active is not None:
                fresh_stop = bool(prev_running) and active is not None \
                    and str(active["study_date"] or "") == now_dt.strftime("%Y-%m-%d")
                _finalize_active_session(conn, end_dt=now_dt, force_end=fresh_stop)

        if should_notify:
            cooldowns[subject] = now_ts
            set_meta(
                conn,
                STUDY_START_NOTIFY_KEY,
                json.dumps({"subjects": cooldowns, "last_any": now_ts}, ensure_ascii=False),
            )
        conn.commit()

        notified = False
        if should_notify:
            notified = notify_study_start(subject, webhook_url)
            # 알림이 실패해도 타이머 동기화는 성공으로 돌려준다(쿨다운은 그대로 두어 재시도 폭주를 막는다).
        return jsonify(ok=True, notified=notified)
    finally:
        conn.close()


@app.post("/api/discord/interactions")
def api_discord_interactions():
    """디스코드 봇 인터랙션 엔드포인트.

    PING(1) → pong, 답장 버튼(3) → 답변 모달, 모달 제출(5) → help_questions 저장 후 공개 답장.
    서명이 맞지 않으면 401을 돌려준다(디스코드가 엔드포인트를 검증할 때도 이 경로를 쓴다).
    """
    signature = request.headers.get("X-Signature-Ed25519", "")
    timestamp = request.headers.get("X-Signature-Timestamp", "")
    raw_body = request.get_data(cache=False) or b""
    if not verify_discord_signature(signature, timestamp, raw_body):
        return jsonify({"error": "invalid request signature"}), 401

    try:
        payload = json.loads(raw_body.decode("utf-8") or "{}")
    except Exception:
        return jsonify({"error": "invalid payload"}), 400
    if not isinstance(payload, dict):
        return jsonify({"error": "invalid payload"}), 400

    try:
        interaction_type = int(payload.get("type", 0) or 0)
    except Exception:
        interaction_type = 0

    if interaction_type == 1:  # PING
        return jsonify({"type": 1})

    data = payload.get("data") or {}
    if not isinstance(data, dict):
        data = {}
    custom_id = str(data.get("custom_id", ""))

    if interaction_type == 3:  # MESSAGE_COMPONENT (버튼 클릭)
        if custom_id.startswith("reply_q:"):
            qid = custom_id.split(":", 1)[1].strip()
            if qid:
                return jsonify(build_reply_modal(qid))
        return jsonify(ephemeral_message("이 버튼은 지금 사용할 수 없어요."))

    if interaction_type == 5:  # MODAL_SUBMIT (답변 입력 완료)
        if custom_id.startswith("modal_q:"):
            qid = custom_id.split(":", 1)[1].strip()
            components = data.get("components") or []
            answer_text = extract_modal_text(components, "answer_text").strip()[:2000]
            attachment_ids = extract_modal_attachment_ids(components, "answer_photo")
            if not qid:
                return jsonify(ephemeral_message("질문 번호를 찾지 못했어요."))
            if not answer_text and not attachment_ids:
                return jsonify(ephemeral_message("답변 내용을 적거나 풀이 사진을 올려 주세요."))

            answer_photo = ""
            photo_failed = False
            if attachment_ids:
                resolved = data.get("resolved")
                if not isinstance(resolved, dict):
                    resolved = payload.get("resolved")
                attachments = resolved.get("attachments") if isinstance(resolved, dict) else None
                attachment = attachments.get(attachment_ids[0]) if isinstance(attachments, dict) else None
                answer_photo = download_discord_attachment(attachment)
                photo_failed = not answer_photo
                if photo_failed and not answer_text:
                    return jsonify(ephemeral_message("풀이 사진을 불러오지 못했어요. 잠시 뒤 다시 올려 주세요."))

            if save_discord_answer(qid, answer_text, answer_photo) is None:
                return jsonify(ephemeral_message("질문을 찾지 못했어요. 보드에서 질문을 다시 확인해 주세요."))
            if answer_text:
                quoted = answer_text.replace("\r\n", "\n").replace("\n", "\n> ")
                content = f"✅ **형 답변 등록 완료!**\n> {quoted}"
            else:
                content = "✅ **형 답변 등록 완료!** (풀이 사진으로 답했어요)"
            if answer_photo:
                content += "\n🖼️ 풀이 사진도 함께 저장했어요."
            elif photo_failed:
                content += "\n⚠️ 풀이 사진은 저장하지 못했어요."
            return jsonify({"type": 4, "data": {"content": content[:1900]}})
        return jsonify(ephemeral_message("이 답변은 저장할 수 없어요."))

    return jsonify({"error": f"unsupported interaction type: {interaction_type}"}), 400


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)

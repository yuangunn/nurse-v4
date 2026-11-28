import sqlite3
import json
import os
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Dict, Any


class ProfileClosed(RuntimeError):
    """프로필을 닫은 뒤 온 DB 접근 — 닫힌 병동 경로에 빈 스텁 .db 를 만들지 않게 거부한다."""


# 지금 DB — api 가 프로필을 열면 open_db(경로), 닫으면 close_db(). 프로필을 연 적 없으면 기본 DB.
_profile_db: Optional[str] = None
_closed = False
_busy = 0                      # 지금 DB 의 with get_conn() 블록 수 — 닫기가 쓰는 중에 찍지 않게
_cv = threading.Condition()


def get_db_path() -> str:
    """DB 파일 경로 반환 (EXE 번들 또는 개발 환경 모두 대응)"""
    if _profile_db:
        return _profile_db
    app_data = os.environ.get("APPDATA", "")
    if app_data:
        db_dir = Path(app_data) / "NurseScheduler"
    elif getattr(sys, "frozen", False) and sys.platform == "darwin":
        # 맥 앱엔 APPDATA 가 없다 — 앱 안(.app/…/_internal/data)에 두면 새 판으로 바꿀 때 지워진다
        db_dir = Path.home() / "Library" / "Application Support" / "NurseScheduler"
    else:
        db_dir = Path(__file__).parent.parent / "data"
    db_dir.mkdir(parents=True, exist_ok=True)
    return str(db_dir / "nurse_scheduler.db")


def open_db(path: Optional[str]) -> None:
    """지금 DB 를 프로필 DB 로 바꾼다 (닫힌 표지를 걷는다). None 이면 기본 DB — 서버가 켜질 때."""
    global _profile_db, _closed
    with _cv:
        _profile_db, _closed = path, False


def close_db(timeout: float = 1.5) -> None:
    """프로필을 닫기(암호화) 전 — 새 DB 접근을 막고 쓰는 중인 연결이 끝나길 잠깐 기다린다.
    안 막으면 늦게 온 요청(생성 끝의 이력 쓰기·새로고침·틀린 비밀번호로 전환한 뒤의 편집)이 지운 평문 자리에
    빈 스텁 .db 를 만들었고, 다음 열기가 그것을 진짜로 써서 예시 명부를 시드한 뒤 진짜 .db.enc 를 덮었다."""
    global _closed
    with _cv:
        _closed = True
        # ponytail: 시간을 넘기면 그냥 찍는다 — Electron 이 닫기를 2초만 기다린다. 1.5초 넘게 쥐는 쓰기는 없다
        _cv.wait_for(lambda: _busy == 0, timeout)


def _release():
    global _busy
    with _cv:
        _busy -= 1
        _cv.notify_all()


class _Conn(sqlite3.Connection):
    """지금 DB 연결 — with 블록이 끝나면 커밋하고 닫은 뒤 '쓰는 중'에서 뺀다."""
    def __exit__(self, *exc):
        try:
            return super().__exit__(*exc)
        finally:
            self.close()
            _release()


def get_conn(path: Optional[str] = None) -> sqlite3.Connection:
    """지금 DB 연결 — with 로만 쓴다 (블록 동안 '쓰는 중'으로 센다). 프로필을 닫은 뒤엔 ProfileClosed.
    path 는 init_db 가 새 프로필·게스트 DB 를 만들 때만 (없으면 만든다)."""
    global _busy
    if path:
        conn = sqlite3.connect(path)
    else:
        with _cv:
            if _closed:
                raise ProfileClosed("열린 프로필이 없습니다 — 프로필을 다시 열어 주세요.")
            _busy += 1
        try:
            conn = sqlite3.connect(get_db_path(), factory=_Conn)
        except BaseException:
            _release()
            raise
    conn.row_factory = sqlite3.Row
    return conn


def init_db(path: Optional[str] = None, seed_nurses: bool = True):
    """테이블 초기화 — path 를 주면 그 파일 (새 프로필·게스트 DB).
    seed_nurses=False 면 예시 간호사를 넣지 않는다 — 예시는 예시 병동(게스트)에만 둔다 (결정 1-128)."""
    with get_conn(path) as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS nurses (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                grp TEXT DEFAULT '',
                gender TEXT DEFAULT 'female',
                capable_shifts TEXT DEFAULT '[]',
                is_night_shift INTEGER DEFAULT 0,
                seniority INTEGER DEFAULT 0,
                wishes TEXT DEFAULT '{}'
            );

            CREATE TABLE IF NOT EXISTS rules (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS requirements (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                data TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT,
                year INTEGER NOT NULL,
                month INTEGER NOT NULL,
                data TEXT NOT NULL,
                created_at TEXT DEFAULT (datetime('now','localtime'))
            );

            CREATE TABLE IF NOT EXISTS prev_schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT,
                year INTEGER NOT NULL,
                month INTEGER NOT NULL,
                data TEXT NOT NULL,
                created_at TEXT DEFAULT (datetime('now','localtime'))
            );

            CREATE TABLE IF NOT EXISTS shifts (
                code        TEXT PRIMARY KEY,
                name        TEXT NOT NULL,
                period      TEXT NOT NULL,
                is_charge   INTEGER DEFAULT 0,
                hours       TEXT DEFAULT '',
                color_bg    TEXT DEFAULT '#f3f4f6',
                color_text  TEXT DEFAULT '#374151',
                sort_order  INTEGER DEFAULT 0,
                auto_assign INTEGER DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS scoring_rules (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                name       TEXT NOT NULL,
                rule_type  TEXT NOT NULL,
                params     TEXT NOT NULL DEFAULT '{}',
                score      INTEGER NOT NULL DEFAULT 0,
                enabled    INTEGER DEFAULT 1,
                sort_order INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS scoring_presets (
                name TEXT PRIMARY KEY,
                rules TEXT NOT NULL DEFAULT '[]',
                saved_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS generation_runs (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                year            INTEGER,
                month           INTEGER,
                solver          TEXT,
                success         INTEGER,
                stopped         INTEGER,
                relaxed         INTEGER,
                duration_s      REAL,
                final_gap       REAL,
                num_vars        INTEGER,
                num_constraints INTEGER,
                nurse_count     INTEGER,
                pre_filled      INTEGER,
                time_limit      INTEGER,
                mip_gap         REAL,
                created_at      TEXT DEFAULT (datetime('now','localtime'))
            );
        """)
        # 기존 DB 호환: juhu 컬럼 마이그레이션
        try:
            conn.execute("ALTER TABLE nurses ADD COLUMN juhu_day INTEGER DEFAULT NULL")
        except Exception:
            pass
        try:
            conn.execute("ALTER TABLE nurses ADD COLUMN juhu_auto_rotate INTEGER DEFAULT 1")
        except Exception:
            pass
        # 기존 DB 호환: night_months 컬럼 마이그레이션
        try:
            conn.execute("ALTER TABLE nurses ADD COLUMN night_months TEXT DEFAULT '{}'")
        except Exception:
            pass
        # 기존 DB 호환: trainee 컬럼 마이그레이션
        for col, default in [("is_trainee", "0"), ("training_end_date", "NULL"), ("preceptor_id", "NULL")]:
            try:
                conn.execute(f"ALTER TABLE nurses ADD COLUMN {col} TEXT DEFAULT {default}")
            except Exception:
                pass
        # 기존 DB 호환: 전입/전출일 컬럼 마이그레이션
        for col in ("start_date", "end_date"):
            try:
                conn.execute(f"ALTER TABLE nurses ADD COLUMN {col} TEXT DEFAULT NULL")
            except Exception:
                pass
        # 기존 DB 호환: 임산부(모성보호) 컬럼 마이그레이션
        try:
            conn.execute("ALTER TABLE nurses ADD COLUMN is_pregnant INTEGER DEFAULT 0")
        except Exception:
            pass
        try:
            conn.execute("ALTER TABLE nurses ADD COLUMN pregnancy TEXT DEFAULT '{}'")
        except Exception:
            pass
        # 기존 DB 호환: 근무 성향(시간대별 상한·선호·기피) 컬럼 마이그레이션
        try:
            conn.execute("ALTER TABLE nurses ADD COLUMN shift_prefs TEXT DEFAULT '{}'")
        except Exception:
            pass
        # 기존 DB 호환: shifts.auto_assign 컬럼 마이그레이션
        try:
            conn.execute("ALTER TABLE shifts ADD COLUMN auto_assign INTEGER DEFAULT 1")
        except Exception:
            pass
        # 사전입력 전용 근무 코드의 auto_assign=0 보장 (기존 시드 데이터 포함)
        pre_input_only = ("D1", "중", "주", "특", "공", "법", "병", "경가", "조가", "산전")
        conn.execute(
            f"UPDATE shifts SET auto_assign=0 WHERE code IN ({','.join('?'*len(pre_input_only))})",
            pre_input_only
        )

        # 기본 요구사항 삽입 (D/E/N 통합 방식)
        existing = conn.execute("SELECT id FROM requirements WHERE id=1").fetchone()
        if not existing:
            default_req = {
                "mon": {"D": 4, "E": 5, "N": 3},
                "tue": {"D": 5, "E": 5, "N": 3},
                "wed": {"D": 5, "E": 5, "N": 3},
                "thu": {"D": 5, "E": 5, "N": 3},
                "fri": {"D": 5, "E": 4, "N": 3},
                "sat": {"D": 4, "E": 3, "N": 2},  # 제1원칙 4 (2026-08-20): 토 최소 4/3/2
                "sun": {"D": 3, "E": 4, "N": 3},
            }
            conn.execute("INSERT INTO requirements (id, data) VALUES (1, ?)", (json.dumps(default_req),))

        # 예시 간호사 삽입 (처음 실행 시 DB가 비어 있을 때만)
        # 단, 저장된 근무표/사전입력이 있으면 '사용하던 DB에서 간호사만 전부
        # 삭제된 상태'이므로 재시드하지 않는다 — 재시드하면 예시 ID(a0~c5)가
        # valid 집합이 되어 cleanup_orphan_nurse_refs()가 저장본의 실데이터
        # 키를 전부 유령으로 오인해 영구 삭제한다.
        existing_nurses = conn.execute("SELECT COUNT(*) FROM nurses").fetchone()[0]
        if existing_nurses == 0:
            saved_rows = conn.execute(
                "SELECT (SELECT COUNT(*) FROM schedules) + (SELECT COUNT(*) FROM prev_schedules)"
            ).fetchone()[0]
            if saved_rows == 0 and seed_nurses:
                _seed_nurses(conn)

        # 기본 근무 시드 (shifts 테이블이 비어 있을 때만)
        existing_shifts = conn.execute("SELECT COUNT(*) FROM shifts").fetchone()[0]
        if existing_shifts == 0:
            _seed_shifts(conn)

        # 기본 배점 규칙 시드 (scoring_rules 테이블이 비어 있을 때만)
        existing_scoring = conn.execute("SELECT COUNT(*) FROM scoring_rules").fetchone()[0]
        if existing_scoring == 0:
            _seed_scoring_rules(conn)

        # 옛 배점 규칙 마이그레이션(퐁당퐁당·법정공휴일/주말 5종)은 버전 1 전 DB 에서 한 번만 — 이름·유형으로 찾아
        # 없으면 넣어서, 사용자가 지운 규칙이 열 때마다 켜진 채 되살아났고 이름을 바꾸면 하나 더 생겼다
        if conn.execute("PRAGMA user_version").fetchone()[0] < 1:
            # 퐁당퐁당 회피 규칙 마이그레이션 (기존 DB에 없을 경우 추가)
            has_pondang = conn.execute(
                "SELECT COUNT(*) FROM scoring_rules WHERE rule_type='pattern' AND name LIKE '%퐁당%'"
            ).fetchone()[0]
            if not has_pondang:
                conn.execute(
                    "INSERT INTO scoring_rules (name, rule_type, params, score, enabled, sort_order) VALUES (?,?,?,?,?,?)",
                    ("퐁당퐁당 회피", "pattern", json.dumps({"pattern": ["work", "rest_leave", "work"]}), -20, 1, 12)
                )
            # 법정공휴일 + 주말 배점 규칙 마이그레이션
            _migrate_holiday_weekend_rules(conn)
        _migrate_single_night_rule(conn)
        _migrate_single_night_score(conn)
        _migrate_juhu_off_rules(conn)
        _migrate_two_month_night_count(conn)
        _migrate_saeng_score(conn)
        _migrate_shape_scores(conn)
        _migrate_even_rules(conn)
        _migrate_step_scores(conn)
        _migrate_five_same(conn)

        # 임부휴무(P1) 근무 코드 마이그레이션 (기존 DB에 없을 경우 추가)
        conn.execute(
            "INSERT OR IGNORE INTO shifts "
            "(code, name, period, is_charge, hours, color_bg, color_text, sort_order, auto_assign) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            ("P1", "임부휴무", "rest", 0, "-", "#E3F4F4", "#2C7A7B", 16, 1),
        )
        # 병동 휴가 코드 마이그레이션 — 경가·조가·산전 (2026-10-03, 101병동 번표 표기)
        conn.executemany(
            "INSERT OR IGNORE INTO shifts "
            "(code, name, period, is_charge, hours, color_bg, color_text, sort_order, auto_assign) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            _WARD_LEAVE_SHIFTS,
        )


# ── 근무 시드 데이터 ─────────────────────────────────────────────────────────

# 병동 휴가 코드 — 사전입력 전용 (번표에 실제로 쓰는 표기, 2026-10-03)
#   경가 = 경사휴가 (결혼 등) · 조가 = 조사휴가 (장례) · 산전 = 산전검진 (임산부)
_WARD_LEAVE_SHIFTS = [
    ("경가", "경사휴가", "leave", 0, "-", "#F1ECFB", "#6D4AC0", 17, 0),
    ("조가", "조사휴가", "leave", 0, "-", "#EDEFF3", "#4A5160", 18, 0),
    ("산전", "산전검진", "leave", 0, "-", "#E3F4F4", "#2C7A7B", 19, 0),
]


def _seed_shifts(conn: sqlite3.Connection):
    """기본 근무 20종 삽입"""
    # auto_assign: 1=솔버 자동배정 가능, 0=사전입력 전용
    # YGinvest 팔레트: D=블루, E=레드, N=바이올렛, V=그린, 휴무=그레이
    shifts = [
        # code   name            period    is_charge  hours              color_bg   color_text  sort  auto_assign
        ("DC", "Day Charge",    "day",     1, "06:00~14:00", "#E2ECFD", "#1B4FC3", 0,  1),
        ("D",  "Day",           "day",     0, "06:00~14:00", "#EEF3FE", "#1B4FC3", 1,  1),
        ("D1", "Day1",          "day1",    0, "08:30~17:30", "#F0F6FF", "#2563EB", 2,  0),
        ("EC", "Evening Charge","evening", 1, "14:00~22:00", "#FCE3E5", "#C7384A", 3,  1),
        ("E",  "Evening",       "evening", 0, "14:00~22:00", "#FEEFEF", "#C7384A", 4,  1),
        ("중", "중간번",         "middle",  0, "11:00~19:00", "#FBF3E2", "#B7791F", 5,  0),
        ("NC", "Night Charge",  "night",   1, "22:00~06:00", "#E7E0F8", "#5B3FB0", 6,  1),
        ("N",  "Night",         "night",   0, "22:00~06:00", "#EFEBFB", "#5B3FB0", 7,  1),
        ("OF", "Off",           "rest",    0, "-",           "#F2F3F5", "#8A93A1", 8,  1),
        ("주", "주휴",           "rest",    0, "-",           "#EDEFF3", "#4A5160", 9,  0),
        ("P1", "임부휴무",        "rest",    0, "-",           "#E3F4F4", "#2C7A7B", 16, 1),
        ("V",  "연차",           "leave",   0, "-",           "#ECF7F0", "#1F8A5B", 10, 1),
        ("생", "생리휴가",        "leave",   0, "-",           "#FCEAF1", "#B83280", 11, 1),
        ("특", "특별휴가",        "leave",   0, "-",           "#F1ECFB", "#6D4AC0", 12, 0),
        ("공", "공적업무",        "leave",   0, "-",           "#E8F5EE", "#1F8A5B", 13, 0),
        ("법", "법정공휴일",      "leave",   0, "-",           "#FDEEE5", "#C2410C", 14, 0),
        ("병", "병가",           "leave",   0, "-",           "#FEEAEA", "#C7384A", 15, 0),
    ] + _WARD_LEAVE_SHIFTS
    conn.executemany(
        "INSERT OR IGNORE INTO shifts "
        "(code, name, period, is_charge, hours, color_bg, color_text, sort_order, auto_assign) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        shifts,
    )


# ── 예시 간호사 시드 데이터 ──────────────────────────────────────────────────

def _seed_nurses(conn: sqlite3.Connection):
    """
    앱 최초 실행 시 예시 간호사 18명 삽입 (이름 앞 * = 임시 데이터).
    그룹 A/B/C 각 6명, 그룹당 여4 + 남2.
    """
    ALL = json.dumps(["DC", "D", "D1", "EC", "E", "중", "NC", "N"])
    seed = [
        # id         name        grp  gender    capable_shifts  is_night  seniority
        ("a0", "*김지현", "A", "female", ALL, 0, 0),
        ("a1", "*이수진", "A", "female", ALL, 0, 1),
        ("a2", "*박민지", "A", "female", ALL, 0, 2),
        ("a3", "*정수아", "A", "female", ALL, 0, 3),
        ("a4", "*김준혁", "A", "male",   ALL, 0, 4),
        ("a5", "*이민준", "A", "male",   ALL, 0, 5),
        ("b0", "*최은혜", "B", "female", ALL, 0, 6),
        ("b1", "*강혜진", "B", "female", ALL, 0, 7),
        ("b2", "*조나연", "B", "female", ALL, 0, 8),
        ("b3", "*윤예진", "B", "female", ALL, 0, 9),
        ("b4", "*박정호", "B", "male",   ALL, 0, 10),
        ("b5", "*최현우", "B", "male",   ALL, 0, 11),
        ("c0", "*장소연", "C", "female", ALL, 0, 12),
        ("c1", "*임유진", "C", "female", ALL, 0, 13),
        ("c2", "*한지원", "C", "female", ALL, 0, 14),
        ("c3", "*신하은", "C", "female", ALL, 0, 15),
        ("c4", "*정성민", "C", "male",   ALL, 0, 16),
        ("c5", "*강동현", "C", "male",   ALL, 0, 17),
    ]
    conn.executemany(
        "INSERT OR IGNORE INTO nurses "
        "(id, name, grp, gender, capable_shifts, is_night_shift, seniority, wishes) "
        "VALUES (?,?,?,?,?,?,?,'{}')",
        seed,
    )


# ── Nurse CRUD ──────────────────────────────────────────────────────────────

def get_nurses() -> List[Dict]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM nurses ORDER BY seniority").fetchall()
        return [_nurse_row_to_dict(r) for r in rows]


def upsert_nurse(nurse: Dict) -> None:
    with get_conn() as conn:
        conn.execute("""
            INSERT INTO nurses
                (id, name, grp, gender, capable_shifts, is_night_shift, seniority, wishes,
                 juhu_day, juhu_auto_rotate, night_months,
                 is_trainee, training_end_date, preceptor_id,
                 start_date, end_date, is_pregnant, pregnancy, shift_prefs)
            VALUES
                (:id, :name, :grp, :gender, :capable_shifts, :is_night_shift, :seniority, :wishes,
                 :juhu_day, :juhu_auto_rotate, :night_months,
                 :is_trainee, :training_end_date, :preceptor_id,
                 :start_date, :end_date, :is_pregnant, :pregnancy, :shift_prefs)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name, grp=excluded.grp, gender=excluded.gender,
                capable_shifts=excluded.capable_shifts, is_night_shift=excluded.is_night_shift,
                seniority=excluded.seniority, wishes=excluded.wishes,
                juhu_day=excluded.juhu_day, juhu_auto_rotate=excluded.juhu_auto_rotate,
                night_months=excluded.night_months,
                is_trainee=excluded.is_trainee, training_end_date=excluded.training_end_date,
                preceptor_id=excluded.preceptor_id,
                start_date=excluded.start_date, end_date=excluded.end_date,
                is_pregnant=excluded.is_pregnant, pregnancy=excluded.pregnancy,
                shift_prefs=excluded.shift_prefs
        """, {
            "id": nurse["id"],
            "name": nurse["name"],
            "grp": nurse.get("group", ""),
            "gender": nurse.get("gender", "female"),
            "capable_shifts": json.dumps(nurse.get("capable_shifts", [])),
            "is_night_shift": 1 if nurse.get("is_night_shift") else 0,
            "seniority": nurse.get("seniority", 0),
            "wishes": json.dumps(nurse.get("wishes", {})),
            "juhu_day": nurse.get("juhu_day"),
            "juhu_auto_rotate": 1 if nurse.get("juhu_auto_rotate", True) else 0,
            "night_months": json.dumps(nurse.get("night_months", {})),
            "is_trainee": 1 if nurse.get("is_trainee") else 0,
            "training_end_date": nurse.get("training_end_date"),
            "preceptor_id": nurse.get("preceptor_id"),
            "start_date": nurse.get("start_date"),
            "end_date": nurse.get("end_date"),
            "is_pregnant": 1 if nurse.get("is_pregnant") else 0,
            "pregnancy": json.dumps(nurse.get("pregnancy", {})),
            "shift_prefs": json.dumps(nurse.get("shift_prefs", {}) or {}),
        })


def delete_nurse(nurse_id: str) -> None:
    """간호사 삭제 + 저장된 prev_schedules / schedules JSON에서 해당 간호사 엔트리 캐스케이드 정리."""
    NURSE_KEYED_KEYS = (
        "schedule", "extended_schedule", "prev_schedule",
        "nurse_scores", "nurse_score_details", "prev_month_nights",
        "locked_cells", "cell_notes", "relaxed_cells",
    )
    with get_conn() as conn:
        conn.execute("DELETE FROM nurses WHERE id=?", (nurse_id,))
        # prev_schedules, schedules 양쪽에서 캐스케이드 정리
        for table in ("prev_schedules", "schedules"):
            for row in conn.execute(f"SELECT id, data FROM {table}").fetchall():
                try:
                    data = json.loads(row["data"])
                except (json.JSONDecodeError, TypeError):
                    continue
                changed = False
                for key in NURSE_KEYED_KEYS:
                    sub = data.get(key)
                    if isinstance(sub, dict) and nurse_id in sub:
                        del sub[nurse_id]
                        changed = True
                if changed:
                    conn.execute(f"UPDATE {table} SET data=? WHERE id=?",
                                 (json.dumps(data, ensure_ascii=False), row["id"]))


def cleanup_orphan_nurse_refs() -> int:
    """모든 저장본 스캔하여 현재 nurses 테이블에 없는 간호사 ID 엔트리 제거.
    시작 시 한 번 호출하여 기존 유령 정리. 반환: 제거된 엔트리 수."""
    NURSE_KEYED_KEYS = (
        "schedule", "extended_schedule", "prev_schedule",
        "nurse_scores", "nurse_score_details", "prev_month_nights",
        "locked_cells", "cell_notes", "relaxed_cells",
    )
    removed = 0
    with get_conn() as conn:
        valid = set(r["id"] for r in conn.execute("SELECT id FROM nurses").fetchall())
        for table in ("prev_schedules", "schedules"):
            for row in conn.execute(f"SELECT id, data FROM {table}").fetchall():
                try:
                    data = json.loads(row["data"])
                except (json.JSONDecodeError, TypeError):
                    continue
                changed = False
                for key in NURSE_KEYED_KEYS:
                    sub = data.get(key)
                    if isinstance(sub, dict):
                        orphans = [k for k in sub if k not in valid]
                        for k in orphans:
                            del sub[k]
                            removed += 1
                        if orphans:
                            changed = True
                if changed:
                    conn.execute(f"UPDATE {table} SET data=? WHERE id=?",
                                 (json.dumps(data, ensure_ascii=False), row["id"]))
    return removed


# 위시 판정용 표준 코드 집합 (저장본 기반 파생 계산 — 솔버 클래스와 독립)
WISH_REST_LIKE = {"OF", "주", "P1"}
WISH_LEAVE_LIKE = {"V", "생", "특", "공", "법", "병", "경가", "조가", "산전"}
_WORK_CODES = {"DC", "D", "D1", "EC", "E", "중", "NC", "N"}
_NIGHT_CODES = {"N", "NC"}
_WORK_PERIODS = ("day", "day1", "evening", "middle", "night")


def _ledger_codes(conn):
    """(근무 코드, 야간 코드) — 기본 코드에 병동이 근무 정의에 보탠 코드를 시간대(period)로 더한다.
    엔진은 시간대로 근무를 가른다(WORK_SHIFTS·NIGHT_SHIFTS). 이름으로만 세면 새로 만든 근무(예: 중간번을 하나 더)가
    누적 야간·주말에서 빠져, 그 근무를 선 사람이 덜 일한 것으로 잡힌다 (2026-11-23)."""
    work, night = set(_WORK_CODES), set(_NIGHT_CODES)
    try:
        for r in conn.execute("SELECT code, period FROM shifts").fetchall():
            if r["period"] in _WORK_PERIODS:
                work.add(r["code"])
            if r["period"] == "night":
                night.add(r["code"])
    except Exception:
        pass   # shifts 테이블이 없는 옛 DB — 기본 코드로
    return work, night


def _latest_saved(conn, year: int, month: int):
    """해당 월의 최신 저장 근무표 data(JSON dict) — 없으면 None."""
    row = conn.execute(
        "SELECT data FROM schedules WHERE year=? AND month=? "
        "ORDER BY id DESC LIMIT 1", (year, month)).fetchone()
    if not row:
        return None
    try:
        return json.loads(row["data"])
    except (json.JSONDecodeError, TypeError):
        return None


def _saved_night_kept(data: Dict, key: str) -> set:
    """그 달(key = 'YYYY-MM') 저장본에서 야간전담(나이트킵)이었던 간호사 id.
    저장본에 함께 담긴 그 달의 명부로 판정하고, 없으면 현재 명부로."""
    saved_nurses = data.get("nurses") or []
    if not saved_nurses:
        try:
            saved_nurses = get_nurses()
        except Exception:
            saved_nurses = []
    kept = set()
    for n in saved_nurses:
        nm = n.get("night_months") or {}
        if (nm.get(key) if nm else n.get("is_night_shift")):
            kept.add(n.get("id"))
    return kept


def prev_month_tail_night_delta(year: int, month: int, prev_schedule: Dict) -> Dict[str, int]:
    """이 달 표에 함께 보이는 지난달 칸(그 주 일요일~지난달 말일)에서, 사전입력에 적힌 것과 지난달 저장본의 야간 수 차이 — {간호사: +1·-1…}.
    전월N 은 지난달 저장본에서 센다. 표의 지난달 칸을 사전입력에서 고치면(실제로 선 근무로) 저장본과 어긋나 두 달 합산이 틀렸다 —
    11/29 를 N 으로 고쳐 11월 야간이 5회인데 4회로 세어 12월에 6회를 줬다(합 11회 = 수면오프). 사전입력에 적힌 칸만 견준다 (결정 1-104)."""
    from datetime import date, timedelta
    first = date(year, month, 1)
    days = [(first - timedelta(days=k)).isoformat() for k in range(1, (first.weekday() + 1) % 7 + 1)]
    out: Dict[str, int] = {}
    if not days:
        return out
    with get_conn() as conn:
        data = _latest_saved(conn, first.year - 1 if month == 1 else year, 12 if month == 1 else month - 1)
        _, night_codes = _ledger_codes(conn)
    if not data:
        return out
    saved = data.get("schedule") or {}
    for nid, pre in (prev_schedule or {}).items():
        d = sum((1 if pre[k] in night_codes else 0) - (1 if (saved.get(nid) or {}).get(k) in night_codes else 0)
                for k in days if (pre or {}).get(k))
        if d:
            out[nid] = d
    return out


def compute_prev_month_nights(year: int, month: int) -> Dict[str, int]:
    """직전 달 최신 저장 근무표에서 간호사별 야간(N/NC) 횟수 — '전월N' 자동 인수인계.
    수동으로 옮겨 적다 빼먹으면 월초 연속야간 검증이 빠지는 문제를 막는다.

    **야간전담(나이트킵)이었던 달은 0으로 센다** (2026-08-20:
    나이트킵 때의 나이트는 수면오프와 전혀 연관 없다). 이 값은 홀짝월
    합산(수면오프 회피) 상한에 쓰이므로, 나이트킵 14회를 그대로 넘기면 다음 달
    야간 상한이 0이 되어 그 사람만 야간을 아예 못 받는다.
    """
    py, pm = (year - 1, 12) if month == 1 else (year, month - 1)
    prefix = f"{py:04d}-{pm:02d}-"
    key = f"{py:04d}-{pm:02d}"
    out: Dict[str, int] = {}
    with get_conn() as conn:
        data = _latest_saved(conn, py, pm)
        _, night_codes = _ledger_codes(conn)
    if not data:
        return out
    night_kept = _saved_night_kept(data, key)
    for nid, days in (data.get("schedule") or {}).items():
        if nid in night_kept:
            continue                      # 나이트킵 달 — 수면오프와 무관
        c = sum(1 for dk, s in (days or {}).items()
                if dk.startswith(prefix) and s in night_codes)
        if c:
            out[nid] = c
    return out


def compute_prev_month_juhu(year: int, month: int) -> Dict[str, list]:
    """직전 달 최신 저장 근무표에서 간호사별 주휴(주) 날짜 — 달이 4주 블록 중간에서 시작할 때
    그 블록의 주휴 요일을 이어받는 데 쓴다 (결정 1-37). 직전 달 날짜만, 날짜순."""
    py, pm = (year - 1, 12) if month == 1 else (year, month - 1)
    prefix = f"{py:04d}-{pm:02d}-"
    with get_conn() as conn:
        data = _latest_saved(conn, py, pm)
    out: Dict[str, list] = {}
    for nid, days in ((data or {}).get("schedule") or {}).items():
        ds = sorted(dk for dk, s in (days or {}).items() if dk.startswith(prefix) and s == "주")
        if ds:
            out[nid] = ds
    return out


def compute_fairness_ledger(year: int, month: int, months_back: int = 3) -> Dict:
    """공정성 원장 — 직전 months_back개월 저장본에서 간호사별 누적 부담 집계.
    Returns {nid: {"nights": n, "weekends": n, "holiday_work": n,
                   "weekend_holiday": n, "months": k}}
    weekend_holiday = 토·일 ∪ 법정공휴일 근무일 수(합집합 — 토요일 공휴일은 1회).
    weekend_fairness 오프셋의 원천 (M6 P3②).

    **야간전담(나이트킵)이었던 달의 야간은 누적에 넣지 않는다** (결정 1-74) — 그 달 14회는 맡은 일이지 일반 근무로 쌓은 야간이
    아니다(제1원칙 7). 넣으면 누적이 20회를 넘어 '야간을 많이 선 사람'으로 잡히고, 다음 달들에 야간을 덜 받는다.
    주말·공휴일 수는 그대로 센다."""
    import datetime as _dt
    targets = []
    y, m = year, month
    for _ in range(months_back):
        m -= 1
        if m == 0:
            y, m = y - 1, 12
        targets.append((y, m))
    ledger: Dict = {}
    with get_conn() as conn:
        work_codes, night_codes = _ledger_codes(conn)
        for ty, tm in targets:
            data = _latest_saved(conn, ty, tm)
            if not data:
                continue
            prefix = f"{ty:04d}-{tm:02d}-"
            night_kept = _saved_night_kept(data, f"{ty:04d}-{tm:02d}")
            holidays = {h for h in (data.get("holidays") or []) if str(h).startswith(prefix)}
            for nid, days in (data.get("schedule") or {}).items():
                touched = False
                ent = ledger.setdefault(
                    nid, {"nights": 0, "weekends": 0, "holiday_work": 0,
                          "weekend_holiday": 0, "months": 0})
                for dk, s in (days or {}).items():
                    if not dk.startswith(prefix) or s not in work_codes:
                        continue
                    touched = True
                    if s in night_codes and nid not in night_kept:
                        ent["nights"] += 1
                    is_weekend = False
                    try:
                        is_weekend = _dt.date.fromisoformat(dk).weekday() >= 5
                    except ValueError:
                        pass
                    if is_weekend:
                        ent["weekends"] += 1
                    if dk in holidays:
                        ent["holiday_work"] += 1
                    if is_weekend or dk in holidays:
                        ent["weekend_holiday"] += 1
                if touched:
                    ent["months"] += 1
    return ledger


# 사전입력 플렉스(D↔DC 등 차지 승격)는 '뒤집힘'이 아니다 — 원장 집계에서 제외
_RELAX_FLEX = {"D": {"D", "DC"}, "DC": {"D", "DC"}, "E": {"E", "EC"}, "EC": {"E", "EC"},
               "N": {"N", "NC"}, "NC": {"N", "NC"}}
_PERIOD_WORK = {"day": {"D", "DC"}, "evening": {"E", "EC"}, "night": _NIGHT_CODES}


def _relax_kept(pre: str, got: str) -> bool:
    """구버전 저장본(relaxed_cells 없음) 폴백 — 사전입력 pre 자리에 got 이 들어갔으면 지킨 것인가.
    차지 승격·원티드 '둘 중 하나'·'N 빼고'(제1원칙 14)·번표 표기(OFF)를 엔진과 같게 본다 — 지켜 준 D/E·N제외 칸까지 셌다."""
    from .scheduler_base import _FLEX_NOT, _FLEX_ONE_OF, _PRE_ALIAS
    pre = _PRE_ALIAS.get(pre, pre)
    if pre in _FLEX_NOT:
        return not any(got in _PERIOD_WORK[p] for p in _FLEX_NOT[pre])
    if pre in _FLEX_ONE_OF:
        return any(got in _PERIOD_WORK[p] for p in _FLEX_ONE_OF[pre])
    return got == pre or got in _RELAX_FLEX.get(pre, set())


def compute_relax_ledger(year: int, month: int, months_back: int = 3) -> Dict:
    """완화 이력 원장 — 직전 months_back개월 저장본에서 간호사별 '뒤집힌 원티드' 수.

    원티드(사전입력)에는 사연이 있다(제1원칙 8). 같은 사람의 원티드가 매달 완화로
    뒤집히면 다음 달엔 더 강하게 지켜야 한다 — 위시 거절 원장과 같은 파생 뷰 방식.
    저장본에 `relaxed_cells`가 있으면(빈 {} 도) 그것을, 없으면(구버전 저장본) `prev_schedule` 대
    `schedule` 차이를 센다. 차지 승격(D→DC 등)·지켜진 원티드 D/E·N제외·주휴('주')·신규 트레이닝 칸('/')은
    뒤집힘으로 안 센다.
    Returns: {nurse_id: {"overridden": n, "months": k}}"""
    targets = []
    y, m = year, month
    for _ in range(months_back):
        m -= 1
        if m == 0:
            y, m = y - 1, 12
        targets.append((y, m))
    ledger: Dict = {}
    with get_conn() as conn:
        for ty, tm in targets:
            row = conn.execute(
                "SELECT data FROM schedules WHERE year=? AND month=? "
                "ORDER BY id DESC LIMIT 1", (ty, tm)).fetchone()
            if not row:
                continue
            try:
                data = json.loads(row["data"])
            except (json.JSONDecodeError, TypeError):
                continue
            prefix = f"{ty:04d}-{tm:02d}-"
            rc = data.get("relaxed_cells")
            if isinstance(rc, dict):   # 저장본에 있으면 빈 {} 도 믿는다 — 다 지켜진 달을 '차이'로 다시 세지 않게
                for nid, cells in rc.items():
                    ent = ledger.setdefault(nid, {"overridden": 0, "months": 0})
                    ent["months"] += 1
                    for dk, info in (cells or {}).items():
                        if not str(dk).startswith(prefix):
                            continue
                        orig = (info or {}).get("original") if isinstance(info, dict) else None
                        if orig == "주":
                            continue
                        ent["overridden"] += 1
                continue
            prev = data.get("prev_schedule") or {}
            sched = data.get("schedule") or {}
            for nid, pcells in prev.items():
                ns = sched.get(nid) or {}
                ent = ledger.setdefault(nid, {"overridden": 0, "months": 0})
                ent["months"] += 1
                for dk, pre in (pcells or {}).items():
                    if not pre or not str(dk).startswith(prefix) or pre == "주" or pre.startswith("/"):
                        continue   # 신규의 트레이닝 칸('/')은 완화 대상이 아니다 (위시 원장과 같게)
                    got = ns.get(dk)
                    if not got or got.startswith("/") or _relax_kept(pre, got):
                        continue
                    ent["overridden"] += 1
    return {k: v for k, v in ledger.items() if v["overridden"]}


def compute_wish_ledger(year: int, month: int, months_back: int = 3) -> Dict:
    """직전 months_back개월의 '최신 저장 근무표'에서 간호사별 위시 신청/반영 집계.
    별도 기록 테이블 없이 저장본(저장 시점의 nurses[].wishes + schedule)만으로
    계산하는 파생 뷰 — 같은 달을 여러 번 저장해도 최신본 1개만 본다.
    Returns: {nurse_id: {"requested": n, "granted": m}}"""
    targets = []
    y, m = year, month
    for _ in range(months_back):
        m -= 1
        if m == 0:
            y, m = y - 1, 12
        targets.append((y, m))
    ledger: Dict = {}
    with get_conn() as conn:
        for ty, tm in targets:
            row = conn.execute(
                "SELECT data FROM schedules WHERE year=? AND month=? "
                "ORDER BY id DESC LIMIT 1", (ty, tm)).fetchone()
            if not row:
                continue
            try:
                data = json.loads(row["data"])
            except (json.JSONDecodeError, TypeError):
                continue
            sched = data.get("schedule") or {}
            for n in data.get("nurses") or []:
                nid = n.get("id")
                wishes = n.get("wishes") or {}
                if not nid or not wishes:
                    continue
                ns = sched.get(nid) or {}
                ent = ledger.setdefault(nid, {"requested": 0, "granted": 0})
                for day_str, wish in wishes.items():
                    ds = str(day_str)
                    if "-" in ds:
                        dk = ds
                        if not dk.startswith(f"{ty:04d}-{tm:02d}-"):
                            continue  # 다른 달 키는 그 달 집계에서 제외
                    else:
                        try:
                            dk = f"{ty:04d}-{tm:02d}-{int(ds):02d}"
                        except (ValueError, TypeError):
                            continue
                    s = ns.get(dk, "")
                    if not s or s.startswith("/"):
                        continue   # 신규의 트레이닝 날('/'+프리셉터 근무)은 위시 대상이 아니다 (_build_wish_report 와 같게)
                    ent["requested"] += 1
                    if wish == "OFF":
                        ok = s in WISH_REST_LIKE or s in WISH_LEAVE_LIKE
                    else:
                        ok = (s == wish)
                    if ok:
                        ent["granted"] += 1
    return ledger


def insert_generation_run(d: Dict):
    """생성 이력 1건 기록. (비교 노트, 최근 5건) 반환 — 노트는 유사 규모의 직전
    성공 이력 대비 3배 이상 느려졌을 때만 생성된다."""
    note = None
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT duration_s, pre_filled FROM generation_runs "
            "WHERE success=1 AND nurse_count BETWEEN ? AND ? "
            "ORDER BY id DESC LIMIT 5",
            (int(d.get("nurse_count") or 0) - 2, int(d.get("nurse_count") or 0) + 2),
        ).fetchall()
        if d.get("success") and len(rows) >= 2 and d.get("duration_s"):
            durs = sorted(float(r["duration_s"] or 0) for r in rows)
            med = durs[len(durs) // 2]
            if med > 0 and float(d["duration_s"]) > 3 * med:
                note = (f"유사 규모의 직전 생성(중앙값 {med:.0f}초) 대비 "
                        f"{float(d['duration_s'])/med:.1f}배 느렸습니다 — 사전입력 "
                        f"{rows[0]['pre_filled']}건 → {d.get('pre_filled')}건 변화가 "
                        f"원인일 수 있습니다.")
        conn.execute(
            "INSERT INTO generation_runs (year, month, solver, success, stopped, "
            "relaxed, duration_s, final_gap, num_vars, num_constraints, "
            "nurse_count, pre_filled, time_limit, mip_gap) "
            "VALUES (:year,:month,:solver,:success,:stopped,:relaxed,:duration_s,"
            ":final_gap,:num_vars,:num_constraints,:nurse_count,:pre_filled,"
            ":time_limit,:mip_gap)",
            {k: d.get(k) for k in (
                "year", "month", "solver", "success", "stopped", "relaxed",
                "duration_s", "final_gap", "num_vars", "num_constraints",
                "nurse_count", "pre_filled", "time_limit", "mip_gap")},
        )
        recent = [dict(r) for r in conn.execute(
            "SELECT created_at, solver, success, stopped, relaxed, duration_s, "
            "final_gap, pre_filled FROM generation_runs "
            "ORDER BY id DESC LIMIT 5").fetchall()]
    return note, recent


def list_generation_runs(limit: int = 20) -> List[Dict]:
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM generation_runs ORDER BY id DESC LIMIT ?",
            (int(limit),)).fetchall()]


def reorder_nurses(ordered_ids: List[str]) -> None:
    with get_conn() as conn:
        for i, nid in enumerate(ordered_ids):
            conn.execute("UPDATE nurses SET seniority=? WHERE id=?", (i, nid))


# ── Rules CRUD ──────────────────────────────────────────────────────────────

def get_rules() -> Dict:
    with get_conn() as conn:
        rows = conn.execute("SELECT key, value FROM rules").fetchall()
        result = {}
        for row in rows:
            try:
                result[row["key"]] = json.loads(row["value"])
            except Exception:
                result[row["key"]] = row["value"]
        return result


def save_rules(rules: Dict) -> None:
    with get_conn() as conn:
        for k, v in rules.items():
            conn.execute(
                "INSERT INTO rules (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (k, json.dumps(v))
            )


# ── Requirements CRUD ───────────────────────────────────────────────────────

def get_requirements() -> Dict:
    with get_conn() as conn:
        row = conn.execute("SELECT data FROM requirements WHERE id=1").fetchone()
        if row:
            return json.loads(row["data"])
        return {}


def save_requirements(data: Dict) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO requirements (id, data) VALUES (1,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
            (json.dumps(data),)
        )


# ── Schedule CRUD ────────────────────────────────────────────────────────────

def list_schedules() -> List[Dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, name, year, month, created_at FROM schedules ORDER BY created_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]


def save_schedule(year: int, month: int, data: Dict, name: Optional[str] = None) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO schedules (name, year, month, data) VALUES (?,?,?,?)",
            (name, year, month, json.dumps(data))
        )
        return cur.lastrowid


def load_schedule(schedule_id: int) -> Optional[Dict]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM schedules WHERE id=?", (schedule_id,)).fetchone()
        if not row:
            return None
        result = dict(row)
        result["data"] = json.loads(result["data"])
        return result


def delete_schedule(schedule_id: int) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM schedules WHERE id=?", (schedule_id,))


# ── PrevSchedule CRUD ────────────────────────────────────────────────────────

def list_prev_schedules() -> List[Dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, name, year, month, created_at FROM prev_schedules ORDER BY created_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]


def save_prev_schedule(year: int, month: int, data: Dict, name: Optional[str] = None) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO prev_schedules (name, year, month, data) VALUES (?,?,?,?)",
            (name, year, month, json.dumps(data))
        )
        return cur.lastrowid


def load_prev_schedule(prev_id: int) -> Optional[Dict]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM prev_schedules WHERE id=?", (prev_id,)).fetchone()
        if not row:
            return None
        result = dict(row)
        result["data"] = json.loads(result["data"])
        return result


def delete_prev_schedule(prev_id: int) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM prev_schedules WHERE id=?", (prev_id,))


# ── Shift CRUD ───────────────────────────────────────────────────────────────

def list_shifts() -> List[Dict]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM shifts ORDER BY sort_order, code").fetchall()
        result = []
        for r in rows:
            d = dict(r)
            d["auto_assign"] = bool(d.get("auto_assign", 1))
            result.append(d)
        return result


def save_shift(code: str, name: str, period: str, is_charge: bool,
               hours: str, color_bg: str, color_text: str, sort_order: int,
               auto_assign: bool = True) -> None:
    with get_conn() as conn:
        conn.execute("""
            INSERT INTO shifts (code, name, period, is_charge, hours, color_bg, color_text, sort_order, auto_assign)
            VALUES (?,?,?,?,?,?,?,?,?)
            ON CONFLICT(code) DO UPDATE SET
                name=excluded.name, period=excluded.period, is_charge=excluded.is_charge,
                hours=excluded.hours, color_bg=excluded.color_bg, color_text=excluded.color_text,
                sort_order=excluded.sort_order, auto_assign=excluded.auto_assign
        """, (code, name, period, 1 if is_charge else 0, hours, color_bg, color_text, sort_order,
              1 if auto_assign else 0))


def delete_shift(code: str) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM shifts WHERE code=?", (code,))


# ── Scoring Rules 시드 ────────────────────────────────────────────────────────

def _seed_scoring_rules(conn: sqlite3.Connection):
    """기본 배점 규칙 12종 삽입 (기존 하드코딩 W_* 상수와 동일)"""
    rules = [
        # name, rule_type, params, score, enabled, sort_order
        ("D→N 전환 페널티",       "transition",       json.dumps({"from": "day",     "to": "night"}),                    -30,  1, 0),
        ("N→공 전환 페널티",       "transition",       json.dumps({"from": "night",   "to": "specific:공"}),              -40,  1, 1),
        ("V(연차) 사용 페널티",    "specific_shift",   json.dumps({"shift_code": "V", "condition": "all"}),              -500, 1, 2),
        ("생리휴가 보상",           "specific_shift",   json.dumps({"shift_code": "생","condition": "female_only"}),      _SAENG_SCORE, 1, 3),
        ("D→E 순방향 보상",        "transition",       json.dumps({"from": "day",     "to": "evening"}),                  +20, 1, 4),
        ("E→N 순방향 보상",        "transition",       json.dumps({"from": "evening", "to": "night"}),                    +20, 1, 5),
        ("연속 동일 낮 근무 보상",  "consecutive_same", json.dumps({"period": "day"}),                                     +15, 1, 6),
        ("연속 동일 저녁 근무 보상","consecutive_same", json.dumps({"period": "evening"}),                                 +15, 1, 7),
        ("연속 동일 야간 근무 보상","consecutive_same", json.dumps({"period": "night"}),                                   +15, 1, 8),
        ("연속 휴일 보상",          "consecutive_same", json.dumps({"period": "rest"}),                                    +30, 1, 9),
        ("희망 근무 반영 보상",     "wish",             json.dumps({}),                                                    +50, 1, 10),
        ("야간 근무 공평성",        "night_fairness",   json.dumps({}),                                                    -50, 1, 11),
        ("퐁당퐁당 회피",           "pattern",          json.dumps({"pattern": ["work", "rest_leave", "work"]}),           -20, 1, 12),
        ("법정공휴일 휴가 보상",     "specific_shift",   json.dumps({"shift_code": "법", "condition": "all"}),               +30, 1, 13),
        ("공휴일 근무 보상",         "holiday_work",     json.dumps({}),                                                     +20, 1, 14),
        ("주말 경감근무 보상",       "weekend_work",     json.dumps({"slots": [{"weekday": 5, "periods": ["evening", "night"]}, {"weekday": 6, "periods": ["day"]}]}), +20, 1, 15),
        ("공휴일 OFF 페널티",        "holiday_off",      json.dumps({}),                                                    -500, 1, 16),
        ("주말·공휴일 근무 공평성",  "weekend_fairness", json.dumps({}),                                                     -30, 1, 17),
        _SINGLE_NIGHT_RULE,
        *_JUHU_OFF_RULES,
    ]
    # 감점 위주 기본 배점 (결정 1-103) — 위 표의 값은 옛 기본값(마이그레이션이 견주는 값)이고, 새 병동은 여기서 새 값을 받는다
    rules = [(n, t, p, next((new for st, sp, _old, new in _SHAPE_SCORES if st == t and sp == json.loads(p)), s), e, o)
             for n, t, p, s, e, o in rules] + list(_BACK_REST_RULES) + list(_EVEN_RULES)
    rules = [(n, t, p, next((new for st, sp, old, new in _STEP_SCORES if st == t and sp == json.loads(p) and s == old), s), e, o)
             for n, t, p, s, e, o in rules] + list(_STEP_RULES)
    conn.executemany(
        "INSERT INTO scoring_rules (name, rule_type, params, score, enabled, sort_order) VALUES (?,?,?,?,?,?)",
        rules,
    )


def _migrate_holiday_weekend_rules(conn: sqlite3.Connection):
    """법정공휴일/주말 배점 규칙 마이그레이션 (기존 DB에 없을 경우 추가) — 5종"""
    # 법정공휴일 휴가 보상
    has_holiday_leave = conn.execute(
        "SELECT COUNT(*) FROM scoring_rules WHERE name LIKE '%법정공휴일 휴가%'"
    ).fetchone()[0]
    if not has_holiday_leave:
        conn.execute(
            "INSERT INTO scoring_rules (name, rule_type, params, score, enabled, sort_order) VALUES (?,?,?,?,?,?)",
            ("법정공휴일 휴가 보상", "specific_shift", json.dumps({"shift_code": "법", "condition": "all"}), 30, 1, 13)
        )

    # 공휴일 근무 보상
    has_holiday_work = conn.execute(
        "SELECT COUNT(*) FROM scoring_rules WHERE rule_type='holiday_work'"
    ).fetchone()[0]
    if not has_holiday_work:
        conn.execute(
            "INSERT INTO scoring_rules (name, rule_type, params, score, enabled, sort_order) VALUES (?,?,?,?,?,?)",
            ("공휴일 근무 보상", "holiday_work", json.dumps({}), 20, 1, 14)
        )

    # 주말 경감근무 보상
    has_weekend_work = conn.execute(
        "SELECT COUNT(*) FROM scoring_rules WHERE rule_type='weekend_work'"
    ).fetchone()[0]
    if not has_weekend_work:
        conn.execute(
            "INSERT INTO scoring_rules (name, rule_type, params, score, enabled, sort_order) VALUES (?,?,?,?,?,?)",
            ("주말 경감근무 보상", "weekend_work",
             json.dumps({"slots": [{"weekday": 5, "periods": ["evening", "night"]}, {"weekday": 6, "periods": ["day"]}]}),
             20, 1, 15)
        )

    # 공휴일 OFF 페널티
    has_holiday_off = conn.execute(
        "SELECT COUNT(*) FROM scoring_rules WHERE rule_type='holiday_off'"
    ).fetchone()[0]
    if not has_holiday_off:
        conn.execute(
            "INSERT INTO scoring_rules (name, rule_type, params, score, enabled, sort_order) VALUES (?,?,?,?,?,?)",
            ("공휴일 OFF 페널티", "holiday_off", json.dumps({}), -500, 1, 16)
        )

    # 주말·공휴일 근무 공평성 (M6 P3②) — 부담일(토·일·공휴일) 근무일 수의 (누적+당월) range 페널티
    has_weekend_fairness = conn.execute(
        "SELECT COUNT(*) FROM scoring_rules WHERE rule_type='weekend_fairness'"
    ).fetchone()[0]
    if not has_weekend_fairness:
        conn.execute(
            "INSERT INTO scoring_rules (name, rule_type, params, score, enabled, sort_order) VALUES (?,?,?,?,?,?)",
            ("주말·공휴일 근무 공평성", "weekend_fairness", json.dumps({}), -30, 1, 17)
        )


# 단독 나이트 — 앞뒤 날이 야간이 아닌 야간 하루에 감점 (2026-10-20, 결정 1-55). 처음 값 -10 은 다른 배점(야간 고르게·순방향 보상)에
# 묻혀 실제 12월 입력에서 야간 묶음 30개 중 16개가 단독이었다 → -200 (결정 1-76).
# 실제 번표 1~10월: 일반 간호사 야간 602회 중 단독 87회(14%) — 금지가 아니라 경미하게. 퐁당퐁당(-20)의 절반.
_SINGLE_NIGHT_RULE = ("단독 나이트 감점", "pattern", json.dumps({"pattern": ["non_night", "night", "non_night"]}), -200, 1, 18)
_SINGLE_NIGHT_OLD_SCORE = -10


def _migrate_single_night_rule(conn: sqlite3.Connection):
    """기존 DB 에 단독 나이트 감점을 한 번만 넣는다 (PRAGMA user_version 1) — 사용자가 지운 규칙을 다음 실행 때 되살리지 않게
    (옛 마이그레이션도 버전 1 전에만 돈다 — init_db)."""
    if conn.execute("PRAGMA user_version").fetchone()[0] >= 1:
        return
    has = conn.execute(
        "SELECT COUNT(*) FROM scoring_rules WHERE rule_type='pattern' AND params LIKE '%non_night%'"
    ).fetchone()[0]
    if not has:
        conn.execute(
            "INSERT INTO scoring_rules (name, rule_type, params, score, enabled, sort_order) VALUES (?,?,?,?,?,?)",
            _SINGLE_NIGHT_RULE,
        )
    conn.execute("PRAGMA user_version = 1")


# 주휴 옆에 OFF 붙이기 — 주휴 자리는 정해져 있어, OFF 를 그 앞뒤에 놓으면 하루짜리 휴무(1오프)가 이틀 휴무가 된다 (결정 1-83).
# '연속 휴일 보상'(+30)은 어느 휴무끼리든 같은 값이라 시간 안에 주휴 옆으로 모으지 못했다.
_JUHU_OFF_RULES = [
    ("주휴 뒤에 OFF 붙이기", "transition", json.dumps({"from": "specific:주", "to": "specific:OF"}), 150, 1, 19),
    ("OFF 뒤에 주휴 붙이기", "transition", json.dumps({"from": "specific:OF", "to": "specific:주"}), 150, 1, 20),
]


def _migrate_juhu_off_rules(conn: sqlite3.Connection):
    """기존 DB 에 '주휴 옆에 OFF 붙이기' 두 규칙을 한 번만 넣는다 (PRAGMA user_version 3) — 같은 조건의 규칙이 이미 있으면
    (직접 만들어 둔 것) 넣지 않고, 사용자가 지운 규칙을 다음 실행 때 되살리지 않는다."""
    if conn.execute("PRAGMA user_version").fetchone()[0] >= 3:
        return
    for rule in _JUHU_OFF_RULES:
        p = json.loads(rule[2])
        has = any(json.loads(r[0] or "{}") == p for r in
                  conn.execute("SELECT params FROM scoring_rules WHERE rule_type='transition'").fetchall())
        if not has:
            conn.execute(
                "INSERT INTO scoring_rules (name, rule_type, params, score, enabled, sort_order) VALUES (?,?,?,?,?,?)", rule)
    conn.execute("PRAGMA user_version = 3")


# 생리휴가 보상 — 처음 값 +80 은 다른 배점에 묻혀, 쉬는 날이 남아 연차(V)가 자동으로 들어가는 달에도 생휴 없는 여성이 남았다
# (실제 12월 입력: 자동 V 7개가 모두 생휴가 이미 있는 사람에게, 여성 4명은 생휴 0). +1000 이면 같은 입력·같은 시간에
# 자격 있는 여성 15명 모두 생휴를 받고 자동 V 는 7→4 로 준다 — 풀린 칸·단독 야간은 그대로 (결정 1-100).
# 보장은 아니다 — 월 ≤1 상한만 두고 강제하지 않는다는 규칙은 그대로다.
_SAENG_SCORE = 1000
_SAENG_OLD_SCORE = 80


def _migrate_saeng_score(conn: sqlite3.Connection):
    """생리휴가 보상을 처음 값(+80)으로 두고 있는 DB 만 새 기본값으로 한 번 올린다 (PRAGMA user_version 5, 결정 1-100).
    사람이 고친 값·끈 규칙·지운 규칙은 건드리지 않고, 올린 뒤 되돌린 것도 다시 바꾸지 않는다."""
    if conn.execute("PRAGMA user_version").fetchone()[0] >= 5:
        return
    for rid, params in conn.execute("SELECT id, params FROM scoring_rules WHERE rule_type='specific_shift' AND score=?",
                                    (_SAENG_OLD_SCORE,)).fetchall():
        if json.loads(params or "{}").get("shift_code") == "생":
            conn.execute("UPDATE scoring_rules SET score=? WHERE id=?", (_SAENG_SCORE, rid))
    conn.execute("PRAGMA user_version = 5")


# 감점 위주 기본 배점 (결정 1-103) — (종류, 조건, 옛 기본값, 새 값). 실제 12월 입력으로 견줘 고른 값:
# · 생리휴가 보상 0 — 생휴는 규칙('여성 생휴 꼭 한 번', 1-102)이 맡는다. 누구나 받는 보상은 총점만 키워 '최고와 2%' 오차를 넓혔다
# · 순방향 보상 0 — D→E→N 으로 하루씩 넘어가는 표에도 같은 점수를 줘 하루짜리 근무가 늘었다 (73개)
# · 같은 근무 이어가기 +15 → +80 — 묶음을 길게 (하루짜리 근무 51 → 19~20개)
# · 연속 휴일 +30 → +60 · 퐁당퐁당 -20 → -150 · 단독 나이트 -200 → -400
_SHAPE_SCORES = [
    ("specific_shift",   {"shift_code": "생", "condition": "female_only"}, 1000, 0),
    ("transition",       {"from": "day", "to": "evening"}, 20, 0),
    ("transition",       {"from": "evening", "to": "night"}, 20, 0),
    ("consecutive_same", {"period": "day"}, 15, 80),
    ("consecutive_same", {"period": "evening"}, 15, 80),
    ("consecutive_same", {"period": "night"}, 15, 80),
    ("consecutive_same", {"period": "rest"}, 30, 60),
    ("pattern",          {"pattern": ["work", "rest_leave", "work"]}, -20, -150),
    ("pattern",          {"pattern": ["non_night", "night", "non_night"]}, -200, -400),
]
# 쉬고 나서 역방향 — 바로 다음 날의 역방향(저녁→낮 등)은 금지지만, 하루 쉬고 거꾸로 가는 것은 감점이 없었다 (쉬고 역방향 19 → 7개)
_BACK_REST_RULES = [
    ("쉬고 나서 역방향 (저녁→휴무→낮)",   "pattern", json.dumps({"pattern": ["evening", "rest_leave", "day"]}), -100, 1, 21),
    ("쉬고 나서 역방향 (야간→휴무→저녁)", "pattern", json.dumps({"pattern": ["night", "rest_leave", "evening"]}), -100, 1, 22),
]


# 고르게 · 5일 연속 (결정 1-107 · 1-109) — '같은 근무 이어가기'(+80)는 길수록 점수를 줘, 한 사람을 한 달 내내 낮(또는 저녁)에 두거나
# 같은 근무를 닷새 잇는 것이 가장 유리했다. 실제 12월: 낮−저녁 차이 합 56 → 88~110(낮 15·저녁 3), 같은 근무 5일 연속 10곳.
# · 낮·저녁 고르게 — 한 사람의 그 달 낮·저녁 차이가 4를 넘는 만큼 -100 (차이 합 88 → 42, 한 사람 최대 12 → 4)
# · 같은 근무 5일 연속(낮·저녁) -300 · 5일 연속 근무 -100 (같은 근무 5일 연속 10 → 5)
_EVEN_RULES = [
    ("낮·저녁 고르게",            "shift_balance", json.dumps({"tolerance": 4}), -100, 1, 23),
    ("같은 근무 5일 연속 (낮)",   "pattern", json.dumps({"pattern": ["day"] * 5}), -600, 1, 24),
    ("같은 근무 5일 연속 (저녁)", "pattern", json.dumps({"pattern": ["evening"] * 5}), -600, 1, 25),
    ("5일 연속 근무",             "pattern", json.dumps({"pattern": ["work"] * 5}), -100, 1, 26),
]


# 하나씩 넘어가기 줄이기 (결정 1-110) — 낮→저녁→야간을 하루씩 넘어가는 사흘에 감점을 두고, 퐁당퐁당과 쉬고 나서 역방향을 더 크게 깎는다.
# 1시간짜리 14개 조건을 견준 것 가운데 사전입력을 더 풀지 않으면서(3칸 그대로) 나아진 유일한 조합: 쉬고 나서 역방향 12 → 8, 1오프 48 → 45,
# 풀이가 끝나는 시간 55분 → 32분. 대가는 하루짜리 근무 30 → 33, 단독 야간 8 → 9.
# (같은 근무 5일 감점을 -600 · -1000 으로 올리거나 고르게를 더 세게 건 조합은 1시간에 풀이가 끝나지 않거나 야간 0회인 사람이 생겼다)
_STEP_SCORES = [
    ("pattern", {"pattern": ["work", "rest_leave", "work"]}, -150, -300),
    ("pattern", {"pattern": ["evening", "rest_leave", "day"]}, -100, -300),
    ("pattern", {"pattern": ["night", "rest_leave", "evening"]}, -100, -300),
]
_STEP_RULES = [
    ("하나씩 넘어가기 (낮→저녁→야간)", "pattern", json.dumps({"pattern": ["day", "evening", "night"]}), -200, 1, 27),
]


# 같은 근무 5일 연속 -300 → -600 (결정 1-127) — 낮 다섯 날이면 '같은 근무 이어가기' 보상이 네 번(+320) 붙어 -300 을 지운다.
# 실제 12월(CP-SAT 10분): 6곳 → 5곳, 1오프 · 단독 야간은 그대로. 보상을 +40 으로 줄이는 쪽은 한 곳도 줄이지 못했다.
_FIVE_SAME_SCORES = [
    ("pattern", {"pattern": ["day"] * 5}, -300, -600),
    ("pattern", {"pattern": ["evening"] * 5}, -300, -600),
]


def _migrate_five_same(conn: sqlite3.Connection):
    """같은 근무 5일 연속 감점을 앞 기본값(-300) 그대로 둔 DB 만 -600 으로 한 번 올린다 (PRAGMA user_version 9, 결정 1-127).
    사람이 고친 값 · 지운 규칙은 건드리지 않는다."""
    if conn.execute("PRAGMA user_version").fetchone()[0] >= 9:
        return
    for rid, rtype, params, score in conn.execute("SELECT id, rule_type, params, score FROM scoring_rules").fetchall():
        p = json.loads(params or "{}")
        for st, sp, old, new in _FIVE_SAME_SCORES:
            if st == rtype and sp == p and score == old:
                conn.execute("UPDATE scoring_rules SET score=? WHERE id=?", (new, rid))
    conn.execute("PRAGMA user_version = 9")


def _migrate_step_scores(conn: sqlite3.Connection):
    """'하나씩 넘어가기 줄이기' 배점으로 한 번 옮긴다 (PRAGMA user_version 8, 결정 1-110) — 앞 기본값 그대로인 규칙만 새 값으로 바꾸고,
    낮→저녁→야간 패턴 규칙은 같은 조건이 없을 때만 넣는다. 사람이 고친 값·지운 규칙은 건드리지 않는다."""
    if conn.execute("PRAGMA user_version").fetchone()[0] >= 8:
        return
    rows = conn.execute("SELECT id, rule_type, params, score FROM scoring_rules").fetchall()
    for rid, rtype, params, score in rows:
        p = json.loads(params or "{}")
        for st, sp, old, new in _STEP_SCORES:
            if st == rtype and sp == p and score == old:
                conn.execute("UPDATE scoring_rules SET score=? WHERE id=?", (new, rid))
    have = [json.loads(r[2] or "{}") for r in rows if r[1] == "pattern"]
    for rule in _STEP_RULES:
        if json.loads(rule[2]) not in have:
            conn.execute(
                "INSERT INTO scoring_rules (name, rule_type, params, score, enabled, sort_order) VALUES (?,?,?,?,?,?)", rule)
    conn.execute("PRAGMA user_version = 8")


def _migrate_even_rules(conn: sqlite3.Connection):
    """'낮·저녁 고르게'와 5일 연속 감점 셋을 한 번만 넣는다 (PRAGMA user_version 7) — 같은 종류·조건의 규칙이 이미 있으면 넣지 않고,
    사용자가 지운 규칙을 다음 실행 때 되살리지 않는다."""
    if conn.execute("PRAGMA user_version").fetchone()[0] >= 7:
        return
    have = [(r[0], json.loads(r[1] or "{}")) for r in conn.execute("SELECT rule_type, params FROM scoring_rules").fetchall()]
    for rule in _EVEN_RULES:
        same = (lambda t, p: t == "shift_balance") if rule[1] == "shift_balance" else (lambda t, p, q=json.loads(rule[2]): t == "pattern" and p == q)
        if not any(same(t, p) for t, p in have):
            conn.execute(
                "INSERT INTO scoring_rules (name, rule_type, params, score, enabled, sort_order) VALUES (?,?,?,?,?,?)", rule)
    conn.execute("PRAGMA user_version = 7")


def _migrate_shape_scores(conn: sqlite3.Connection):
    """감점 위주 기본 배점으로 한 번 옮긴다 (PRAGMA user_version 6, 결정 1-103) — 옛 기본값 그대로인 규칙만 새 값으로 바꾸고,
    '쉬고 나서 역방향' 두 규칙은 같은 조건의 규칙이 없을 때만 넣는다. 사람이 고친 값·끈 규칙·지운 규칙은 건드리지 않는다."""
    if conn.execute("PRAGMA user_version").fetchone()[0] >= 6:
        return
    rows = conn.execute("SELECT id, rule_type, params, score FROM scoring_rules").fetchall()
    for rid, rtype, params, score in rows:
        p = json.loads(params or "{}")
        for st, sp, old, new in _SHAPE_SCORES:
            if st == rtype and sp == p and score == old:
                conn.execute("UPDATE scoring_rules SET score=? WHERE id=?", (new, rid))
    have = [json.loads(r[2] or "{}") for r in rows if r[1] == "pattern"]
    for rule in _BACK_REST_RULES:
        if json.loads(rule[2]) not in have:
            conn.execute(
                "INSERT INTO scoring_rules (name, rule_type, params, score, enabled, sort_order) VALUES (?,?,?,?,?,?)", rule)
    conn.execute("PRAGMA user_version = 6")


def _migrate_two_month_night_count(conn: sqlite3.Connection):
    """두 달 합산 야간 한도를 옛 기본값(11)으로 둔 DB 만 10 으로 한 번 내린다 (PRAGMA user_version 4, 결정 1-99) —
    수면오프가 합산 11회부터 생긴다(전에는 12회로 알고 11까지 허용했다). 사람이 고친 값과, 내린 뒤 되돌린 값은 그대로 둔다."""
    if conn.execute("PRAGMA user_version").fetchone()[0] >= 4:
        return
    conn.execute("UPDATE rules SET value='10' WHERE key='maxNightTwoMonthCount' AND value='11'")
    conn.execute("PRAGMA user_version = 4")


def _migrate_single_night_score(conn: sqlite3.Connection):
    """단독 나이트 감점을 처음 값(-10)으로 두고 있는 DB 만 새 기본값으로 한 번 올린다 (PRAGMA user_version 2, 결정 1-76).
    사람이 고친 값·끈 규칙·지운 규칙은 건드리지 않고, 올린 뒤 -10 으로 되돌린 것도 다시 바꾸지 않는다."""
    if conn.execute("PRAGMA user_version").fetchone()[0] >= 2:
        return
    conn.execute(
        "UPDATE scoring_rules SET score=? WHERE rule_type='pattern' AND params LIKE '%non_night%' AND score=?",
        (_SINGLE_NIGHT_RULE[3], _SINGLE_NIGHT_OLD_SCORE),
    )
    conn.execute("PRAGMA user_version = 2")


# ── Scoring Rules CRUD ────────────────────────────────────────────────────────

def list_scoring_rules() -> List[Dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM scoring_rules ORDER BY sort_order, id"
        ).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            d["params"] = json.loads(d["params"])
            d["enabled"] = bool(d["enabled"])
            d["score"] = _int_score(d["score"])
            result.append(d)
        return result


def _int_score(v) -> int:
    """배점은 정수 — 예전 저장 경로가 소수(-0.5)·빈칸을 그대로 넣어, 읽을 때 ScoringRule 검증이 모든 생성을 500 으로 막았다."""
    try:
        return int(round(float(v)))
    except (TypeError, ValueError, OverflowError):
        return 0


def save_scoring_rule(
    name: str, rule_type: str, params: dict, score: int,
    enabled: bool, sort_order: int, rule_id: Optional[int] = None
) -> int:
    with get_conn() as conn:
        if rule_id:
            conn.execute("""
                UPDATE scoring_rules
                SET name=?, rule_type=?, params=?, score=?, enabled=?, sort_order=?
                WHERE id=?
            """, (name, rule_type, json.dumps(params), score, 1 if enabled else 0, sort_order, rule_id))
            return rule_id
        else:
            cur = conn.execute("""
                INSERT INTO scoring_rules (name, rule_type, params, score, enabled, sort_order)
                VALUES (?,?,?,?,?,?)
            """, (name, rule_type, json.dumps(params), score, 1 if enabled else 0, sort_order))
            return cur.lastrowid


def delete_scoring_rule(rule_id: int) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM scoring_rules WHERE id=?", (rule_id,))


# ── 배점 프리셋 (결정 1-78) — 지금 배점 규칙 전체를 이름 붙여 병동 DB 에 남기고, 불러오면 규칙 전체를 그것으로 바꾼다 ──

def _replace_scoring_rules(conn: sqlite3.Connection, rules: List[Dict]) -> None:
    conn.execute("DELETE FROM scoring_rules")
    conn.executemany(
        "INSERT INTO scoring_rules (name, rule_type, params, score, enabled, sort_order) VALUES (?,?,?,?,?,?)",
        [(r["name"], r["rule_type"], json.dumps(r.get("params") or {}), _int_score(r.get("score")),
          1 if r.get("enabled", True) else 0, int(r.get("sort_order") or 0)) for r in rules],
    )


def reset_scoring_rules() -> None:
    """배점 규칙을 앱의 기본값(새 병동이 받는 것 — _seed_scoring_rules)으로 되돌린다. 프리셋은 그대로."""
    with get_conn() as conn:
        conn.execute("DELETE FROM scoring_rules")
        _seed_scoring_rules(conn)


def list_scoring_presets() -> List[Dict]:
    with get_conn() as conn:
        rows = conn.execute("SELECT name, rules, saved_at FROM scoring_presets ORDER BY saved_at DESC, name").fetchall()
    return [{"name": r["name"], "saved_at": r["saved_at"], "count": len(json.loads(r["rules"] or "[]"))} for r in rows]


def save_scoring_preset(name: str) -> None:
    """지금 배점 규칙 전체를 이 이름으로 — 같은 이름이 있으면 덮어쓴다."""
    rules = [{k: r[k] for k in ("name", "rule_type", "params", "score", "enabled", "sort_order")} for r in list_scoring_rules()]
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO scoring_presets (name, rules, saved_at) VALUES (?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET rules=excluded.rules, saved_at=excluded.saved_at",
            (name, json.dumps(rules, ensure_ascii=False), datetime.now().isoformat(timespec="seconds")),
        )


def apply_scoring_preset(name: str) -> bool:
    with get_conn() as conn:
        row = conn.execute("SELECT rules FROM scoring_presets WHERE name=?", (name,)).fetchone()
        if not row:
            return False
        _replace_scoring_rules(conn, json.loads(row["rules"] or "[]"))
    return True


def delete_scoring_preset(name: str) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM scoring_presets WHERE name=?", (name,))


# ── 내부 헬퍼 ───────────────────────────────────────────────────────────────

def _nurse_row_to_dict(row: sqlite3.Row) -> Dict:
    d = dict(row)

    def _json(key, default):
        # 손상된 JSON 컬럼 하나가 간호사 목록 전체(=앱 전체)를 죽이지 않도록 방어
        try:
            return json.loads(d.get(key) or default)
        except (json.JSONDecodeError, TypeError):
            return json.loads(default)

    return {
        "id": d["id"],
        "name": d["name"],
        "group": d["grp"],
        "gender": d["gender"],
        "capable_shifts": _json("capable_shifts", "[]"),
        "is_night_shift": bool(d["is_night_shift"]),
        "seniority": d["seniority"],
        "wishes": _json("wishes", "{}"),
        "juhu_day": d.get("juhu_day"),           # None or 0-6
        "juhu_auto_rotate": bool(d.get("juhu_auto_rotate", 1)),
        "night_months": _json("night_months", "{}"),
        "is_trainee": d.get("is_trainee") in (1, "1", True),
        "training_end_date": d.get("training_end_date"),
        "preceptor_id": d.get("preceptor_id"),
        "start_date": d.get("start_date"),
        "end_date": d.get("end_date"),
        "is_pregnant": d.get("is_pregnant") in (1, "1", True),
        "pregnancy": _json("pregnancy", "{}"),
        "shift_prefs": _json("shift_prefs", "{}"),
    }

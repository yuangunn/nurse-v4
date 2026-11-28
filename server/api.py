from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, StreamingResponse
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional
import json
import math
import queue
import logging
import traceback
import threading

from . import solver_progress  # solver-agnostic progress/cancel registry

logger = logging.getLogger(__name__)

from . import database as db
from . import profiles as prof
from .models import GenerateRequest, ScheduleSave, ScoringRule, Nurse, Rules
from .scheduler import NurseScheduler

# ── 현재 활성 프로필 ──────────────────────────────────────────────────────────
_current_profile_id: Optional[str] = None
_current_profile_password: Optional[str] = None
# 프로필 열기·닫기·만들기·지우기·비밀번호를 한 줄로 — 겹치면(앱을 끌 때 창과 main 이 함께 닫기 등)
# 서로의 암호화·profiles.json 쓰기를 덮는다
_profile_lock = threading.Lock()

# ── HiGHS 인스턴스 추적 (중지 기능용) ────────────────────────────────────────
# PuLP의 HiGHS 솔버가 내부적으로 생성하는 highspy.Highs 인스턴스를 가로채
# cancelSolve() 호출과 mip_gap 캡처를 가능하게 함.
_solve_lock = threading.Lock()
_last_mip_gap: Optional[float] = None
_log_queue: queue.Queue = solver_progress.log_queue  # 생성을 시작할 때 solver_progress 가 비운다
# 마지막 생성 결과 (새로고침 복구용) — profile_id·year·month 를 달아 지금 열린 병동의 것만 돌려준다
# (병동 사이에 넘어가 다른 병동 화면에 그 표가 '저장됨'으로 깔렸다)
_last_generate_result: Optional[dict] = None
_generating_profile_id: Optional[str] = None  # 지금 도는 생성의 병동

try:
    import highspy as _highspy_mod
    _OrigHighs = _highspy_mod.Highs

    class _HighsAdapter:
        """solver_progress 어댑터 — HiGHS 라이브 인스턴스 래핑 (cancel/progress).

        진행은 MIP 콜백이 남긴 값(snap)으로 — highspy 1.8 의 getInfoValue 는 풀이가 끝나야 갱신돼, 도중엔 지난 값을
        돌려줬다(앱의 진행 줄이 20분 내내 '조건을 정리하는 중', 2026-10-19)."""
        def __init__(self, highs, snap, fingerprint=None):
            self._h = highs
            self._snap = snap
            self._fp = fingerprint     # 이어 찾기 중일 때만 — 앞 실행과 같은 모델이면 진행 차이에 앞 하한을 합친다

        def cancel(self):
            try:
                self._h.cancelSolve()
            except Exception:
                pass

        def progress(self) -> dict:
            import math
            out = {"gap_percent": None, "nodes": 0, "has_solution": False, "is_running": True}
            s = dict(self._snap)
            gap, primal, dual = s.get("gap"), s.get("primal"), s.get("dual")
            if gap is not None and primal is not None and math.isfinite(gap) and math.isfinite(primal):
                out["gap_percent"] = round(gap * 100, 2)
                out["has_solution"] = True
                if dual is not None and math.isfinite(dual):
                    out["primal"], out["dual"] = primal, dual    # 감점 점수 — 이어 찾기 진행이 앞 하한과 합친다
                    out["fingerprint"] = self._fp
            out["nodes"] = int(s.get("nodes") or 0)
            return out

    # 솔버 로그 패턴 → 사용자 행동 힌트 (run당 키별 1회만)
    import re as _re
    _LOG_HINTS = [
        (_re.compile(r"Presolve\s*:?.*[Ii]nfeasible"), "presolve_infeasible",
         "💡 전처리에서 모순 감지 — 사전입력끼리 충돌일 가능성이 높습니다. 실패 시 '정밀 충돌 분석'을 실행해 보세요."),
        (_re.compile(r"kTimeLimit|[Tt]ime limit reached"), "time_limit",
         "💡 시간 제한 도달 — 현재 해는 표시된 gap% 이내의 품질입니다."),
        (_re.compile(r"kInterrupt"), "interrupted",
         "💡 중지 신호로 탐색이 종료되었습니다."),
    ]

    def _start_partial_watch(h, builder, snap):
        """찾는 도중의 표 (결정 1-97) — HiGHS 가 더 나은 답을 낼 때마다 파일 끝에 덧붙이게 하고(mip_improving_solution_file),
        그 파일을 지켜보다 새 답이 다 적히면 표로 바꿔 SSE 로 보낸다. 끝낼 때 부를 함수를 돌려준다.
        콜백(cbMipImprovingSolution)이 주는 답은 줄인 문제의 값이라 쓸 수 없다 — 파일의 답만 원래 변수 차례다 (highspy 1.8.1)."""
        if builder is None:
            return lambda: None
        import os, tempfile, threading, time as _time
        try:
            fd, path = tempfile.mkstemp(prefix="nsv4-sol-", suffix=".txt")
            os.close(fd)
            h.setOptionValue("mip_improving_solution_file", path)
            ncol = int(h.getNumCol())
        except Exception:
            return lambda: None
        stop = threading.Event()

        def last_block(text):
            """파일에 새로 적힌 글에서 마지막으로 **다 적힌** 답 — (목적값, 값들). 없으면 None."""
            i = text.rfind("Objective ")
            while i >= 0:
                lines = text[i:].split("\n")
                vals = [0.0] * ncol
                seen = 0
                for ln in lines[1:]:
                    if ln.startswith("C"):
                        k, _, v = ln[1:].partition(" ")
                        try:
                            vals[int(k)] = float(v)
                            seen += 1
                        except (ValueError, IndexError):
                            break
                if seen >= ncol:
                    try:
                        return float(lines[0].split()[1]), vals
                    except (ValueError, IndexError):
                        return None, vals
                i = text.rfind("Objective ", 0, i)      # 마지막 것이 아직 적히는 중 — 그 앞의 것
            return None

        def watch():
            offset, last_emit = 0, None      # 첫 표는 바로 보낸다 (단조 시계는 0 에서 시작할 수 있다)
            while not stop.wait(0.7):
                try:
                    size = os.path.getsize(path)
                    if size <= offset or (last_emit is not None and _time.monotonic() - last_emit < solver_progress.PARTIAL_MIN_GAP_SEC):
                        continue
                    with open(path, "r") as f:
                        f.seek(offset)
                        text = f.read()
                    got = last_block(text)
                    if not got:
                        continue
                    offset = size
                    table = builder(got[1])
                    import math
                    gap = snap.get("gap")
                    table["objective"] = got[0]
                    # 사전입력 지키기 단계(keep)의 차이는 다른 목적식의 것이라 싣지 않는다
                    table["mip_gap_percent"] = (round(gap * 100, 2) if gap is not None and math.isfinite(gap)
                                                and table.get("stage") not in ("keep", "priority") else None)
                    unit = solver_progress.score_unit()        # 합쳐 푸는 풀이 — 솔버의 차이는 배점의 것이 아니다 (결정 1-106)
                    if unit:
                        table["score_unit"] = unit
                        table["mip_gap_percent"] = None
                    solver_progress.push_table(table)
                    last_emit = _time.monotonic()
                except Exception as e:      # 표를 못 보내도 풀이는 계속된다
                    logger.debug("partial table skipped: %s", e)

        th = threading.Thread(target=watch, name="nsv4-partial", daemon=True)
        th.start()

        def finish():
            stop.set()
            th.join(timeout=2)
            try:
                os.unlink(path)
            except OSError:
                pass
        return finish

    class _TrackableHighs(_OrigHighs):
        def run(self):
            global _last_mip_gap, _log_queue
            # 큐 초기화 (이전 실행 잔여 로그 제거)
            while not _log_queue.empty():
                try: _log_queue.get_nowait()
                except Exception: break
            # 로그 콜백 등록 — 솔버 출력을 큐에 적재
            # highspy 1.8+: cbLogging.subscribe(fn) — event.message로 로그 수신
            _hinted = set()

            def _on_log(event):
                msg = getattr(event, "message", "")
                if msg and msg.strip():
                    _log_queue.put({"type": "log", "msg": msg.rstrip()})
                    for rx, key, hint in _LOG_HINTS:
                        if key not in _hinted and rx.search(msg):
                            _hinted.add(key)
                            _log_queue.put({"type": "hint", "msg": hint})
            try:
                self.cbLogging.subscribe(_on_log)
            except Exception:
                pass
            # 진행 — MIP 로그 줄·더 나은 답마다 콜백이 지금 값을 넘긴다 (output_flag 가 켜져 있어야 로그 콜백이 온다)
            snap: dict = {}

            def _on_mip(event):
                d = event.data_out
                snap.update(gap=float(d.mip_gap), primal=float(d.mip_primal_bound), dual=float(d.mip_dual_bound),
                            nodes=int(d.mip_node_count))
            try:
                self.cbMipLogging.subscribe(_on_mip)
                self.cbMipImprovingSolution.subscribe(_on_mip)
            except Exception:
                pass
            self.setOptionValue("output_flag", True)
            # HandleUserInterrupt=True 필수: 이 플래그가 있어야 cancelSolve()가
            # MIP 인터럽트 콜백을 활성화하여 솔버를 실제로 중단할 수 있음
            self.HandleUserInterrupt = True
            fp = None
            if solver_progress.prev_fingerprint():          # 이어 찾기 중 — 이 모델이 앞 실행과 같은지 (진행 차이 합치기)
                try:
                    from .scheduler import highs_fingerprint
                    fp = highs_fingerprint(self)
                except Exception:
                    pass
            _hadapter = _HighsAdapter(self, snap, fp)
            solver_progress.register(_hadapter)
            _partial_stop = _start_partial_watch(self, solver_progress.take_partial_builder(), snap)
            try:
                result = super().run()
                return result
            finally:
                _partial_stop()
                try:
                    status, gap = super().getInfoValue("mip_gap")
                    if status.value == 0:  # kOk
                        _last_mip_gap = float(gap)
                except Exception:
                    pass
                solver_progress.unregister(_hadapter)

    _highspy_mod.Highs = _TrackableHighs
except ImportError:
    pass  # highspy 없으면 패스 (cancel/gap 기능 비활성화)

app = FastAPI(title="NurseScheduler v3")

# 정적 파일 서빙 (frontend/ 하위 css, js, lib)
_frontend_dir = Path(__file__).resolve().parent.parent / "frontend"
for _subdir in ("css", "js", "lib", "fonts", "assets"):
    _sub_path = _frontend_dir / _subdir
    if _sub_path.exists():
        app.mount(f"/{_subdir}", StaticFiles(directory=str(_sub_path)), name=_subdir)


# 이 서버는 이 컴퓨터의 앱 화면만 쓴다 — 웹페이지가 보낸 요청(CSRF)이나 DNS 리바인딩으로 다른 사이트가 열린 병동을
# 닫거나 지우거나 내려받지 못하게, Host 는 127.0.0.1·localhost 만, 바꾸는 요청의 Origin 도 같은 곳만 (리뷰 2026-10-21).
# testserver = FastAPI TestClient
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "testserver"}


def _host_of(value: str) -> str:
    v = (value or "").strip().lower()
    if v.startswith("["):                      # [::1]:5757
        return v[1:v.find("]")] if "]" in v else v
    return v.rsplit(":", 1)[0] if v.count(":") == 1 else v


@app.middleware("http")
async def _local_only(request, call_next):
    from fastapi.responses import JSONResponse
    from urllib.parse import urlparse
    if _host_of(request.headers.get("host", "")) not in _LOCAL_HOSTS | {"::1"}:
        return JSONResponse(status_code=403, content={"detail": "이 컴퓨터의 앱 화면에서만 쓸 수 있습니다."})
    origin = request.headers.get("origin")
    if origin and request.method not in ("GET", "HEAD", "OPTIONS"):
        if (urlparse(origin).hostname or "").lower() not in _LOCAL_HOSTS | {"::1"}:
            return JSONResponse(status_code=403, content={"detail": "다른 사이트에서 온 요청은 받지 않습니다."})
    return await call_next(request)


@app.middleware("http")
async def _profile_guard(request, call_next):
    """화면이 연 병동(X-Profile 머리줄)과 서버가 연 병동이 다르면 받지 않는다.
    서버가 다시 시작되면 병동이 닫히는데, 열려 있던 화면은 모르고 계속 요청해 기본 DB(다른 명부)를 읽고 썼다 —
    화면의 사전입력·근무표가 명부와 어긋나 빈 표로 보였다. 머리줄이 없는 요청(병동 고르는 화면·테스트)은 그대로 받는다."""
    from fastapi.responses import JSONResponse
    from urllib.parse import unquote
    want = request.headers.get("x-profile")
    path = request.url.path
    if want and path.startswith("/api/") and not path.startswith("/api/profiles") and unquote(want) != (_current_profile_id or ""):
        return JSONResponse(status_code=409, content={"code": "profile_closed", "detail": "병동(프로필)이 닫혀 있습니다 — 다시 열어 주세요."})
    return await call_next(request)


# 개발 중 stylesheet/script 캐시로 인한 stale UI 방지 — 정적 파일에 no-cache
@app.middleware("http")
async def _no_cache_static(request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path.startswith(("/css/", "/js/", "/lib/", "/fonts/", "/assets/")) or path == "/":
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        # ETag / Last-Modified 제거 — 브라우저 304 conditional 응답 차단
        for h in ("etag", "last-modified"):
            if h in response.headers:
                del response.headers[h]
    return response


@app.on_event("startup")
def startup():
    prof.init_default_profiles()
    # 기본 DB 초기화 (프로필 전환 전 폴백) — 켜질 때 열린 프로필은 없다
    db.open_db(None)
    db.init_db()
    # 직전 비정상 종료로 남은 게스트 임시 DB 정리
    try:
        guest_db = prof._db_path_for_profile("_guest_temp")
        if guest_db.exists():
            guest_db.unlink()
    except Exception:
        pass


@app.on_event("shutdown")
def shutdown():
    """서버 종료 시 열린 프로필을 닫아 재암호화 보장 (graceful 종료 경로)."""
    with _profile_lock:
        try:
            _close_current()
        except Exception:
            pass


# ── 프로필 API ────────────────────────────────────────────────────────────────

def _close_current():
    """열린 프로필을 닫는다 (_profile_lock 안에서) — DB 접근부터 막고 쓰는 중인 요청을 기다린 뒤 재암호화.
    돌던 생성은 멈추지 않는다 — 새로고침(F5)으로 닫혀도 같은 병동을 다시 열면 결과를 이어 받는다(새로고침 복구).
    닫힌 동안 끝난 생성의 이력 쓰기는 ProfileClosed 로 거부된다."""
    global _current_profile_id, _current_profile_password
    if _current_profile_id:
        db.close_db()
        prof.close_profile(_current_profile_id, _current_profile_password or "")
        _current_profile_id = None
        _current_profile_password = None


@app.exception_handler(db.ProfileClosed)
def _profile_closed(request, exc):
    """닫힌 프로필 화면에서 온 요청 — 알림에 '다시 열어 주세요'가 뜨게 (500 대신)."""
    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.get("/api/profiles")
def get_profiles():
    return {
        "profiles": prof.list_profiles(),
        "has_master_password": prof.has_master_password(),
        "current_profile": _current_profile_id,
    }


@app.post("/api/profiles/create")
def create_profile(body: dict):
    profile_id = body.get("id", "").strip()
    name = body.get("name", "").strip()
    password = body.get("password", "")
    is_guest = body.get("is_guest", False)
    if not profile_id or not name:
        raise HTTPException(400, "프로필 ID와 이름을 입력해주세요.")
    # 예시 병동을 연 채 '이 자료로 내 병동 만들기' — 그 DB 를 새 병동으로 옮긴다 (결정 1-128)
    copy_from = str(prof._db_path_for_profile("_guest_temp")) if body.get("from_guest") and _current_profile_id == "guest" else None
    with _profile_lock:
        result = prof.create_profile(profile_id, name, password, is_guest, copy_from=copy_from)
    if not result.get("ok"):
        raise HTTPException(400, result.get("error", "프로필 생성 실패"))
    return result


@app.post("/api/profiles/open")
def open_profile(body: dict):
    global _current_profile_id, _current_profile_password
    profile_id = body.get("id", "")
    password = body.get("password", "")

    # 마스터 비밀번호 확인
    if prof.has_master_password():
        master_pw = body.get("master_password", "")
        if not master_pw:
            return {"ok": False, "need_master_password": True,
                    "error": "마스터 비밀번호를 입력해주세요."}
        if not prof.verify_master_password(master_pw):
            return {"ok": False, "error": "마스터 비밀번호가 틀렸습니다."}

    with _profile_lock:
        # 대상 프로필을 먼저 검증·복호화하고, 성공했을 때에만 현재 프로필을 닫는다 — 틀리면 지금 프로필은 열린 그대로.
        # 같은 프로필을 다시 열면(새로고침) 닫지 않고 이어 쓴다 (예전엔 먼저 닫은 뒤에야 비밀번호를 봐서, 틀리면
        # 닫힌 병동 화면의 다음 요청이 빈 스텁 DB를 만들었다).
        result = prof.open_profile(profile_id, password)
        if not result.get("ok"):
            return result

        if _current_profile_id != profile_id:
            _close_current()

        # DB 경로 전환
        db.open_db(result["db_path"])
        _current_profile_id = profile_id
        _current_profile_password = password if not result.get("is_guest") else ""
        db.init_db(seed_nurses=bool(result.get("is_guest")))    # 예시 간호사는 예시 병동에만 (결정 1-128)

        # 한 번 열릴 때 유령 간호사 참조 정리 (과거 데이터 호환)
        try:
            removed = db.cleanup_orphan_nurse_refs()
            if removed:
                print(f"[cleanup] {removed} orphan nurse references removed from saved data")
        except Exception as e:
            print(f"[cleanup] failed: {e}")

    return {"ok": True, "profile_id": profile_id,
            "is_guest": result.get("is_guest", False)}


@app.post("/api/profiles/close")
def close_profile():
    with _profile_lock:
        _close_current()
    return {"ok": True}


@app.delete("/api/profiles/{profile_id}")
def delete_profile(profile_id: str):
    global _current_profile_id, _current_profile_password
    with _profile_lock:
        # 현재 열린 프로필이면 먼저 close 상태로 전환 (삭제 중 암호화 시도 방지) — DB 접근도 막는다
        # (안 막으면 늦은 요청이 지운 자리에 빈 스텁 DB를 만들었다)
        if _current_profile_id == profile_id:
            db.close_db()
            _current_profile_id = None
            _current_profile_password = None
        result = prof.delete_profile(profile_id)
    if not result.get("ok"):
        raise HTTPException(400, result.get("error"))
    return result


@app.post("/api/profiles/change-password")
def change_profile_password(body: dict):
    profile_id = body.get("id", "")
    old_password = body.get("old_password", "")
    new_password = body.get("new_password", "")
    force_reset = body.get("force_reset", False)
    if force_reset:
        # 개발자 모드: 비밀번호 강제 초기화 (제거)
        # 마스터 비밀번호가 설정돼 있으면 검증 — 무인증 강제 초기화 방지
        if prof.has_master_password():
            if not prof.verify_master_password(body.get("master_password", "")):
                raise HTTPException(403, "마스터 비밀번호가 필요합니다.")
        with _profile_lock:
            result = prof.force_reset_password(profile_id)
        if not result.get("ok"):
            raise HTTPException(400, result.get("error"))
        return result
    if not new_password:
        raise HTTPException(400, "새 비밀번호를 입력해주세요.")
    global _current_profile_password
    with _profile_lock:
        is_open = _current_profile_id == profile_id
        if is_open:
            # 바꾸는 동안 평문을 암호화해 지웠다 되살린다 — 그 사이 요청은 막고, 쓰는 중이면 기다린다
            path = db.get_db_path()
            db.close_db()
        try:
            result = prof.change_password(profile_id, old_password, new_password, is_open=is_open)
        finally:
            if is_open:
                db.open_db(path)
        # 현재 열린 프로필이면 비밀번호 업데이트
        if is_open and result.get("ok"):
            _current_profile_password = new_password
    if not result.get("ok"):
        raise HTTPException(400, result.get("error"))
    return result


@app.post("/api/profiles/master-password")
def set_master_password(body: dict):
    action = body.get("action", "set")
    if action == "set":
        password = body.get("password", "")
        if not password:
            raise HTTPException(400, "비밀번호를 입력해주세요.")
        # 이미 있으면 지금 마스터를 확인한다 (remove 와 같게) — 모르는 사람이 덮어써 열기·초기화 관문을 지났다
        if prof.has_master_password() and not prof.verify_master_password(body.get("current_password", "")):
            raise HTTPException(400, "현재 마스터 비밀번호가 틀렸습니다.")
        prof.set_master_password(password)
        return {"ok": True}
    elif action == "remove":
        current = body.get("current_password", "")
        if prof.has_master_password() and not prof.verify_master_password(current):
            raise HTTPException(400, "현재 마스터 비밀번호가 틀렸습니다.")
        prof.remove_master_password()
        return {"ok": True}
    elif action == "verify":
        password = body.get("password", "")
        return {"ok": prof.verify_master_password(password)}
    raise HTTPException(400, "알 수 없는 action")


# ── 개발자 API ────────────────────────────────────────────────────────────────

@app.get("/api/dev/cpsat-selftest")
def dev_cpsat_selftest():
    """CP-SAT(ortools)가 번들 환경에서 임포트·풀이되는지 셀프테스트.
    Phase 0 오프라인 번들 게이트 검증용 — 번들된 exe에서 호출해 ortools 네이티브
    libs가 올바로 실렸는지 확인한다. (ortools는 런타임 네트워크를 쓰지 않음.)"""
    try:
        from ortools.sat.python import cp_model
        m = cp_model.CpModel()
        xs = [m.NewBoolVar(f"x{i}") for i in range(5)]
        m.Add(sum(xs) == 2)
        s = cp_model.CpSolver()
        st = s.Solve(m)
        ok = st in (cp_model.OPTIMAL, cp_model.FEASIBLE)
        return {
            "ok": ok,
            "sum": sum(int(s.Value(x)) for x in xs) if ok else None,
            "ortools_status": int(st),
        }
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


@app.get("/api/dev/highs-selftest")
def dev_highs_selftest():
    """HiGHS(highspy)가 번들 환경에서 실리고 풀리는지 셀프테스트 — cpsat-selftest 의 짝.
    맨 위 `import highspy` 는 ImportError 를 삼키므로 엔진 라이브러리가 빠져도 서버는 켜진다.
    macOS 빌드(build-mac.sh)가 끝에 두 셀프테스트를 불러 확인한다 (2026-10-15)."""
    if not solver_progress.try_begin():
        return {"ok": False, "error": "생성이 진행 중입니다"}
    try:
        import pulp
        p = pulp.LpProblem("selftest", pulp.LpMaximize)
        xs = [pulp.LpVariable(f"x{i}", cat="Binary") for i in range(5)]
        p += pulp.lpSum(xs)
        p += pulp.lpSum(xs) <= 2
        p.solve(pulp.HiGHS(msg=False))
        ok = pulp.LpStatus[p.status] == "Optimal"
        return {"ok": ok, "sum": int(round(pulp.value(p.objective))) if ok else None,
                "status": pulp.LpStatus[p.status]}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    finally:
        solver_progress.end()


@app.get("/api/dev/info")
def dev_info():
    """현재 DB 경로, 크기, 간호사 수"""
    import os
    db_path = db.get_db_path()
    size_bytes = os.path.getsize(db_path) if os.path.exists(db_path) else 0
    if size_bytes < 1024:
        size_str = f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        size_str = f"{size_bytes / 1024:.1f} KB"
    else:
        size_str = f"{size_bytes / 1024 / 1024:.1f} MB"
    nurses = db.get_nurses()
    return {"path": db_path, "size": size_str, "nurses": len(nurses)}


@app.post("/api/dev/reset-seed")
def dev_reset_seed():
    """예시 데이터(18명) 재생성 — 저장된 근무표·사전입력이 있으면 거절한다 (init_db 가 재시드하지 않는 것과 같은 이유:
    예시 ID 만 남으면 다음 열기의 유령 정리가 저장본의 실제 간호사 칸을 전부 지운다 — 공정성 원장·전월N 의 원천)."""
    from .database import _seed_nurses
    # 삭제와 시드를 같은 트랜잭션에서 — 분리하면 시드 INSERT가 커밋되지 않고
    # GC 롤백되어 빈 테이블만 남는다.
    with db.get_conn() as conn:
        saved = conn.execute(
            "SELECT (SELECT COUNT(*) FROM schedules) + (SELECT COUNT(*) FROM prev_schedules)").fetchone()[0]
        if saved:
            raise HTTPException(409, f"저장된 근무표·사전입력이 {saved}개 있어 예시 데이터로 바꾸지 않습니다 — 바꾸면 "
                                     "그 저장본의 간호사 칸이 모두 지워집니다. 새 프로필이나 게스트에서 시험해 주세요.")
        conn.execute("DELETE FROM nurses")
        _seed_nurses(conn)
    return {"ok": True}


@app.get("/api/fairness_ledger")
def get_fairness_ledger(year: int, month: int, months_back: int = 3):
    """공정성 원장 — 직전 N개월 저장본 누적 (야간/주말/공휴일 근무 + 위시)."""
    try:
        return {"ledger": db.compute_fairness_ledger(year, month, months_back),
                "wish": db.compute_wish_ledger(year, month, months_back)}
    except Exception:
        return {"ledger": {}, "wish": {}}


@app.get("/api/relax_ledger")
def get_relax_ledger(year: int, month: int, months_back: int = 3):
    """완화 이력 원장 — 직전 N개월 저장본에서 간호사별 뒤집힌 원티드 수 (M6 P2①)."""
    try:
        return db.compute_relax_ledger(year, month, months_back)
    except Exception:
        return {}


@app.get("/api/prev_month_juhu")
def get_prev_month_juhu(year: int, month: int):
    """직전 달 저장본의 주휴 날짜 — 분석 탭 주휴 추천이 지난달 요일을 이어받는다 (결정 1-37)."""
    try:
        return db.compute_prev_month_juhu(year, month)
    except Exception:
        return {}


@app.get("/api/prev_month_nights")
def get_prev_month_nights(year: int, month: int):
    """직전 달 최신 저장 근무표 기준 간호사별 야간 수 — '전월N' 자동 채움용."""
    try:
        return db.compute_prev_month_nights(year, month)
    except Exception:
        return {}


@app.get("/api/generation_runs")
def get_generation_runs(limit: int = 20):
    """생성 이력 (현재 프로필 DB 기준, 최신순)."""
    try:
        return db.list_generation_runs(limit=limit)
    except Exception:
        return []


@app.get("/api/dev/download-db")
def dev_download_db():
    """현재 DB 파일 다운로드"""
    from fastapi.responses import FileResponse as FR
    db_path = db.get_db_path()
    return FR(db_path, media_type="application/octet-stream",
              filename="nurse_backup.db")


# ── 간호사 CSV 템플릿/임포트 ──────────────────────────────────────────────

_NURSE_CSV_HEADER = [
    "id", "이름", "팀", "성별", "가능근무",
    "야간전담", "시니어리티", "주휴요일", "주휴로테이션",
    "트레이닝", "트레이닝종료일", "프리셉터ID",
    "전입일", "전출일",
]
_NURSE_CSV_EXAMPLE = [
    ["n001", "김지현", "A", "female", "DC,D,EC,E,NC,N", "N", "0", "", "Y", "N", "", "", "", ""],
    ["n002", "이수진", "A", "female", "DC,D,EC,E,NC,N", "N", "1", "목", "Y", "N", "", "", "2026-04-01", ""],
    ["n003", "박민지", "B", "male", "D,E,N", "Y", "5", "", "N", "N", "", "", "", "2026-06-30"],
    ["n004", "신입간호사", "C", "female", "D,E,N", "N", "20", "", "Y", "Y", "2026-04-30", "n001", "2026-04-01", ""],
]
_NURSE_CSV_GUIDE = [
    ["# 작성 방법:"],
    ["# id — 고유 ID (영문/숫자, 중복 불가)"],
    ["# 이름 — 간호사 이름"],
    ["# 팀 — A/B/C 등 자유 입력, 한 사람 하나 (여러 그룹에 겹쳐 속하는 그룹은 앱 명부 위 그룹 띠에서 넣는다)"],
    ["# 성별 — female 또는 male"],
    ["# 가능근무 — 쉼표로 구분 (예: DC,D,EC,E,NC,N)"],
    ["# 야간전담 — Y(야간전담) 또는 N(일반)"],
    ["# 시니어리티 — 숫자 (작을수록 선임). 앱 내 간호사 목록 순서로 자동 결정됨 (생략 가능)"],
    ["# 주휴요일 — 일/월/화/수/목/금/토 중 하나, 또는 빈칸(임의)"],
    ["# 주휴로테이션 — Y(4주마다 당김) 또는 N(고정)"],
    ["# 트레이닝 — Y(신규) 또는 N"],
    ["# 트레이닝종료일 — YYYY-MM-DD (트레이닝=Y일 때)"],
    ["# 프리셉터ID — 트레이닝=Y일 때 담당 프리셉터의 id"],
    ["# 전입일 — YYYY-MM-DD (이 날부터 근무 가능, 빈칸=상시 근무)"],
    ["# 전출일 — YYYY-MM-DD (이 날까지 근무 가능, 빈칸=상시 근무)"],
    ["#"],
    ["# 주의: #으로 시작하는 행은 무시됩니다. 헤더 행과 데이터 행만 남기고 사용하세요."],
    ["#"],
]


@app.get("/api/nurses/template")
def nurse_template():
    """간호사 일괄 등록용 CSV 템플릿 다운로드"""
    import io
    import csv
    from fastapi.responses import Response

    buf = io.StringIO()
    # UTF-8 BOM (한글 엑셀 호환)
    buf.write("\ufeff")
    writer = csv.writer(buf)
    for row in _NURSE_CSV_GUIDE:
        writer.writerow(row)
    writer.writerow(_NURSE_CSV_HEADER)
    for row in _NURSE_CSV_EXAMPLE:
        writer.writerow(row)

    content = buf.getvalue().encode("utf-8")
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="nurses_template.csv"'
        },
    )


_JUHU_REV = {0: "일", 1: "월", 2: "화", 3: "수", 4: "목", 5: "금", 6: "토"}


def _nurse_to_row(n: dict) -> list:
    """간호사 dict → 템플릿 컬럼 순서의 행 (CSV·xlsx 내보내기 공용)."""
    capable = n.get("capable_shifts", [])
    if isinstance(capable, str):
        capable = [capable]
    juhu_day = n.get("juhu_day")
    juhu_ko = _JUHU_REV.get(juhu_day, "") if juhu_day is not None else ""
    return [
        n.get("id", ""),
        n.get("name", ""),
        n.get("group", ""),
        n.get("gender", ""),
        ",".join(capable),
        "Y" if n.get("is_night_shift") else "N",
        str(n.get("seniority", 0)),
        juhu_ko,
        "Y" if n.get("juhu_auto_rotate", True) else "N",
        "Y" if n.get("is_trainee") else "N",
        n.get("training_end_date") or "",
        n.get("preceptor_id") or "",
        n.get("start_date") or "",
        n.get("end_date") or "",
    ]


@app.get("/api/nurses/export")
def nurse_export():
    """현재 등록된 간호사 목록을 템플릿 형식 CSV로 내보내기 (호환용 — 기본은 export.xlsx)"""
    import io
    import csv
    from fastapi.responses import Response

    buf = io.StringIO()
    buf.write("\ufeff")  # UTF-8 BOM
    writer = csv.writer(buf)
    writer.writerow(_NURSE_CSV_HEADER)
    for n in db.get_nurses():
        writer.writerow(_nurse_to_row(n))

    content = buf.getvalue().encode("utf-8")
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="nurses_current.csv"'
        },
    )


_XLSX_MEDIA = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _build_nurse_xlsx(data_rows: list) -> bytes:
    """간호사 명부 xlsx 생성 — 헤더 서식·열 폭·드롭다운(성별/Y·N/요일) + '작성 방법' 시트.
    템플릿(예시 행)과 내보내기(현재 명부)가 같은 형식을 공유해 왕복 편집이 된다."""
    import io
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    wb = Workbook()
    ws = wb.active
    ws.title = "간호사 명부"
    ws.append(_NURSE_CSV_HEADER)
    head_font = Font(bold=True, color="FFFFFF")
    head_fill = PatternFill("solid", fgColor="4A6FA5")
    for cell in ws[1]:
        cell.font = head_font
        cell.fill = head_fill
        cell.alignment = Alignment(horizontal="center")
    for row in data_rows:
        ws.append(list(row))
    widths = [12, 12, 7, 10, 24, 9, 10, 9, 13, 9, 15, 12, 12, 12]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "A2"

    def add_dropdown(col_name, options):
        dv = DataValidation(type="list", formula1=f'"{options}"',
                            allow_blank=True, showErrorMessage=False)
        ws.add_data_validation(dv)
        col = get_column_letter(_NURSE_CSV_HEADER.index(col_name) + 1)
        dv.add(f"{col}2:{col}400")

    add_dropdown("성별", "female,male,여,남")
    add_dropdown("야간전담", "Y,N")
    add_dropdown("주휴요일", "일,월,화,수,목,금,토")
    add_dropdown("주휴로테이션", "Y,N")
    add_dropdown("트레이닝", "Y,N")

    guide = wb.create_sheet("작성 방법")
    for line in _NURSE_CSV_GUIDE:
        guide.append([line[0].lstrip("#").strip()])
    guide.column_dimensions["A"].width = 72

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@app.get("/api/nurses/template.xlsx")
def nurse_template_xlsx():
    """간호사 일괄 등록용 엑셀 템플릿 — 드롭다운·안내 시트 포함 ('CSV로 저장' 단계 불필요)"""
    from fastapi.responses import Response

    return Response(
        content=_build_nurse_xlsx(_NURSE_CSV_EXAMPLE),
        media_type=_XLSX_MEDIA,
        headers={"Content-Disposition": 'attachment; filename="nurses_template.xlsx"'},
    )


# ── 명부 조사 양식 (결정 1-80) — 다른 병동에 보내 채워 받는 엑셀. 앱 안의 형식(id·female·DC,D,EC…·프리셉터ID)을 모르는 사람이
#    채우도록 한글 칸·예/아니오 고르기·위에서부터 선임 순으로 받고, 가져오기가 그대로 읽는다 (_survey_to_standard) ──
_SURVEY_HEADER = ["순서", "이름", "팀", "성별", "낮 근무", "저녁 근무", "야간 근무", "낮 차지", "저녁 차지", "야간 차지",
                  "주휴 요일", "신규", "트레이닝 끝나는 날", "프리셉터 이름", "전입일", "전출일", "임산부", "출산 예정일", "메모"]
_SURVEY_GROUPS = [("", 1), ("기본", 3), ("할 수 있는 근무", 3), ("차지(책임)를 맡을 수 있는 근무", 3), ("주휴", 1),
                  ("신규 간호사만", 3), ("이 달에 오거나 가는 분만", 2), ("임산부만", 2), ("", 1)]
_SURVEY_EXAMPLE = [
    ["예시", "김하나", "A", "여", "예", "예", "예", "예", "예", "예", "", "아니오", "", "", "", "", "아니오", "", "차지 가능한 선임"],
    ["예시", "이두리", "B", "여", "예", "예", "아니오", "아니오", "아니오", "아니오", "수", "예", "2026-12-20", "김하나", "2026-12-01", "", "아니오", "", "신규 — 프리셉터와 같이 근무"],
]
_SURVEY_NOTES = [
    "한 줄에 한 분씩, 위에서부터 선임 순서로 적어 주세요. 회색 '예시' 두 줄은 그대로 두셔도 됩니다.",
    "노란 칸은 모든 분이 채워 주세요. 나머지 칸은 해당하는 분만 적으시면 됩니다. 고르는 칸은 칸을 누르면 목록이 나옵니다.",
    "날짜는 2026-12-01 처럼 적어 주세요. 주휴 요일이 정해져 있지 않으면 비워 두세요.",
]
_SURVEY_ROWS = 40


def _build_nurse_survey_xlsx() -> bytes:
    import io
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    wb = Workbook()
    ws = wb.active
    ws.title = "명부 조사"
    ncol = len(_SURVEY_HEADER)
    last = get_column_letter(ncol)
    thin = Side(style="thin", color="B8BFC9")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    ko = lambda size, bold=False, color="000000", italic=False: Font(name="맑은 고딕", size=size, bold=bold, color=color, italic=italic)

    ws["A1"] = "간호사 명부 조사 양식"
    ws["A1"].font = ko(16, True)
    ws.row_dimensions[1].height = 30
    ws["A2"] = "\n".join(_SURVEY_NOTES)
    ws.merge_cells(f"A2:{last}2")
    ws["A2"].font = ko(10, color="4A5160")
    ws["A2"].alignment = Alignment(vertical="center", wrap_text=True)
    ws.row_dimensions[2].height = 54

    c = 1                                           # 3행 — 칸 묶음 이름
    for label, span in _SURVEY_GROUPS:
        if label:
            ws.cell(3, c, label)
            if span > 1:
                ws.merge_cells(start_row=3, start_column=c, end_row=3, end_column=c + span - 1)
            for k in range(c, c + span):
                ws.cell(3, k).fill = PatternFill("solid", fgColor="E4E7EC")
                ws.cell(3, k).border = box
                ws.cell(3, k).font = ko(9, True, "4A5160")
                ws.cell(3, k).alignment = center
        c += span
    required = {"이름", "성별", "낮 근무", "저녁 근무", "야간 근무", "낮 차지", "저녁 차지", "야간 차지"}
    for i, h in enumerate(_SURVEY_HEADER, start=1):   # 4행 — 머리줄 (가져오기가 '이름'·'낮 근무'로 찾는다)
        cell = ws.cell(4, i, h)
        cell.font = ko(10, True)
        cell.fill = PatternFill("solid", fgColor="FFE699" if h in required else "F4F5F7")
        cell.border = box
        cell.alignment = center
    ws.row_dimensions[4].height = 32
    for r, row in enumerate(_SURVEY_EXAMPLE, start=5):
        for i, v in enumerate(row, start=1):
            cell = ws.cell(r, i, v)
            cell.font = ko(10, color="8A93A1", italic=True)
            cell.fill = PatternFill("solid", fgColor="F4F5F7")
            cell.border = box
            cell.alignment = Alignment(horizontal="left" if i in (2, ncol) else "center", vertical="center")
    first = 5 + len(_SURVEY_EXAMPLE)
    end = first + _SURVEY_ROWS - 1
    for k in range(_SURVEY_ROWS):
        r = first + k
        for i in range(1, ncol + 1):
            cell = ws.cell(r, i, k + 1 if i == 1 else None)
            cell.font = ko(11, color="8A93A1" if i == 1 else "000000")
            cell.border = box
            cell.alignment = Alignment(horizontal="left" if i in (2, ncol) else "center", vertical="center")
        ws.row_dimensions[r].height = 20
    widths = [6, 12, 6, 6, 8, 8, 8, 8, 8, 8, 8, 6, 14, 12, 12, 12, 7, 12, 30]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "C5"

    def pick(names, options):
        dv = DataValidation(type="list", formula1=f'"{options}"', allow_blank=True, showErrorMessage=True,
                            errorTitle="목록에서 골라 주세요", error=f"{options.replace(',', ' · ')} 가운데 하나를 골라 주세요.")
        ws.add_data_validation(dv)
        for n in names:
            col = get_column_letter(_SURVEY_HEADER.index(n) + 1)
            dv.add(f"{col}{first}:{col}{end}")

    pick(["성별"], "여,남")
    pick(["낮 근무", "저녁 근무", "야간 근무", "낮 차지", "저녁 차지", "야간 차지", "신규", "임산부"], "예,아니오")
    pick(["주휴 요일"], "일,월,화,수,목,금,토")
    for n in ("트레이닝 끝나는 날", "전입일", "전출일", "출산 예정일"):
        col = get_column_letter(_SURVEY_HEADER.index(n) + 1)
        for r in range(first, end + 1):
            ws[f"{col}{r}"].number_format = "yyyy-mm-dd"
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@app.get("/api/nurses/survey.xlsx")
def nurse_survey_xlsx():
    """다른 병동에 보내 채워 받는 명부 조사 양식 — 채워 온 파일은 '엑셀/CSV 가져오기'가 그대로 읽는다."""
    from fastapi.responses import Response

    return Response(
        content=_build_nurse_survey_xlsx(),
        media_type=_XLSX_MEDIA,
        headers={"Content-Disposition": "attachment; filename*=UTF-8''%EB%AA%85%EB%B6%80_%EC%A1%B0%EC%82%AC_%EC%96%91%EC%8B%9D.xlsx"},
    )


_SURVEY_YES = {"예", "네", "O", "ㅇ", "Y", "YES", "가능", "TRUE", "1"}
_SURVEY_NO = {"아니오", "아니요", "X", "N", "NO", "불가", "FALSE", "0"}


def _survey_date(v: str) -> str:
    """양식의 날짜 칸 — 엑셀 날짜(2026-12-01 00:00:00)·2026.12.1·2026/12/01 을 YYYY-MM-DD 로. 못 읽으면 적힌 그대로(파서가 오류로 알린다)."""
    import re
    v = (v or "").strip()
    m = re.match(r"^(\d{4})[-./]\s*(\d{1,2})[-./]\s*(\d{1,2})", v)
    return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}" if m else v


def _survey_to_standard(rows_in: list):
    """명부 조사 양식(_SURVEY_HEADER)이면 표준 열로 바꾼 rows 와 안내 목록을, 아니면 (rows_in, []) 을 돌려준다.
    머리줄은 '이름'과 '낮 근무'가 함께 있는 줄 — 그 위(제목·안내)와 '예시' 줄은 버린다. 선임 순서는 적힌 순서,
    가능 근무는 예/아니오 여섯 칸에서 만든다. 양식에 없는 칸(야간전담·주휴 로테이션)은 싣지 않아 기존 값이 남는다."""
    rows = [["" if c is None else str(c).strip() for c in r] for r in rows_in]
    hi = next((i for i, r in enumerate(rows[:12]) if "이름" in r and "낮 근무" in r), None)
    if hi is None:
        return rows_in, []
    head = rows[hi]
    at = {h: head.index(h) for h in _SURVEY_HEADER if h in head}
    get = lambda r, h: (r[at[h]] if h in at and at[h] < len(r) else "")
    notes, out = [], [["이름", "팀", "성별", "가능근무", "시니어리티", "주휴요일", "트레이닝", "트레이닝종료일",
                       "전입일", "전출일", "임산부", "프리셉터이름"]]
    order = 0
    for k, r in enumerate(rows[hi + 1:], start=hi + 2):
        name = get(r, "이름")
        if not name or get(r, "순서") == "예시":
            continue

        def yes(h, default):
            v = get(r, h).upper()
            if v in _SURVEY_YES:
                return True
            if v in _SURVEY_NO:
                return False
            if h in at:
                notes.append({"row": k, "col": h, "got": get(r, h), "expected": "예/아니오",
                              "message": f"{k}행 {name}: '{h}' 칸이 {'비어 있어' if not v else '예/아니오가 아니라'} "
                                         f"'{'예' if default else '아니오'}'로 넣었습니다 — 확인해 주세요"})
            return default

        capable = [code for h, code, d in (("낮 차지", "DC", False), ("낮 근무", "D", True), ("저녁 차지", "EC", False),
                                           ("저녁 근무", "E", True), ("야간 차지", "NC", False), ("야간 근무", "N", True))
                   if yes(h, d)]
        preg = yes("임산부", False) if get(r, "임산부") else False
        if preg:
            due = _survey_date(get(r, "출산 예정일"))
            notes.append({"row": k, "col": "임산부", "got": due, "expected": "",
                          "message": f"{k}행 {name}: 임산부로 넣었습니다{f' (출산 예정일 {due})' if due else ''} — "
                                     "임신 초기·말기 구간은 간호사 창에서 넣어 주세요"})
        out.append([name, get(r, "팀"), get(r, "성별"), ",".join(capable), str(order), get(r, "주휴 요일"),
                    "Y" if (get(r, "신규") and yes("신규", False)) else "N", _survey_date(get(r, "트레이닝 끝나는 날")),
                    _survey_date(get(r, "전입일")), _survey_date(get(r, "전출일")), "Y" if preg else "N", get(r, "프리셉터 이름")])
        order += 1
    return out, notes


def _link_preceptor_names(parsed_nurses: list, existing_nurses: list, errors: list) -> None:
    """양식의 '프리셉터 이름' → 프리셉터 id. 이번 파일의 사람이 먼저, 없으면 기존 명부. 이름이 없거나 둘 이상이면 비워 두고 알린다.
    기존 간호사와 짝지은 뒤(_resolve_nurse_ids)에 불러야 id 가 맞는다."""
    by_name: dict = {}
    for n in list(parsed_nurses) + [e for e in existing_nurses if e["id"] not in {p["id"] for p in parsed_nurses}]:
        by_name.setdefault((n.get("name") or "").strip(), []).append(n["id"])
    for p in parsed_nurses:
        want = (p.pop("_preceptor_name", "") or "").strip()
        if not want:
            continue
        ids = [i for i in by_name.get(want, []) if i != p["id"]]
        if len(ids) == 1:
            p["preceptor_id"] = ids[0]
        else:
            p["preceptor_id"] = None
            errors.append({"row": p.get("_row"), "col": "프리셉터 이름", "got": want, "expected": "명부에 있는 이름 하나",
                           "message": f"{p.get('_row')}행 {p['name']}: 프리셉터 '{want}'{'이 명부에 없어' if not ids else '이 여러 명이라'} "
                                      "비워 두었습니다 — 간호사 창에서 골라 주세요"})


@app.get("/api/nurses/export.xlsx")
def nurse_export_xlsx():
    """현재 간호사 목록을 템플릿과 같은 형식의 엑셀로 내보내기"""
    from fastapi.responses import Response

    rows = [_nurse_to_row(n) for n in db.get_nurses()]
    return Response(
        content=_build_nurse_xlsx(rows),
        media_type=_XLSX_MEDIA,
        headers={"Content-Disposition": 'attachment; filename="nurses_current.xlsx"'},
    )


def _xlsx_set_cached(data: bytes, vals: list) -> bytes:
    """openpyxl 은 수식만 쓰고 결과 칸(<v/>)을 비운다 — 시트 XML 에 계산해 둔 값을 넣는다 (vals = 시트 순서대로 {칸: 값}).
    엑셀을 거치지 않고 data_only 로 읽어도(근무표 파일 올리기 · 미리보기) 숫자가 보인다 (결정 1-44 ②)."""
    import io
    import re
    import zipfile
    from xml.sax.saxutils import escape

    src, out = zipfile.ZipFile(io.BytesIO(data)), io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for it in src.infolist():
            b = src.read(it.filename)
            sheet = re.fullmatch(r"xl/worksheets/sheet(\d+)\.xml", it.filename)
            if sheet:
                v = vals[int(sheet.group(1)) - 1]

                def fill(mo):                                  # 글자 값(앞 달 시트를 가리키는 칸)은 t="str" 이어야 글자로 읽힌다
                    val = v[mo.group(1)]
                    kind = ' t="str"' if isinstance(val, str) else ""
                    return f'<c r="{mo.group(1)}"{mo.group(2)}{kind}><f>{mo.group(3)}</f><v>{escape(str(val))}</v>'
                b = re.sub(r'<c r="([A-Z]+\d+)"([^>]*)><f>([^<]*)</f><v\s*/>', fill, b.decode("utf-8")).encode("utf-8")
            z.writestr(zipfile.ZipInfo(it.filename, it.date_time), b, zipfile.ZIP_DEFLATED)
    return out.getvalue()


def _build_schedule_xlsx(body: dict) -> bytes:
    """근무표 xlsx. body.prev(같은 모양)가 있으면 앞 달 시트를 먼저 그리고 이 달 시트를 뒤에 둔다 (결정 1-61):
    이 달 1일~첫 토요일은 앞 달 표에도 들어 있어, 이 달 시트의 그 칸은 앞 달 시트를 가리키고 계는 이 시트 안에서 1일부터 센다.
    파일을 열면 이 달 시트가 보인다."""
    import io
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    wb._fonts[0] = Font(name="맑은 고딕", size=11)             # 기본 글꼴 = 양식과 같게 — 열 너비 단위가 기본 글꼴의 숫자 폭이다
    ws, vals, link = wb.active, [], None
    if body.get("prev"):
        v, link = _xlsx_sheet(ws, body["prev"])
        vals.append(v)
        ws = wb.create_sheet()
        wb.active = ws
    vals.append(_xlsx_sheet(ws, body, link)[0])
    buf = io.BytesIO()
    wb.save(buf)
    return _xlsx_set_cached(buf.getvalue(), vals)


def _xlsx_sheet(ws, body: dict, link: dict = None):
    """근무표 시트 한 장 — 병동 번표 양식: 제목 · 주기 · 날짜 · 요일 머리줄, 간호사 줄 + 오른쪽 계, 아래 날마다 인원 · 차지 줄.
    body = {year, month, title?, days: [ISO…], holidays?, rows: [[이름, 코드…]…],
            teams?: [줄마다 팀], team_colors?: {팀: '#RRGGBB'}, marks?: [줄마다 날짜 수만큼 글자],
            charge?: [줄마다 'DEN' 중 차지 가능한 근무], notes?: [[줄, 날짜 칸, 글]…]}.
    marks 한 글자 = 그 칸 바탕: 'w' 원티드(분홍) · 'r' 사전입력이 풀린 칸(파랑 바탕 흰 글씨) · 'k' 나이트킵 줄(노랑).
    이름 칸은 팀 색, 팀이 바뀌는 줄 위는 굵은 선. 코드는 클라이언트가 인쇄처럼 D/E/N 으로 바꿔 보낸다 (rdPrintCode).
    계는 양식과 같은 수식(COUNTIF·SUM): 오른쪽 계는 모두 그 달(1일~말일) 칸만, 총근무 = D+E+N+중.
    link(앞 달 시트가 돌려준 것)가 있으면 앞 달 시트에도 있는 날짜 칸은 그 시트의 같은 이름 줄을 가리키는 수식이 된다.
    차지 줄은 차지 가능한 사람 줄에서 그날 D·E·N 을 센다 — 줄이 떨어져 있으면 구간마다 COUNTIF 를 더한다.
    COUNTIF 는 칸 전체가 같아야 세므로 신규 '/D'·'D1' 은 D 에 들지 않는다 (양식과 같다).
    수식마다 같은 뜻으로 계산한 값을 함께 넣는다 (_xlsx_set_cached) — 다시 올리면 숫자뿐인 줄이라 붙여넣기가 건너뛴다.
    돌려주는 것 = (수식 칸 → 계산값, 다음 달 시트가 이 시트를 가리킬 때 쓸 link)."""
    import re
    from datetime import date
    from openpyxl.comments import Comment
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter as L
    from .scheduler_base import _SchedulerBase

    y, m = int(body["year"]), int(body["month"])
    days = [date.fromisoformat(s) for s in body["days"]]
    if not (1 <= m <= 12 and days):
        raise ValueError("년월이나 날짜가 없습니다")
    nd, c0 = len(days), 2                                      # B열부터 날짜
    rows = [[str(r[0])] + [str(c or "") for c in (list(r[1:]) + [""] * nd)[:nd]] for r in body["rows"]]
    nr = len(rows)
    if not nr:
        raise ValueError("간호사가 없습니다")
    per_row = lambda key: [str(v or "") for v in (list(body.get(key) or []) + [""] * nr)[:nr]]   # noqa: E731
    teams, marks, charge = per_row("teams"), per_row("marks"), per_row("charge")
    colors = {str(t): "FF" + c[1:].upper() for t, c in (body.get("team_colors") or {}).items()
              if re.fullmatch(r"#[0-9A-Fa-f]{6}", str(c))}
    hol = set(body.get("holidays") or [])
    mon = [i for i, d in enumerate(days) if (d.year, d.month) == (y, m)] or list(range(nd))   # 그 달 칸 (이어진 한 구간)
    totals = ("D", "E", "N", "중", "OF", "법", "생", "V", "주", "총근무")
    work = ("D", "E", "N", "중")
    t0 = c0 + nd                                               # 오른쪽 계 첫 칸
    last = t0 + len(totals) - 1
    r0, r1 = 5, 4 + nr                                         # 간호사 줄
    rs = r1 + 1                                                # 아래 인원 줄 시작
    has_charge = "charge" in body
    end = rs + len(work) + (3 if has_charge else 0)            # 마지막 줄

    ws.title = f"{m}월"
    ko = lambda size, color=None: Font(name="맑은 고딕", size=size, bold=True, color=color)   # noqa: E731
    f8, f9, f10, sums = ko(8), ko(9), ko(10), Font(name="Calibri", size=8, bold=True)
    mid = Alignment(horizontal="center", vertical="center")
    solid = lambda rgb: PatternFill("solid", fgColor=rgb)      # noqa: E731
    yellow, pink, blue = solid("FFFFFF00"), solid("FFFF99FF"), solid("FF0070C0")
    tfill = {"N": yellow, "중": solid("FF00B0F0"), "생": solid("FFA9D08E"), "V": solid("FFA9D08E")}   # 계 열 바탕 — 양식 값
    vals = {}                                                  # 수식 칸 → 계산해 둔 값

    def put(r, c, v, font=f9, fill=None, calc=None):
        cell = ws.cell(r, c, v)
        if calc is not None:
            vals[cell.coordinate] = calc
        elif isinstance(v, str) and v.startswith("="):
            cell.data_type = "s"                               # '=' 로 시작하는 이름이 수식이 되지 않게
        cell.font, cell.alignment = font, mid
        if fill:
            cell.fill = fill
        return cell

    def merge(r, c1, c2):
        if c2 > c1:
            ws.merge_cells(start_row=r, start_column=c1, end_row=r, end_column=c2)

    put(1, 1, f"{body.get('title') or f'{y}년 {m}월 근무표'} "
              f"({days[0].month}월 {days[0].day}일~{days[-1].month}월 {days[-1].day}일)", ko(12))
    merge(1, 1, t0 - 1)
    ref = _SchedulerBase._CYCLE_REF                            # 화면 getCycleNum 과 같은 기준일·산식
    starts = [i for i, d in enumerate(days) if i == 0 or d.weekday() == 6]   # 주기 = 일요일~토요일. 받은 날짜가 주 가운데서 시작하면 첫 묶음이 짧다
    for i, nxt in zip(starts, starts[1:] + [nd]):
        put(2, c0 + i, f"{(days[i] - ref).days % 28 // 7 + 1}주기", f8)
        merge(2, c0 + i, c0 + nxt - 1)
    put(4, 1, "이름")
    for i, d in enumerate(days):
        color = "FFFF0000" if d.weekday() == 6 or d.isoformat() in hol else None
        c = put(3, c0 + i, d, ko(8, color))
        c.number_format = 'm"/"d'
        c.alignment = Alignment(horizontal="center", vertical="center", shrink_to_fit=True)   # 좁은 칸에서 12/10 이 #### 로 그려지지 않게 — 넘치면 글자를 줄인다
        put(4, c0 + i, "월화수목금토일"[d.weekday()], ko(9, color))
        ws.column_dimensions[L(c0 + i)].width = 3.75   # 날짜 칸 — 병동 양식의 4.25 보다 좁게 (한 화면·한 장에 더 들어온다)
    for j, t in enumerate(totals):
        put(4, t0 + j, t, Font(name="Calibri", size=6, bold=True) if t == "총근무" else sums, tfill.get(t))
        ws.column_dimensions[L(t0 + j)].width = 3.62
    ws.column_dimensions["A"].width = 7.88

    # 앞 달 시트에도 있는 날짜(이 달 1일~첫 토요일)는 그 시트의 같은 이름 줄을 가리킨다 — 값은 한 곳(앞 달 시트)에서만 고친다
    ref_cell = {}                                              # (줄, 날짜 칸) → 앞 달 시트의 칸
    if link:
        at = {d: i for i, d in enumerate(link["days"])}
        where = {}                                             # 이름 → 앞 달 시트의 줄 (같은 이름은 나온 순서대로)
        for pk, prow in enumerate(link["rows"]):
            where.setdefault(prow[0], []).append(pk)
        for k, row in enumerate(rows):
            pk = where[row[0]].pop(0) if where.get(row[0]) else None
            for i, d in enumerate(days):
                if pk is not None and d in at:
                    ref_cell[k, i] = f"'{link['title']}'!{L(c0 + at[d])}{r0 + pk}"
                    row[1 + i] = link["rows"][pk][1 + at[d]]
    up = [[c.upper() for c in row[1:]] for row in rows]        # COUNTIF 는 대소문자를 가리지 않는다
    for k, row in enumerate(rows):
        r, rgb = r0 + k, colors.get(teams[k])
        dark = rgb and int(rgb[2:4], 16) * 299 + int(rgb[4:6], 16) * 587 + int(rgb[6:8], 16) * 114 < 140000
        put(r, 1, row[0], ko(10, "FFFFFFFF" if dark else None), solid(rgb) if rgb else None)
        for i, code in enumerate(row[1:]):
            mk = marks[k][i:i + 1]
            src = ref_cell.get((k, i))
            put(r, c0 + i, f'=IF({src}="","",{src})' if src else code or None, ko(9, "FFFFFFFF") if mk == "r" else f9,
                {"w": pink, "k": yellow, "r": blue}.get(mk), calc=code if src else None)
        got = []
        a, b = mon[0], mon[-1]                                 # 계는 모두 그 달(1일~말일) 칸만 — 끝에 붙은 다음 달 며칠은 다음 달 표가 센다
        for j, t in enumerate(totals[:-1]):
            got.append(up[k][a:b + 1].count(t))
            put(r, t0 + j, f'=COUNTIF({L(c0 + a)}{r}:{L(c0 + b)}{r},"{t}")', sums, tfill.get(t), calc=got[-1])
        put(r, last, f"=SUM({L(t0)}{r}:{L(t0 + 3)}{r})", sums, calc=sum(got[:4]))
    for k, i, text in body.get("notes") or []:
        if 0 <= int(k) < nr and 0 <= int(i) < nd and text:
            ws.cell(r0 + int(k), c0 + int(i)).comment = Comment(str(text), "근무표")

    # 강조 (결정 1-105) — 제목 줄 오른쪽 칸에서 고르면 그 칸이 표에서 색으로 뜬다. 목록(데이터 유효성) + 조건부 서식이라 매크로가 없다.
    # 이웃 칸을 보는 세 가지(1오프·단독 나이트·하루짜리 근무)는 첫 날짜 칸과 끝 칸에는 걸지 않는다 — 그 옆 날은 이 시트에 없다
    from openpyxl.formatting.rule import FormulaRule
    from openpyxl.worksheet.datavalidation import DataValidation
    std = ("D", "E", "N", "중", "D1", "OF", "주", "생", "V", "법")
    seen = {c for row in rows for c in row[1:] if c and "," not in c and '"' not in c}
    picks = [c for c in std if c in seen] + sorted(seen - set(std))
    while len(",".join(picks)) > 160:                          # 목록 글자는 255자까지 — 드문 코드부터 뺀다
        picks.pop()
    picks += ["1오프", "단독 나이트", "하루짜리 근무", "쉬고 나서 역방향", "하나씩 넘어가기", "같은 근무 5일", "6일 연속 근무"]
    put(1, t0, "강조", f8)
    merge(1, t0, t0 + 1)
    put(1, t0 + 2, None, f9, solid("FFFFF2CC"))
    merge(1, t0 + 2, last)
    dv = DataValidation(type="list", formula1='"' + ",".join(picks) + '"', allow_blank=True, showInputMessage=True,
                        promptTitle="강조", prompt="고르면 그 칸이 표에서 색으로 표시됩니다. 지우면 평소 모양으로 돌아갑니다.")
    ws.add_data_validation(dv)
    dv.add(ws.cell(1, t0 + 2))
    sel = f"${L(t0 + 2)}$1"
    mark = dict(fill=PatternFill(start_color="FFFFC000", end_color="FFFFC000", fill_type="solid"), font=Font(bold=True, color="FF000000"))
    is_work = lambda x: "OR(" + ",".join(f'{x}="{w}"' for w in work + ("D1",)) + ")"   # noqa: E731
    cur = f"{L(c0)}{r0}"
    ws.conditional_formatting.add(f"{cur}:{L(c0 + nd - 1)}{r1}", FormulaRule(formula=[f'AND({sel}<>"",{cur}={sel})'], **mark))
    if nd >= 3:
        lft, cur, rgt = (f"{L(c0 + k)}{r0}" for k in range(3))
        area = f"{cur}:{L(c0 + nd - 2)}{r1}"
        for name, cond in (("1오프", f'{cur}<>"",NOT({is_work(cur)}),{is_work(lft)},{is_work(rgt)}'),
                           ("단독 나이트", f'{cur}="N",{lft}<>"N",{rgt}<>"N",{lft}<>"",{rgt}<>""'),
                           ("하루짜리 근무", f'{is_work(cur)},{lft}<>{cur},{rgt}<>{cur}'),
                           # 쉬고 나서 역방향 = 저녁→휴무→낮 · 야간→휴무→낮/저녁 의 그 쉬는 날, 하나씩 넘어가기 = 낮→저녁→야간의 가운데 칸
                           ("쉬고 나서 역방향", f'{cur}<>"",NOT({is_work(cur)}),OR(AND(OR({lft}="E",{lft}="중"),OR({rgt}="D",{rgt}="D1")),'
                                                f'AND({lft}="N",{is_work(rgt)},{rgt}<>"N"))'),
                           ("하나씩 넘어가기", f'OR({lft}="D",{lft}="D1"),OR({cur}="E",{cur}="중"),{rgt}="N"')):
            ws.conditional_formatting.add(area, FormulaRule(formula=[f'AND({sel}="{name}",{cond})'], **mark))
    # 길게 이어진 것(같은 근무 5일 · 6일 연속 근무)은 이웃 칸만으로는 못 가린다 — 표 오른쪽 숨긴 칸에 '여기까지 며칠째'를 수식으로 세고,
    # 어느 칸이든 그 칸부터 오른쪽 넷(다섯) 안에 5(6) 이상이 있으면 그 묶음에 든 칸이다. 수식이라 엑셀에서 칸을 고쳐도 따라 바뀐다
    cur = f"{L(c0)}{r0}"
    codes = [[c.upper() for c in row[1:]] for row in rows]
    for name, need, h0, step, count in (
            ("같은 근무 5일", 5, last + 2, lambda c, p, ph: f'=IF(OR({c}="D",{c}="E"),IF({c}={p},{ph}+1,1),0)',
             lambda row, k, n: (n + 1 if k and row[k] == row[k - 1] else 1) if row[k] in ("D", "E") else 0),
            ("6일 연속 근무", 6, last + nd + 8, lambda c, p, ph: f'=IF({is_work(c)},{ph}+1,0)',
             lambda row, k, n: n + 1 if row[k] in work + ("D1",) else 0)):
        for j, r in enumerate(range(r0, r1 + 1)):
            n = 0
            for k in range(nd):
                n = count(codes[j], k, n)                      # 수식과 같은 셈 — 엑셀을 거치지 않고 읽어도 값이 보이게 넣어 둔다
                put(r, h0 + k, step(f"{L(c0 + k)}{r}", f"{L(c0 + k - 1)}{r}", f"{L(h0 + k - 1)}{r}"), calc=n)
        for k in range(-1, nd + need):
            ws.column_dimensions[L(h0 + k)].hidden = True
        ws.conditional_formatting.add(f"{cur}:{L(c0 + nd - 1)}{r1}", FormulaRule(
            formula=[f'AND({sel}="{name}",MAX({L(h0)}{r0}:{L(h0 + need - 1)}{r0})>={need})'], **mark))

    for j, t in enumerate(work + ("근무자수",)):
        r = rs + j
        put(r, 1, t, fill=yellow if t == "N" else solid("FF42C7F1") if t == "중" else None)
        for i in range(nd):
            col, day = L(c0 + i), [u[i] for u in up]
            if t == "근무자수":
                put(r, c0 + i, f"=SUM({col}{rs}:{col}{rs + 3})", calc=sum(map(day.count, work)))
            else:
                put(r, c0 + i, f'=COUNTIF({col}${r0}:{col}${r1},"{t}")', fill=yellow if t == "N" else None, calc=day.count(t))
    for j, s in enumerate("DEN" if has_charge else ""):
        r = rs + 5 + j
        ks = [k for k in range(nr) if s in charge[k]]
        runs = [[a, b] for a, b in zip(ks, ks) if a - 1 not in ks]   # 이어진 줄끼리 한 구간
        for run in runs:
            while run[1] + 1 in ks:
                run[1] += 1
        put(r, 1, f"{s}차지")
        for i in range(nd):
            col = L(c0 + i)
            fx = "+".join(f'COUNTIF({col}{r0 + a}:{col}{r0 + b},"{s}")' for a, b in runs)
            put(r, c0 + i, "=" + fx if fx else 0, Font(name="Calibri", size=9, bold=True),
                calc=sum(up[k][i] == s for k in ks) if fx else None)

    # 테두리 — 바깥 · 주 경계(일요일 왼쪽) · 팀 경계 · 인원 줄 사이는 굵게, 안쪽은 가늘게 (양식과 같다)
    thin, med = Side(style="thin"), Side(style="medium")
    side = lambda on: med if on else thin                      # noqa: E731
    vm = {1, c0, t0} | {c0 + i for i, d in enumerate(days) if d.weekday() == 6}
    hm = {2, 3, r0, end + 1} | {r0 + k for k in range(1, nr) if teams[k] != teams[k - 1]} | set(range(rs, rs + 6))
    for r in range(2, end + 1):
        for c in range(1, t0):
            ws.cell(r, c).border = Border(left=side(c in vm), right=side(c + 1 in vm), top=side(r in hm), bottom=side(r + 1 in hm))
        if 4 <= r <= r1:
            for c in range(t0, last + 1):
                ws.cell(r, c).border = Border(left=med, right=med, top=side(r in hm or r == 4), bottom=side(r + 1 in hm))
    for r in (2, 3, 4):                                        # 이름 머리 칸은 세 줄을 한 칸처럼
        ws.cell(r, 1).border = Border(left=med, right=med, top=med if r == 2 else Side(), bottom=med if r == 4 else Side())
    for r in range(1, end + 1):
        ws.row_dimensions[r].height = 17.25
    ws.freeze_panes = "B5"
    ws.page_setup.orientation, ws.page_setup.paperSize = "landscape", ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToHeight = 0                              # 가로 한 장에 맞추고 세로는 사람 수대로
    return vals, {"title": ws.title, "days": days, "rows": rows, "up": up}


@app.post("/api/schedules/export.xlsx")   # GET·DELETE /api/schedules/{schedule_id} 보다 먼저 선언 — 메서드도 달라 겹치지 않는다
def schedule_export_xlsx(body: dict):
    """근무표 엑셀 내보내기 — 병동 번표 양식(팀 색 · 원티드 · 계 수식). '근무표 파일 올리기'로 다시 올릴 수 있다."""
    from fastapi.responses import Response
    from openpyxl.utils.exceptions import IllegalCharacterError

    try:
        content = _build_schedule_xlsx(body)
    except (KeyError, TypeError, ValueError, IndexError, IllegalCharacterError) as e:
        raise HTTPException(400, f"근무표 형식이 맞지 않습니다: {e}")
    return Response(
        content=content,
        media_type=_XLSX_MEDIA,
        headers={"Content-Disposition": 'attachment; filename="schedule.xlsx"'},
    )


# ── CSV 파싱 헬퍼 (preview / import 양쪽에서 사용) ─────────────────────

_CSV_ENCODINGS = ("utf-8-sig", "cp949", "euc-kr", "utf-8")


def _pick_nurse_sheet_rows(sheets: list) -> list:
    """명부가 든 시트 선택: '이름' 헤더가 있는 첫 시트 → 없으면 데이터 최다 시트."""
    for s in sheets:
        for row in s["rows"][:5]:
            if any(str(c).strip() == "이름" for c in row):
                return s["rows"]
    if not sheets:
        raise HTTPException(400, "파일에서 표를 찾지 못했습니다.")
    return max(
        sheets,
        key=lambda s: sum(1 for r in s["rows"] for c in r if str(c).strip()),
    )["rows"]


def _decode_nurse_table_rows(body: dict) -> list:
    """가져오기 입력(body) → 2D 문자열 rows.
    csv_b64가 xlsx면 매직 바이트(PK)로 감지해 시트 파싱 — 파일명·확장자 무관.
    텍스트면 인코딩 자동 감지(UTF-8/CP949) 후 CSV 파싱."""
    import base64

    csv_b64 = body.get("csv_b64")
    if csv_b64:
        try:
            raw = base64.b64decode(csv_b64)
        except Exception as e:
            raise HTTPException(400, f"base64 디코딩 실패: {e}")
        if raw[:4] == b"PK\x03\x04":  # zip 컨테이너 = xlsx/xlsm
            return _pick_nurse_sheet_rows(_parse_xlsx_sheets(raw))
        text = None
        for enc in _CSV_ENCODINGS:
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            raise HTTPException(400, "지원되지 않는 인코딩 (UTF-8 / CP949 모두 실패)")
    else:
        text = body.get("csv", "")
        if not text:
            raise HTTPException(400, "CSV 내용이 비어 있습니다.")

    if text.startswith("\ufeff"):
        text = text[1:]
    return _csv_rows(text)


def _csv_rows(text: str, delimiter: str = ",") -> list:
    """CSV 글 → 행 목록. 따옴표가 닫히지 않아 한 칸이 커지면(csv.Error) 400 — 처리 안 된 500 이었다."""
    import csv as _csv
    import io

    try:
        return list(_csv.reader(io.StringIO(text), delimiter=delimiter))
    except _csv.Error as e:
        raise HTTPException(400, f"CSV 를 읽지 못했습니다 — 따옴표(\")가 닫히지 않은 칸이 있는지 확인해 주세요 ({e})")


def _parse_nurses_rows(rows_in: list) -> dict:
    """2D 문자열 rows → {nurses, errors[{row,col,got,expected,message}], fields}.
    id 비어 있으면 자동 생성. '#' 시작 행(안내 주석)·빈 행은 무시. fields = 파일에 있는 열의 키
    (기존 간호사는 이 열만 덮는다 — _resolve_nurse_ids). 간호사마다 '_row' 에 파일 행 번호.
    CSV·xlsx 어느 쪽 입력이든 _decode_nurse_table_rows가 rows로 맞춰 준다."""
    import uuid

    rows_in, survey_notes = _survey_to_standard(rows_in)
    rows = []
    for r in rows_in:
        cells = ["" if c is None else str(c) for c in r]
        if cells and cells[0].lstrip().startswith("#"):
            continue
        if not any(c.strip() for c in cells):
            continue
        rows.append(cells)

    if len(rows) < 2:
        return {
            "nurses": [], "fields": [],
            "errors": [{
                "row": 0, "col": "_file", "got": "",
                "expected": "헤더 행 + 최소 1명",
                "message": "헤더 행과 최소 1명의 데이터 행이 필요합니다.",
            }],
        }

    # 옛 파일의 '그룹' 칸 = 지금의 '팀' (2026-11-12 — 그룹은 여러 개에 겹쳐 속하는 따로 된 것이 됐다)
    header = ["팀" if c.strip() == "그룹" else c.strip() for c in rows[0]]
    data_rows = rows[1:]

    if "이름" not in header:
        return {
            "nurses": [], "fields": [],
            "errors": [{
                "row": 1, "col": "이름", "got": ",".join(header)[:120],
                "expected": "헤더에 '이름' 포함",
                "message": (
                    "필수 컬럼 '이름'이 헤더에 없습니다. "
                    "엑셀이 다른 인코딩으로 저장한 경우, 템플릿(📥)을 다시 받아 "
                    "수정 후 업로드해 주세요."
                ),
            }],
        }

    juhu_map = {"일": 0, "월": 1, "화": 2, "수": 3, "목": 4, "금": 5, "토": 6}

    def col(row, name, default=""):
        if name in header:
            try:
                return row[header.index(name)].strip()
            except IndexError:
                return default
        return default

    def yn(val, default=False):
        v = (val or "").strip().upper()
        if v in ("Y", "YES", "TRUE", "1", "O"):
            return True
        if v in ("N", "NO", "FALSE", "0", "X"):
            return False
        return default

    def err(row_idx, col_name, got, expected, msg):
        return {"row": row_idx, "col": col_name, "got": got,
                "expected": expected, "message": msg}

    nurses = []
    errors = []

    for idx, row in enumerate(data_rows, start=2):
        name = col(row, "이름")
        if not name:
            errors.append(err(idx, "이름", "", "비어있지 않음",
                              f"{idx}행: 이름이 비어 있어 건너뜀"))
            continue

        nid = col(row, "id")
        if not nid:
            nid = f"n_{uuid.uuid4().hex[:10]}"

        capable_str = col(row, "가능근무", "DC,D,EC,E,NC,N")
        capable = [s.strip() for s in capable_str.split(",") if s.strip()]

        juhu_ko = col(row, "주휴요일")
        juhu_day = juhu_map.get(juhu_ko) if juhu_ko else None
        if juhu_ko and juhu_day is None:
            errors.append(err(idx, "주휴요일", juhu_ko,
                              "일/월/화/수/목/금/토 또는 빈칸",
                              f"{idx}행: 주휴요일 '{juhu_ko}' 인식 불가 → 임의로 처리"))

        seniority_str = col(row, "시니어리티", "0")
        try:
            seniority = int(seniority_str) if seniority_str else 0
        except ValueError:
            seniority = 0
            errors.append(err(idx, "시니어리티", seniority_str, "정수",
                              f"{idx}행: 시니어리티 정수 변환 실패 → 0 처리"))

        def chk_date(field):
            v = col(row, field)
            if not v:
                return None
            # 자릿수만 검사하면 2026-02-31 같은 존재하지 않는 날짜가 통과해
            # 전입/전출·트레이닝 종료 제약이 조용히 무시된다 — 실제 달력 검증
            try:
                datetime.strptime(v, "%Y-%m-%d")
            except ValueError:
                errors.append(err(idx, field, v, "YYYY-MM-DD",
                                  f"{idx}행: {field} 형식/날짜 오류 → 빈값 처리"))
                return None
            return v

        gender_raw = col(row, "성별", "female").lower()
        if gender_raw == "여":
            gender_raw = "female"
        elif gender_raw == "남":
            gender_raw = "male"
        elif gender_raw == "":
            gender_raw = "female"
        elif gender_raw not in ("female", "male"):
            errors.append(err(idx, "성별", gender_raw, "female/male/여/남",
                              f"{idx}행: 성별 '{gender_raw}' → female 처리"))
            gender_raw = "female"

        nurses.append({
            "_row": idx,
            "id": nid,
            "name": name,
            "group": col(row, "팀"),
            "gender": gender_raw,
            "capable_shifts": capable,
            "is_night_shift": yn(col(row, "야간전담"), False),
            "seniority": seniority,
            "wishes": {},
            "juhu_day": juhu_day,
            "juhu_auto_rotate": yn(col(row, "주휴로테이션"), True),
            "night_months": {},
            "is_trainee": yn(col(row, "트레이닝"), False),
            "training_end_date": chk_date("트레이닝종료일"),
            "preceptor_id": col(row, "프리셉터ID") or None,
            "start_date": chk_date("전입일"),
            "end_date": chk_date("전출일"),
        })
        if "임산부" in header:                     # 명부 조사 양식에만 있는 칸 (결정 1-80)
            nurses[-1]["is_pregnant"] = yn(col(row, "임산부"), False)
        if "프리셉터이름" in header:
            nurses[-1]["_preceptor_name"] = col(row, "프리셉터이름")

    fields = [k for c, k in zip(_NURSE_CSV_HEADER[1:], _NURSE_DIFF_FIELDS) if c in header]
    if "임산부" in header:
        fields.append("is_pregnant")
    if "프리셉터이름" in header:
        fields.append("preceptor_id")
    return {"nurses": nurses, "errors": errors + survey_notes, "fields": fields}


# 파일 열(_NURSE_CSV_HEADER[1:])과 같은 순서 — 열 → 간호사 키
_NURSE_DIFF_FIELDS = (
    "name", "group", "gender", "capable_shifts", "is_night_shift",
    "seniority", "juhu_day", "juhu_auto_rotate", "is_trainee",
    "training_end_date", "preceptor_id", "start_date", "end_date",
)


def _resolve_nurse_ids(parsed_nurses: list, existing_nurses: list, fields: list, errors: list) -> set:
    """파싱한 nurse를 기존 DB와 매칭 — id 우선, name+group fallback. 지우면 안 되는 기존 ID 집합 반환.
    · 매칭되면 파일에 있는 열(fields)만 기존 값에 덮는다 — 임신·월별 야간전담·희망처럼 파일에 없는 칸은 그대로
      (내보내기 → 그대로 다시 가져오기만 해도 그 칸이 지워졌다).
    · 같은 이름·그룹이 기존에 둘 이상이면 이름으로 짝짓지 않고, 한 사람에 두 행이 붙으면 뒤 행은 건너뛴다(errors) —
      뒤 행이 앞 행을 덮고 '전체 교체'가 다른 한 명을 지웠다."""
    by_id = {n["id"]: n for n in existing_nurses}
    by_name_grp: dict = {}
    for n in existing_nurses:
        by_name_grp.setdefault((n.get("name", "").strip(), n.get("group", "").strip()), []).append(n)

    taken, protected, kept = set(), set(), []
    for p in parsed_nurses:
        row = p.get("_row")
        key = (p.get("name", "").strip(), p.get("group", "").strip())
        match = by_id.get(p["id"])
        if match is None and key[0]:
            same = by_name_grp.get(key, [])
            if len(same) > 1:
                protected.update(n["id"] for n in same)
                errors.append({"row": row, "col": "id", "got": f"{key[0]} ({key[1]})", "expected": "id 칸",
                               "message": f"{row}행: 같은 이름·팀이 {len(same)}명이라 누구인지 몰라 건너뜀 — id 칸을 채워 주세요"})
                continue
            match = same[0] if same else None
        if match:
            p = {**match, **{k: p[k] for k in fields}, "id": match["id"]}
        if p["id"] in taken:
            errors.append({"row": row, "col": "id", "got": p["id"], "expected": "겹치지 않는 사람",
                           "message": f"{row}행: 앞 행과 같은 사람({p['name']})이라 건너뜀"})
            continue
        taken.add(p["id"])
        kept.append(p)
    parsed_nurses[:] = kept
    return taken | protected


def _build_diff(parsed_nurses: list, existing_nurses: list, matched_ids: set,
                replace_all: bool) -> dict:
    by_id = {n["id"]: n for n in existing_nurses}

    will_add = []
    will_update = []
    unchanged = 0

    for p in parsed_nurses:
        old = by_id.get(p["id"])
        if old is None:
            will_add.append({
                "id": p["id"], "name": p["name"], "group": p.get("group", ""),
            })
            continue

        diff_fields = []
        for key in _NURSE_DIFF_FIELDS:
            old_v = old.get(key)
            new_v = p.get(key)
            if isinstance(old_v, list):
                old_v = sorted(old_v or [])
            if isinstance(new_v, list):
                new_v = sorted(new_v or [])
            if old_v != new_v:
                diff_fields.append({
                    "field": key, "old": old.get(key), "new": p.get(key),
                })
        if diff_fields:
            will_update.append({
                "id": p["id"], "name": p["name"],
                "group": p.get("group", ""), "fields": diff_fields,
            })
        else:
            unchanged += 1

    will_delete = []
    if replace_all:
        for n in existing_nurses:
            if n["id"] not in matched_ids:
                will_delete.append({
                    "id": n["id"], "name": n["name"],
                    "group": n.get("group", ""),
                })

    return {
        "will_add": will_add,
        "will_update": will_update,
        "will_delete": will_delete,
        "unchanged_count": unchanged,
    }


@app.post("/api/nurses/import/preview")
def nurse_import_preview(body: dict):
    """업로드 전 미리보기: 어떤 행이 추가/수정/삭제될지 계산만 하고 DB는 건드리지 않음."""
    rows = _decode_nurse_table_rows(body)
    replace_all = bool(body.get("replace_all", False))

    parsed = _parse_nurses_rows(rows)
    existing = db.get_nurses()
    matched_ids = _resolve_nurse_ids(parsed["nurses"], existing, parsed["fields"], parsed["errors"])
    _link_preceptor_names(parsed["nurses"], existing, parsed["errors"])
    diff = _build_diff(parsed["nurses"], existing, matched_ids, replace_all)

    return {
        "ok": True,
        "errors": parsed["errors"],
        "parsed_count": len(parsed["nurses"]),
        "replace_all": replace_all,
        **diff,
    }


@app.post("/api/nurses/import")
def nurse_import(body: dict):
    """
    CSV 파싱 + 매칭 + 저장.
    body: {"csv": "<text>"} 또는 {"csv_b64": "<base64>"} + "replace_all"(bool)
    """
    rows = _decode_nurse_table_rows(body)
    replace_all = bool(body.get("replace_all", False))

    parsed = _parse_nurses_rows(rows)
    nurses_to_save = parsed["nurses"]
    errors = parsed["errors"]
    existing = db.get_nurses()
    matched_ids = _resolve_nurse_ids(nurses_to_save, existing, parsed["fields"], errors)
    _link_preceptor_names(nurses_to_save, existing, errors)

    if not nurses_to_save:
        raise HTTPException(
            400,
            f"유효한 행이 없습니다. 오류 {len(errors)}건: "
            + "; ".join(e["message"] for e in errors[:5]),
        )

    try:
        # 업서트를 먼저, 삭제는 마지막에 — 중간 실패 시 '삭제만 반영되고 신규는
        # 미반영'되는 최악의 경우(데이터 소실)를 피한다.
        for nurse in nurses_to_save:
            db.upsert_nurse(nurse)
        if replace_all:
            for n in existing:
                if n["id"] not in matched_ids:
                    db.delete_nurse(n["id"])
    except Exception as e:
        raise HTTPException(500, f"DB 저장 실패: {e}")

    return {
        "ok": True,
        "imported": len(nurses_to_save),
        "errors": errors,
        "replaced": replace_all,
    }


# ── 표 파일 파싱 (붙여넣기 모달의 '파일에서 읽기') ────────────────────────────

_TABLE_FILE_MAX_CELLS = 200_000  # 시트당 셀 상한 — 실수로 올린 초대형 파일 방어


def _cell_to_str(v) -> str:
    """엑셀 셀 값 → 문자열. 날짜는 ISO(YYYY-MM-DD)로 — 클라이언트 날짜 해석이 월·연도까지 받게."""
    import datetime as _dt

    if v is None:
        return ""
    if isinstance(v, _dt.datetime):
        if v.hour == 0 and v.minute == 0 and v.second == 0:
            return v.date().isoformat()
        return f"{v.date().isoformat()} {v.hour:02d}:{v.minute:02d}"
    if isinstance(v, _dt.date):
        return v.isoformat()
    if isinstance(v, _dt.time):
        return f"{v.hour:02d}:{v.minute:02d}"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def _comment_text(comment) -> str:
    """셀 메모 → 본문만. 스레드 댓글은 옛 엑셀용 안내문과 '댓글:'·'답글:' 머리줄을, 옛 메모는 첫 줄 '작성자:' 를 뗀다."""
    text = comment.text or ""
    mark = "linkid=870924"   # 스레드 댓글을 옛 메모로 풀어 쓸 때 엑셀이 붙이는 안내문의 끝
    if mark in text:
        # 안내문 뒤는 '머리줄:' + 들여 쓴 본문의 반복. 머리줄 글자는 엑셀 언어마다 달라 들여쓰기로 가른다
        return " / ".join(ln.strip() for ln in text.split(mark, 1)[1].splitlines() if ln[:1] == " " and ln.strip())
    author = comment.author or ""
    if author and text.startswith(author + ":"):
        text = text[len(author) + 1:]
    return text.strip()


def _parse_xlsx_sheets(raw: bytes) -> list:
    """xlsx/xlsm 바이트 → [{name, rows, notes}]. 병합 셀은 좌상단 값을 범위 전체로 전파.
    notes 는 메모·스레드 댓글이 달린 칸 [[행, 열, 글]] — rows 와 같은 0부터 세는 자리."""
    import io

    try:
        import openpyxl
    except ImportError:
        raise HTTPException(500, "openpyxl이 설치되어 있지 않습니다 (pip install openpyxl)")

    # 병합 범위는 적재하면서 칸마다 객체가 생긴다 — 수 KB 파일의 큰 병합 하나가 수 초·수백 MB 를 먹어
    # 적재 뒤의 셀 상한 검사로는 막지 못했다. 적재 전에 시트 XML 의 병합 칸 수를 센다.
    import re
    import zipfile
    from openpyxl.utils.cell import range_boundaries
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            for name in z.namelist():
                if not name.endswith(".xml"):
                    continue
                cells = 0
                for ref in re.findall(rb'<(?:\w+:)?mergeCell\b[^>]*\bref="([A-Za-z]+\d+:[A-Za-z]+\d+)"', z.read(name)):
                    c1, r1, c2, r2 = range_boundaries(ref.decode())
                    cells += (r2 - r1 + 1) * (c2 - c1 + 1)
                if cells > _TABLE_FILE_MAX_CELLS:
                    raise HTTPException(400, f"시트의 병합 셀이 너무 큽니다 (셀 {_TABLE_FILE_MAX_CELLS:,}개 초과)")
    except (zipfile.BadZipFile, ValueError):
        pass   # 깨진 파일은 아래 load_workbook 이 알린다

    try:
        wb = openpyxl.load_workbook(io.BytesIO(raw), data_only=True)
    except Exception as e:
        raise HTTPException(400, f"엑셀 파일을 열 수 없습니다: {e}")

    sheets = []
    for ws in wb.worksheets:
        if ws.max_row * ws.max_column > _TABLE_FILE_MAX_CELLS:
            raise HTTPException(400, f"시트 '{ws.title}'가 너무 큽니다 (셀 {_TABLE_FILE_MAX_CELLS:,}개 초과)")
        grid, notes = [], []
        for r, row in enumerate(ws.iter_rows()):
            grid.append([_cell_to_str(c.value) for c in row])
            notes += [[r, i, t] for i, c in enumerate(row) if c.comment and (t := _comment_text(c.comment))]
        # 병합 셀 전파 — 병동 양식은 날짜/이름 헤더가 병합돼 있는 경우가 많다
        for rng in ws.merged_cells.ranges:
            top = _cell_to_str(ws.cell(rng.min_row, rng.min_col).value)
            if not top:
                continue
            for r in range(rng.min_row - 1, rng.max_row):
                for c in range(rng.min_col - 1, rng.max_col):
                    if r < len(grid) and c < len(grid[r]) and not grid[r][c]:
                        grid[r][c] = top
        # 끝쪽 빈 행/열 정리
        while grid and not any(s.strip() for s in grid[-1]):
            grid.pop()
        for row in grid:
            while row and not row[-1].strip():
                row.pop()
        if grid:
            sheets.append({"name": ws.title, "rows": grid, "notes": notes})
    return sheets


def _parse_delimited_sheets(raw: bytes, filename: str) -> list:
    """csv/tsv/txt 바이트 → [{name, rows}]. 인코딩 자동 감지(CP949 폴백)."""
    text = None
    for enc in _CSV_ENCODINGS:
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise HTTPException(400, "지원되지 않는 인코딩 (UTF-8 / CP949 모두 실패)")
    if text.startswith("\ufeff"):
        text = text[1:]

    lines = text.splitlines()
    first_line = lines[0] if lines else ""
    delimiter = "\t" if "\t" in first_line else ","
    rows = _csv_rows(text, delimiter)
    while rows and not any(s.strip() for s in rows[-1]):
        rows.pop()
    return [{"name": filename, "rows": rows}] if rows else []


@app.post("/api/parse-table-file")
def parse_table_file(body: dict):
    """
    xlsx/xlsm/csv/tsv 파일(base64) → 시트별 2D 문자열 그리드.
    붙여넣기 모달의 '파일에서 읽기' — 결과는 클라이언트 매칭 파이프라인에 그대로 공급된다.
    body: {"file_b64": "<base64>", "filename": "표.xlsx"}
    """
    import base64

    filename = str(body.get("filename") or "")
    file_b64 = body.get("file_b64")
    if not file_b64:
        raise HTTPException(400, "file_b64가 비어 있습니다.")
    try:
        raw = base64.b64decode(file_b64)
    except Exception as e:
        raise HTTPException(400, f"base64 디코딩 실패: {e}")

    lower = filename.lower()
    if lower.endswith(".xls"):
        raise HTTPException(400, "구형 xls(97-2003)는 지원되지 않습니다 — 엑셀에서 xlsx로 다시 저장하거나, 표를 복사해 붙여넣으세요.")
    if lower.endswith((".xlsx", ".xlsm")):
        sheets = _parse_xlsx_sheets(raw)
    elif lower.endswith((".csv", ".tsv", ".txt")):
        sheets = _parse_delimited_sheets(raw, filename)
    else:
        raise HTTPException(400, "지원 형식: xlsx, xlsm, csv, tsv, txt")

    return {"ok": True, "sheets": sheets}


@app.get("/health")
def health():
    return {"status": "healthy", "message": "서버가 정상 동작 중입니다."}


# ── 프론트엔드 서빙 ─────────────────────────────────────────────────────────

@app.get("/")
def index():
    html_path = Path(__file__).parent.parent / "frontend" / "index.html"
    if html_path.exists():
        return FileResponse(str(html_path))
    raise HTTPException(status_code=404, detail="index.html not found")


# ── 간호사 API ────────────────────────────────────────────────────────────────

@app.get("/api/nurses")
def get_nurses():
    return db.get_nurses()


@app.post("/api/nurses")
def upsert_nurse(nurse: Nurse):
    db.upsert_nurse(nurse.model_dump())
    return {"ok": True}


@app.delete("/api/nurses/{nurse_id}")
def delete_nurse(nurse_id: str):
    db.delete_nurse(nurse_id)
    return {"ok": True}


@app.post("/api/nurses/reorder")
def reorder_nurses(body: dict):
    ids = body.get("ids", [])
    db.reorder_nurses(ids)
    return {"ok": True}


# ── 규칙 API ──────────────────────────────────────────────────────────────────

def _bad_rule_keys(rules: dict) -> list:
    """규칙 모델이 못 읽는 값의 키 — 빈칸으로 저장된 null · 글자 · 정수 칸의 소수 · 범위 밖 숫자."""
    from pydantic import ValidationError

    from .models import Rules
    bad = []
    for k, v in rules.items():
        if k in Rules.model_fields:
            try:
                Rules(**{k: v})
            except ValidationError:
                bad.append(k)
    return bad


@app.get("/api/rules")
def get_rules():
    # 기본값 위에 저장값 — 새로 생긴 규칙 키(병원 휴일 등)도 옛 DB 에서 기본값으로 보인다.
    # '여성 생휴 먼저 챙기기'는 화면 기본값이 켬이다(결정 1-102) — 규칙을 한 번도 저장하지 않은 병동이 모델 기본값(끔)을 받아
    # 병동마다 다르게 시작했다. 모델 기본값은 '요청에 없으면 끔'이라 그대로 둔다.
    # 예전에 빈칸으로 저장된 값(null)은 버리고 기본값으로 읽는다 — 그 값이 요청에 실리면 만들기가 매번 422 로 막혔다 (결정 1-116)
    from .models import Rules
    stored = db.get_rules()
    bad = set(_bad_rule_keys(stored))
    return {**Rules().model_dump(), "autoMenstrualLeave": True, **{k: v for k, v in stored.items() if k not in bad}}


@app.post("/api/rules")
def save_rules(rules: dict):
    # 받은 값을 모델로 검사한다 (결정 1-116) — 숫자 칸을 비운 채 저장하면 null 이 들어가, 그 뒤 만들기 · 자동 저장 · 신호등이 모두 422 로 막혔다
    bad = _bad_rule_keys(rules)
    if bad:
        raise HTTPException(status_code=422, detail=f"규칙 값이 맞지 않습니다 ({', '.join(bad)}) — 숫자 칸이 비었거나 범위를 벗어났습니다")
    db.save_rules(rules)
    return {"ok": True}


# ── 요구사항 API ──────────────────────────────────────────────────────────────

@app.get("/api/requirements")
def get_requirements():
    req = db.get_requirements()
    if not req:
        from .models import Requirements
        return Requirements().model_dump()
    return req


@app.post("/api/requirements")
def save_requirements(body: dict):
    from pydantic import ValidationError

    from .models import Requirements
    try:
        Requirements(**body)                 # 빈칸(null) · 글자를 저장하지 않는다 — 요청에 실리면 만들기가 막힌다 (결정 1-116)
    except ValidationError:
        raise HTTPException(status_code=422, detail="필요 인원 값이 맞지 않습니다 — 숫자 칸이 비었습니다")
    db.save_requirements(body)
    return {"ok": True}


# ── 근무 API ──────────────────────────────────────────────────────────────────

@app.get("/api/shifts")
def get_shifts():
    return db.list_shifts()


@app.post("/api/shifts")
def save_shift(body: dict):
    # 병동이 보태는 근무(기본 코드가 아닌 근무 시간대)는 시작·끝 시각이 있어야 한다 — 엔진이 그 시간으로 근무 사이 휴식을 잰다 (결정 1-92)
    from .scheduler_base import BUILTIN_WORK_CODES, parse_shift_hours
    if (body.get("period") in ("day", "day1", "evening", "middle", "night") and body.get("code") not in BUILTIN_WORK_CODES
            and not parse_shift_hours(body.get("hours"))):
        raise HTTPException(400, "근무 시간을 넣어 주세요 (예: 09:00~18:00). 이 시간으로 앞뒤 근무 사이의 휴식을 잽니다.")
    db.save_shift(
        code=body["code"],
        name=body["name"],
        period=body["period"],
        is_charge=body.get("is_charge", False),
        hours=body.get("hours", ""),
        color_bg=body.get("color_bg", "#f3f4f6"),
        color_text=body.get("color_text", "#374151"),
        sort_order=body.get("sort_order", 0),
        auto_assign=body.get("auto_assign", True),
    )
    return {"ok": True}


# 기본 근무는 지울 수 없다 — 화면(settings-defs.js deleteShift)과 같은 목록. V 도 (2026-10-26, 결정 1-56)
_PROTECTED_SHIFTS = {"DC", "D", "D1", "EC", "E", "중", "NC", "N", "OF", "주", "V"}


@app.delete("/api/shifts/{code}")
def delete_shift(code: str):
    if code in _PROTECTED_SHIFTS:
        raise HTTPException(400, "기본 근무는 삭제할 수 없습니다.")
    db.delete_shift(code)
    return {"ok": True}


# ── 스케줄 생성 API ───────────────────────────────────────────────────────────

# 일별 인원 사전 검증
from datetime import date as _date, timedelta as _td

def _attach_wish_boosts(request: GenerateRequest) -> Optional[dict]:
    """직전 달들의 위시 거절 이력에서 간호사별 가중 배수를 산출해 request에 주입.
    배수 = 1 + 0.5×누적 미반영 (최대 3배). '지난달 거절당한 사람 우선'의 자동화."""
    try:
        if not any((n.wishes or {}) for n in request.nurses):
            return None
        ledger = db.compute_wish_ledger(request.year, request.month)
        boosts = {}
        for n in request.nurses:
            ent = ledger.get(n.id)
            if ent:
                rejected = max(0, ent["requested"] - ent["granted"])
                if rejected:
                    boosts[n.id] = round(min(3.0, 1.0 + 0.5 * rejected), 2)
        if boosts:
            request.wish_boosts = boosts
        return {"ledger": ledger, "boosts": boosts}
    except Exception:
        return None


def _attach_relax_boosts(request: GenerateRequest) -> Optional[dict]:
    """직전 달들에 원티드(사전입력)가 완화로 뒤집힌 간호사에게 유지 보너스 배수를 주입.
    배수 = 1 + 0.5×누적 뒤집힘 (최대 3배) — 위시 보정과 같은 공식. '지난달 당한 사람은
    이번 달 더 지킨다'의 자동화 (제1원칙 8, M6 P2①)."""
    try:
        if not request.prev_schedule:
            return None
        ledger = db.compute_relax_ledger(request.year, request.month)
        boosts = {}
        for n in request.nurses:
            ent = ledger.get(n.id)
            if ent and ent.get("overridden"):
                boosts[n.id] = round(min(3.0, 1.0 + 0.5 * ent["overridden"]), 2)
        if boosts:
            request.relax_boosts = boosts
        return {"ledger": ledger, "boosts": boosts}
    except Exception:
        return None


def _attach_fairness_offsets(request: GenerateRequest) -> Optional[dict]:
    """공정성 원장(직전 3개월 저장본 누적)을 켜진 규칙별 오프셋으로 request에 주입.
    night_fairness → fairness_offsets(누적 야간), weekend_fairness → weekend_offsets
    (누적 주말·공휴일 근무일, 합집합). 규칙이 없으면 그 오프셋은 건드리지 않는다.
    저장본 파생이라 별도 기록이 필요 없다 (M6 P3②, 결정 1-21)."""
    try:
        rts = {getattr(r, "rule_type", "") for r in request.scoring_rules
               if getattr(r, "enabled", True)}
        want_n = "night_fairness" in rts
        want_w = "weekend_fairness" in rts
        if not (want_n or want_w):
            return None
        fl = db.compute_fairness_ledger(request.year, request.month)
        out = {"ledger": fl}
        if want_n:
            offsets = {nid: int(ent.get("nights") or 0)
                       for nid, ent in fl.items() if ent.get("nights")}
            if offsets:
                request.fairness_offsets = offsets
                out["fairness_offsets"] = offsets
        if want_w:
            offsets = {nid: int(ent.get("weekend_holiday") or 0)
                       for nid, ent in fl.items() if ent.get("weekend_holiday")}
            if offsets:
                request.weekend_offsets = offsets
                out["weekend_offsets"] = offsets
        return out
    except Exception:
        return None


def _attach_prev_tail_nights(request: GenerateRequest) -> list:
    """전월N 을 이 달 표에 함께 보이는 지난달 칸(사전입력)에 맞춘다 — 돌려주는 것 = 바꾼 사람 [(id, 앞 값, 새 값)] (결정 1-104).
    전월N 이 저장본에서 센 값 그대로일 때만 고친다 — 사람이 직접 적어 둔 값은 이미 맞춘 것으로 본다(두 번 더하지 않는다)."""
    try:
        if not getattr(request.rules, "maxNightTwoMonth", False) or not request.prev_schedule:
            return []
        delta = db.prev_month_tail_night_delta(request.year, request.month, request.prev_schedule)
        if not delta:
            return []
        saved = db.compute_prev_month_nights(request.year, request.month)
        nights, changed = dict(request.prev_month_nights or {}), []
        for nid, d in delta.items():
            old = int(nights.get(nid) or 0)
            if old == int(saved.get(nid) or 0):
                nights[nid] = max(0, old + d)
                changed.append((nid, old, nights[nid]))
        if changed:
            request.prev_month_nights = nights
        return changed
    except Exception:
        return []


def _attach_prev_juhu(request: GenerateRequest) -> None:
    """주휴 이동 허용 + 블록 잠금일 때 지난달 저장본의 주휴 날짜를 주입 — 달이 블록 중간에서 시작하면
    엔진이 그 블록의 지난달 요일을 이어받는다 (결정 1-37). 저장본이 없으면 아무것도 안 한다."""
    try:
        if request.allow_juhu_relax and request.juhu_block_lock and not request.prev_juhu_dates:
            got = db.compute_prev_month_juhu(request.year, request.month)
            if got:
                request.prev_juhu_dates = got
    except Exception:
        pass


def _build_wish_report(request: GenerateRequest, result: dict) -> Optional[dict]:
    """생성 결과 대비 위시 반영 리포트 — 간호사별 신청/반영/미반영 목록."""
    if not result.get("success"):
        return None
    sched = result.get("schedule") or {}
    per_nurse = []
    total_req = total_ok = 0
    month_prefix = f"{request.year:04d}-{request.month:02d}-"
    for n in request.nurses:
        wishes = n.wishes or {}
        if not wishes:
            continue
        ns = sched.get(n.id) or {}
        requested = granted = 0
        unmet = []
        leave_filled = []   # OFF 위시를 OF가 아니라 연차·휴가(V/생/…)로 채운 날 — 반영은 맞지만 연차가 소진된다
        for day_str, wish in wishes.items():
            ds = str(day_str)
            if "-" in ds:
                dk = ds
                if not dk.startswith(month_prefix):
                    continue
            else:
                try:
                    dk = f"{month_prefix}{int(ds):02d}"
                except (ValueError, TypeError):
                    continue
            assigned = ns.get(dk, "")
            # 신규의 트레이닝 날('/'+프리셉터 근무)은 엔진이 고르지 않는다 — 위시 대상이 아니다
            # (미반영으로 세면 다음 달 위시 보정이 그를 끌어올린다)
            if not assigned or assigned.startswith("/"):
                continue
            requested += 1
            if wish == "OFF":
                ok = assigned in db.WISH_REST_LIKE or assigned in db.WISH_LEAVE_LIKE
                if ok and assigned in db.WISH_LEAVE_LIKE:
                    leave_filled.append(dk)
            else:
                ok = (assigned == wish)
            if ok:
                granted += 1
            else:
                unmet.append({"date": dk, "wish": wish, "assigned": assigned})
        if requested:
            total_req += requested
            total_ok += granted
            per_nurse.append({
                "nurse_id": n.id, "name": n.name,
                "requested": requested, "granted": granted, "unmet": unmet,
                "leave_filled": len(leave_filled), "leave_filled_dates": leave_filled,
                "boost": (request.wish_boosts or {}).get(n.id),
            })
    if not per_nurse:
        return None
    per_nurse.sort(key=lambda r: (r["granted"] / r["requested"], -len(r["unmet"])))
    return {"total_requested": total_req, "total_granted": total_ok,
            "total_leave_filled": sum(r["leave_filled"] for r in per_nurse),
            "per_nurse": per_nurse}


def _validate_locked_conflicts(request: GenerateRequest) -> Optional[str]:
    """잠긴 셀의 사전입력이 규칙에 의해 무효화(드롭)되는 충돌 검출.
    '잠금은 완화에서도 고정'이 약속이지만, 공휴일 OF 금지 같은 규칙이 사전입력
    자체를 드롭하면 잠금이 적용될 수 없다 — 조용히 무시하지 말고 경고한다."""
    from .scheduler_base import night_keeper_in_month, _PRE_ALIAS
    locked = request.locked_cells or {}
    first_key = f"{request.year:04d}-{request.month:02d}-01"   # 지난달 칸은 기록이라 지우지 않는다
    prev = request.prev_schedule or {}
    holidays = set(request.holidays or [])
    name_by_id = {n.id: n.name for n in request.nurses}
    # 야간전담(나이트킵)은 법을 받지 못해 공휴일에도 OF로 쉰다 — 그 사람의 공휴일 OF 는 정상.
    # 나이트킵인지는 그 칸의 달로 본다 (생성 범위 끝의 다음 달 며칠 — 엔진 _keeper_on 과 같게)
    by_id = {n.id: n.model_dump() for n in request.nurses}
    bad = []
    for nid, cells in locked.items():
        for dt_str, flag in (cells or {}).items():
            if not flag:
                continue
            if dt_str < first_key:
                continue
            nd = by_id.get(nid)
            try:
                ky, km = int(dt_str[:4]), int(dt_str[5:7])
            except ValueError:
                ky, km = request.year, request.month
            if nd and night_keeper_in_month(nd, ky, km):
                continue
            pre = (prev.get(nid) or {}).get(dt_str)
            pre = _PRE_ALIAS.get(pre, pre)          # 번표 표기 OFF → OF (엔진과 같게)
            if pre == "OF" and dt_str in holidays:
                bad.append(f"  · {name_by_id.get(nid, nid)} {dt_str}: 공휴일 OF 잠금")
    if not bad:
        return None
    return ("⚠ 공휴일에 일반 간호사는 OF 대신 '법'으로 쉬어서 아래 잠금이 적용되지 않습니다 "
            "('법' 코드로 바꿔 주세요. 야간전담은 공휴일에도 OF):\n" + "\n".join(bad[:8]))


def _validate_staffing(request: GenerateRequest, leave_shifts: list, rest_shifts: list) -> Optional[str]:
    """
    prev_schedule의 고정 근무를 반영한 후, 각 날짜별 근무 가능 인원이
    요구사항을 충족할 수 있는지 사전 검증.
    부족한 날이 있으면 경고 메시지 반환, 없으면 None.
    """
    from .scheduler_base import _PRE_ALIAS, generation_bounds, trainee_last_day
    weekday_keys = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
    year, month = request.year, request.month
    first = _date(year, month, 1)

    req_dict = request.requirements.model_dump()
    off_shifts = leave_shifts + rest_shifts
    prev = request.prev_schedule or {}
    warnings = []
    # 신규간호사는 트레이닝 날엔 인원으로 세지 않는다 — 마지막 트레이닝 날은 엔진과 같은 규칙
    # (끝나는 날과 생성 범위 안 '/' 칸 중 늦은 쪽, None = 계속 트레이닝)
    g0, g1 = generation_bounds(year, month)
    range_iso = {(g0 + _td(days=i)).strftime("%Y-%m-%d") for i in range((g1 - g0).days + 1)}
    in_training = {}
    for nurse in request.nurses:
        if nurse.is_trainee:
            lt = trainee_last_day(nurse.model_dump(), prev.get(nurse.id), range_iso)
            in_training[nurse.id] = lt.strftime("%Y-%m-%d") if lt else "9999-12-31"

    cur = first
    while cur <= g1:   # 끝에 붙은 다음 달 며칠도 — 엔진이 그날 인원을 건다 (결정 1-47)
        dt_str = cur.strftime("%Y-%m-%d")
        weekday_key = weekday_keys[cur.weekday()]
        per_day = request.per_day_requirements or {}
        # 날짜별 인원은 요일 기본에 덮어쓴다 (엔진과 같다 — 한 시간대만 넣은 값도 있다)
        day_req = {**req_dict.get(weekday_key, {}), **(per_day.get(dt_str) or {})}

        unavailable = sum(
            1 for nurse in request.nurses
            if dt_str <= in_training.get(nurse.id, "")
            or _PRE_ALIAS.get(prev.get(nurse.id, {}).get(dt_str, ""),
                              prev.get(nurse.id, {}).get(dt_str, "")) in off_shifts
        )
        available = len(request.nurses) - unavailable

        total_needed = sum(day_req.get(p, 0) for p in ["D", "E", "N"])
        if available < total_needed:
            warnings.append(
                f"{cur.strftime('%m/%d')}({['월','화','수','목','금','토','일'][cur.weekday()]}): "
                f"필요 {total_needed}명, 가용 {available}명 (부족 {total_needed - available}명)"
            )
        cur += _td(days=1)

    if warnings:
        return "경고: 일부 날짜에 인원이 부족할 수 있습니다.\n" + "\n".join(warnings[:5]) + (
            f"\n... 외 {len(warnings)-5}일" if len(warnings) > 5 else ""
        )
    return None


@app.post("/api/estimate")
def estimate(request: GenerateRequest):
    """스케줄 생성 전 예상 소요시간(초) 반환."""
    try:
        if not request.scoring_rules:
            raw = db.list_scoring_rules()
            request.scoring_rules = [ScoringRule(**r) for r in raw]
        if not request.shifts:
            from .models import ShiftDef
            raw = db.list_shifts()
            request.shifts = [ShiftDef(**s) for s in raw]
        scheduler = NurseScheduler(request)
        return {"estimated_seconds": scheduler.estimate_seconds()}
    except Exception as e:
        logger.error("Server error: %s\n%s", e, traceback.format_exc())
        raise HTTPException(status_code=500, detail="서버 오류가 발생했습니다. 다시 시도해주세요.")


@app.post("/api/generate/stop")
def stop_generate():
    """진행 중인 스케줄 생성을 중지하고 지금까지 찾은 최선의 해를 반환하도록 신호."""
    # is_active(어댑터 등록) 대신 is_running(수명주기 래치) 기준 — 모델 빌드
    # 구간(어댑터 등록 전)에 눌린 중지도 플래그로 보존되어, register() 시점에
    # 자동으로 cancel이 전달된다.
    if solver_progress.is_running():
        solver_progress.request_cancel()
        return {"ok": True, "message": "중지 신호를 전송했습니다."}
    return {"ok": False, "message": "진행 중인 생성이 없습니다."}


@app.get("/api/generate/stream")
def generate_stream():
    """SSE: 솔버 로그 + 진행 상황 실시간 스트리밍"""
    def event_gen():
        import time
        # 생성이 시작될 때까지 최대 30초 대기 — 프론트는 POST /api/generate 보다 스트림을 먼저 연다.
        # 큐에 지난 실행의 로그가 남아 있다고 기다리지 않으면 그것만 흘리고 생성 전에 'done' 으로 끝나
        # 그 생성 내내 진행·로그가 안 보였다 (큐는 생성을 시작할 때 solver_progress 가 비운다)
        waited = 0
        while not solver_progress.is_running() and waited < 30:
            time.sleep(0.2)
            waited += 0.2
        while True:
            # 로그 메시지 우선 드레인
            try:
                item = _log_queue.get(timeout=0.05)
                yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
                continue
            except queue.Empty:
                pass
            # 솔버 종료 + 큐 비어있으면 done
            if not solver_progress.is_active() and _log_queue.empty() and not solver_progress.is_running():
                yield "data: {\"type\":\"done\"}\n\n"
                break
            # 1초 heartbeat — 현재 progress 전송
            prog = solver_progress.get_progress()
            prog["type"] = "progress"
            yield f"data: {json.dumps(prog)}\n\n"
            time.sleep(1)
    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/generate/progress")
def get_generate_progress():
    """생성 중 실시간 진행 상황 반환 (2초 간격 폴링용)"""
    return solver_progress.get_progress()


def _carry_bound(result: dict, request: GenerateRequest) -> None:
    """이어 찾기 — 같은 모델(지문)이면 앞 실행의 하한을 이어 써서 차이를 잰다 (결정 1-50).
    다시 찾으면 하한은 처음부터 다시 쌓여, 그대로 두면 같은 표인데도 앞 실행보다 차이가 커 보였다."""
    import math
    obj, lb = result.get("objective"), result.get("mip_dual_bound")
    if (request.prev_bound is None or not request.prev_fingerprint or obj is None or lb is None
            or request.prev_fingerprint != result.get("model_fingerprint")
            or not (math.isfinite(obj) and math.isfinite(lb))):
        return
    gap, bound = solver_progress.combined_gap(obj, lb, request.prev_bound)
    result["mip_dual_bound"] = bound
    unit = result.get("score_unit")
    if unit:      # 합쳐 푼 풀이 — 이은 하한으로 배점만의 차이를 다시 잰다 (결정 1-106)
        _s, result["score_bound"], gap = solver_progress.score_view(obj, bound, unit, result.get("score_offset") or 0.0)
    result["mip_gap_percent"] = gap


def _drop_non_finite(result: dict) -> None:
    """inf·nan 은 JSON 에 못 싣는다 — 실으면 이 응답과 새로고침 복구(/api/generate/result)가 500 이었다 (리뷰 2026-10-19)."""
    for k in [k for k, v in result.items() if isinstance(v, float) and not math.isfinite(v)]:
        result.pop(k)


def _mark_continuation(result: dict, request: GenerateRequest) -> None:
    """이어 찾기 결과 표시 — improved: 같은 모델(지문)에서 앞 표보다 감점이 낮은가 (결정 1-50).
    화면과 새로고침 복구가 이것으로 표를 바꿀지 가른다 — 모델이 다르면(완화 경로가 갈리거나 엔진이 다르면) 목적식이 달라 견주지 않는다."""
    import math
    obj = result.get("objective")
    result["continued"] = True
    result["improved"] = bool(
        result.get("success") and obj is not None and math.isfinite(obj)
        and request.prev_objective is not None and request.prev_fingerprint
        and request.prev_fingerprint == result.get("model_fingerprint")
        and obj < request.prev_objective - 1e-6)


def _run_race(request: GenerateRequest) -> dict:
    """두 엔진 레이스 — HiGHS와 CP-SAT를 동시 실행, 먼저 성공한 쪽을 채택하고
    패자는 즉시 중지(cancel_all_adapters, 사용자 취소 플래그는 건드리지 않음).

    안전성: 승자 확정 후 양 스레드를 bounded join으로 정리한다. 드물게 패자(특히
    incumbent 없는 CP-SAT)가 콜백 게이트 때문에 즉시 멈추지 못하면 데몬 스레드로
    남지만, generate()의 solver_progress.end()가 레지스트리를 비우므로 다음 생성이
    409로 막히거나 상태가 오염되지 않는다(패자 결과는 폐기)."""
    from .scheduler_cpsat import CpSatScheduler
    results: dict = {}
    first_success = threading.Event()
    decide_lock = threading.Lock()
    winner = {"name": None}

    def _run(name, factory):
        solver_progress.bind_thread()   # 이 생성이 끝난 뒤 패자가 여는 풀이는 곧바로 취소된다
        try:
            res = factory(request).solve()
        except Exception as e:  # 한 엔진이 터져도 다른 엔진 결과로 진행
            res = {"success": False, "message": f"[{name}] 오류: {e}", "schedule": {}}
        results[name] = res
        if res.get("success"):
            with decide_lock:
                if winner["name"] is None:
                    winner["name"] = name
                    first_success.set()
                    solver_progress.cancel_all_adapters()  # 패자 중지

    threads = []
    for name, factory in (("HiGHS", NurseScheduler), ("CP-SAT", CpSatScheduler)):
        t = threading.Thread(target=_run, args=(name, factory), daemon=True, name=f"race-{name}")
        t.start()
        threads.append(t)

    # 첫 성공 OR 둘 다 종료까지 대기 — 솔버 자체 time_limit가 전체 백스톱.
    # (둘 다 빠르게 실패하면 first_success가 안 떠도 all-dead로 즉시 빠져나가야 함)
    import time as _time
    overall = float(getattr(request, "time_limit", 1200) or 1200) + 60
    deadline = _time.monotonic() + overall
    while not first_success.is_set() and any(t.is_alive() for t in threads):
        if _time.monotonic() > deadline:
            break
        first_success.wait(timeout=0.1)
    solver_progress.cancel_all_adapters()  # 안전망: 승자 유무와 무관하게 남은 어댑터 취소
    for t in threads:  # 패자 정리(HiGHS는 즉시, CP-SAT는 다음 incumbent까지) — 최대 30s 바운드
        t.join(timeout=30)

    win = winner["name"]
    if win and results.get(win, {}).get("success"):
        res = dict(results[win])
        res["race_winner"] = win
        base = res.get("message", "")
        res["message"] = f"[{win} 우승] {base}" if base else f"{win} 엔진이 먼저 해를 찾았습니다."
        return res
    # 성공한 엔진이 없음 → 더 유용한 메시지(둘 다 infeasible/timeout)를 HiGHS 우선 반환
    for name in ("HiGHS", "CP-SAT"):
        if name in results:
            res = dict(results[name])
            res["race_winner"] = None
            return res
    return {"success": False, "message": "레이스 실패 (두 엔진 모두 결과 없음).", "schedule": {}}


@app.post("/api/generate")
def generate(request: GenerateRequest):
    global _last_mip_gap, _last_generate_result, _generating_profile_id
    # 이전 솔버가 아직 돌고 있으면 거부 (체크-시작을 원자적으로)
    if not solver_progress.try_begin():
        raise HTTPException(status_code=409, detail="이미 생성이 진행 중입니다. 중지 후 다시 시도하세요.")
    _last_mip_gap = None
    _last_generate_result = None  # 새 생성 시작 시 이전 결과 초기화
    pid = _generating_profile_id = _current_profile_id
    tag = {"profile_id": pid, "year": request.year, "month": request.month}
    try:
        # shifts가 비어있으면 DB에서 로드
        if not request.scoring_rules:
            raw = db.list_scoring_rules()
            request.scoring_rules = [ScoringRule(**r) for r in raw]

        # shifts가 비어있으면 DB에서 로드
        if not request.shifts:
            from .models import ShiftDef
            raw = db.list_shifts()
            request.shifts = [ShiftDef(**s) for s in raw]

        leave_shifts = [s.code for s in request.shifts if s.period == "leave"]
        rest_shifts  = [s.code for s in request.shifts if s.period == "rest"]

        warning = _validate_staffing(request, leave_shifts, rest_shifts)
        lock_warn = _validate_locked_conflicts(request)
        if lock_warn:
            warning = (warning + "\n\n" + lock_warn) if warning else lock_warn
        wish_ctx = _attach_wish_boosts(request)
        relax_ctx = _attach_relax_boosts(request)
        # 공정성 원장 — night_fairness·weekend_fairness가 (직전 3개월 누적 + 당월)
        # 편차를 줄이도록 누적 오프셋을 자동 주입 (저장본 파생 — 별도 기록 불필요)
        fair_ctx = _attach_fairness_offsets(request)
        _attach_prev_juhu(request)
        tail_fix = _attach_prev_tail_nights(request)
        if tail_fix:      # 화면의 전월N 과 다른 값으로 풀었다는 것을 알린다
            names = {n.id: n.name for n in request.nurses}
            note = "전월 야간 수를 사전입력의 지난달 칸에 맞춰 셌습니다 — " + ", ".join(f"{names.get(i, i)} {a}→{b}회" for i, a, b in tail_fix)
            warning = (warning + "\n\n" + note) if warning else note
        solver_progress.set_prev_bound(request.prev_bound, request.prev_fingerprint)   # 이어 찾기 — 같은 모델의 진행 차이를 앞 하한과 합친다
        if request.solver == "race":
            result = _run_race(request)
        elif request.solver == "cpsat":
            from .scheduler_cpsat import CpSatScheduler
            result = CpSatScheduler(request).solve()
        else:
            result = NurseScheduler(request).solve()

        # MIP gap 및 중지 여부 추가 (race는 _run_race가 승자 gap을 이미 결과에 담음 →
        # HiGHS 패자의 stale _last_mip_gap로 CP-SAT 승자 gap을 덮어쓰지 않도록 제외)
        if _last_mip_gap is not None and request.solver != "race":
            import math
            if math.isfinite(_last_mip_gap):
                result["mip_gap_percent"] = round(_last_mip_gap * 100, 2)
        _carry_bound(result, request)
        if request.warm_start:
            _mark_continuation(result, request)
        _drop_non_finite(result)
        if solver_progress.is_cancelled() and result.get("success"):
            result["stopped"] = True

        # 실패하면 신호등과 같은 한 줄 원인을 맨 앞에 — 13단계 진단은 누적 단계에서 처음 터진 곳을
        # 짚어 엉뚱한 원인('야간전담 설정')을 대기도 한다. 한 사람·한 날의 충돌이면 그것을 먼저 말한다.
        # 완화를 켜고 실패했으면 넣지 않는다 — '사전입력 완화를 켜 주세요'가 거꾸로 읽히고, 완화 전 원인이라 이 실패의 답이 아니다
        if (not result.get("success") and not solver_progress.is_cancelled()
                and not request.allow_pre_relax):
            try:
                from .conflict_analyzer import check_feasibility
                fz = check_feasibility(request.model_copy(update={"allow_pre_relax": False}))
                if fz.get("status") == "infeasible" and fz.get("summary"):
                    result["summary"] = fz["summary"]
                    result["message"] = f"[원인] {fz['summary']}\n\n" + result.get("message", "")
                    if not result.get("anchored") and fz.get("focus"):
                        result["anchored"] = [fz["focus"]]
            except Exception:
                logger.exception("실패 원인 한 줄 요약 실패")
        if warning and not result.get("success"):
            result["message"] = warning + "\n\n" + result.get("message", "")
        elif warning:
            result["warning"] = warning

        # 위시 반영 리포트 — 거절의 투명성 (누가 몇 건 신청·반영됐는지 + 보정 배수)
        try:
            wr = _build_wish_report(request, result)
            if wr:
                if wish_ctx:
                    wr["ledger"] = wish_ctx.get("ledger") or {}
                result["wish_report"] = wr
        except Exception:
            pass
        # 공정성 원장 오프셋 — ⚖ 공정성 카드가 '누적이 이번 생성에 반영됐다'를 보여주도록 노출
        if fair_ctx and result.get("success"):
            for _k in ("fairness_offsets", "weekend_offsets"):
                if fair_ctx.get(_k):
                    result[_k] = fair_ctx[_k]
        # 생성 리포트 — run 레코더 집계 (end() 호출 전에 만들어야 함)
        try:
            report = solver_progress.build_report(result)
            if report:
                if relax_ctx and relax_ctx.get("boosts"):
                    result["relax_boosts"] = relax_ctx["boosts"]
                if result.get("relaxed_cells"):
                    report["relax_attempted"] = True
                if _current_profile_id == pid:   # 생성 중 다른 병동을 열었으면 그 병동 DB 에 이 생성 이력을 쓰지 않는다
                    try:
                        note, recent = db.insert_generation_run({
                            "year": request.year, "month": request.month,
                            "solver": request.solver,
                            "success": 1 if result.get("success") else 0,
                            "stopped": 1 if result.get("stopped") else 0,
                            "relaxed": 1 if report.get("relax_attempted") else 0,
                            "duration_s": report.get("duration_seconds"),
                            "final_gap": report.get("final_gap_percent"),
                            "num_vars": report.get("num_vars"),
                            "num_constraints": report.get("num_constraints"),
                            "nurse_count": len(request.nurses or []),
                            "pre_filled": sum(len(v) for v in (request.prev_schedule or {}).values()),
                            "time_limit": request.time_limit,
                            "mip_gap": request.mip_gap,
                        })
                        if note:
                            report["history_note"] = note
                        report["recent_runs"] = recent
                    except Exception:
                        pass
                result["generation_report"] = report
        except Exception:
            pass
        result.update(tag)   # 어느 병동·어느 달의 표인지 — 새로고침 복구·프론트가 맞는 화면에만 깐다
        _last_generate_result = result  # 결과 보관
        solver_progress.end()
        return result
    except Exception as e:
        solver_progress.end()
        _last_generate_result = {"success": False, "message": str(e), "schedule": {}, **tag}
        logger.error("Server error: %s\n%s", e, traceback.format_exc())
        raise HTTPException(status_code=500, detail="서버 오류가 발생했습니다. 다시 시도해주세요.")


@app.get("/api/generate/result")
def get_generate_result():
    """마지막 생성 결과 조회 (새로고침 복구용) — 지금 열린 병동의 생성만. 결과의 year·month 로 프론트가 달을 가린다.
    다른 병동의 생성이 도는 중이면 idle — 'running' 이면 이 화면이 끝까지 기다려도 받을 결과가 없다."""
    if solver_progress.is_running():
        return {"status": "running" if _generating_profile_id == _current_profile_id else "idle"}
    r = _last_generate_result
    if r is not None and r.get("profile_id") == _current_profile_id:
        return {"status": "done", "result": r}
    return {"status": "idle"}


class CheckScheduleRequest(GenerateRequest):
    schedule: Dict[str, Dict[str, str]] = {}


@app.post("/api/check_schedule")
def check_schedule(request: CheckScheduleRequest):
    """완성된 근무표가 앱 규칙과 다른 지점 목록 — 풀지 않고 세기만 한다 (결정 1-90, 근무 교환 검사).
    일별 인원 · 금지 전환 · 주별 OF · V 한도 · 월 야간 · 연속 근무·야간 · 신규-프리셉터 짝 (_pinned_rule_notes 와 같은 기준).
    지난달 칸은 사전입력(prev_schedule)의 기록을 쓴다. 생성 상태·저장본은 건드리지 않는다."""
    from datetime import date as _d
    from .scheduler import NurseScheduler
    if not request.shifts:
        from .models import ShiftDef
        request.shifts = [ShiftDef(**s) for s in db.list_shifts()]
    try:
        s = NurseScheduler(request)
        first = _d(s.year, s.month, 1)
        valid = {dt.strftime("%Y-%m-%d"): dt for dt in s.all_dates}
        table: Dict[str, Dict[str, str]] = {}
        for nurse in s.nurses:
            nid = nurse["id"]
            row = {k: v for k, v in s.prev.get(nid, {}).items() if k in valid and valid[k] < first and v}
            for k, v in (request.schedule.get(nid) or {}).items():
                if k in valid and v and s._nurse_active_on(nurse, valid[k]):
                    row[k] = v
            if row:
                table[nid] = row
        return {"notes": s._pinned_rule_notes(table) + s._trainee_pair_notes(table)}
    except Exception as e:
        logger.error("check_schedule error: %s", e)
        raise HTTPException(500, f"근무표 검사 실패: {e}")


@app.post("/api/diagnose")
def diagnose(request: GenerateRequest):
    """CP-SAT assumptions 기반 정밀 충돌 분석.
    어느 엔진으로 생성하다 infeasible이 나든 '어느 제약이 동시 충족 불가인지' 짚는다."""
    from .conflict_analyzer import analyze_conflicts
    if not request.shifts:
        from .models import ShiftDef
        request.shifts = [ShiftDef(**s) for s in db.list_shifts()]
    if not request.scoring_rules:
        request.scoring_rules = [ScoringRule(**r) for r in db.list_scoring_rules()]
    try:
        return analyze_conflicts(request)
    except Exception as e:
        logger.error("diagnose error: %s\n%s", e, traceback.format_exc())
        return {"conflicts": [], "message": f"충돌 분석 중 오류: {e}"}


_feasibility_lock = threading.Lock()  # 프로브 동시 실행 방지 (편집 연타 시 CPU 보호)


@app.post("/api/feasibility")
def feasibility(request: GenerateRequest):
    """사전입력 실시간 신호등 — 하드 제약만 1회 풀이(기본 5초 캡).
    생성 솔버 실행 중이거나 다른 프로브가 도는 중엔 busy 반환 (프론트가 재시도)."""
    if solver_progress.is_running() or not _feasibility_lock.acquire(blocking=False):
        return {"status": "busy"}
    try:
        from .conflict_analyzer import check_feasibility
        if not request.shifts:
            from .models import ShiftDef
            request.shifts = [ShiftDef(**s) for s in db.list_shifts()]
        if not request.scoring_rules:
            request.scoring_rules = [ScoringRule(**r) for r in db.list_scoring_rules()]
        return check_feasibility(request)
    except Exception as e:
        logger.error("feasibility error: %s\n%s", e, traceback.format_exc())
        # 배지는 '미확정'으로 — 실시간 피드백이 500으로 UI를 흔들지 않게
        return {"status": "unknown", "conflicts": []}
    finally:
        _feasibility_lock.release()


@app.post("/api/suggest-fix")
def suggest_fix(request: GenerateRequest):
    """최소 수정 처방(MCS): 어떤 사전입력을 빼거나 인원을 얼마나 늘리면 생성 가능한지."""
    from .conflict_analyzer import suggest_correction
    if not request.shifts:
        from .models import ShiftDef
        request.shifts = [ShiftDef(**s) for s in db.list_shifts()]
    if not request.scoring_rules:
        request.scoring_rules = [ScoringRule(**r) for r in db.list_scoring_rules()]
    try:
        return suggest_correction(request)
    except Exception as e:
        logger.error("suggest-fix error: %s\n%s", e, traceback.format_exc())
        return {"fixable": False, "message": f"수정 처방 계산 중 오류: {e}"}


# ── 스케줄 저장/관리 API ──────────────────────────────────────────────────────

@app.get("/api/schedules")
def list_schedules():
    return db.list_schedules()


@app.post("/api/schedules")
def save_schedule(body: ScheduleSave):
    sid = db.save_schedule(
        year=body.year,
        month=body.month,
        data={
            "nurses": [n.model_dump() for n in body.nurses],
            "requirements": body.requirements.model_dump(),
            "rules": body.rules.model_dump(),
            "schedule": body.schedule,
            "prev_schedule": body.prev_schedule or {},
            "nurse_scores": body.nurse_scores or {},
            "nurse_score_details": body.nurse_score_details or {},
            "locked_cells": body.locked_cells or {},
            "cell_notes": body.cell_notes or {},
            "relaxed_cells": body.relaxed_cells or {},   # 완화 이력 원장의 정본 (결정 1-20)
            "holidays": body.holidays or [],
            "prev_day_reqs": body.prev_day_reqs or {},
            "prev_month_nights": body.prev_month_nights or {},
            "solver_log": body.solver_log or "",
            **({"versions": body.versions} if body.versions else {}),
        },
        name=body.name,
    )
    return {"id": sid}


@app.get("/api/schedules/{schedule_id}")
def load_schedule(schedule_id: int):
    result = db.load_schedule(schedule_id)
    if not result:
        raise HTTPException(status_code=404, detail="스케줄을 찾을 수 없습니다.")
    return result


@app.delete("/api/schedules/{schedule_id}")
def delete_schedule(schedule_id: int):
    db.delete_schedule(schedule_id)
    return {"ok": True}


# ── 사전입력 저장/관리 API ─────────────────────────────────────────────────────

@app.get("/api/prev_schedules")
def list_prev_schedules():
    return db.list_prev_schedules()


@app.post("/api/prev_schedules")
def save_prev_schedule(body: dict):
    # 저장 전 정규화: 삭제된 간호사(유령) 엔트리 제거
    data = body.get("data") or {}
    valid_ids = set(n["id"] for n in db.get_nurses())
    for key in ("schedule", "prev_month_nights", "locked_cells", "cell_notes", "relaxed_cells"):
        sub = data.get(key)
        if isinstance(sub, dict):
            data[key] = {k: v for k, v in sub.items() if k in valid_ids}
    pid = db.save_prev_schedule(
        year=body["year"],
        month=body["month"],
        data=data,
        name=body.get("name"),
    )
    return {"id": pid}


@app.get("/api/prev_schedules/{prev_id}")
def load_prev_schedule(prev_id: int):
    result = db.load_prev_schedule(prev_id)
    if not result:
        raise HTTPException(status_code=404, detail="사전입력을 찾을 수 없습니다.")
    return result


@app.delete("/api/prev_schedules/{prev_id}")
def delete_prev_schedule(prev_id: int):
    db.delete_prev_schedule(prev_id)
    return {"ok": True}


# ── 배점 규칙 API ─────────────────────────────────────────────────────────────

@app.get("/api/scoring_rules")
def get_scoring_rules():
    return db.list_scoring_rules()


@app.post("/api/scoring_rules")
def save_scoring_rule(body: ScoringRule):
    # 생성이 읽을 때와 같은 모델로 받는다 — 소수 배점(-0.5)·빈칸이 그대로 저장되면 그 뒤 모든 생성이 검증 오류(500)였다 (422 로 거절)
    rid = db.save_scoring_rule(
        name=body.name,
        rule_type=body.rule_type,
        params=body.params,
        score=body.score,
        enabled=body.enabled,
        sort_order=body.sort_order,
        rule_id=body.id,
    )
    return {"id": rid}


@app.delete("/api/scoring_rules/{rule_id}")
def delete_scoring_rule(rule_id: int):
    db.delete_scoring_rule(rule_id)
    return {"ok": True}


# 배점 프리셋 (결정 1-78) — 규칙 전체를 이름 붙여 남기고, 불러오기·기본값 되돌리기는 규칙 전체를 바꾼다
class ScoringPresetName(BaseModel):
    name: str


def _preset_name(body: ScoringPresetName) -> str:
    name = (body.name or "").strip()
    if not name or len(name) > 40:
        raise HTTPException(status_code=422, detail="프리셋 이름은 1~40자로 적어 주세요.")
    return name


@app.post("/api/scoring_rules/reset")
def reset_scoring_rules():
    db.reset_scoring_rules()
    return db.list_scoring_rules()


@app.get("/api/scoring_presets")
def get_scoring_presets():
    return db.list_scoring_presets()


@app.post("/api/scoring_presets")
def save_scoring_preset(body: ScoringPresetName):
    db.save_scoring_preset(_preset_name(body))
    return db.list_scoring_presets()


@app.post("/api/scoring_presets/apply")
def apply_scoring_preset(body: ScoringPresetName):
    if not db.apply_scoring_preset(_preset_name(body)):
        raise HTTPException(status_code=404, detail="그 이름의 프리셋이 없습니다.")
    return db.list_scoring_rules()


@app.post("/api/scoring_presets/delete")
def delete_scoring_preset(body: ScoringPresetName):
    db.delete_scoring_preset(_preset_name(body))
    return db.list_scoring_presets()

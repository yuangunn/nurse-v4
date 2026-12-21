"""
간호사 스케줄러 — CP-SAT(OR-Tools) 엔진.

NurseScheduler(HiGHS)와 평행한 두 번째 생성 엔진. 공유 _SchedulerBase에서 데이터/
날짜/추출/점수 로직을 상속하고, 여기서는 cp_model 변수·제약·solve만 구현한다.
제약은 HiGHS의 _c_* 메서드와 1:1 대응 (의미 동일, 네이티브 표현).

Phase 4a: 변수 도메인 + 선형 하드 제약 + 피저빌리티 solve.
(목적함수=4d, 네이티브 조합제약=4b, 비자명 제약=4c, 콜백=6a)
"""
from __future__ import annotations

import os
import time
from datetime import date
from typing import Dict

from ortools.sat.python import cp_model

from .models import GenerateRequest
from .scheduler_base import (_SchedulerBase, WEEKDAY_KEYS, timeoff_class, _OFF_TEUKGEUN_PENALTY, _SAENG_MISS_PENALTY, _ONEOFF_OVER_PENALTY,
                             _RARE_TRANSITION_PENALTY, _FIXED_DATE_LEAVE, _TAIL_KEEPER_SHORT_PENALTY,
                             _TRAINEE_PAIR_BONUS, _GROUP_LIMIT_PENALTY,
                             _TEAM_JUNIOR_PENALTY, _TEAM_SPREAD_PENALTY, _TEAM_SPREAD_FREE)


def _proto_fingerprint(model) -> str:
    """CP-SAT 모델 지문 (힌트 빼고) — 이어 찾기가 앞 실행의 하한을 이어 써도 되는지 가른다 (결정 1-50)."""
    import hashlib
    from ortools.sat import cp_model_pb2
    p = cp_model_pb2.CpModelProto()
    p.CopyFrom(model.Proto())
    p.ClearField("solution_hint")
    return hashlib.sha1(p.SerializeToString(deterministic=True)).hexdigest()[:16]


class _CpSatProgress:
    """solver_progress 어댑터 — CP-SAT 진행/취소 상태."""
    def __init__(self):
        self.cancelled = False
        self.gap_percent = None
        self.nodes = 0
        self.has_solution = False
        self.primal = self.dual = None   # 감점 점수(낮을수록 좋다) — 이어 찾기 진행이 앞 하한과 합쳐 차이를 잰다
        self.fingerprint = None          # 이 풀이의 모델 지문 — 앞 실행과 같은 모델일 때만 하한을 합친다
        self.solver = None  # cancel() 시 즉시 stop_search 호출용

    def cancel(self):
        self.cancelled = True
        # 콜백은 '개선 incumbent'에서만 호출되므로 그것만으로는 해 개선이 없는
        # 구간에서 중지가 무시된다 — solver.stop_search()로 즉시 중단을 요청한다.
        s = self.solver
        if s is not None:
            try:
                stop = getattr(s, "stop_search", None) or getattr(s, "StopSearch", None)
                if stop:
                    stop()
            except Exception:
                pass

    def progress(self) -> dict:
        return {"gap_percent": self.gap_percent, "nodes": self.nodes,
                "has_solution": self.has_solution, "is_running": True,
                "primal": self.primal, "dual": self.dual, "fingerprint": self.fingerprint}


class _CpSatCb(cp_model.CpSolverSolutionCallback):
    """incumbent마다 진행 갱신·로그 push·취소 확인 (HiGHS 콜백 패리티).
    주의: 콜백은 개선 incumbent에서만 호출 → 취소 지연은 max_time_in_seconds가 백스톱."""
    def __init__(self, prog: _CpSatProgress, log_sink, table_fn=None):
        super().__init__()
        self._p = prog
        self._log = log_sink
        self._table_fn = table_fn      # 찾는 도중의 표 (결정 1-130) — 값 읽는 함수를 받아 표를 돌려준다
        self._last_table = 0.0

    def on_solution_callback(self):
        if self._p.cancelled:   # 멈춘 풀이(중지·레이스 패자)는 진행·기록을 남기지 않는다 — 다음 생성에 섞였다
            self.StopSearch()
            return
        ov = self.ObjectiveValue()
        bound = self.BestObjectiveBound()
        self._p.has_solution = True
        self._p.primal, self._p.dual = -ov, -bound     # 최대화 → 감점 점수 (HiGHS 와 같은 쪽)
        denom = max(1.0, abs(ov))
        self._p.gap_percent = round(abs(bound - ov) / denom * 100, 2)
        self._p.nodes = int(self.NumBranches())
        try:
            from . import solver_progress
            solver_progress.record_event("incumbent", engine="CP-SAT",
                                         obj=ov, gap=self._p.gap_percent)
        except Exception:
            pass
        if self._log:
            self._log({"type": "log",
                       "msg": f"[CP-SAT] incumbent {ov:.0f} · bound {bound:.0f} · branches {self._p.nodes}"})
        # 찾는 도중의 표 — 더 나은 답이 나올 때마다 화면에 보낸다(몰려 나올 때는 4초에 하나). 레이스는 두 엔진의 표가 섞여 보내지 않는다
        if self._table_fn:
            try:
                from . import solver_progress
                now = time.time()
                if now - self._last_table >= solver_progress.PARTIAL_MIN_GAP_SEC and not solver_progress.in_race_thread():
                    self._last_table = now
                    solver_progress.push_table(self._table_fn(self.Value))
            except Exception:
                pass


class CpSatScheduler(_SchedulerBase):
    @staticmethod
    def _stopped_result() -> Dict:
        from .scheduler import NurseScheduler   # 멈춤 문구는 HiGHS 와 한 곳에서
        return NurseScheduler._stopped_result()

    @staticmethod
    def _halted(prog) -> bool:
        """다음 풀이를 시작하지 않는다 — 이 풀이가 취소됐거나(중지·레이스 정리) 사용자 중지·레이스 패자."""
        from . import solver_progress
        return prog.cancelled or solver_progress.is_cancelled() or solver_progress.was_cancel_all()

    def _partial_fn(self, x, stage: str = "score"):
        """찾는 도중의 표를 만드는 함수 (결정 1-130) — 값 읽는 함수(콜백의 Value · 풀이의 Value)를 받아 끝난 풀이와 같은 길로 표를 만든다."""
        def build(value) -> Dict:
            from .scheduler import NurseScheduler      # 풀린 칸 세기는 HiGHS 와 한 곳에서
            schedule, extended = self._extract_solution(x, lambda v: value(v))
            scores, details = self._compute_nurse_scores(schedule)
            relaxed = NurseScheduler._relaxed_cells_of(self, schedule)[0] if self.allow_pre_relax else {}
            return {"success": True, "partial": True, "schedule": schedule, "extended_schedule": extended,
                    "nurse_scores": scores, "nurse_score_details": details, "relaxed_cells": relaxed,
                    "message": "찾는 도중에 나온 표입니다.", "stage": stage}
        return build

    def _priority_pass(self, model, x) -> bool:
        """원티드 다음으로 먼저 맞추는 것을 **모양보다 먼저** 푼다 — 생휴 → 한 사람의 1오프 한도 → 자동 연차 → 이 달 야간 고르기
        (결정 1-108 · 1-124 · 1-125, HiGHS _priority_pass 와 같은 차례). 단계마다 그 식만 줄여 닿은 수준을 못 박고, 그 표를 다음 풀이의 힌트로 준다.
        한 단계에 식이 둘이면 앞의 것이 먼저다(앞 식 1 이 뒤 식 전체보다 무겁다). 표를 낸 단계가 하나라도 있으면 True.
        모델의 목적식과 힌트는 바뀐 채 돌아간다 — 부른 쪽이 목적식을 다시 정한다."""
        from . import solver_progress
        tl = float(self.time_limit)
        short = min(120.0, max(15.0, tl / 8))
        first, any_hint = date(self.year, self.month, 1), False
        auto_v = [] if self.unlimited_v else [
            x[n["id"]][d]["V"] for n in self.nurses for d, dt in enumerate(self.all_dates)
            if dt >= first and not isinstance(x[n["id"]][d].get("V", 0), int)
            and self.prev.get(n["id"], {}).get(dt.strftime("%Y-%m-%d")) != "V"]
        guard = [sl for _pen, sl in self._last_resort_terms()] + list(getattr(self, "_off_slack", []))
        for name, exprs, limit in (("saeng", [list(getattr(self, "_saeng_miss", []))], min(300.0, max(30.0, tl / 5))),
                                   ("oneoff", [list(getattr(self, "_oneoff_over", []))], min(300.0, max(30.0, tl / 6))),
                                   ("team", [list(getattr(self, "_team_junior", []))], short),      # 막내 팀 몰림만 못 박는다 — 팀 사이 차이까지 못 박으면 1오프가 10개 늘었다
                                   ("v", [guard, auto_v], short),
                                   ("night", self._night_even_terms(model, x), short)):
            if not exprs or not exprs[-1]:
                continue
            exprs = [e for e in exprs if e]
            goal, big = 0, 1
            for e in reversed(exprs):
                goal += big * sum(e)
                big *= sum(int(v.Proto().domain[-1]) for v in e) + 1
            model.Minimize(goal)
            s = cp_model.CpSolver()
            s.parameters.max_time_in_seconds = limit
            s.parameters.num_workers = max(1, min(8, os.cpu_count() or 4))
            s.parameters.random_seed = 1
            p = _CpSatProgress()
            p.solver = s
            solver_progress.register(p)                      # 중지·레이스 패자 정리가 닿게
            try:
                st = None if self._halted(p) else s.Solve(model)
            finally:
                solver_progress.unregister(p)
            if st not in (cp_model.OPTIMAL, cp_model.FEASIBLE) or p.cancelled:
                break
            for i, e in enumerate(exprs):
                model.Add(sum(e) <= sum(int(s.Value(v)) for v in e))
            try:        # 단계가 낸 표도 화면에 — 첫 표가 모양 풀이를 기다리지 않게
                if not solver_progress.in_race_thread():
                    solver_progress.push_table(self._partial_fn(x, "priority")(s.Value))
            except Exception:
                pass
            model.ClearHints()
            for days in x.values():
                for cell in days.values() if isinstance(days, dict) else days:
                    for v in cell.values():
                        if not isinstance(v, int):
                            model.AddHint(v, s.Value(v))
            any_hint = True
        return any_hint

    def _night_even_terms(self, model, x) -> list:
        """[야간을 기피하는 사람의 야간, 이 달 야간의 최대−최소, 평균에서 벗어난 합] — 야간 공정 배분 대상끼리, 지난달 누적은 보지 않는다
        (HiGHS 와 같은 식). 기피가 맨 앞 — 대상끼리의 차이만 줄이면 대상 밖 사람에게 야간을 몰아 차이 0 을 만든다."""
        pool = self._night_fairness_pool()
        month = [d for d, dt in enumerate(self.all_dates) if dt.year == self.year and dt.month == self.month]
        if len(pool) < 2 or not month:
            return []
        k, m = len(pool), len(month)
        cnt = {n["id"]: sum(x[n["id"]][d].get(s, 0) for d in month for s in self.NIGHT_SHIFTS) for n in pool}
        hi, lo, rng = (model.NewIntVar(0, m, f"pri_night_{w}") for w in ("hi", "lo", "rng"))
        model.Add(rng >= hi - lo)
        total, devs = sum(cnt.values()), []
        for nid, c in cnt.items():
            model.Add(hi >= c)
            model.Add(lo <= c)
            dev = model.NewIntVar(0, k * m, f"pri_night_dev_{nid}")
            model.Add(dev >= k * c - total)
            model.Add(dev >= total - k * c)
            devs.append(dev)
        avoid = [x[n["id"]][d][s] for n, key, shifts, _cap, sign in self._shift_pref_items() if key == "N" and sign < 0
                 for d in month for s in shifts if not isinstance(x[n["id"]][d].get(s, 0), int)]
        return [avoid, [rng], devs]

    def _apply_hints(self, model, x) -> int:
        """이어 찾기 — 앞 실행이 낸 표의 칸을 CP-SAT 힌트로 (결정 1-50). 넣은 힌트 수."""
        pairs = self._mip_start_pairs(x, lambda v: isinstance(v, cp_model.IntVar)) if self.warm_start else []
        for v, b in pairs:
            model.AddHint(v, b)
        return len(pairs)

    @staticmethod
    def _cp_info(solver, fingerprint) -> dict:
        """목적값·하한을 감점 점수로(최대화의 부호를 바꿔 HiGHS 와 같은 쪽 — 낮을수록 좋다) + 모델 지문 (결정 1-50)."""
        import math
        out = {"engine": "CP-SAT", "model_fingerprint": fingerprint}
        try:
            ov, bd = float(solver.ObjectiveValue()), float(solver.BestObjectiveBound())
        except Exception:
            return out
        if math.isfinite(ov):
            out["objective"] = -ov
            if math.isfinite(bd):
                out["mip_dual_bound"] = -bd
                # 차이도 끝난 뒤 값으로 — 콜백 값은 마지막 해를 찾은 때의 것이라 Optimal 로 끝나도 수억 % 로 남아
                # 끝난 문제를 이어 찾았다 (리뷰 2026-10-19)
                out["mip_gap_percent"] = round(abs(bd - ov) / max(1.0, abs(ov)) * 100, 2)
        return out

    def solve(self) -> Dict:
        if not self.nurses:
            return {"success": False, "message": "간호사가 등록되지 않았습니다.", "schedule": {}}

        model = cp_model.CpModel()
        self._pre_soft = False  # strict 모드 — 사전입력은 변수 도메인으로 고정
        self._build_pin_index()  # 사실-클램프: 확정 셀 인덱스 (완화 요청 시 빈 dict)
        x = self._build_vars(model)
        self._apply_hard_constraints(model, x)

        # ── Objective (Soft Constraints) — 4d ────────────────────────────────
        obj_terms = self._build_objective_cpsat(model, x)
        self._apply_hints(model, x)                     # 이어 찾기 — 앞 실행이 낸 표 (결정 1-50). 단계 풀이도 그 표에서 시작한다
        self._priority_pass(model, x)                   # 생휴 · 1오프 한도 · 자동 연차 · 야간 고르기를 모양보다 먼저
        model.Maximize(sum(obj_terms) if obj_terms else 0)
        fingerprint = _proto_fingerprint(model)

        # ── Solve (진행/중지/로그 콜백 — HiGHS 패리티) ──────────────────────
        from . import solver_progress
        prog = _CpSatProgress()

        def _log_sink(item):
            try:
                from . import api  # 런타임 lazy (순환 import 회피)
                api._log_queue.put(item)
            except Exception:
                pass
        # 이전 로그 드레인
        try:
            from . import api as _api
            while not _api._log_queue.empty():
                _api._log_queue.get_nowait()
        except Exception:
            pass

        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = float(self.time_limit)  # 취소 하드 백스톱
        solver.parameters.relative_gap_limit = float(self.mip_gap)
        solver.parameters.log_search_progress = False
        # ── 성능 튜닝 ───────────────────────────────────────────────────────
        # CP-SAT는 포트폴리오 병렬 탐색(여러 워커가 서로 다른 전략)으로 큰 이득.
        # 데스크톱 UI/Electron과 공존하므로 코어 전부를 점유하지 않고 8로 캡.
        _cores = os.cpu_count() or 4
        solver.parameters.num_workers = max(1, min(8, _cores))
        solver.parameters.random_seed = 1          # 재현성(병렬이어도 시드 고정)
        solver.parameters.use_lns_only = False     # 기본 포트폴리오 유지(LNS+완전탐색 혼합)
        try:
            proto = model.Proto()
            solver_progress.record_event("model", engine="CP-SAT",
                                         vars=len(proto.variables),
                                         cons=len(proto.constraints))
        except Exception:
            pass
        cb = _CpSatCb(prog, _log_sink, self._partial_fn(x))
        prog.solver = solver  # cancel() → stop_search() 즉시 중단 경로
        prog.fingerprint = fingerprint
        solver_progress.register(prog)
        # 모델 빌드 중 눌린 중지는 register가 cancel()로 전달하지만, Solve 시작
        # 전의 stop_search()는 no-op이므로 여기서 플래그를 직접 확인한다
        if prog.cancelled:
            solver_progress.unregister(prog)
            return self._stopped_result()
        try:
            status = solver.Solve(model, cb)
        finally:
            solver_progress.unregister(prog)

        if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            schedule, extended = self._extract_solution(x, lambda v: solver.Value(v))
            nurse_scores, nurse_score_details = self._compute_nurse_scores(schedule)
            label = "Optimal" if status == cp_model.OPTIMAL else "Feasible"
            return self._attach_pin_notes({
                "success": True,
                "schedule": schedule,
                "extended_schedule": extended,
                "nurse_scores": nurse_scores,
                "nurse_score_details": nurse_score_details,
                "mip_gap_percent": prog.gap_percent if prog.gap_percent is not None else 0.0,
                "message": f"근무표가 생성되었습니다. (CP-SAT 상태: {label})",
                "estimated_seconds": self.estimate_seconds(),
                **self._cp_info(solver, fingerprint),
            })
        if status == cp_model.INFEASIBLE:
            # 사전입력 완화 재시도 (HiGHS 패리티 — 최소 침습).
            # 취소(사용자 중지·레이스 패자)면 후속 솔브를 시작하지 않는다.
            cancelled_now = self._halted(prog)
            if self.allow_pre_relax and self._has_pre() and not cancelled_now:
                relaxed = self._solve_relaxed()
                if relaxed:
                    return relaxed
            # 완전 확정 표: 검증 거부 대신 그대로 확정 (HiGHS 패리티)
            if self._fully_pinned():
                return self._confirm_pinned_result()
            if solver_progress.is_cancelled():       # 완화 중 멈춤 — 진단을 돌리지 않는다 (HiGHS 패리티)
                return self._stopped_result()
            if getattr(self, "_relax_timed_out", False):
                return self._relax_timeout_result()
            msg = "CP-SAT: 제약을 모두 만족하는 근무표가 없습니다 (infeasible)."
            anchored = []
            # 인라인 정밀분석은 단독 CP-SAT 모드에서만 — 레이스 패자의 분석은
            # 결과가 폐기되는데 분~수십 분 CPU를 태울 수 있고 취소도 안 된다.
            in_race = getattr(self._request, "solver", "") == "race"
            if not in_race and not cancelled_now:
                try:
                    from .conflict_analyzer import analyze_conflicts
                    diag = analyze_conflicts(self._request)
                    if diag.get("conflicts"):
                        msg += "\n\n[정밀 충돌 분석]\n" + diag["message"]
                        anchored = diag.get("anchored") or []   # '충돌 위치로 이동' 칩 (HiGHS 패리티)
                except Exception:
                    pass
            return {"success": False, "schedule": {}, "extended_schedule": {}, "message": msg,
                    "anchored": anchored}
        # UNKNOWN(타임아웃·중단) — HiGHS의 'Not Solved' 완화 재시도와 패리티.
        # 사용자 중지·레이스 패자 취소면 제외 (취소 무시하고 새 솔브를 도는 셈).
        if self.allow_pre_relax and self._has_pre() and not self._halted(prog):
            relaxed = self._solve_relaxed()
            if relaxed:
                return relaxed
        if self._fully_pinned():
            return self._confirm_pinned_result()
        if solver_progress.is_cancelled():
            return self._stopped_result()
        if getattr(self, "_relax_timed_out", False):
            return self._relax_timeout_result()
        return {
            "success": False, "schedule": {}, "extended_schedule": {},
            "message": f"CP-SAT: 제한 시간 내에 해를 찾지 못했습니다 (상태: {solver.StatusName(status)}).",
        }

    def _apply_hard_constraints(self, model, x):
        """solve()/완화 공통 하드 제약 — 두 경로의 제약 동등성 보장."""
        self._cs_one_shift_per_day(model, x)
        self._cs_shift_eligibility(model, x)
        self._cs_daily_requirements(model, x)
        self._cs_charge_requirements(model, x)
        if self.rules.weeklyOff:
            self._cs_weekly_off(model, x)
        self._cs_pregnancy_p1_weekly(model, x)         # 임산부 P1 주1회 (모성보호)
        self._cs_max_v_per_month(model, x)
        self._cs_shift_pref_caps(model, x)             # 간호사별 시간대 상한 (결정 1-70)
        if self.rules.maxNightPerMonth:
            self._cs_max_night_per_month(model, x)
        if self.rules.maxNightTwoMonth:
            self._cs_max_night_two_month(model, x)
        self._cs_forbidden_transitions(model, x)
        if self.rules.noNOD:
            self._cs_nod_pattern(model, x)
        if self.rules.maxConsecutiveWork:
            self._cs_max_consecutive_work(model, x, self.rules.maxConsecutiveWorkDays)
        if self.rules.maxConsecutiveNight:
            self._cs_max_consecutive_night(model, x, self.rules.maxConsecutiveNightDays)
        if getattr(self.rules, "maxOneOff", False):
            self._cs_max_oneoff(model, x, max(0, int(self.rules.maxOneOffCount)))
        if getattr(self.rules, "restAfterNight", False):
            self._cs_rest_after_night(model, x)
        self._cs_charge_seniority(model, x)
        self._cs_menstrual_leave(model, x)
        self._cs_night_shift_nurses(model, x)

    # ── 사전입력 완화 (최소 침습 — HiGHS _solve_with_relaxed_pre 패리티) ──────
    def _build_vars_relaxed(self, model):
        """사전입력 셀을 자유화한 변수 + pre_keeps[(nid,d,pre,[flex_vars])].
        잠긴 셀/전입전출/공휴일OF/주휴(고정)는 solve()와 동일 규칙으로 보존."""
        x = {}
        pre_keeps = []
        for nurse in self.nurses:
            nid = nurse["id"]
            x[nid] = {}
            is_male = nurse.get("gender") != "female"
            for d in range(self.T):
                dt = self.all_dates[d]
                dt_str = dt.strftime("%Y-%m-%d")
                x[nid][d] = {}
                is_holiday = dt_str in self.holidays
                is_night = self._keeper_on(nurse, dt)   # 날짜가 속한 달의 나이트킵 (다음 달 며칠 포함)
                pre = self.prev.get(nid, {}).get(dt_str)
                # 유효 사전입력 (공휴일 OF 드롭[일반 간호사] + 모성보호 드롭 — 공용 헬퍼)
                pre = self._effective_pre(nurse, dt, pre, is_holiday)
                active = self._nurse_active_on(nurse, dt)
                # 잠긴 셀 + 전월(역사) 기록은 완화에서도 하드 고정 — 전월 기록을
                # 변수로 두면 완화가 이미 일어난 과거를 '변조'한다 (HiGHS 패리티)
                locked = bool(self.locked_cells.get(nid, {}).get(dt_str)) \
                    or dt < date(self.year, self.month, 1)
                fixed_to = None
                if active and pre and locked:
                    keep = self._locked_domain(nurse, dt, pre)   # 잠긴 D·E·N 은 차지로 올릴 수 있다
                    if self._day_all_pinned(d, dt):
                        keep = {pre}                             # 지난달 표로 꽉 찬 날은 문자 그대로 (HiGHS 패리티)
                    if len(keep) > 1:
                        for s in self.ALL_SHIFTS:
                            x[nid][d][s] = model.NewBoolVar(f"rx_{nid}_{d}_{s}") if s in keep else 0
                        continue
                    fixed_to = pre
                elif active and pre == "주" and not self.allow_juhu_relax:
                    fixed_to = "주"
                if fixed_to is not None:
                    for s in self.ALL_SHIFTS:
                        x[nid][d][s] = 1 if s == fixed_to else 0
                    continue
                if not active:
                    for s in self.ALL_SHIFTS:
                        x[nid][d][s] = 0
                    continue
                for s in self.ALL_SHIFTS:
                    if s == "OF" and self._holiday_of_banned(nurse, is_holiday, dt):
                        x[nid][d][s] = 0
                    elif self._preg_forbids(nurse, dt, s, pre):
                        x[nid][d][s] = 0   # 임산부 모성보호 (P1 구간 외/야간 제외/생 면제)
                    elif self._keeper_forbids(nurse, dt, s):
                        x[nid][d][s] = 0   # 다음 달 나이트킵 — 원티드도 (HiGHS 패리티)
                    elif pre == "주" and self.allow_juhu_relax:
                        # 주휴 무시(HiGHS 패리티): 주 유지 or 근무 전환 허용,
                        # 단 주→OF 금지(무의미) + 일반 게이팅 동일 적용
                        if s == "OF":
                            x[nid][d][s] = 0
                        elif s == "법" and (is_night or not is_holiday):
                            x[nid][d][s] = 0
                        elif s in ("생", "V") and is_holiday and not is_night:
                            x[nid][d][s] = 0
                        elif s == "생" and is_male:
                            x[nid][d][s] = 0
                        elif s != "주" and s != "법" and s not in self.SOLVER_SHIFTS:
                            x[nid][d][s] = 0
                        else:
                            x[nid][d][s] = model.NewBoolVar(f"rx_{nid}_{d}_{s}")
                    elif s == "법" and is_night:
                        x[nid][d][s] = 0
                    elif s == "법" and not is_holiday:
                        x[nid][d][s] = 0
                    elif s == "법" and is_holiday:
                        x[nid][d][s] = model.NewBoolVar(f"rx_{nid}_{d}_{s}")
                    elif s in ("생", "V") and is_holiday and not is_night:
                        x[nid][d][s] = 0
                    elif s not in self.SOLVER_SHIFTS and s != "법" and pre and s == pre:
                        # 사전입력 전용 코드 유지 변수 — 생(남성) 차단보다 먼저
                        # 평가해 HiGHS 분기 순서와 동일하게 (최소 침습: 유지 우선)
                        x[nid][d][s] = model.NewBoolVar(f"rx_{nid}_{d}_{s}")
                    elif s == "생" and is_male:
                        x[nid][d][s] = 0
                    elif s == "주" and self.allow_juhu_relax and self._relax_juhu_free_ok(nurse, d):
                        # 주휴 재배치: 임의 날짜에 '주' 배치 가능 — 나이트킵의 날은 그 주에 미리 넣은 주휴를 옮길 때만 (HiGHS 패리티)
                        x[nid][d][s] = model.NewBoolVar(f"rx_{nid}_{d}_{s}")
                    elif s in self.SOLVER_SHIFTS:
                        x[nid][d][s] = model.NewBoolVar(f"rx_{nid}_{d}_{s}")
                    elif pre and s == pre:
                        x[nid][d][s] = model.NewBoolVar(f"rx_{nid}_{d}_{s}")
                    else:
                        x[nid][d][s] = 0
                if pre:
                    flex = self._PRE_FLEX.get(pre, {pre})
                    # 근무 목록에 없는 코드(설정에서 지운 휴가 등)는 변수가 없다 — 건너뛴다 (HiGHS 패리티)
                    flex_vars = [x[nid][d][s] for s in flex if not isinstance(x[nid][d].get(s, 0), int)]
                    if flex_vars:
                        pre_keeps.append((nid, d, pre, flex_vars))
        # 원티드 D/E·N제외: 허용 근무 중 하나면 지킨 것 (잠긴 칸·지난달은 하드, HiGHS 패리티)
        pre_keeps.extend(self._apply_flex_wishes(x, soft=True))
        return x, pre_keeps

    def _solve_relaxed(self):
        """INFEASIBLE 시 사전입력을 소프트로 풀어 최소 침습 완화 재시도. 성공 시 결과, 실패 시 None."""
        model = cp_model.CpModel()
        from . import solver_progress
        solver_progress.record_event("relax_start", engine="CP-SAT")
        # 제약 함수(시니어리티 게이팅 등)에 '사전입력=소프트' 모드임을 알림
        self._pre_soft = True
        self._pin = self._relax_pin()  # 풀 수 있는 칸·잠근 칸에는 제약이 온전히 걸린다 — 지난달 표의 칸만 사실로 남긴다
        x, pre_keeps = self._build_vars_relaxed(model)
        self._apply_hard_constraints(model, x)
        self._cs_juhu_block_dow(model, x)
        self._apply_hints(model, x)                     # 이어 찾기 — 1단계·2단계 모두 (결정 1-50)
        # 주휴 재배치 시 주당 주휴 ≤1 (HiGHS weekly_juhu 패리티 — 나이트킵 포함, 나이트킵의 날·일반의 날 각각)
        # + 사전입력 주휴가 있던 주는 옮겨도 없애지 않는다 (제1원칙 3, 결정 1-36 — HiGHS 패리티)
        _juhu_drop = []
        if self.allow_juhu_relax and "주" in self.ALL_SHIFTS:
            first_of_month = date(self.year, self.month, 1)
            for nurse in self.nurses:
                nid = nurse["id"]
                for ws, we in self.weeks:
                    week_days = [d for d in range(ws, we + 1)
                                 if self.all_dates[d] >= first_of_month]
                    if not week_days:
                        continue
                    # 나이트킵의 날과 일반의 날은 따로 — 상한도 바닥도 묶음마다 (HiGHS 패리티)
                    for seg in self._juhu_week_segments(nurse, week_days):
                        juhu_terms = [x[nid][d].get("주", 0) for d in seg]
                        seg_vars = [t for t in juhu_terms if not isinstance(t, int)]
                        const_sum = sum(t for t in juhu_terms if isinstance(t, int))
                        # 사용자 고정(잠금 주휴) 존중 — 자유 변수만 잔여 한도로 제한
                        if seg_vars:
                            model.Add(sum(seg_vars) <= max(0, 1 - const_sum))
                        # 엔진이 실제로 옮길 수 있는 주휴 칸만 — 재적 밖에 남은 주는 없는 칸
                        if const_sum >= 1:
                            continue
                        if seg_vars and any(
                                self.prev.get(nid, {}).get(self.all_dates[d].strftime("%Y-%m-%d")) == "주"
                                and not isinstance(x[nid][d].get("주", 0), int)
                                for d in seg):
                            u = model.NewBoolVar(f"juhu_drop_{nid}_{seg[0]}")
                            model.Add(sum(seg_vars) + u >= 1)
                            _juhu_drop.append(u)
        obj_terms = self._build_objective_cpsat(model, x)
        # 사전순 지배 유지보너스 — 근무 < OFF < 연차류. 사용자 설정(preBonus*)을
        # HiGHS와 동일 소스에서 읽는다 (하드코딩 시 엔진별 완화 결과가 달라짐).
        _BONUS = {
            "work": int(getattr(self.rules, "preBonusWork", 500) or 0),
            "off": int(getattr(self.rules, "preBonusOff", 3000) or 0),
            "leave": int(getattr(self.rules, "preBonusLeave", 5000) or 0),
            "juhu": int(getattr(self.rules, "preBonusRest", 300) or 0),
        }
        # 날이 정해진 휴가(경가·조가·공·특·병·산전)는 오프특근보다 먼저 지킨다 (결정 1-35, HiGHS 패리티)
        _BONUS["fixed"] = self._relax_fixed_leave_bonus(_BONUS["leave"], _BONUS["off"], _BONUS["work"])
        keep_terms = []
        for nid, d, pre, flex_vars in pre_keeps:
            if pre in _FIXED_DATE_LEAVE:
                b = _BONUS["fixed"]
            else:
                b = _BONUS[timeoff_class(pre)]
                if timeoff_class(pre) != "juhu":      # 완화 이력 보정 (HiGHS 패리티)
                    b = int(round(b * float(self.relax_boosts.get(nid, 1.0))))
            for v in flex_vars:
                keep_terms.append(b * v)
        # 파트장 확인 마지막 수단(제1원칙 13)·오프특근도 1단계에서 원티드와 맞바꾼다 (HiGHS 패리티)
        lr = (self._last_resort_terms()
              + self._relax_off_teukgeun_terms(_BONUS["leave"], _BONUS["off"], _BONUS["work"])
              # 주휴 없애기 — 오프특근보다 나중, 날이 정해진 휴가보다 먼저 (HiGHS 패리티)
              + [(self._relax_juhu_drop_pen(_BONUS["juhu"], _BONUS["leave"], _BONUS["off"], _BONUS["work"]), u)
                 for u in _juhu_drop]
              # 지난달에 시작한 블록의 요일 어기기 (결정 1-37, HiGHS 패리티)
              + [(self._juhu_anchor_pen(_BONUS["off"], _BONUS["leave"]), y)
                 for y in getattr(self, "_juhu_anchor_dev", [])]
              if keep_terms else [])
        # 한 사람에게 몰리지 않게 — 같은 사람의 둘째 칸부터 한 칸마다 조금 깎는다 (결정 1-79, HiGHS 패리티)
        _by_nurse: Dict[str, list] = {}
        for nid, d, pre, flex_vars in pre_keeps:
            if pre != "주" and flex_vars:
                _by_nurse.setdefault(nid, []).append(flex_vars)
        for nid, cells in (_by_nurse.items() if keep_terms else ()):
            if len(cells) >= 2:
                again = model.NewIntVar(0, len(cells), f"relax_again_{nid}")
                model.Add(again >= len(cells) - 1 - sum(v for c in cells for v in c))
                lr.append((self._RELAX_AGAIN_PEN, again))
        for pen, sl in lr:
            keep_terms.append(-pen * sl)
        # ── 2단계 사전순 솔브 (HiGHS 완화 경로와 동일 정책) ───────────────────
        # 1단계: 유지 보너스만 최대화(gap 0) → 최소 침습 수준 확정.
        # 2단계: 그 수준을 하드로 고정하고 배점을 사용자 gap으로 최적화.
        # 1단계 미증명 시 dom 가중 단일 솔브(gap 0)로 폴백.
        stage2_gap = 0.0
        def _relax_log_sink(item):
            # 완화 구간 incumbent도 SSE 로그로 — 기존엔 None이라 곡선 공백
            try:
                from . import api
                api._log_queue.put(item)
            except Exception:
                pass
        if keep_terms:
            model.Maximize(sum(keep_terms))
            s1 = cp_model.CpSolver()
            s1.parameters.max_time_in_seconds = max(30.0, float(self.time_limit) / 3)
            s1.parameters.relative_gap_limit = 0.0
            s1.parameters.num_workers = max(1, min(8, os.cpu_count() or 4))
            s1.parameters.random_seed = 1
            # 1단계도 등록한다 — 중지·레이스 패자 정리(cancel_all)가 닿게 (HiGHS 는 모든 풀이가 등록된다)
            p1 = _CpSatProgress()
            p1.solver = s1
            solver_progress.register(p1)
            try:
                st1 = None if self._halted(p1) else s1.Solve(model, _CpSatCb(p1, _relax_log_sink, self._partial_fn(x, "keep")))
            finally:
                solver_progress.unregister(p1)
            if st1 is None or p1.cancelled or st1 == cp_model.INFEASIBLE:   # 멈췄거나 완화로도 안 된다 — 2단계 없이
                self._pre_soft = False
                return None
            if st1 == cp_model.OPTIMAL:
                best_keep = int(round(s1.ObjectiveValue()))
                model.Add(sum(keep_terms) >= best_keep)
                self._priority_pass(model, x)                 # 생휴 · 1오프 한도 · 자동 연차 · 야간 고르기를 모양보다 먼저
                model.Maximize(sum(obj_terms) if obj_terms else 0)
                stage2_gap = float(self.mip_gap)
            else:
                max_score = max((abs(int(round(getattr(r, "score", 0)))) for r in self.scoring_rules), default=100)
                coarse = max_score * max(1, len(self.nurses)) * max(1, self.T) * max(1, len(self.scoring_rules)) + 1
                # scoring_rules와 무관한 상시 페널티항(이후달 V -500, v2/v3,
                # m2 -20100)까지 보수적 상한 가산 — 지배 붕괴 방지
                coarse += 25100 * max(1, self.T) * max(1, len(self.nurses))
                # 지배 분모는 보너스 조합 차의 최솟값인 gcd
                import math
                bonus_gcd = 0
                for b in (*_BONUS.values(), *(pen for pen, _ in lr)):
                    if b > 0:
                        bonus_gcd = math.gcd(bonus_gcd, b)
                dom = coarse // max(1, bonus_gcd) + 2
                model.Maximize(sum(obj_terms) + dom * sum(keep_terms))
        else:
            model.Maximize(sum(obj_terms) if obj_terms else 0)
            stage2_gap = float(self.mip_gap)
        fingerprint = _proto_fingerprint(model)
        prog = _CpSatProgress()
        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = float(self.time_limit)
        solver.parameters.relative_gap_limit = stage2_gap
        solver.parameters.num_workers = max(1, min(8, os.cpu_count() or 4))
        solver.parameters.random_seed = 1
        cb = _CpSatCb(prog, _relax_log_sink, self._partial_fn(x))
        prog.solver = solver
        prog.fingerprint = fingerprint
        solver_progress.register(prog)
        if self._halted(prog):      # 단계 사이에 멈췄거나 레이스에서 졌다 (register 는 사용자 중지만 넘긴다)
            solver_progress.unregister(prog)
            self._pre_soft = False
            return None
        try:
            status = solver.Solve(model, cb)
        finally:
            solver_progress.unregister(prog)
            self._pre_soft = False  # 플래그 누수 방지 (후속 분석 경로 보호)
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            # 시간이 모자랐는지(진단 대신 시간 안내) 정말 안 되는지 — 중지·레이스 패자는 시간 탓이 아니다
            self._relax_timed_out = (status != cp_model.INFEASIBLE and not prog.cancelled
                                     and not solver_progress.is_cancelled())
            return None
        schedule, extended = self._extract_solution(x, lambda v: solver.Value(v))
        nurse_scores, nurse_score_details = self._compute_nurse_scores(schedule)
        relaxed_cells = {}
        timeoff_changed = 0
        charge_promotions = 0
        for nid, days in self.prev.items():
            for dt_str, pre_shift in days.items():
                assigned = schedule.get(nid, {}).get(dt_str)
                if assigned and assigned != pre_shift:
                    flex = self._PRE_FLEX.get(pre_shift, {pre_shift})
                    if assigned not in flex:
                        is_timeoff = timeoff_class(pre_shift) != "work"
                        if is_timeoff:
                            timeoff_changed += 1
                        relaxed_cells.setdefault(nid, {})[dt_str] = {
                            "original": pre_shift, "assigned": assigned, "is_timeoff": is_timeoff,
                        }
                    else:
                        charge_promotions += 1  # D→DC 등 차지 자동승격 (HiGHS 패리티)
        self._flex_relaxed(schedule, relaxed_cells)    # 못 지킨 원티드 D/E·N제외 (근무)
        relax_count = sum(len(v) for v in relaxed_cells.values())
        work_changed = relax_count - timeoff_changed
        if relax_count == 0:
            relax_msg = "사전입력을 그대로 유지했습니다."
        else:
            relax_msg = f"⚠ 최소 침습 완화: 근무 {work_changed}건 조정"
            if timeoff_changed:
                relax_msg += f" · ⚠ 휴무 {timeoff_changed}건 변경(불가피 — 인원 추가/수요 감축 검토 권장)"
            relax_msg += "."
        if charge_promotions:
            relax_msg += f" (차지 자동승격 {charge_promotions}건: D→DC·E→EC 등)"
        return self._attach_reports({
            "success": True,
            "schedule": schedule,
            "extended_schedule": extended,
            "nurse_scores": nurse_scores,
            "nurse_score_details": nurse_score_details,
            "relaxed_cells": relaxed_cells,
            "timeoff_relaxed_count": timeoff_changed,
            "charge_promotions": charge_promotions,
            "mip_gap_percent": prog.gap_percent if prog.gap_percent is not None else 0.0,
            "message": f"근무표가 생성되었습니다. (CP-SAT 완화)\n{relax_msg}",
            "estimated_seconds": self.estimate_seconds(),
            **self._cp_info(solver, fingerprint),
        })

    # ── 변수 도메인 (HiGHS solve()의 변수 생성 블록과 동일 규칙) ──────────────
    def _build_vars(self, model) -> Dict[str, Dict[int, Dict[str, object]]]:
        """x[nid][d][shift] = BoolVar(자유) 또는 int 0(고정). HiGHS와 동일 도메인 규칙."""
        x: Dict[str, Dict[int, Dict[str, object]]] = {}
        for nurse in self.nurses:
            nid = nurse["id"]
            x[nid] = {}
            is_male = nurse.get("gender") != "female"
            for d in range(self.T):
                dt = self.all_dates[d]
                dt_str = dt.strftime("%Y-%m-%d")
                x[nid][d] = {}
                pre = self.prev.get(nid, {}).get(dt_str)
                is_holiday = dt_str in self.holidays
                is_night = self._keeper_on(nurse, dt)   # 날짜가 속한 달의 나이트킵 (다음 달 며칠 포함)
                # 유효 사전입력 (공휴일 OF 드롭[일반 간호사] + 모성보호 드롭 — 공용 헬퍼)
                pre = self._effective_pre(nurse, dt, pre, is_holiday)
                pre_flex = self._PRE_FLEX.get(pre, {pre} if pre else set())
                # 사실-클램프: 날 전체 확정이면 문자 그대로 (HiGHS 패리티)
                if pre and self._pin and self._day_all_pinned(d, dt):
                    pre_flex = {pre}
                if not self._nurse_active_on(nurse, dt):
                    for s in self.ALL_SHIFTS:
                        x[nid][d][s] = 0
                    continue
                for s in self.ALL_SHIFTS:
                    if s == "OF" and self._holiday_of_banned(nurse, is_holiday, dt):
                        x[nid][d][s] = 0
                        continue
                    # 임산부 모성보호 게이팅 (P1 구간 외/야간 제외/생 면제 → 0 고정)
                    if self._preg_forbids(nurse, dt, s, pre):
                        x[nid][d][s] = 0
                        continue
                    # 다음 달 나이트킵: 생성 달 뒤 며칠에도 야간 외 근무 금지 (HiGHS 패리티)
                    if self._keeper_forbids(nurse, dt, s, pre):
                        x[nid][d][s] = 0
                        continue
                    if pre:
                        if s in pre_flex:
                            x[nid][d][s] = model.NewBoolVar(f"x_{nid}_{d}_{s}")
                        else:
                            x[nid][d][s] = 0
                    elif s == "법" and is_night:
                        x[nid][d][s] = 0
                    elif s == "법" and not is_holiday:
                        x[nid][d][s] = 0
                    elif s == "법" and is_holiday:
                        x[nid][d][s] = model.NewBoolVar(f"x_{nid}_{d}_{s}")
                    elif s in ("생", "V") and is_holiday and not is_night:
                        x[nid][d][s] = 0
                    elif s not in self.SOLVER_SHIFTS:
                        x[nid][d][s] = 0
                    elif s == "생" and is_male:
                        x[nid][d][s] = 0
                    else:
                        x[nid][d][s] = model.NewBoolVar(f"x_{nid}_{d}_{s}")
        self._apply_flex_wishes(x)       # 원티드 D/E·N제외 — 허용 근무만 (HiGHS 패리티)
        return x

    def _cs_juhu_block_dow(self, model, x):
        """HiGHS _c_juhu_block_dow 패리티 — 재배치해도 블록(4주기) 안에서는 같은 요일.
        달이 블록 중간에서 시작하면 그 블록은 지난달 요일 그대로 (결정 1-37)."""
        self._juhu_anchor_dev = []
        if not (self.allow_juhu_relax and self.juhu_block_lock):
            return
        if "주" not in self.ALL_SHIFTS:
            return
        for nurse in self.nurses:
            nid = nurse["id"]   # 나이트킵의 날은 _juhu_block_items 가 날짜마다 뺀다 (HiGHS 패리티)
            is_var = lambda t: not isinstance(t, int)
            blocks = self._juhu_block_items(nurse, x, is_var)
            anchors = self._juhu_block_dows(nurse, x, is_var)   # 지난달 요일·이번 달 잠긴 주휴 요일 (HiGHS 패리티)
            for blk, items in blocks.items():
                dows = sorted({wd for _, wd, _ in items})
                # 그 요일에 옮길 칸이 없으면 잇지 않는다 (HiGHS 패리티)
                anchored = anchors.get(blk) in dows
                if len(dows) <= 1:
                    continue
                y = {wd: model.NewBoolVar(f"juhudow_{nid}_{blk}_{wd}") for wd in dows}
                model.Add(sum(y.values()) <= 1)
                for _d, wd, t in items:
                    model.Add(t <= y[wd])
                if anchored:   # 지난달·잠긴 주휴의 요일이 아니면 감점 (HiGHS 패리티)
                    self._juhu_anchor_dev += [y[wd] for wd in dows if wd != anchors[blk]]

    # ── 선형 하드 제약 (각각 HiGHS _c_* 와 1:1) ──────────────────────────────
    def _cs_one_shift_per_day(self, model, x):
        for nurse in self.nurses:
            nid = nurse["id"]
            for d in range(self.T):
                if not self._nurse_active_idx(nurse, d):
                    continue
                model.Add(sum(x[nid][d][s] for s in self.ALL_SHIFTS) == 1)

    def _cs_shift_eligibility(self, model, x):
        eligible_check = [
            s["code"] for s in self._shifts
            if s["period"] in ("day", "evening", "night")
        ]
        for nurse in self.nurses:
            nid = nurse["id"]
            capable = set(nurse.get("capable_shifts", self.WORK_SHIFTS))
            impossible = [s for s in eligible_check if s not in capable]
            for d in range(self.T):
                if self._pin.get((nid, d)):
                    continue  # 사실-클램프: 확정 셀 자격 소급 검증 안 함
                for s in impossible:
                    v = x[nid][d][s]
                    if not isinstance(v, int):
                        model.Add(v == 0)

    def _cs_daily_requirements(self, model, x):
        req_dict = self.req.model_dump()
        period_map = {"D": self.DAY_SHIFTS, "E": self.EVENING_SHIFTS, "N": self.NIGHT_SHIFTS}
        grouped_codes = set()
        for shifts in period_map.values():
            grouped_codes.update(shifts)
        for s in self._shifts:
            code = s["code"]
            if s.get("auto_assign", True) and code in self.SOLVER_SHIFTS and code not in grouped_codes:
                period_map[code] = [code]

        first_of_month = date(self.year, self.month, 1)
        for d, dt in enumerate(self.all_dates):
            if dt < first_of_month:
                continue
            date_key = dt.strftime('%Y-%m-%d')
            weekday_key = WEEKDAY_KEYS[dt.weekday()]
            base_req = req_dict.get(weekday_key, {})
            # 날짜별 인원은 그 날짜에 — 끝에 붙은 다음 달 며칠도 (예전엔 생성 달만, 2026-10-18)
            override = self.per_day_req.get(date_key, {})
            day_req = {**base_req, **override} if override else base_req
            if self._day_all_pinned(d, dt):
                continue  # 사실-클램프: 확정된 날은 인원 검증 스킵 (HiGHS 패리티)
            for period, shifts in period_map.items():
                if period not in day_req:
                    continue
                required = max(0, int(day_req.get(period) or 0))
                required = max(required, self._pin_day_period_count(d, shifts))
                # 명시적 0도 == 제약으로 강제 ('정확히 일치' 사양 — HiGHS 패리티)
                exprs = [x[n["id"]][d][s] for n in self.nurses for s in shifts]
                if any(not isinstance(e, int) for e in exprs):
                    model.Add(sum(exprs) == required)
                elif sum(exprs) != required:
                    model.AddBoolOr([])  # 전부 고정인데 요구와 모순 — 명시적 infeasible

    def _cs_charge_requirements(self, model, x):
        req_dict = self.req.model_dump()
        period_to_req = {"day": "D", "evening": "E", "night": "N"}
        charge_shifts = [s for s in self._shifts if s["is_charge"]]
        first_of_month = date(self.year, self.month, 1)
        for d, dt in enumerate(self.all_dates):
            if dt < first_of_month:
                continue
            date_key = dt.strftime('%Y-%m-%d')
            weekday_key = WEEKDAY_KEYS[dt.weekday()]
            base_req = req_dict.get(weekday_key, {})
            # 날짜별 인원은 그 날짜에 — 끝에 붙은 다음 달 며칠도 (예전엔 생성 달만, 2026-10-18)
            override = self.per_day_req.get(date_key, {})
            day_req = {**base_req, **override} if override else base_req
            if self._day_all_pinned(d, dt):
                continue  # 사실-클램프: 확정된 날의 차지 구성은 표 그대로
            for s in charge_shifts:
                req_key = period_to_req.get(s["period"])
                if req_key and day_req.get(req_key, 0) > 0:
                    model.Add(sum(x[n["id"]][d][s["code"]] for n in self.nurses) == 1)

    def _cs_weekly_off(self, model, x):
        of_code = "OF"
        self._off_slack = []          # 오프특근 슬랙 (목적함수에서 페널티)
        if of_code not in self.SOLVER_SHIFTS:
            return
        for nurse in self.nurses:
            nid = nurse["id"]
            for ws, we in self.weeks:
                # 나이트킵의 날은 OF 무제한 — 날짜가 속한 달로 (_of_week_days, HiGHS 패리티)
                week_days = self._of_week_days(nurse, ws, we)
                if not week_days:
                    continue
                if all(self._pin.get((nid, d)) for d in week_days):
                    continue  # 사실-클램프: 주 전체 확정
                bound = self._of_week_bound(nurse, ws, we, week_days)
                of_sum = sum(x[nid][d][of_code] for d in week_days)
                if len(week_days) < 7:
                    model.Add(of_sum <= bound)
                    continue                      # 부분 주는 상한만
                # 오프특근(제1원칙 3, HiGHS 패리티): 슬랙 + 압도적 페널티 —
                # 결원으로 성립이 안 될 때만 OF를 반납한다.
                sl = model.NewBoolVar(f"of_slack_{nid}_{ws}")
                model.Add(of_sum + sl == bound)
                self._off_slack.append(sl)

    def _cs_pregnancy_p1_weekly(self, model, x):
        """임산부: P1 구간 완전 포함 주마다 P1 정확히 1회 (부분 주 ≤1).
        HiGHS _c_pregnancy_p1_weekly 대응. 야간 제외·생 면제는 변수 게이팅으로 처리."""
        if "P1" not in self.ALL_SHIFTS:
            return
        first_of_month = date(self.year, self.month, 1)
        for nurse in self.nurses:
            if not nurse.get("is_pregnant"):
                continue
            nid = nurse["id"]
            for ws, we in self.weeks:
                # 전월(역사) 날짜 제외 — 빈 과거 칸에 P1 '날조' 배치 방지
                win_days = [d for d in range(ws, we + 1)
                            if self.all_dates[d] >= first_of_month
                            and self._nurse_active_idx(nurse, d)
                            and self._preg_window_on(nid, self.all_dates[d])]
                if not win_days:
                    continue
                p1_vars = [x[nid][d]["P1"] for d in win_days
                           if not isinstance(x[nid][d].get("P1"), int)]
                if not p1_vars:
                    continue
                if all(self._pin.get((nid, d)) for d in win_days):
                    continue  # 사실-클램프
                bound = max(1, self._pin_nurse_count(nid, win_days, ("P1",)))
                full_week = (we - ws + 1) == len(win_days)
                if full_week and len(win_days) >= 7:
                    model.Add(sum(p1_vars) == bound)
                else:
                    model.Add(sum(p1_vars) <= bound)

    def _cs_max_v_per_month(self, model, x):
        if "V" not in self.ALL_SHIFTS:
            return   # 근무 설정에서 V 를 지웠다 — V 상한도 없다
        first_of_month = date(self.year, self.month, 1)
        month_idx = [d for d, dt in enumerate(self.all_dates)
                     if dt.month == self.month and dt.year == self.year]
        for nurse in self.nurses:
            nid = nurse["id"]
            cap = self._v_month_cap(nurse, month_idx)   # None = 상한 없음 · 0 = 자동으로 넣지 않는다 (HiGHS 패리티, 결정 1-115)
            v_vars = [x[nid][d]["V"] for d in month_idx]
            if cap is not None and v_vars:
                model.Add(sum(v_vars) <= cap)
            # 이전달 overflow: V 금지 — 사전입력으로 확정된 전월 기록은 존중
            # (무조건 금지하면 1일1근무와 모순돼 전체 infeasible)
            for d, dt in enumerate(self.all_dates):
                if dt < first_of_month and "V" in self.ALL_SHIFTS:
                    v = x[nid][d]["V"]
                    pre = self.prev.get(nid, {}).get(dt.strftime("%Y-%m-%d"))
                    if not isinstance(v, int) and pre != "V":
                        model.Add(v == 0)
            next_idx = [d for d, dt in enumerate(self.all_dates)
                        if (dt.month != self.month or dt.year != self.year) and dt >= first_of_month]
            next_v_vars = [x[nid][d]["V"] for d in next_idx]
            if next_v_vars:
                model.Add(sum(next_v_vars) <= self._v_cap(nurse, next_idx, self._v_tail_base()))

    def _cs_max_night_per_month(self, model, x):
        max_n = self.rules.maxNightPerMonthCount
        for nurse in self.nurses:
            if nurse.get("is_night_shift"):
                continue
            nid = nurse["id"]
            month_idx = [d for d, dt in enumerate(self.all_dates)
                         if dt.month == self.month and dt.year == self.year]
            night_vars = [x[nid][d][s] for d in month_idx for s in self.NIGHT_SHIFTS]
            if night_vars:
                cap = max(max_n, self._pin_nurse_count(nid, month_idx, self.NIGHT_SHIFTS))
                model.Add(sum(night_vars) <= cap)

    def _cs_shift_pref_caps(self, model, x):
        """간호사별 시간대 상한 (HiGHS 패리티, 결정 1-70)."""
        month_idx = self._shift_pref_month_idx()
        for nurse, _key, shifts, cap, _sign in self._shift_pref_items():
            if cap is None:
                continue
            nid = nurse["id"]
            vs = [x[nid][d][s] for d in month_idx for s in shifts]
            if vs:
                model.Add(sum(vs) <= max(cap, self._pin_nurse_count(nid, month_idx, shifts)))

    def _cs_max_night_two_month(self, model, x):
        max_n = self.rules.maxNightTwoMonthCount
        prev_nights = getattr(self, 'prev_month_nights', None) or {}
        for nurse in self.nurses:
            if nurse.get("is_night_shift"):
                continue
            nid = nurse["id"]
            prev_count = prev_nights.get(nid, 0)
            month_idx = [d for d, dt in enumerate(self.all_dates)
                         if dt.month == self.month and dt.year == self.year]
            night_vars = [x[nid][d][s] for d in month_idx for s in self.NIGHT_SHIFTS]
            if night_vars:
                # RHS 음수 클램프 포함 (공용 헬퍼 — HiGHS 패리티) + 사실-클램프
                cap = max(self._two_month_rhs(nid),
                          self._pin_nurse_count(nid, month_idx, self.NIGHT_SHIFTS))
                model.Add(sum(night_vars) <= cap)

    # ── 조합/네이티브 하드 제약 (HiGHS _c_* 와 1:1) — 4b ─────────────────────
    def _cs_forbidden_transitions(self, model, x):
        """역순 전환 9종 (_transition_rules). 하드 7종은 v1+v2<=1,
        마지막 수단 2종(E→D1·중→D, 제1원칙 13)은 Σ앞+Σ뒤-t<=1 + 감점 (HiGHS 패리티)."""
        rules = self._transition_rules()
        self._rare_tr_slack = []      # [(감점, 슬랙)]
        first_of_month = date(self.year, self.month, 1)
        x = self._training_view(x)    # 독립한 신규의 트레이닝 날 = 그날 한 근무 (HiGHS 패리티)
        pin = self._pin_view()        # 사실-클램프 + 트레이닝 날 (자기 사전입력·프리셉터 확정 칸)
        for nurse in self.nurses:
            nid = nurse["id"]
            from_ = self._rules_from(nurse, first_of_month)
            for d in range(self.T - 1):
                # 전월(역사)·트레이닝 날 내부 완결 쌍 제외 — 과거 기록에 현재 규칙 소급 금지
                if self.all_dates[d + 1] < from_:
                    continue
                # 사실-클램프: 두 셀 모두 확정 = 사용자 사실 (HiGHS 패리티)
                if pin.get((nid, d)) and pin.get((nid, d + 1)):
                    continue
                for ri, (label, first_group, second_group, soft) in enumerate(rules):
                    if soft:
                        a = [x[nid][d][s] for s in first_group
                             if not isinstance(x[nid][d][s], int) or x[nid][d][s] == 1]
                        b = [x[nid][d + 1][s] for s in second_group
                             if not isinstance(x[nid][d + 1][s], int) or x[nid][d + 1][s] == 1]
                        if not a or not b:
                            continue
                        if all(isinstance(v, int) for v in a + b):
                            continue  # 둘 다 사용자 고정 — 사용자 입력 존중
                        t = model.NewBoolVar(f"rare_tr_{nid}_{d}_{ri}")
                        model.Add(sum(a) + sum(b) - t <= 1)
                        self._rare_tr_slack.append((_RARE_TRANSITION_PENALTY, t))
                        continue
                    for s1 in first_group:
                        v1 = x[nid][d][s1]
                        v1_const = isinstance(v1, int)
                        # 상수 1(잠금/주휴 고정)은 식에 반영 — 건너뛰면 잠긴 셀 옆
                        # 자유 변수에 금지 전환이 안 걸린다 (HiGHS 패리티)
                        if v1_const and v1 != 1:
                            continue
                        for s2 in second_group:
                            v2 = x[nid][d + 1][s2]
                            v2_const = isinstance(v2, int)
                            if v2_const and v2 != 1:
                                continue
                            if v1_const and v2_const:
                                continue  # 둘 다 사용자 고정 — 사용자 입력 존중
                            model.Add(v1 + v2 <= 1)

    def _cs_nod_pattern(self, model, x):
        """N→휴무→D 금지 (vn+vr+vd<=2) — 휴무는 OFF_SHIFTS (V·생·법 같은 휴가 포함)."""
        first_of_month = date(self.year, self.month, 1)
        x = self._training_view(x)    # 독립한 신규의 트레이닝 날 = 그날 한 근무 (HiGHS 패리티)
        pin = self._pin_view()        # 사실-클램프 + 트레이닝 날 (자기 사전입력·프리셉터 확정 칸)
        for nurse in self.nurses:
            nid = nurse["id"]
            from_ = self._rules_from(nurse, first_of_month)
            for d in range(self.T - 2):
                # 전월(역사)·트레이닝 날 내부 완결 윈도우 제외
                if self.all_dates[d + 2] < from_:
                    continue
                if (pin.get((nid, d)) and pin.get((nid, d + 1))
                        and pin.get((nid, d + 2))):
                    continue  # 사실-클램프: 세 셀 모두 확정
                # 하루 한 근무라 세 합은 각각 0/1 — N·쉼·D 가 다 서는 것만 막는다 (HiGHS 패리티)
                terms = ([x[nid][d][s] for s in self.NIGHT_SHIFTS]
                         + [x[nid][d + 1][s] for s in self.OFF_SHIFTS]
                         + [x[nid][d + 2][s] for s in self.DAY_SHIFTS])
                if all(isinstance(v, int) for v in terms):
                    continue  # 전부 사용자 고정 — 사용자 입력 존중
                model.Add(sum(terms) <= 2)

    def _cs_max_consecutive_work(self, model, x, max_days: int):
        """최대 연속 근무 — longRunLastResort 면 한도+1 은 슬랙+감점, 한도+2 윈도우에서
        한도+1 하드 상한 (HiGHS _c_max_consecutive_work 패리티)."""
        first_of_month = date(self.year, self.month, 1)
        soft = self._soft_long_run()
        cap = max_days + 1 if soft else max_days
        self._long_run_slack = []     # [(감점, 슬랙)]
        x = self._training_view(x)    # 독립한 신규의 트레이닝 날 근무도 연속에 센다 (HiGHS 패리티)
        pin = self._pin_view()        # 사실-클램프 + 트레이닝 날 (자기 사전입력·프리셉터 확정 칸)
        for nurse in self.nurses:
            nid = nurse["id"]
            from_ = self._rules_from(nurse, first_of_month)
            for start in range(self.T - cap):
                if self.all_dates[start + cap] < from_:
                    continue  # 전월·트레이닝 날 내부 완결 윈도우 제외 (역사 소급 금지)
                window = range(start, start + cap + 1)
                if all(pin.get((nid, d)) for d in window):
                    continue  # 사실-클램프
                model.Add(sum(x[nid][d][s] for d in window for s in self.WORK_SHIFTS) <= cap)
            if not soft:
                continue
            for start in range(self.T - max_days):
                if self.all_dates[start + max_days] < from_:
                    continue
                window = range(start, start + max_days + 1)
                if all(pin.get((nid, d)) for d in window):
                    continue
                if self._window_has_pinned_rest(nid, window, pin):
                    continue
                sl = model.NewBoolVar(f"long_run_{nid}_{start}")
                model.Add(sum(x[nid][d][s] for d in window for s in self.WORK_SHIFTS) - sl <= max_days)
                self._long_run_slack.append((self._long_run_penalty(window), sl))

    def _cs_max_consecutive_night(self, model, x, max_nights: int):
        first_of_month = date(self.year, self.month, 1)
        x = self._training_view(x)    # 독립한 신규의 트레이닝 날 야간도 연속에 센다 (HiGHS 패리티)
        pin = self._pin_view()        # 사실-클램프 + 트레이닝 날 (자기 사전입력·프리셉터 확정 칸)
        for nurse in self.nurses:
            nid = nurse["id"]
            from_ = self._rules_from(nurse, first_of_month)
            for start in range(self.T - max_nights):
                if self.all_dates[start + max_nights] < from_:
                    continue  # 전월·트레이닝 날 내부 완결 윈도우 제외
                window = range(start, start + max_nights + 1)
                if all(pin.get((nid, d)) for d in window):
                    continue  # 사실-클램프
                model.Add(sum(x[nid][d][s] for d in window for s in self.NIGHT_SHIFTS) <= max_nights)

    def _cs_max_oneoff(self, model, x, cap: int, lit_of=None, pin=None):
        """한 사람의 1오프를 cap 개까지 — 넘는 개수마다 목적함수에서 깎는다 (결정 1-98 · 1-108, HiGHS _c_max_oneoff 대응)."""
        work, rest = self._resolve_group("work"), self._resolve_group("rest_leave")
        pin = self._pin_view() if pin is None else pin
        self._oneoff_over = []
        for nurse in self.nurses:
            nid = nurse["id"]
            zs = []
            for a, b, c in self._oneoff_windows(nid, pin):
                z = model.NewBoolVar(f"one_{nid}_{b}")
                model.Add(z >= sum(x[nid][a][s] for s in work) + sum(x[nid][b][s] for s in rest)
                          + sum(x[nid][c][s] for s in work) - 2)
                zs.append(z)
            if len(zs) > cap:
                over = model.NewIntVar(0, len(zs) - cap, f"one_over_{nid}")
                model.Add(sum(zs) <= cap + over)
                self._oneoff_over.append(over)

    def _cs_rest_after_night(self, model, x):
        """연속 야간(min_consec) 후 rest_days 일간 근무 불가 — 둘째 휴무일부터는 N 도 근무, 나이트킵도 같다.
        lhs = ΣN(d..d+mc-1) - ΣN(next) + ΣW(rest_d) <= min_consec (HiGHS _c_rest_after_night 대응)."""
        min_consec = getattr(self.rules, 'restAfterNightMinConsec', 2)
        rest_days = getattr(self.rules, 'restAfterNightDays', 2)
        first_of_month = date(self.year, self.month, 1)
        x = self._training_view(x)    # 독립한 신규의 트레이닝 날 연속 야간 뒤도 쉰다 (HiGHS 패리티)
        for nurse in self.nurses:
            nid = nurse["id"]
            from_ = self._rules_from(nurse, first_of_month)
            for d in range(self.T - min_consec):
                night_terms = [x[nid][d + i][s] for i in range(min_consec)
                               for s in self.NIGHT_SHIFTS if not isinstance(x[nid][d + i][s], int)]
                night_fixed = sum(x[nid][d + i][s] for i in range(min_consec)
                                  for s in self.NIGHT_SHIFTS if isinstance(x[nid][d + i][s], int))
                if not night_terms and night_fixed < min_consec:
                    continue
                next_d = d + min_consec
                if next_d >= self.T:
                    continue
                night_next = [x[nid][next_d][s] for s in self.NIGHT_SHIFTS
                              if not isinstance(x[nid][next_d][s], int)]
                night_next_fixed = sum(x[nid][next_d][s] for s in self.NIGHT_SHIFTS
                                       if isinstance(x[nid][next_d][s], int))
                for k in range(rest_days):
                    rest_d = next_d + k
                    if rest_d >= self.T:
                        break
                    if self.all_dates[rest_d] < from_:
                        continue  # 전월(역사)·트레이닝 날에 휴식 강제 소급 금지
                    # 휴무일 칸을 사람이 근무로 정해 두었으면 그 앞에 연속 야간을 놓지 못하게 건다 (HiGHS 와 같게, 2026-11-23).
                    # 야간까지 사람이 넣은 것이면 사실끼리라 걸지 않는다.
                    fact_work = self._rest_day_fact_work(nurse, rest_d, k)
                    if fact_work:
                        if not night_terms or self._nights_all_facts(nurse, d, min_consec):
                            continue
                        work_vars = [1]
                    else:
                        if self._pin.get((nid, rest_d)):
                            continue  # 사실-클램프: 확정된 휴식일 셀(쉬는 코드)은 사용자 선택 그대로
                        work_vars = [x[nid][rest_d][s] for s in self.WORK_SHIFTS
                                     if (k > 0 or s not in self.NIGHT_SHIFTS) and not isinstance(x[nid][rest_d][s], int)]
                        if not work_vars:
                            continue
                    lhs = sum(night_terms) + night_fixed
                    if night_next:
                        lhs = lhs - sum(night_next)
                    else:
                        lhs = lhs - night_next_fixed
                    lhs = lhs + sum(work_vars)
                    model.Add(lhs <= min_consec)

    # ── 비자명 하드 제약 (HiGHS _c_* 와 1:1) — 4c ────────────────────────────
    def _cs_charge_seniority(self, model, x):
        """Charge는 같은 듀티 최선임에게만 (후임 charge + 선임 일반 동시 금지)."""
        period_peers = {"day": ("day",), "evening": ("evening",), "night": ("night",)}
        charge_regular_map = {}
        for s in self._shifts:
            if not s["is_charge"]:
                continue
            peers = period_peers.get(s["period"], (s["period"],))
            charge_regular_map[s["code"]] = [
                r["code"] for r in self._shifts if r["period"] in peers and not r["is_charge"]
            ]
        eligible_pairs = []
        for i_nurse in self.nurses:
            for j_nurse in self.nurses:
                if i_nurse["id"] == j_nurse["id"]:
                    continue
                if i_nurse.get("seniority", 0) <= j_nurse.get("seniority", 0):
                    continue
                j_capable = set(j_nurse.get("capable_shifts", []))
                for charge_s, regulars in charge_regular_map.items():
                    if charge_s not in j_capable:
                        continue
                    eligible_pairs.append((i_nurse["id"], j_nurse["id"], charge_s, regulars))
        nurse_by_id = {n["id"]: n for n in self.nurses}
        first_of_month = date(self.year, self.month, 1)
        for d, dt in enumerate(self.all_dates):
            if dt < first_of_month:
                continue   # 지난달 칸은 기록 — 끝에 붙은 다음 달 며칠은 건다 (HiGHS 패리티, 2026-10-18)
            dt_str = dt.strftime("%Y-%m-%d")
            is_holiday = dt_str in self.holidays
            for nid_i, nid_j, charge_s, regulars in eligible_pairs:
                # 사실-클램프: 후임이 그 차지를 직접 넣었고 선임 칸도 넣은 것이면 사용자 배치 그대로 (HiGHS 패리티 —
                # 둘 다 차지 표시 없이 넣었으면 시니어리티대로)
                if self._pin.get((nid_i, d)) == charge_s and self._pin.get((nid_j, d)):
                    continue
                # 선임 j의 '유효' 사전입력으로 게이팅 (공용 헬퍼 — HiGHS 패리티)
                j_fixed = self._seniority_jfixed(nurse_by_id[nid_j], dt, dt_str, is_holiday)
                if j_fixed and j_fixed != charge_s:
                    continue
                v_charge = x[nid_i][d][charge_s]
                vc_const = isinstance(v_charge, int)
                if vc_const and v_charge != 1:
                    continue
                for regular_s in regulars:
                    v_reg = x[nid_j][d][regular_s]
                    vr_const = isinstance(v_reg, int)
                    if vr_const and v_reg != 1:
                        continue
                    if vc_const and vr_const:
                        continue  # 둘 다 사용자 고정 — 사용자 입력 존중
                    model.Add(v_charge + v_reg <= 1)

    def _cs_menstrual_leave(self, model, x):
        """생리휴가: 여성 당월 최대 1회 + overflow 처리. 규칙이 켜져 있으면 못 놓은 사람마다 목적함수에서 깎는다 (결정 1-108)."""
        self._saeng_miss = []
        if "생" not in self.ALL_SHIFTS:
            return
        first_of_month = date(self.year, self.month, 1)
        for nurse in self.nurses:
            nid = nurse["id"]
            if nurse.get("gender") != "female":
                continue
            month_idx = [d for d, dt in enumerate(self.all_dates)
                         if dt.month == self.month and dt.year == self.year]
            month_vars = [x[nid][d]["생"] for d in month_idx]
            if month_vars:
                cap = self._cap_with_training(nurse, month_idx, "생", 1)
                model.Add(sum(month_vars) <= cap)
                if self._saeng_required(nurse, cap) and any(not isinstance(v, int) for v in month_vars):
                    miss = model.NewBoolVar(f"saeng_miss_{nid}")
                    model.Add(sum(month_vars) + miss >= 1)
                    self._saeng_miss.append(miss)
            # 이전달 overflow: 생 금지 — 사전입력된 전월 확정 기록은 존중
            for d, dt in enumerate(self.all_dates):
                if dt < first_of_month:
                    v = x[nid][d]["생"]
                    pre = self.prev.get(nid, {}).get(dt.strftime("%Y-%m-%d"))
                    if not isinstance(v, int) and pre != "생":
                        model.Add(v == 0)
            next_idx = [d for d, dt in enumerate(self.all_dates)
                        if (dt.month != self.month or dt.year != self.year) and dt >= first_of_month]
            next_m = [x[nid][d]["생"] for d in next_idx]
            if next_m:   # 끝에 붙은 다음 달 며칠: 미리 넣은 생만 (자유 생 0, HiGHS 패리티)
                model.Add(sum(next_m) <= self._tail_saeng_cap(nurse, next_idx))

    def _cs_night_shift_nurses(self, model, x):
        """야간전담: N/NC만, 당월 정확 14일 — 야간 뒤 휴무는 _cs_rest_after_night 가 일반과 같게. (생휴 강제 없음 — ≤1 상한만)"""
        night_nurses = [n for n in self.nurses if n.get("is_night_shift")]
        if not night_nurses:
            return
        import calendar
        month_days = calendar.monthrange(self.year, self.month)[1]
        month_idxs = [d for d, dt in enumerate(self.all_dates)
                      if dt.month == self.month and dt.year == self.year]
        if not month_idxs:
            return
        non_night_work = [s["code"] for s in self._shifts
                          if s["period"] not in ("night", "rest", "leave")]
        for nurse in night_nurses:
            nid = nurse["id"]
            active_days, night_target = self._night_dedicated_quota(
                nurse, month_idxs, month_days)
            if active_days <= 0:
                continue  # 당월 재적 없음 — ==14를 걸면 무조건 infeasible
            for d in month_idxs:
                if self._pin.get((nid, d)):
                    continue  # 사실-클램프: 확정 셀은 코드 그대로
                for s in non_night_work:
                    v = x[nid][d].get(s)
                    if v is not None and not isinstance(v, int):
                        model.Add(v == 0)
            # 야간 일수 — 재적 비례 + N 가용일 클램프 (공용 헬퍼, HiGHS 패리티)
            #   + 사실-클램프 (확정분 초과 시 실측 존중, 자유 일수 내 달성 가능치로)
            pin_n = self._pin_nurse_count(nid, month_idxs, self.NIGHT_SHIFTS)
            free_days = sum(1 for d in month_idxs
                            if self._nurse_active_idx(nurse, d) and not self._pin.get((nid, d)))
            eff_target = min(max(night_target, pin_n), pin_n + free_days)
            model.Add(sum(x[nid][d][s] for d in month_idxs for s in self.NIGHT_SHIFTS) == eff_target)
            leave = self._keeper_month_leave(nurse, active_days, month_days)     # 31일 달 — 여자 생휴 · 남자 V 하나 (결정 1-102)
            if leave:
                model.Add(sum(x[nid][d][leave] for d in month_idxs) >= 1)
            # (과거 '여성+31일달 생 정확히 1회' 강제는 제거 — 생휴는 보장이 아님.
            #  월 ≤1 상한은 _cs_menstrual_leave가 담당. HiGHS 패리티)

    # ── 목적함수 (Soft Constraints, 정수 가중합) — 4d ─────────────────────────
    def _build_objective_cpsat(self, model, x) -> list:
        """HiGHS _build_objective와 1:1. 모든 가중치가 정수라 스케일 불필요.
        리피케이션(AND-of-k)·night_fairness range는 동일 선형 패턴, 보조변수는 cp_model."""
        terms = []
        month_days = [d for d, dt in enumerate(self.all_dates)
                      if dt.month == self.month and dt.year == self.year]
        # 전환·연속·패턴·주말·공휴일 항목은 끝에 붙은 다음 달 며칠과 1일 이음새까지 (HiGHS 패리티, 2026-10-18)
        score_days = self._score_days()
        score_pairs = [(w[0], w[1]) for w in self._score_windows(2)]
        ub_nights = max(1, len(month_days))

        def lin(expr_list):
            return sum(expr_list) if expr_list else 0

        for rule in self.scoring_rules:
            rt, p = rule.rule_type, rule.params
            sc = int(round(rule.score))
            rid = rule.id if rule.id is not None else rule.sort_order

            if rt == "specific_shift":
                code = p.get("shift_code", "")
                cond = p.get("condition", "all")
                if code not in self.ALL_SHIFTS:
                    continue
                for nurse in self.nurses:
                    nid = nurse["id"]
                    if cond == "female_only" and nurse.get("gender") != "female":
                        continue
                    for d in month_days:
                        terms.append(sc * x[nid][d][code])

            elif rt == "transition":
                from_shifts = self._resolve_group(p.get("from", ""))
                to_shifts = self._resolve_group(p.get("to", ""))
                if not from_shifts or not to_shifts:
                    continue
                for nurse in self.nurses:
                    nid = nurse["id"]
                    for d, d1 in score_pairs:
                        if not self._score_window_ok(nid, (d, d1)):
                            continue
                        f_sum = lin([x[nid][d][s] for s in from_shifts if s in self.ALL_SHIFTS])
                        t_sum = lin([x[nid][d1][s] for s in to_shifts if s in self.ALL_SHIFTS])
                        v = model.NewBoolVar(f"tr{rid}_{nid}_{d}")
                        model.Add(v <= f_sum)
                        model.Add(v <= t_sum)
                        model.Add(v >= f_sum + t_sum - 1)
                        terms.append(sc * v)

            elif rt == "consecutive_same":
                period_shifts = self._resolve_group(p.get("period", ""))
                if not period_shifts:
                    continue
                for nurse in self.nurses:
                    nid = nurse["id"]
                    for d, d1 in score_pairs:
                        if not self._score_window_ok(nid, (d, d1)):
                            continue
                        g1 = lin([x[nid][d][s] for s in period_shifts if s in self.ALL_SHIFTS])
                        g2 = lin([x[nid][d1][s] for s in period_shifts if s in self.ALL_SHIFTS])
                        v = model.NewBoolVar(f"cs{rid}_{nid}_{d}")
                        model.Add(v <= g1)
                        model.Add(v <= g2)
                        model.Add(v >= g1 + g2 - 1)
                        terms.append(sc * v)

            elif rt == "pattern":
                pattern = p.get("pattern", [])
                n_steps = len(pattern)
                if n_steps < 2:
                    continue
                groups = [self._resolve_group(g) for g in pattern]
                if any(not g for g in groups):
                    continue
                for nurse in self.nurses:
                    nid = nurse["id"]
                    for window in self._score_windows(n_steps):
                        if not self._score_window_ok(nid, window):
                            continue
                        start_d = window[0]
                        sums = [lin([x[nid][window[k]][s] for s in groups[k] if s in self.ALL_SHIFTS])
                                for k in range(n_steps)]
                        v = model.NewBoolVar(f"pat{rid}_{nid}_{start_d}")
                        for s_expr in sums:
                            model.Add(v <= s_expr)
                        model.Add(v >= lin(sums) - (n_steps - 1))
                        terms.append(sc * v)

            elif rt == "wish":
                for nurse in self.nurses:
                    nid = nurse["id"]
                    # 위시 공정성 보정 (HiGHS 패리티)
                    wsc = int(round(sc * float(self.wish_boosts.get(nid, 1.0))))
                    for day_str, wish_shift in nurse.get("wishes", {}).items():
                        try:
                            ds = str(day_str)
                            # 일(day) 숫자 키와 'YYYY-MM-DD' 키 모두 허용
                            if "-" in ds:
                                wish_date = date.fromisoformat(ds)
                            else:
                                wish_date = date(self.year, self.month, int(ds))
                            if wish_date not in self.date_to_idx or wish_date < date(self.year, self.month, 1):
                                continue   # 지난달 칸은 기록 — 거기 남은 위시가 숨은 변수를 끌면 1일 배정이 흔들린다
                            d = self.date_to_idx[wish_date]
                            if wish_shift == "OFF":
                                terms.append(wsc * lin([x[nid][d][s] for s in self.REST_SHIFTS + self.LEAVE_SHIFTS]))
                            elif wish_shift in self.ALL_SHIFTS:
                                terms.append(wsc * x[nid][d][wish_shift])
                        except (ValueError, KeyError):
                            pass

            elif rt == "shift_balance":
                # 낮·저녁 고르게 (결정 1-107, HiGHS 패리티) — 그 달 낮 수와 저녁 수의 차이가 tolerance 를 넘는 만큼 감점
                if sc >= 0:
                    continue
                tol = self._balance_tolerance(p)
                day, eve = self._resolve_group("day"), self._resolve_group("evening")
                for nurse in self._shift_balance_pool():
                    nid = nurse["id"]
                    diff = (lin([x[nid][d][s] for d in month_days for s in day])
                            - lin([x[nid][d][s] for d in month_days for s in eve]))
                    over = model.NewIntVar(0, len(month_days), f"debal{rid}_{nid}")
                    model.Add(over >= diff - tol)
                    model.Add(over >= -diff - tol)
                    terms.append(sc * over)

            elif rt == "night_fairness":
                # 공정성 풀에서 야간전담(14 고정)·N 비자격·임산부 제외 — 포함 시
                # range가 상수화되어 일반 간호사 간 편차를 벌점하지 못한다 (HiGHS 패리티)
                # 야간 횟수가 구조적으로 고정된 간호사 제외 (공용 헬퍼, HiGHS 패리티)
                fairness_pool = self._night_fairness_pool()
                if len(fairness_pool) >= 2:
                    night_counts = {
                        nurse["id"]: lin([x[nurse["id"]][d][s] for d in month_days for s in self.NIGHT_SHIFTS])
                        for nurse in fairness_pool
                    }
                    max_off = max((int(self.fairness_offsets.get(n["id"], 0))
                                   for n in fairness_pool), default=0)
                    ub_fair = ub_nights + max_off
                    max_n = model.NewIntVar(0, ub_fair, f"max_nights_{rid}")
                    min_n = model.NewIntVar(0, ub_fair, f"min_nights_{rid}")
                    for nurse in fairness_pool:
                        nid = nurse["id"]
                        # 공정성 원장: (직전 달 누적 + 당월) 편차 최소화 (HiGHS 패리티)
                        off = int(self.fairness_offsets.get(nid, 0))
                        model.Add(max_n >= night_counts[nid] + off)
                        model.Add(min_n <= night_counts[nid] + off)
                    range_var = model.NewIntVar(0, ub_fair, f"night_range_{rid}")
                    model.Add(range_var >= max_n - min_n)
                    terms.append(sc * range_var)
                    # 이 달 안에서도 고르게 — 풀 평균에서 벗어난 만큼 감점 (HiGHS 패리티, 결정 1-65)
                    w_even = self._night_even_weight(sc, len(fairness_pool))
                    if w_even:
                        k = len(fairness_pool)
                        total = lin(list(night_counts.values()))
                        for nid, cnt in night_counts.items():
                            dev = model.NewIntVar(0, k * ub_nights, f"night_dev_{rid}_{nid}")
                            model.Add(dev >= k * cnt - total)
                            model.Add(dev >= total - k * cnt)
                            terms.append(w_even * dev)

            elif rt == "weekend_fairness":
                # 주말·공휴일 근무 공정 배분 — 부담일 근무일 수의 (누적+당월) range 최소화
                # (HiGHS 패리티, M6 P3②). 풀은 공용 헬퍼(야간전담·부분 재적 제외).
                fairness_pool = self._weekend_fairness_pool()
                burden_days = [d for d in month_days
                               if self._is_weekend_or_holiday(self.all_dates[d])]
                if len(fairness_pool) >= 2 and burden_days:
                    wh_counts = {
                        nurse["id"]: lin([x[nurse["id"]][d][s]
                                          for d in burden_days for s in self.WORK_SHIFTS])
                        for nurse in fairness_pool
                    }
                    max_off = max((int(self.weekend_offsets.get(n["id"], 0))
                                   for n in fairness_pool), default=0)
                    ub_wh = len(burden_days) + max_off
                    max_w = model.NewIntVar(0, ub_wh, f"max_wh_{rid}")
                    min_w = model.NewIntVar(0, ub_wh, f"min_wh_{rid}")
                    for nurse in fairness_pool:
                        nid = nurse["id"]
                        off = int(self.weekend_offsets.get(nid, 0))
                        model.Add(max_w >= wh_counts[nid] + off)
                        model.Add(min_w <= wh_counts[nid] + off)
                    range_w = model.NewIntVar(0, ub_wh, f"wh_range_{rid}")
                    model.Add(range_w >= max_w - min_w)
                    terms.append(sc * range_w)

            elif rt == "holiday_work":
                for nurse in self.nurses:
                    nid = nurse["id"]
                    for d in score_days:
                        if self.all_dates[d].strftime("%Y-%m-%d") in self.holidays:
                            for s in self.WORK_SHIFTS:
                                terms.append(sc * x[nid][d][s])

            elif rt == "weekend_work":
                slots = p.get("slots", [])
                for nurse in self.nurses:
                    nid = nurse["id"]
                    for d in score_days:
                        wd = self.all_dates[d].weekday()
                        for slot in slots:
                            if wd == slot.get("weekday"):
                                target = []
                                for period in slot.get("periods", []):
                                    target.extend(self._resolve_group(period))
                                for s in target:
                                    if s in self.ALL_SHIFTS:
                                        terms.append(sc * x[nid][d][s])

            elif rt == "holiday_off":
                if "OF" in self.ALL_SHIFTS:
                    for nurse in self.nurses:
                        nid = nurse["id"]
                        for d in score_days:
                            if self._keeper_on(nurse, self.all_dates[d]):
                                continue   # 나이트킵은 공휴일에도 OF — 날짜가 속한 달로 (HiGHS 패리티)
                            if self.all_dates[d].strftime("%Y-%m-%d") in self.holidays:
                                terms.append(sc * x[nid][d]["OF"])

        # 이후달 overflow V 페널티 (항상)
        first_of_month = date(self.year, self.month, 1)
        overflow_days = [d for d, dt in enumerate(self.all_dates)
                         if (dt.month != self.month or dt.year != self.year) and dt >= first_of_month]
        if overflow_days and "V" in self.ALL_SHIFTS:
            for nurse in self.nurses:
                nid = nurse["id"]
                for d in overflow_days:
                    terms.append(-500 * x[nid][d]["V"])

        # 다음 달 나이트킵 — 끝에 붙은 며칠의 야간 몫 (HiGHS 패리티, _tail_keeper_targets)
        for nurse, tail, eff in self._tail_keeper_targets():
            nid = nurse["id"]
            short = model.NewIntVar(0, eff, f"tail_keeper_short_{nid}")
            model.Add(short >= eff - sum(x[nid][d][s] for d in tail for s in self.NIGHT_SHIFTS))
            terms.append(-_TAIL_KEEPER_SHORT_PENALTY * short)

        # 신규가 '/D·/E·/N' 으로 넣은 날 — 프리셉터도 그 근무로 (HiGHS 패리티)
        for pid, d, codes in self._trainee_pair_targets():
            terms.append(_TRAINEE_PAIR_BONUS * lin([x[pid][d][s] for s in codes if s in x[pid][d]]))

        # 간호사별 근무 성향 — 선호 가점·기피 감점 (HiGHS 패리티, 결정 1-70)
        for nurse, _key, shifts, _cap, sign in self._shift_pref_items():
            if sign:
                terms.extend(sign * self._SHIFT_PREF_SCORE * x[nurse["id"]][d][s] for d in month_days for s in shifts)

        # 간호사 그룹 — 한 근무에 그룹원 최대·최소 n명 (HiGHS 패리티, _nurse_group_limits)
        for i, (kind, bound, nids, d, codes) in enumerate(self._nurse_group_limits()):
            cnt = lin([x[nid][d][s] for nid in nids for s in codes if s in x[nid][d]])
            miss = model.NewIntVar(0, max(bound, len(nids)), f"grp_miss_{i}")
            model.Add(miss >= cnt - bound) if kind == "max" else model.Add(miss >= bound - cnt)
            terms.append(-_GROUP_LIMIT_PENALTY * miss)

        # 팀 고르게 (결정 1-129, HiGHS 패리티) — 막내 팀이 나머지보다 많은 만큼 · 팀 사이 차이가 _TEAM_SPREAD_FREE 를 넘는 만큼
        self._team_junior, self._team_spread = [], []
        cap = len(self.nurses)
        for i, (d, codes, act, junior) in enumerate(self._team_balance_items()):
            cnt = {g: lin([x[nid][d][s] for nid in nids for s in codes if s in x[nid][d]]) for g, nids in act.items()}
            if junior in cnt:
                ex = model.NewIntVar(0, cap, f"team_jr_{i}")
                model.Add(ex >= cnt[junior] - sum(c for g, c in cnt.items() if g != junior))
                terms.append(-_TEAM_JUNIOR_PENALTY * ex)
                self._team_junior.append(ex)
            hi, lo, over = (model.NewIntVar(0, cap, f"team_{w}_{i}") for w in ("hi", "lo", "over"))
            for c in cnt.values():
                model.Add(hi >= c)
                model.Add(lo <= c)
            model.Add(over >= hi - lo - _TEAM_SPREAD_FREE)
            terms.append(-_TEAM_SPREAD_PENALTY * over)
            self._team_spread.append(over)

        # V 무제한 모드 점진 페널티
        if self.unlimited_v and "V" in self.ALL_SHIFTS:
            for nurse in self.nurses:
                nid = nurse["id"]
                v_month = [x[nid][d]["V"] for d, dt in enumerate(self.all_dates)
                           if dt.month == self.month and dt.year == self.year]
                if not v_month:
                    continue
                v_total = lin(v_month)
                v2 = model.NewIntVar(0, ub_nights, f"v2_{nid}")
                model.Add(v2 >= v_total - 1)
                v3 = model.NewIntVar(0, ub_nights, f"v3_{nid}")
                model.Add(v3 >= v_total - 2)
                terms.append(-500 * v2)
                terms.append(-4000 * v3)

        # 생리휴가 2회+ 방지 페널티 (안전장치)
        if "생" in self.ALL_SHIFTS:
            for nurse in self.nurses:
                if nurse.get("gender") != "female":
                    continue
                nid = nurse["id"]
                m_vars = [x[nid][d]["생"] for d, dt in enumerate(self.all_dates)
                          if dt.month == self.month and dt.year == self.year]
                if not m_vars:
                    continue
                m2 = model.NewIntVar(0, ub_nights, f"m2_{nid}")
                model.Add(m2 >= lin(m_vars) - 1)
                terms.append(-20100 * m2)

        # ── 오프특근 페널티 (제1원칙 3, HiGHS 패리티) ────────────────────────
        for sl in getattr(self, "_off_slack", []):
            terms.append(-_OFF_TEUKGEUN_PENALTY * sl)

        # ── 원티드 다음으로 먼저 맞추는 것 (결정 1-108, HiGHS 패리티) ──
        for sl in getattr(self, "_saeng_miss", []):
            terms.append(-_SAENG_MISS_PENALTY * sl)
        for sl in getattr(self, "_oneoff_over", []):
            terms.append(-_ONEOFF_OVER_PENALTY * sl)

        # ── 파트장 확인 마지막 수단 (제1원칙 13, HiGHS 패리티) ──────────────────
        for pen, sl in self._last_resort_terms():
            terms.append(-pen * sl)

        return terms

"""
간호사 스케줄러 v2 - HiGHS MIP 엔진
CP-SAT(OR-Tools) 대신 PuLP + HiGHS Mixed Integer Programming 사용
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from typing import Dict, List, Optional, Tuple

import pulp

from .models import GenerateRequest, Nurse, Requirements, Rules, ScoringRule
from .scheduler_base import _SchedulerBase, timeoff_class, _FIXED_DATE_LEAVE, _SAENG_MISS_PENALTY, _ONEOFF_OVER_PENALTY
from .scheduler_highs_constraints import _HighsConstraintsMixin
from .scheduler_highs_diagnosis import _HighsDiagnosisMixin


# ── 상수 ────────────────────────────────────────────────────────────────────
# 기본 근무 목록·요일 키는 scheduler_base 한 곳에 둔다 (여기 있던 사본은 쓰이지 않았다)
from .scheduler_base import WEEKDAY_KEYS, _DEFAULT_SHIFTS  # noqa: E402,F401 (하위호환)


class _WarmHiGHS(pulp.HiGHS):
    """이어 찾기 — 앞 실행이 낸 표를 MIP 시작해로 넘기는 HiGHS (결정 1-50).

    pulp.HiGHS 엔 warmStart 가 없다. buildSolverModel 이 변수 번호(index)를 단 뒤, 풀기 직전에 setSolution 으로
    근무표 칸만 준다 — HiGHS 가 나머지 변수를 채워 그 표에서 출발한다 (실제 11월: 0.6초, 'MIP start solution is feasible').
    시작해가 이 모델에 맞지 않으면 HiGHS 가 버리고 처음부터 푼다."""

    def __init__(self, start=None, **kw):
        super().__init__(**kw)
        self._start = start or []

    def callSolver(self, lp):
        # 모델에 실린 변수만 (buildSolverModel 이 index 를 단다 — 어떤 제약에도 안 든 변수는 모델에 없다)
        start = [(v.index, b) for v, b in self._start if getattr(v, "index", None) is not None]
        if start:
            import numpy as np
            idx = np.array([i for i, _ in start], dtype=np.int32)
            val = np.array([float(b) for _, b in start], dtype=np.float64)
            lp.solverModel.setSolution(len(idx), idx, val)
        super().callSolver(lp)


def highs_fingerprint(h) -> str:
    """HiGHS 모델 지문 — 비용·변수/제약 범위·계수가 같으면 같다. 이어 찾기가 앞 실행의 하한을 이어 써도 되는지 가른다."""
    import hashlib
    import numpy as np
    lp = h.getLp()
    m = lp.a_matrix_
    hs = hashlib.sha1()
    for arr in (lp.col_cost_, lp.col_lower_, lp.col_upper_, lp.row_lower_, lp.row_upper_, m.start_, m.index_, m.value_):
        hs.update(np.asarray(arr, dtype=float).tobytes())
    return hs.hexdigest()[:16]


class NurseScheduler(_HighsConstraintsMixin, _HighsDiagnosisMixin, _SchedulerBase):

    @staticmethod
    def _highs_info(prob) -> dict:
        """풀이 뒤 목적값·하한(감점 점수 — pulp 의 최대화를 HiGHS 는 부호를 바꿔 최소화한다, 낮을수록 좋다)과 모델 지문.
        이어 찾기가 앞 표와 견주고 하한을 이어 쓴다 (결정 1-50)."""
        import math
        h = getattr(prob, "solverModel", None)
        if h is None:
            return {}
        out = {"engine": "HiGHS"}
        try:
            info = h.getInfo()
            # 해 없이 멈춘 풀이면 목적값 inf, 루트 LP 전에 멈추면 하한 -inf — JSON 이 못 실어 500 이 났다 (리뷰 2026-10-19)
            vals = {"objective": float(info.objective_function_value), "mip_dual_bound": float(info.mip_dual_bound),
                    "mip_gap_percent": round(float(info.mip_gap) * 100, 2)}
            if math.isfinite(vals["objective"]):
                out.update({k: v for k, v in vals.items() if math.isfinite(v)})
        except Exception:
            return out
        try:
            out["model_fingerprint"] = highs_fingerprint(h)
        except Exception:
            pass
        return out

    @staticmethod
    def _highs_no_solution(prob) -> bool:
        """마지막 HiGHS 풀이에 해가 없다고 확실할 때만 True — 중지(kInterrupt)를 pulp 가 못 읽으면 prob.status 가 앞 단계
        (완화 1단계)의 'Optimal' 로 남고 변수값이 0 이라, 그대로 두면 빈 근무표가 '성공'으로 나갔다 (리뷰 2026-10-19)."""
        h = getattr(prob, "solverModel", None)
        try:
            return h is not None and h.getInfo().primal_solution_status != 2   # 2 = kSolutionStatusFeasible
        except Exception:
            return False

    @staticmethod
    def _highs_proved_optimal(prob) -> bool:
        """마지막 HiGHS 풀이가 최적을 증명했나 — pulp 는 시간 제한(kTimeLimit)으로 끝난 풀이도 'Optimal' 로 읽는다."""
        h = getattr(prob, "solverModel", None)
        try:
            import highspy
            return h is not None and h.getModelStatus() == highspy.HighsModelStatus.kOptimal
        except Exception:
            return False

    def _status_label(self, prob, status_str: str) -> str:
        """결과 메시지의 상태 — 최적 증명이면 Optimal, 시간 제한으로 끝났으면 Feasible, 중지로 남은 해면 '중지'."""
        if status_str not in ("Optimal", "Feasible"):
            return "중지"
        return "Optimal" if self._highs_proved_optimal(prob) else "Feasible"

    @staticmethod
    def _halted() -> bool:
        """사용자 중지 또는 레이스 패자 취소(cancel_all) — 그 뒤엔 새 풀이를 시작하지 않는다 (결과는 버려지거나 중지)."""
        from . import solver_progress
        return solver_progress.is_cancelled() or solver_progress.was_cancel_all()

    @staticmethod
    def _stopped_result() -> Dict:
        """중지 요청으로 표 없이 끝남 — '제한 시간 안에 못 만들었다'·원인 진단이 아니다."""
        return {"success": False, "stopped": True, "schedule": {}, "extended_schedule": {},     # stopped — 화면이 실패와 가른다
                "message": "중지 요청으로 멈췄습니다 — 그때까지 찾은 표가 없습니다."}

    def _warm_highs(self, x, start=None, stage="score", unit=None, **kw) -> "_WarmHiGHS":
        """HiGHS 솔버 — 시작해는 start(완화 1단계의 해), 없으면 이어 찾기의 앞 표 (둘 다 없으면 보통 pulp.HiGHS 와 같다).
        unit = 합쳐 푸는 풀이(배점 + 큰 수 × 사전입력 지키기)의 눈금(큰 수 × 지키기 값의 최소 걸음) — 결과에서 배점만 떼어 보이는 데 쓴다 (결정 1-106)."""
        if not start and self.warm_start:
            start = self._mip_start_pairs(x, lambda v: isinstance(v, pulp.LpVariable))
        self._score_unit, self._score_stage = unit, stage
        try:   # 찾는 도중의 표 (결정 1-97) — 이 풀이가 더 나은 답을 낼 때마다 표로 바꿔 보낼 함수를 맡긴다
            from . import solver_progress as _sp
            _sp.set_score_unit(unit)
            _sp.set_stage(stage)
            _sp.set_partial_builder(lambda vals: {**self._partial_table(x, vals), "stage": stage})
        except Exception:
            pass
        return _WarmHiGHS(start=start, msg=False, **kw)

    def _priority_pass(self, prob, x, start=None):
        """원티드 다음으로 먼저 맞추는 것(생휴 · 한 사람의 1오프 한도 · 자동 연차 · 이 달 야간 고르기)을 **모양보다 먼저** 푼다 (결정 1-108).
        감점 크기만으로는 순서를 못 지킨다 — 엔진은 '최고와 2% 안'이면 멈추고, 보상이 총점을 키우면 생휴 한 명 몫(-1200)이 그 안에 든다
        (실제 12월 · 마법사 선택: 생휴 없는 사람 1명, 한도 넘긴 사람 4명). 그래서 이 둘만 목적식으로 짧게 풀어 닿은 수준을 못 박고,
        그 안에서 모양을 푼다. 돌려주는 것 = 이어 풀 때의 시작해(이 풀이가 표를 못 냈으면 받은 start 그대로).
        prob 의 목적식은 바뀐 채 돌아간다 — 부른 쪽이 다시 정한다."""
        import math
        # 생휴 먼저, 그다음 1오프 한도 — 따로 푼다. 생휴는 다 줄 수 있으면 답이 0 이라 찾는 즉시 끝난다(하한이 0).
        # 둘을 한 목적식으로 풀었더니 2분 안에 '생휴 없음 1 · 한도 넘김 6'에서 멈췄다 — 시간을 주면 '0 · 5'까지 간다.
        # 실제 12월(혼자 돌릴 때): 사전입력 지키기 35초 → 생휴 11명 없음에서 0명까지 107초 → 1오프 한도 넘김 5개 증명까지 692초.
        # 생휴에 1분만 줬을 때는 1명이 남았다 — 시간의 1/5 까지(5분 상한), 1오프 한도는 1/6 까지 닿는 데까지만
        # 그다음 자동 연차 수, 이 달 야간의 고르기 (결정 1-124 · 1-125) — 감점만으로는 야간이 사람마다 3~6회로 벌어졌다.
        # 한 단계에 식이 둘이면 앞의 것을 먼저 줄이고(앞 식 1 이 뒤 식 전체보다 무겁다) 둘 다 못 박는다.
        # 이 두 단계는 HiGHS 로는 오래 걸린다(실제 12월: 연차 1~2분에 증명, 야간은 10분을 다 써서 차이 1) — 20분 넘게 찾는 풀이에만 넣는다.
        # 짧은 풀이에 넣으면 그 시간 안에 한 걸음도 못 가 시간만 쓴다. CP-SAT 은 같은 단계를 30초 안에 푼다(scheduler_cpsat._priority_pass)
        tl = int(self.time_limit)
        short = getattr(self, "_priority_short", None) or (min(600, tl // 6) if tl > 1200 else 0)
        for name, exprs, limit in (("priority_saeng", [getattr(self, "_saeng_miss", [])], min(300, max(30, tl // 5))),
                                   ("priority_oneoff", [getattr(self, "_oneoff_over", [])], min(300, max(30, tl // 6))),
                                   ("priority_team", [getattr(self, "_team_junior", [])] if short else [], short),   # 막내 팀 몰림만 — 팀 사이 차이는 감점으로
                                   ("priority_v", self._auto_v_terms(x) if short else [], short),
                                   ("priority_night", self._night_even_terms(prob, x) if short else [], short)):
            if not limit or not exprs or not exprs[-1] or (start and self._halted()):
                continue
            exprs = [e for e in exprs if e]
            goal, big = 0, 1
            for e in reversed(exprs):
                goal += big * pulp.lpSum(e)
                big *= int(sum((v.upBound if v.upBound is not None else self.T) for v in e)) + 1
            prob.setObjective(-goal)
            solver = self._warm_highs(x, start=start, stage="priority", timeLimit=int(limit), mip_rel_gap=0.0)
            try:
                prob.solve(solver)
            except Exception:
                pass    # 중지(kInterrupt)는 pulp 가 못 읽는다 — 그때까지 찾은 해는 변수값에 남는다
            if pulp.constants.LpStatus.get(prob.status, "Unknown") == "Infeasible" or self._highs_no_solution(prob):
                return start
            for i, e in enumerate(exprs):
                prob += pulp.lpSum(e) <= math.ceil(sum(v.varValue or 0 for v in e) - 1e-6), f"{name}_{i}" if i else name
            start = [(v, v.varValue) for v in prob.variables() if v.varValue is not None]
        return start

    def _auto_v_terms(self, x) -> list:
        """[마지막 수단·오프특근 슬랙, 엔진이 넣는 연차 칸] — 연차를 줄이려고 6일 연속 근무나 오프특근을 만들지 않게 그것부터 줄인다.
        사전입력 V 는 세지 않는다(넣은 사람의 것). 연차를 넉넉히 주기로 한 요청(unlimited_v)은 줄이지 않는다."""
        if getattr(self, "unlimited_v", False):
            return []
        first = date(self.year, self.month, 1)
        auto = [x[n["id"]][d]["V"] for n in self.nurses for d, dt in enumerate(self.all_dates)
                if dt >= first and isinstance(x[n["id"]][d].get("V"), pulp.LpVariable)
                and self.prev.get(n["id"], {}).get(dt.strftime("%Y-%m-%d")) != "V"]
        guard = [sl for _pen, sl in self._last_resort_terms()] + list(getattr(self, "_off_slack", []))
        return [guard, auto]

    def _night_even_terms(self, prob, x) -> list:
        """[야간을 기피하는 사람의 야간, 이 달 야간의 최대−최소, 평균에서 벗어난 합] — 야간 공정 배분 대상(_night_fairness_pool)끼리,
        지난달 누적은 보지 않는다. 누적까지 본 차이(night_fairness 배점)는 이 안에서 모양과 함께 푼다. 야간은 수당이 걸려 이 달 횟수가 고른 것이 먼저다.
        기피를 맨 앞에 두는 까닭 — 대상끼리의 차이만 줄이면 대상 밖 사람(야간 성향을 정한 사람)에게 야간을 몰아 차이 0 을 만든다."""
        pool = self._night_fairness_pool()
        month = [d for d, dt in enumerate(self.all_dates) if dt.year == self.year and dt.month == self.month]
        if len(pool) < 2 or not month:
            return []
        k, cnt = len(pool), {n["id"]: pulp.lpSum(x[n["id"]][d][s] for d in month for s in self.NIGHT_SHIFTS) for n in pool}
        hi = pulp.LpVariable("pri_night_hi", lowBound=0, upBound=len(month), cat="Integer")
        lo = pulp.LpVariable("pri_night_lo", lowBound=0, upBound=len(month), cat="Integer")
        rng = pulp.LpVariable("pri_night_rng", lowBound=0, upBound=len(month), cat="Integer")
        prob += rng >= hi - lo, "pri_night_rng_def"
        total, devs = pulp.lpSum(cnt.values()), []
        for nid, c in cnt.items():
            prob += hi >= c, f"pri_night_hi_{nid}"
            prob += lo <= c, f"pri_night_lo_{nid}"
            dev = pulp.LpVariable(f"pri_night_dev_{nid}", lowBound=0, upBound=k * len(month))
            prob += dev >= k * c - total, f"pri_night_dev_a_{nid}"
            prob += dev >= total - k * c, f"pri_night_dev_b_{nid}"
            devs.append(dev)
        avoid = [x[n["id"]][d][s] for n, key, shifts, _cap, sign in self._shift_pref_items() if key == "N" and sign < 0
                 for d in month for s in shifts if isinstance(x[n["id"]][d].get(s), pulp.LpVariable)]
        return [avoid, [rng], devs]

    def _score_fields(self, info: dict) -> dict:
        """풀이 정보에 배점만의 점수를 붙인다 — 합쳐 푼 풀이면 차이(%)를 배점 기준으로 바꾸고 눈금·배점 점수·배점 하한을 싣는다.
        objective·mip_dual_bound 는 그대로 둔다(이어 찾기가 같은 모델의 값끼리 견준다). (결정 1-106)"""
        if getattr(self, "_score_stage", None) in ("keep", "priority") and "mip_gap_percent" in info:
            # 사전입력 지키기·먼저 맞추기 단계에서 멈춘 표 — 솔버의 차이는 그 단계 목적식의 것이라 표의 품질로 싣지 않는다
            return {**info, "mip_gap_percent": None}
        unit, keep = getattr(self, "_score_unit", None), getattr(self, "_score_keep", None)
        if not unit or keep is None or info.get("objective") is None or info.get("mip_dual_bound") is None:
            return info
        from . import solver_progress as _sp
        offset = float(keep[0]) * round(pulp.value(keep[1]) or 0)      # 큰 수 × 이 표의 지키기 값(정수) — 목적값에서 이만큼이 사전입력 몫이다
        s, b, g = _sp.score_view(info["objective"], info["mip_dual_bound"], unit, offset)
        return {**info, "score_unit": unit, "score_offset": offset, "score_objective": s, "score_bound": b, "mip_gap_percent": g}

    def _partial_table(self, x, vals) -> Dict:
        """솔버가 낸 답(변수 번호 차례의 값)을 근무표로 — 끝난 풀이와 같은 길(_extract_solution)에 값 읽기만 바꾼다.
        변수 번호는 pulp 가 모델을 실을 때 붙인다(var.index). 완화 풀이면 풀린 칸도 같이 센다."""
        n = len(vals)

        def val(v):
            i = getattr(v, "index", None)
            return vals[i] if i is not None and i < n else 0

        schedule, extended = self._extract_solution(x, val)
        nurse_scores, nurse_score_details = self._compute_nurse_scores(schedule)
        relaxed = self._relaxed_cells_of(schedule)[0] if self.allow_pre_relax else {}
        return {"success": True, "partial": True, "schedule": schedule, "extended_schedule": extended,
                "nurse_scores": nurse_scores, "nurse_score_details": nurse_score_details, "relaxed_cells": relaxed,
                "message": "찾는 도중에 나온 표입니다."}

    def _relaxed_cells_of(self, schedule):
        """사전입력과 다르게 배정된 칸 — (풀린 칸, 그 가운데 휴무 수, 차지 승격 수). PRE_FLEX 안의 변환은 승격으로 따로 센다."""
        relaxed_cells: Dict[str, Dict[str, Dict[str, object]]] = {}
        timeoff_changed = 0
        charge_promotions = 0
        for nid, days in self.prev.items():
            for dt_str, pre_shift in days.items():
                assigned = schedule.get(nid, {}).get(dt_str)
                if assigned and assigned != pre_shift:
                    pre_flex = self._PRE_FLEX.get(pre_shift, {pre_shift})
                    if assigned not in pre_flex:
                        is_timeoff = timeoff_class(pre_shift) != "work"
                        if is_timeoff:
                            timeoff_changed += 1
                        relaxed_cells.setdefault(nid, {})[dt_str] = {
                            "original": pre_shift,
                            "assigned": assigned,
                            "is_timeoff": is_timeoff,
                        }
                    else:
                        # D→DC, E→EC 차지 자동승격 — 변경은 아니지만 표가
                        # 입력과 달라지므로 별도 집계해 사용자에게 알린다
                        charge_promotions += 1
        self._flex_relaxed(schedule, relaxed_cells)    # 못 지킨 원티드 D/E·N제외 (근무)
        return relaxed_cells, timeoff_changed, charge_promotions

    def _c_juhu_block_dow(self, prob, x):
        """주휴를 재배치할 때도 **한 블록(4주기) 안에서는 같은 요일**을 지킨다.

        병동 관행: 1~4주기 동안 주휴 요일이 같고, 4주기→1주기로 넘어갈 때만 바뀐다.
        allow_juhu_relax 만 켜면 주당 ≤1 만 걸려서 주마다 요일이 흩어질 수 있었다.
        juhu_block_lock=False('주휴 이동 제한 풀기')면 걸지 않는다.
        달이 블록 중간에서 시작하면 그 블록은 지난달 요일 그대로 (_juhu_anchor, 결정 1-37), 이번 달 잠긴 주휴가 있으면
        그 요일 (_juhu_block_dows).
        """
        self._juhu_anchor_dev = []
        if not (self.allow_juhu_relax and self.juhu_block_lock):
            return
        if "주" not in self.ALL_SHIFTS:
            return
        def is_var(t):
            return isinstance(t, pulp.LpVariable)
        for nurse in self.nurses:
            nid = nurse["id"]   # 나이트킵의 날은 _juhu_block_items 가 날짜마다 뺀다 (결정 1-33)
            blocks = self._juhu_block_items(nurse, x, is_var)
            anchors = self._juhu_block_dows(nurse, x, is_var)
            for blk, items in blocks.items():
                dows = sorted({wd for _, wd, _ in items})
                # 그 요일에 옮길 칸이 없으면(잠근 근무·재적 밖) 어느 요일이든 같은 감점이라 잇지 않는다
                anchored = anchors.get(blk) in dows
                if len(dows) <= 1:
                    continue
                y = {wd: pulp.LpVariable(f"juhudow_{nid}_{blk}_{wd}", cat="Binary")
                     for wd in dows}
                prob += (pulp.lpSum(y.values()) <= 1, f"juhu_blk_one_{nid}_{blk}")
                for d, wd, t in items:
                    prob += (t <= y[wd], f"juhu_blk_{nid}_{blk}_{d}")
                if anchored:   # 지난달·잠긴 주휴의 요일이 아니면 감점 (완화 1단계)
                    self._juhu_anchor_dev += [y[wd] for wd in dows if wd != anchors[blk]]
    def solve(self) -> Dict:
        if not self.nurses:
            return {"success": False, "message": "간호사가 등록되지 않았습니다.", "schedule": {}}

        nurse_ids = [n["id"] for n in self.nurses]
        self._pre_soft = False  # strict 모드 — 사전입력은 변수 도메인으로 고정
        self._build_pin_index()  # 사실-클램프: 확정 셀 인덱스 (완화 요청 시 빈 dict)
        prob = pulp.LpProblem("nurse_schedule", pulp.LpMaximize)

        # 변수 생성: x[nurse_id][day_idx][shift] ∈ {0,1} 또는 상수 0
        # 성능 최적화: 항상 0인 변수는 LpVariable 대신 정수 0 사용
        x: Dict[str, Dict[int, Dict[str, object]]] = {}
        _free_vars: list = []  # has_solution 스캔용 (Finding 5)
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
                pre_flex = self._pre_domain(nurse, pre)   # 넣은 코드 + 자격 있는 차지 승격
                # 사실-클램프: 날 전체가 확정이면 문자 그대로 (차지 승격 여지도 불필요 —
                # 인원/차지 제약이 스킵되므로 플렉스를 남기면 임의 승격이 생긴다)
                if pre and self._pin and self._day_all_pinned(d, dt):
                    pre_flex = {pre}
                # 전입/전출일 범위 밖: 모든 shift 0으로 고정
                if not self._nurse_active_on(nurse, dt):
                    for s in self.ALL_SHIFTS:
                        x[nid][d][s] = 0
                    continue
                for s in self.ALL_SHIFTS:
                    # OF는 공휴일에 배정 불가 (하드 제약) — 일반 간호사만. 야간전담은 법 대신 OF
                    if s == "OF" and self._holiday_of_banned(nurse, is_holiday, dt):
                        x[nid][d][s] = 0
                        continue
                    # 임산부 모성보호 게이팅 (P1 구간 외/야간 제외/생 면제 → 0 고정)
                    if self._preg_forbids(nurse, dt, s, pre):
                        x[nid][d][s] = 0
                        continue
                    # 다음 달 나이트킵: 생성 달 뒤 며칠에도 야간 외 근무 금지 (사전입력은 사실)
                    if self._keeper_forbids(nurse, dt, s, pre):
                        x[nid][d][s] = 0
                        continue
                    if pre:
                        if s in pre_flex:
                            v = pulp.LpVariable(f"x_{nid}_{d}_{s}", cat="Binary")
                            x[nid][d][s] = v
                            _free_vars.append(v)
                        else:
                            x[nid][d][s] = 0
                    elif s == "법" and is_night:
                        x[nid][d][s] = 0
                    elif s == "법" and not is_holiday:
                        x[nid][d][s] = 0
                    elif s == "법" and is_holiday:
                        v = pulp.LpVariable(f"x_{nid}_{d}_{s}", cat="Binary")
                        x[nid][d][s] = v
                        _free_vars.append(v)
                    elif s in ("생", "V") and is_holiday and not is_night:
                        x[nid][d][s] = 0
                    elif s not in self.SOLVER_SHIFTS:
                        x[nid][d][s] = 0
                    elif s == "생" and is_male:
                        x[nid][d][s] = 0
                    else:
                        v = pulp.LpVariable(f"x_{nid}_{d}_{s}", cat="Binary")
                        x[nid][d][s] = v
                        _free_vars.append(v)
        self._apply_flex_wishes(x)                     # 원티드 D/E·N제외 — 허용 근무만

        # ── Hard Constraints ─────────────────────────────────────────────────

        self._c_one_shift_per_day(prob, x)
        self._c_shift_eligibility(prob, x)
        self._c_daily_requirements(prob, x)
        self._c_charge_requirements(prob, x)
        self._c_charge_seniority(prob, x)              # 선임이 charge 맡기
        self._c_forbidden_transitions(prob, x)         # E→D, N→E, N→D 항상 금지
        if self.rules.noNOD:
            self._c_nod_pattern(prob, x)               # N→OF→D 금지
        if self.rules.weeklyOff:
            self._c_weekly_off(prob, x)
        self._c_pregnancy_p1_weekly(prob, x)           # 임산부 P1 주1회 (모성보호)
        if self.rules.maxConsecutiveWork:
            self._c_max_consecutive_work(prob, x, self.rules.maxConsecutiveWorkDays)
        if self.rules.maxConsecutiveNight:
            self._c_max_consecutive_night(prob, x, self.rules.maxConsecutiveNightDays)
        if getattr(self.rules, 'maxOneOff', False):
            self._c_max_oneoff(prob, x, max(0, int(self.rules.maxOneOffCount)))
        if getattr(self.rules, 'restAfterNight', False):
            self._c_rest_after_night(prob, x)           # 연속야간 후 휴무 보장
        self._c_max_v_per_month(prob, x)               # V 월 최대 횟수
        self._c_shift_pref_caps(prob, x)               # 간호사별 시간대 상한 (결정 1-70)
        if self.rules.maxNightPerMonth:
            self._c_max_night_per_month(prob, x)       # 월 최대 야간 횟수
        if self.rules.maxNightTwoMonth:
            self._c_max_night_two_month(prob, x)       # 홀짝월 합산 야간
        self._c_menstrual_leave(prob, x)
        self._c_night_shift_nurses(prob, x)            # 야간전담 전용 규칙

        # ── Objective (Soft Constraints) ─────────────────────────────────────

        obj = self._build_objective(prob, x)
        prob += obj

        # ── Solve ─────────────────────────────────────────────────────────────

        from . import solver_progress as _sp
        try:
            _sp.record_event("model", engine="HiGHS",
                             vars=prob.numVariables(), cons=prob.numConstraints())
        except Exception:
            pass
        seed = self._priority_pass(prob, x)        # 생휴 · 1오프 한도를 모양보다 먼저 (결정 1-108)
        prob.setObjective(obj)
        solver = self._warm_highs(x, start=seed, timeLimit=self.time_limit, mip_rel_gap=self.mip_gap)
        try:
            if not (seed and self._halted()):       # 먼저 맞추기 단계에서 멈췄으면 그 표를 낸다 — 새 풀이를 시작하지 않는다
                status = prob.solve(solver)
        except Exception:
            # kInterrupt 등 PuLP가 매핑 못하는 상태 → status를 직접 확인
            pass

        status_str = pulp.constants.LpStatus.get(prob.status, "Unknown")

        # feasible solution 존재 여부 (최적화: free 변수만 스캔)
        has_solution = any(
            v.varValue is not None and v.varValue > 0.5
            for v in _free_vars
        )
        if (status_str in ("Optimal", "Feasible") or has_solution) and self._highs_no_solution(prob):
            status_str, has_solution = "Not Solved", False

        if status_str in ("Optimal", "Feasible") or (has_solution and status_str != "Infeasible"):
            schedule, extended = self._extract_solution(x, lambda v: pulp.value(v))
            nurse_scores, nurse_score_details = self._compute_nurse_scores(schedule)
            label = self._status_label(prob, status_str)
            return self._attach_pin_notes({
                "success": True,
                "schedule": schedule,
                "extended_schedule": extended,
                "nurse_scores": nurse_scores,
                "nurse_score_details": nurse_score_details,
                "message": f"근무표가 생성되었습니다. (상태: {label})",
                "estimated_seconds": self.estimate_seconds(),
                **self._highs_info(prob),
            })
        elif status_str == "Infeasible":
            # ── 사전입력 완화 재시도 ── (중지·레이스 패자 뒤엔 새 풀이를 시작하지 않는다)
            if self.allow_pre_relax and self._has_pre() and not self._halted():
                relax_result = self._solve_with_relaxed_pre()
                if relax_result:
                    return relax_result
            # ── 완전 확정 표: 검증 거부 대신 그대로 확정 (+규칙 차이 안내) ──
            if self._fully_pinned():
                return self._confirm_pinned_result()
            if self._halted():       # 완화 중 멈춤·레이스 패자 — 진단(풀이 열몇 번)을 돌리지 않는다
                return self._stopped_result()
            if getattr(self, "_relax_timed_out", False):
                return self._relax_timeout_result()
            # 즉시 판정된 Infeasible → 진단 실행 (각 단계 10초 이내)
            diagnosis = self._diagnose_infeasibility()
            if self._halted():       # 진단 도중 멈춤 — 단계를 건너뛴 진단은 원인이 아니다
                return self._stopped_result()
            return {
                "success": False,
                "schedule": {},
                "extended_schedule": {},
                "message": diagnosis,
                # 진단이 짚은 셀 좌표 — 프론트 '충돌 위치로 이동' 칩 재사용
                "anchored": getattr(self, "_diagnosis_anchors", []),
            }
        else:
            # Not Solved = 타임아웃 또는 해 없이 중단.
            # 사용자 '중지' 또는 레이스 패자 취소(cancel_all) 후에는 완화 재시도를
            # 시작하지 않는다 — 취소를 무시하고 최대 time_limit짜리 새 솔브를
            # (등록 불가 상태로) 도는 셈이 된다.
            from . import solver_progress
            if (self.allow_pre_relax and self._has_pre()
                    and not solver_progress.is_cancelled()
                    and not solver_progress.was_cancel_all()):
                relax_result = self._solve_with_relaxed_pre()
                if relax_result:
                    return relax_result
            if self._fully_pinned():
                return self._confirm_pinned_result()
            if solver_progress.is_cancelled():
                return self._stopped_result()
            if getattr(self, "_relax_timed_out", False):
                return self._relax_timeout_result()
            return {
                "success": False,
                "schedule": {},
                "extended_schedule": {},
                "message": (
                    f"제한 시간({self.time_limit//60}분) 내에 근무표를 완성하지 못했습니다.\n"
                    "힌트:\n"
                    "  · 간호사를 추가하거나 요일별 필요 인원을 줄여보세요.\n"
                    "  · 연속 근무/야간 일수 제한을 완화해보세요.\n"
                    "  · 사전 고정된 V/생 요청이 특정 날짜에 몰려 있지 않은지 확인하세요."
                ),
            }

    # ── 사전입력 완화 재시도 ──────────────────────────────────────────────────

    def _solve_with_relaxed_pre(self) -> Optional[Dict]:
        """
        사전입력을 소프트 제약(큰 보너스)으로 전환하여 재시도.
        성공 시 relaxed_cells 포함 결과 반환, 실패 시 None.
        """
        prob = pulp.LpProblem("nurse_schedule_relaxed", pulp.LpMaximize)
        from . import solver_progress as _sp
        _sp.record_event("relax_start", engine="HiGHS")
        # 제약 함수(시니어리티 게이팅 등)에 '사전입력=소프트' 모드임을 알린다 —
        # 완화 모드에서 원본 prev로 게이팅하면 하드 제약이 통째로 사라진다.
        self._pre_soft = True
        self._pin = self._relax_pin()  # 풀 수 있는 칸·잠근 칸에는 제약이 온전히 걸린다 — 지난달 표의 칸만 사실로 남긴다
        pre_bonus_terms = []
        # 최소 침습 차등 보너스(높을수록 보호 → 늦게 완화). 휴무는 간호사 개인의 시간이라
        # 강하게 보호: 근무 < OFF < 연차류. 주휴(주)는 기본 하드 고정(allow_juhu_relax 시에만).
        PRE_BONUS_LEAVE = getattr(self.rules, 'preBonusLeave', 5000)   # 연차/생리/특/공/법/병/경가/조가/산전
        PRE_BONUS_OFF   = getattr(self.rules, 'preBonusOff', 3000)     # OFF 휴식 (보호)
        PRE_BONUS_WORK  = getattr(self.rules, 'preBonusWork', 500)     # 근무 (먼저 완화)
        PRE_BONUS_REST  = getattr(self.rules, 'preBonusRest', 300)     # 주휴 — allow_juhu_relax 시
        # 날이 정해진 휴가(경가·조가·공·특·병·산전)는 오프특근보다 먼저 지킨다 (결정 1-35)
        PRE_BONUS_FIXED = self._relax_fixed_leave_bonus(PRE_BONUS_LEAVE, PRE_BONUS_OFF, PRE_BONUS_WORK)

        def _pre_bonus_for(code: str, nid: str = "") -> int:
            if code in _FIXED_DATE_LEAVE:
                return PRE_BONUS_FIXED
            cls = timeoff_class(code)
            if cls == "juhu":
                return PRE_BONUS_REST      # 주휴는 개인 요청이 아니라 법정 요일 — 보정 없음
            base = PRE_BONUS_LEAVE if cls == "leave" else PRE_BONUS_OFF if cls == "off" else PRE_BONUS_WORK
            # 완화 이력 보정: 지난달들에 원티드가 뒤집힌 사람은 이번 달 더 강하게 지킨다
            return int(round(base * float(self.relax_boosts.get(nid, 1.0))))

        x: Dict[str, Dict[int, Dict[str, object]]] = {}
        _free_vars_r: list = []
        keep_by_nurse: Dict[str, list] = {}   # 간호사 → 풀 수 있는 원티드 칸마다 '지키면 1'인 변수들 (주휴 빼고)
        first_of_month = date(self.year, self.month, 1)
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
                # 전입/전출일 범위 밖: 모든 shift 0으로 고정
                if not self._nurse_active_on(nurse, dt):
                    for s in self.ALL_SHIFTS:
                        x[nid][d][s] = 0
                    continue
                # 잠긴 셀 + 전월(역사) 기록: 완화 모드에서도 하드 고정 —
                # 전월 기록을 변수로 두면 완화가 이미 일어난 과거를 '변조'한다
                is_locked = bool(self.locked_cells.get(nid, {}).get(dt_str)) \
                    or dt < first_of_month
                if is_locked and pre:
                    keep = self._locked_domain(nurse, dt, pre)   # 잠긴 D·E·N 은 차지로 올릴 수 있다
                    if self._day_all_pinned(d, dt):
                        keep = {pre}                             # 지난달 표로 꽉 찬 날은 문자 그대로 (인원·차지 제약도 건너뛴다 — 엄격과 같다)
                    for s in self.ALL_SHIFTS:
                        if s in keep and len(keep) > 1:
                            v = pulp.LpVariable(f"r_{nid}_{d}_{s}", cat="Binary")
                            x[nid][d][s] = v
                            _free_vars_r.append(v)
                        else:
                            x[nid][d][s] = 1 if s == pre else 0
                    continue
                for s in self.ALL_SHIFTS:
                    # OF는 공휴일에 배정 불가 (하드 제약, 완화 모드 포함) — 일반 간호사만. 야간전담은 법 대신 OF
                    if s == "OF" and self._holiday_of_banned(nurse, is_holiday, dt):
                        x[nid][d][s] = 0
                        continue
                    # 임산부 모성보호 게이팅 (P1 구간 외/야간 제외/생 면제 → 0 고정)
                    if self._preg_forbids(nurse, dt, s, pre):
                        x[nid][d][s] = 0
                        continue
                    # 다음 달 나이트킵: 생성 달 뒤 며칠에도 야간 외 근무 금지 (원티드도 — 잠긴 칸은 위에서 고정)
                    if self._keeper_forbids(nurse, dt, s):
                        x[nid][d][s] = 0
                        continue
                    # 주휴 처리
                    if pre == "주":
                        if self.allow_juhu_relax:
                            # 주휴 무시: 주 유지 or 근무 전환 허용, 단 주→OF 금지(무의미).
                            # 일반 게이팅(법 공휴일 한정·생 성별·사전입력 전용 코드 차단)도
                            # 동일 적용 — 없으면 남성 생리휴가·비공휴일 법·특/공/병 같은
                            # 코드가 자유 배정될 수 있다.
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
                                v = pulp.LpVariable(f"r_{nid}_{d}_{s}", cat="Binary")
                                x[nid][d][s] = v
                                _free_vars_r.append(v)
                            continue
                        else:
                            x[nid][d][s] = 1 if s == "주" else 0
                            continue
                    # 법/생/V/성별/auto_assign 차단
                    if s == "법" and is_night:
                        x[nid][d][s] = 0
                    elif s == "법" and not is_holiday:
                        x[nid][d][s] = 0
                    elif s == "법" and is_holiday:
                        v = pulp.LpVariable(f"r_{nid}_{d}_{s}", cat="Binary")
                        x[nid][d][s] = v
                        _free_vars_r.append(v)
                    elif s in ("생", "V") and is_holiday and not is_night:
                        x[nid][d][s] = 0
                    elif s == "주" and self.allow_juhu_relax and self._relax_juhu_free_ok(nurse, d):
                        # 주휴 재배치 — 나이트킵의 날엔 그 주에 미리 넣은 주휴를 옮길 때만 (제1원칙 10)
                        v = pulp.LpVariable(f"r_{nid}_{d}_{s}", cat="Binary")
                        x[nid][d][s] = v
                        _free_vars_r.append(v)
                    elif s not in self.SOLVER_SHIFTS and s != "법":
                        if pre and s == pre:
                            v = pulp.LpVariable(f"r_{nid}_{d}_{s}", cat="Binary")
                            x[nid][d][s] = v
                            _free_vars_r.append(v)
                        else:
                            x[nid][d][s] = 0
                    elif s == "생" and is_male:
                        x[nid][d][s] = 0
                    else:
                        v = pulp.LpVariable(f"r_{nid}_{d}_{s}", cat="Binary")
                        x[nid][d][s] = v
                        _free_vars_r.append(v)

                # 사전입력 보너스 (소프트: 유지하면 +종류별 차등 보너스)
                if pre:
                    pre_flex = self._PRE_FLEX.get(pre, {pre})
                    bonus_amount = _pre_bonus_for(pre, nid)
                    kept = [x[nid][d].get(s) for s in pre_flex if isinstance(x[nid][d].get(s), pulp.LpVariable)]
                    pre_bonus_terms.extend(bonus_amount * v for v in kept)
                    if kept and pre != "주":
                        keep_by_nurse.setdefault(nid, []).append(kept)
        # 원티드 D/E·N제외: 허용 근무 중 하나면 근무 원티드를 지킨 것 (잠긴 칸·지난달은 하드)
        for nid, d, code, terms in self._apply_flex_wishes(x, soft=True):
            bonus_amount = _pre_bonus_for(code, nid)
            pre_bonus_terms.extend(bonus_amount * v for v in terms)
            if terms:
                keep_by_nurse.setdefault(nid, []).append(list(terms))

        # 제약 (동일)
        self._c_one_shift_per_day(prob, x)
        self._c_shift_eligibility(prob, x)
        self._c_daily_requirements(prob, x)
        self._c_charge_requirements(prob, x)
        self._c_charge_seniority(prob, x)
        self._c_forbidden_transitions(prob, x)
        if self.rules.noNOD:
            self._c_nod_pattern(prob, x)
        if self.rules.weeklyOff:
            self._c_weekly_off(prob, x)
        self._c_pregnancy_p1_weekly(prob, x)           # 임산부 P1 주1회 (모성보호)
        self._c_juhu_block_dow(prob, x)
        # 주휴 재배치: 주당 주휴 최대 1개 하드 제약 (나이트킵의 날·일반의 날 각각)
        # + 사전입력 주휴가 있던 주는 주휴를 옮길 수는 있어도 없애지 않는다 — 주휴는 오프특근 때도
        #   깎이지 않는 최소한의 휴무다 (제1원칙 3). 유지 보너스(300)만으로는 오프특근(5100)을
        #   피하려고 주휴를 지웠다. 없애면 _relax_juhu_drop_pen(기본 14900)만큼 깎는다 —
        #   오프특근 < 주휴 없애기 < 날이 정해진 휴가 (결정 1-36)
        # 나이트킵도 건다 — 빼면 미리 넣은 주휴가 근무로 바뀌거나(다음 달 며칠엔 일반 간호사인데도)
        #   한 주에 주휴가 여럿 생겼다. 근무일 수는 14일로 정해져 있어 어느 쉬는 날이 주휴인지만 정한다.
        _juhu_drop: list = []
        if self.allow_juhu_relax and "주" in self.ALL_SHIFTS:
            for nurse in self.nurses:
                nid = nurse["id"]
                for ws, we in self.weeks:
                    week_days = [d for d in range(ws, we + 1)
                                 if self.all_dates[d] >= first_of_month]
                    if not week_days:
                        continue
                    # 나이트킵의 날과 일반의 날은 따로 — 상한도 바닥도 묶음마다 (_juhu_week_segments)
                    for seg in self._juhu_week_segments(nurse, week_days):
                        juhu_terms = [x[nid][d]["주"] for d in seg]
                        seg_vars = [t for t in juhu_terms if isinstance(t, pulp.LpVariable)]
                        const_sum = sum(t for t in juhu_terms
                                        if not isinstance(t, pulp.LpVariable))
                        # 사용자 고정(잠금 주휴) 존중: 상수 합이 한도를 넘어도 모순
                        # 제약(2<=1)을 만들지 않고, 솔버 자유 변수만 잔여 한도로 제한
                        # (CP-SAT 쪽과 동일 의미로 통일).
                        if seg_vars:
                            prob += (
                                pulp.lpSum(seg_vars) <= max(0, 1 - const_sum),
                                f"weekly_juhu_{nid}_{seg[0]}"
                            )
                        # 그 칸이 엔진이 실제로 옮길 수 있는 주휴일 때만 — 재적 밖(전입 전·전출 뒤)에 남은 주는 없는 칸
                        if const_sum >= 1:
                            continue
                        if seg_vars and any(
                                self.prev.get(nid, {}).get(self.all_dates[d].strftime("%Y-%m-%d")) == "주"
                                and isinstance(x[nid][d]["주"], pulp.LpVariable)
                                for d in seg):
                            u = pulp.LpVariable(f"juhu_drop_{nid}_{seg[0]}", cat="Binary")
                            prob += (pulp.lpSum(seg_vars) + u >= 1, f"weekly_juhu_floor_{nid}_{seg[0]}")
                            _juhu_drop.append(u)
        if self.rules.maxConsecutiveWork:
            self._c_max_consecutive_work(prob, x, self.rules.maxConsecutiveWorkDays)
        if self.rules.maxConsecutiveNight:
            self._c_max_consecutive_night(prob, x, self.rules.maxConsecutiveNightDays)
        if getattr(self.rules, 'maxOneOff', False):
            self._c_max_oneoff(prob, x, max(0, int(self.rules.maxOneOffCount)))
        if getattr(self.rules, 'restAfterNight', False):
            self._c_rest_after_night(prob, x)
        self._c_max_v_per_month(prob, x)
        self._c_shift_pref_caps(prob, x)
        if self.rules.maxNightPerMonth:
            self._c_max_night_per_month(prob, x)
        if self.rules.maxNightTwoMonth:
            self._c_max_night_two_month(prob, x)
        self._c_menstrual_leave(prob, x)
        self._c_night_shift_nurses(prob, x)

        # 목적함수: 기본 배점 + 사전입력 유지 보너스
        # 최소 침습(minimally invasive): 유지 보너스가 배점(scoring)을 '사전순(lexicographic)'으로
        # 지배하도록 스케일한다. 가장 작은 보너스(보통 휴식)조차 배점 총합을 넘게 만들어, 솔버가
        # '점수를 더 따려고' 사전입력을 바꾸는 일을 원천 차단한다. → 사전입력 변경은 오직
        # 실현가능성에 꼭 필요할 때만, 그리고 그때도 휴식<근무<휴가 순으로 최소한만 일어난다.
        obj = self._build_objective(prob, x)
        if self._halted():       # 모델을 짓는 사이 중지·레이스 패자 — 새 풀이를 시작하지 않는다
            self._pre_soft = False
            self._relax_timed_out = False
            return None
        stopped = False
        if pre_bonus_terms:
            # ── 2단계 사전순 솔브 ────────────────────────────────────────────
            # 1단계: '사전입력 유지 보너스'만 최대화(gap 0) → 최소 침습 수준을
            #         정확히 확정.
            # 2단계: 그 수준을 하드 제약으로 고정하고 배점을 사용자 gap으로 최적화.
            # → dom 가중 단일 솔브의 '거대 계수 + 상대 갭에 의한 보존 희생' 문제를
            #   모두 제거. 1단계가 시간 내 증명 안 되면 가중 방식(gap 0)으로 폴백.
            bonus_expr = pulp.lpSum(pre_bonus_terms)
            # 파트장 확인 마지막 수단(제1원칙 13)도 1단계에서 원티드와 맞바꾼다 —
            # 근무 원티드(500) 하나를 지키려고 6일 연속(1500~3000)을 만들지 않게.
            # 오프특근도 같이 넣는다 — 빠지면 6일 연속 대신 오프특근을 공짜로 고른다 (원티드보다 나중).
            lr = self._last_resort_terms() + self._relax_off_teukgeun_terms(
                PRE_BONUS_LEAVE, PRE_BONUS_OFF, PRE_BONUS_WORK)
            # 주휴 없애기 — 오프특근보다 나중, 날이 정해진 휴가보다 먼저 (유지 보너스까지 더해도 그 휴가 한 칸보다 작게)
            _juhu_drop_pen = self._relax_juhu_drop_pen(
                PRE_BONUS_REST, PRE_BONUS_LEAVE, PRE_BONUS_OFF, PRE_BONUS_WORK)
            lr += [(_juhu_drop_pen, u) for u in _juhu_drop]
            # 지난달에 시작한 블록의 요일 어기기 (결정 1-37)
            _anchor_pen = self._juhu_anchor_pen(PRE_BONUS_OFF, PRE_BONUS_LEAVE)
            lr += [(_anchor_pen, y) for y in getattr(self, "_juhu_anchor_dev", [])]
            # 한 사람에게 몰리지 않게 — 같은 사람의 둘째 칸부터 한 칸마다 조금 깎는다 (결정 1-79)
            for _nid, _cells in keep_by_nurse.items():
                if len(_cells) >= 2:
                    _again = pulp.LpVariable(f"relax_again_{_nid}", lowBound=0)
                    prob += (_again >= len(_cells) - 1 - pulp.lpSum(v for c in _cells for v in c),
                             f"relax_again_{_nid}")
                    lr.append((self._RELAX_AGAIN_PEN, _again))
            if lr:
                bonus_expr = bonus_expr - pulp.lpSum(pen * sl for pen, sl in lr)
            prob.setObjective(bonus_expr)
            stage1 = self._warm_highs(x, stage="keep", timeLimit=max(30, int(self.time_limit) // 3), mip_rel_gap=0.0)
            try:
                prob.solve(stage1)
            except Exception:
                pass    # 중지(kInterrupt)는 pulp 가 못 읽는다 — 그때까지 찾은 1단계 해는 변수값에 남는다
            s1_status = pulp.constants.LpStatus.get(prob.status, "Unknown")
            if s1_status == "Infeasible":
                self._pre_soft = False
                self._relax_timed_out = False
                return None
            # 1단계 해(하드 제약을 다 지킨 표)가 다음 풀이의 시작해 — 2단계는 유지 수준을 못 박아 첫 해 찾기가 가장 어려운
            # 꼴이라, 넘기지 않으면 1단계가 표를 찾고도 완화 전체가 '시간 초과'로 실패했다 (리뷰 2026-10-20)
            seed = None if self._highs_no_solution(prob) else [
                (v, v.varValue) for v in prob.variables() if v.varValue is not None]
            if self._halted():
                # 중지·레이스 패자 — 2단계를 시작하지 않고 1단계 표(있으면)를 '중지'로 낸다 (엄격의 중지와 같다)
                solver, stopped = None, True
            elif self._highs_proved_optimal(prob):   # 시간 제한으로 끝난 1단계는 증명이 아니다 — 폴백으로
                best_keep = int(round(pulp.value(bonus_expr) or 0))
                prob += bonus_expr >= best_keep - 0.5, "keep_bonus_floor"   # 값은 정수 — 부동소수 여유만
                seed = self._priority_pass(prob, x, seed)                 # 생휴 · 1오프 한도를 모양보다 먼저 (결정 1-108)
                prob.setObjective(obj)
                if self._halted():
                    solver, stopped = None, True
                else:
                    solver = self._warm_highs(x, start=seed, timeLimit=self.time_limit, mip_rel_gap=self.mip_gap)
            else:
                # 폴백: dom 가중 단일 솔브 — 사전순 지배 스케일.
                # 배점 상한: 이진 변수는 |계수|, 정수 보조변수(night_range·v2/v3
                # 등, 값 상한 ≤ T)는 |계수|×T. 이진성은 bounds로 판정(pulp는
                # cat="Binary"를 'Integer'로 정규화해 저장).
                scoring_bound = 0
                for var, coef in obj.items():
                    is_bin = (getattr(var, "lowBound", None) == 0
                              and getattr(var, "upBound", None) == 1)
                    span = 1 if is_bin else max(1, self.T)
                    scoring_bound += abs(coef) * span
                # 보너스 '조합 차'의 최솟값은 gcd — 예: 휴가 1건(5000) vs
                # 주휴3+근무8(4900)의 차는 100.
                import math
                bonus_gcd = 0
                for b in (PRE_BONUS_LEAVE, PRE_BONUS_OFF, PRE_BONUS_WORK, PRE_BONUS_REST,
                          PRE_BONUS_FIXED, *(pen for pen, _ in lr)):
                    if b > 0:
                        bonus_gcd = math.gcd(bonus_gcd, int(b))
                dom = int(scoring_bound // max(1, bonus_gcd)) + 2
                prob.setObjective(obj + dom * bonus_expr)
                # 가중 방식에선 gap=0 필수 — 상대 갭만큼 보존이 희생될 수 있음
                self._score_keep = (dom, bonus_expr)       # 끝난 표의 지키기 값을 읽어 배점만 떼어 낸다 (_score_fields)
                solver = self._warm_highs(x, start=seed, unit=dom * max(1, bonus_gcd), timeLimit=self.time_limit, mip_rel_gap=0.0)
        else:
            prob.setObjective(obj)
            solver = self._warm_highs(x, timeLimit=self.time_limit, mip_rel_gap=self.mip_gap)
        try:
            if solver is not None:
                prob.solve(solver)
        except Exception:
            pass
        finally:
            # 플래그 누수 방지 — 이후 진단(_diagnose_infeasibility)이 soft 게이팅
            # 으로 빌드되면 strict 모델과 다른 모델을 진단하게 된다
            self._pre_soft = False

        status_str = pulp.constants.LpStatus.get(prob.status, "Unknown")
        has_solution = any(
            v.varValue is not None and v.varValue > 0.5
            for v in _free_vars_r
        )
        # 1단계와 같은 prob — 2단계가 첫 해 전에 멈추면 1단계의 'Optimal' 이 남는다. 마지막 풀이에 해가 있을 때만 결과로 쓴다
        if (status_str in ("Optimal", "Feasible") or has_solution) and self._highs_no_solution(prob):
            status_str, has_solution = "Not Solved", False


        if status_str in ("Optimal", "Feasible") or (has_solution and status_str != "Infeasible"):
            schedule, extended = self._extract_solution(x, lambda v: pulp.value(v))
            nurse_scores, nurse_score_details = self._compute_nurse_scores(schedule)

            # 사전입력과 다르게 배정된 셀 찾기 (PRE_FLEX 내 변환은 승격으로 분리 집계)
            relaxed_cells, timeoff_changed, charge_promotions = self._relaxed_cells_of(schedule)

            label = "중지" if stopped else self._status_label(prob, status_str)
            relax_count = sum(len(v) for v in relaxed_cells.values())
            work_changed = relax_count - timeoff_changed
            # 투명성: 무엇을 얼마나 바꿨는지 + 휴무(OFF·연차류) 변경은 별도 경고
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
                "message": f"근무표가 생성되었습니다. (상태: {label})\n{relax_msg}",
                "estimated_seconds": self.estimate_seconds(),
                **self._score_fields(self._highs_info(prob)),
            })
        # 완화해도 해를 못 찾음 — 시간이 모자랐는지(진단 대신 시간 안내) 정말 안 되는지
        self._relax_timed_out = (status_str != "Infeasible" and not _sp.is_cancelled()
                                 and not _sp.was_cancel_all())
        return None

    # ── 결과 추출 ────────────────────────────────────────────────────────────

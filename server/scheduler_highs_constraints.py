"""
HiGHS 엔진 하드 제약 + 목적함수 믹스인 (scheduler.py NurseScheduler에서 분리).
모든 메서드는 self.*(인스턴스 속성)를 사용하며 NurseScheduler에 믹스인된다.
"""
from __future__ import annotations

from datetime import date

import pulp

from .scheduler_base import (WEEKDAY_KEYS, _OFF_TEUKGEUN_PENALTY, _SAENG_MISS_PENALTY, _ONEOFF_OVER_PENALTY, _RARE_TRANSITION_PENALTY, _TAIL_KEEPER_SHORT_PENALTY,
                             _TRAINEE_PAIR_BONUS, _GROUP_LIMIT_PENALTY,
                             _TEAM_JUNIOR_PENALTY, _TEAM_SPREAD_PENALTY, _TEAM_SPREAD_FREE)


class _HighsConstraintsMixin:
    # ── Hard Constraint 구현 ──────────────────────────────────────────────────

    def _c_one_shift_per_day(self, prob, x):
        """하루에 정확히 1개의 근무/휴무 (전입/전출 범위 밖은 제외)"""
        for nurse in self.nurses:
            nid = nurse["id"]
            for d in range(self.T):
                if not self._nurse_active_idx(nurse, d):
                    continue  # 재적 중 아님 → 제약 없음 (모든 변수 이미 0)
                prob += pulp.lpSum(x[nid][d][s] for s in self.ALL_SHIFTS) == 1, f"one_{nid}_{d}"

    # (주휴 재배치 ≤1 제약은 scheduler.py 완화 경로에 단일 구현 — 과거의
    #  _add_weekly_juhu는 호출처가 없는 사장 코드라 제거됨)

    def _c_shift_eligibility(self, prob, x):
        """간호사별 가능한 근무만 배정.
        자격 체크는 day/evening/night period 근무에만 적용.
        day1(상근)·middle(중간번)은 누구나 배정 가능 — UI에 체크박스 없음.
        """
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
                    continue  # 확정 셀 — 자격을 소급 검증하지 않음 (사실 존중)
                for s in impossible:
                    v = x[nid][d][s]
                    if isinstance(v, pulp.LpVariable):
                        prob += v == 0, f"elig_{nid}_{d}_{s}"

    def _c_daily_requirements(self, prob, x):
        """
        일별 시프트 인원 충족.
        요구사항은 D/E/N 시간대 총 인원 (charge 포함) + 추가 자동배정 근무.
          D=3 → DC+D 합계 == 3
          E=3 → EC+E 합계 == 3
          N=3 → NC+N 합계 == 3
          중=1 → 중 합계 == 1 (auto_assign이고 별도 코드인 경우)
        """
        req_dict = self.req.model_dump()
        # 기본 D/E/N 그룹
        period_map = {
            "D": self.DAY_SHIFTS,      # DC, D
            "E": self.EVENING_SHIFTS,   # EC, E
            "N": self.NIGHT_SHIFTS,     # NC, N
        }
        # auto_assign이고 D/E/N 그룹에 속하지 않는 근무 코드 → 개별 제약
        grouped_codes = set()
        for shifts in period_map.values():
            grouped_codes.update(shifts)
        for s in self._shifts:
            code = s["code"]
            if s.get("auto_assign", True) and code in self.SOLVER_SHIFTS and code not in grouped_codes:
                period_map[code] = [code]  # 예: 중 → [중]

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
            # 사실-클램프: 날 전체가 확정이면 그 날은 사실 — 인원 검증 스킵.
            # 일부만 확정이면 확정분만큼 요구를 상향 (확정 셀 수용 + 자유 셀이 잔여 충족)
            if self._day_all_pinned(d, dt):
                continue
            for period, shifts in period_map.items():
                if period not in day_req:
                    continue
                required = max(0, int(day_req.get(period) or 0))
                required = max(required, self._pin_day_period_count(d, shifts))
                # 명시적 0도 == 제약으로 강제 — '정확히 일치(초과 불가)' 사양.
                # 생략하면 0명 요구 시간대가 잉여 인력의 투입처로 쓰일 수 있다.
                prob += (
                    pulp.lpSum(x[n["id"]][d][s] for n in self.nurses for s in shifts) == required,
                    f"req_{d}_{period}"
                )

    def _c_charge_requirements(self, prob, x):
        """
        Charge 근무 정확히 1명 배정.
        D/E/N 인원이 필요한 날이면 해당 period의 charge shift도 정확히 1명 자동 배정.
        """
        req_dict = self.req.model_dump()
        # period → 요구사항 키 매핑 (day/day1 모두 "D" 요구사항에 포함)
        period_to_req = {"day": "D", "evening": "E", "night": "N"}
        charge_shifts = [s for s in self._shifts if s["is_charge"]]
        first_of_month = date(self.year, self.month, 1)
        for d, dt in enumerate(self.all_dates):
            # 이전달 overflow는 charge 제약 skip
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
                    prob += (
                        pulp.lpSum(x[n["id"]][d][s["code"]] for n in self.nurses) == 1,
                        f"charge_{d}_{s['code']}"
                    )

    def _c_charge_seniority(self, prob, x):
        """
        Charge 간호사는 해당 시간대 근무자 중 가장 선임이어야 함.
        seniority 숫자가 낮을수록 선임.
        후임(seniority 높음) i 가 Charge 일 때, 선임(seniority 낮음) j 가
        같은 시간대 일반 근무 배정되는 경우를 금지:
          x[i][d][charge] + x[j][d][regular] <= 1
        """
        # period → 같은 시간대로 보는 period 집합
        # day charge는 day/day1 일반 근무자에 대해 제약
        period_peers = {
            "day":     ("day",),
            "evening": ("evening",),
            "night":   ("night",),
        }
        # charge shift → 같은 시간대 일반 근무 코드 목록
        charge_regular_map = {}
        for s in self._shifts:
            if not s["is_charge"]:
                continue
            peers = period_peers.get(s["period"], (s["period"],))
            regulars = [r["code"] for r in self._shifts
                        if r["period"] in peers and not r["is_charge"]]
            charge_regular_map[s["code"]] = regulars

        # 성능 최적화: eligible pairs를 미리 계산 (O(N²) → 1회)
        eligible_pairs = []
        for i_nurse in self.nurses:
            for j_nurse in self.nurses:
                if i_nurse["id"] == j_nurse["id"]:
                    continue
                if i_nurse.get("seniority", 0) <= j_nurse.get("seniority", 0):
                    continue
                nid_i = i_nurse["id"]
                nid_j = j_nurse["id"]
                j_capable = set(j_nurse.get("capable_shifts", []))
                for charge_s, regulars in charge_regular_map.items():
                    if charge_s not in j_capable:
                        continue
                    eligible_pairs.append((nid_i, nid_j, charge_s, regulars))

        nurse_by_id = {n["id"]: n for n in self.nurses}
        first_of_month = date(self.year, self.month, 1)
        for d, dt in enumerate(self.all_dates):
            if dt < first_of_month:
                continue   # 지난달 칸은 기록 — 끝에 붙은 다음 달 며칠은 건다 (예전엔 생성 달만, 2026-10-18)
            dt_str = dt.strftime("%Y-%m-%d")
            is_holiday = dt_str in self.holidays
            for nid_i, nid_j, charge_s, regulars in eligible_pairs:
                # 사실-클램프: 후임이 그 차지를 직접 넣었고 선임 칸도 넣은 것이면 사용자 배치 그대로. 둘 다 D 처럼
                # 차지 표시 없이 넣었으면 누가 차지로 올라갈지는 시니어리티대로 (2026-10-19 — 건너뛰어 후임이 차지였다)
                if self._pin.get((nid_i, d)) == charge_s and self._pin.get((nid_j, d)):
                    continue
                # 선임 j의 '유효' 사전입력으로 게이팅 (공용 헬퍼 — 변수 생성과
                # 동일하게 공휴일 OF·임산부 드롭 + 완화 모드 잠금 처리)
                j_fixed = self._seniority_jfixed(nurse_by_id[nid_j], dt, dt_str, is_holiday)
                if j_fixed and j_fixed != charge_s:
                    continue
                v_charge = x[nid_i][d][charge_s]
                vc_const = not isinstance(v_charge, pulp.LpVariable)
                if vc_const and v_charge != 1:
                    continue
                for regular_s in regulars:
                    v_reg = x[nid_j][d][regular_s]
                    vr_const = not isinstance(v_reg, pulp.LpVariable)
                    if vr_const and v_reg != 1:
                        continue
                    if vc_const and vr_const:
                        continue  # 둘 다 사용자 고정 — 사용자 입력 존중
                    prob += (
                        v_charge + v_reg <= 1,
                        f"seniority_{nid_i}_{nid_j}_{d}_{charge_s}_{regular_s}"
                    )

    def _c_forbidden_transitions(self, prob, x):
        """
        물리적으로 불가능한 근무 전환 (_transition_rules 9종)
        하드 7종: a + b <= 1  (두 변수 동시에 1이 될 수 없음)
        마지막 수단 2종(E→D1·중→D, 제1원칙 13): Σ앞 + Σ뒤 - t <= 1, t 는 큰 감점 슬랙
        """
        rules = self._transition_rules()
        self._rare_tr_slack = []      # [(감점, 슬랙)] — 목적함수·완화 1단계에서 깎는다
        first_of_month = date(self.year, self.month, 1)
        x = self._training_view(x)    # 독립한 신규의 트레이닝 날 = 그날 한 근무 (/E 다음 날 D 금지)
        pin = self._pin_view()        # 사실-클램프 + 트레이닝 날 (자기 사전입력·프리셉터 확정 칸)
        for nurse in self.nurses:
            nid = nurse["id"]
            from_ = self._rules_from(nurse, first_of_month)
            for d in range(self.T - 1):
                # 전월(역사) 내부에 완전히 갇힌 쌍은 제외 — 과거 기록에 현재
                # 규칙을 소급하면 불필요 infeasible. 경계를 넘는 쌍만 검사.
                # (트레이닝 날끼리도 같다 — 프리셉터 근무라 프리셉터 쪽에서 검사한다)
                if self.all_dates[d + 1] < from_:
                    continue
                # 사실-클램프: 두 셀 모두 확정 = 사용자 사실 — 검증하지 않음
                if pin.get((nid, d)) and pin.get((nid, d + 1)):
                    continue
                for ri, (label, first_group, second_group, soft) in enumerate(rules):
                    if soft:
                        # 상수 0은 빼고, 상수 1(잠금 고정)은 식에 남긴다
                        a = [x[nid][d][s] for s in first_group
                             if isinstance(x[nid][d][s], pulp.LpVariable) or x[nid][d][s] == 1]
                        b = [x[nid][d + 1][s] for s in second_group
                             if isinstance(x[nid][d + 1][s], pulp.LpVariable) or x[nid][d + 1][s] == 1]
                        if not a or not b:
                            continue
                        if not any(isinstance(v, pulp.LpVariable) for v in a + b):
                            continue  # 둘 다 사용자 고정 — 사용자 입력 존중
                        t = pulp.LpVariable(f"rare_tr_{nid}_{d}_{ri}", cat="Binary")
                        prob += (
                            pulp.lpSum(a) + pulp.lpSum(b) - t <= 1,
                            f"rare_tr_{nid}_{d}_{ri}"
                        )
                        self._rare_tr_slack.append((_RARE_TRANSITION_PENALTY, t))
                        continue
                    for s1 in first_group:
                        v1 = x[nid][d][s1]
                        v1_const = not isinstance(v1, pulp.LpVariable)
                        # 상수 0은 무관하지만 상수 1(잠금/주휴 고정)은 식에 반영해야
                        # 한다 — 건너뛰면 잠긴 셀 옆 자유 변수에 금지 전환이 안 걸린다.
                        if v1_const and v1 != 1:
                            continue
                        for s2 in second_group:
                            v2 = x[nid][d + 1][s2]
                            v2_const = not isinstance(v2, pulp.LpVariable)
                            if v2_const and v2 != 1:
                                continue
                            if v1_const and v2_const:
                                continue  # 둘 다 사용자 고정 — 사용자 입력 존중
                            prob += (
                                v1 + v2 <= 1,
                                f"forbid_{nid}_{d}_{s1}_{s2}"
                            )

    def _c_nod_pattern(self, prob, x):
        """N→휴무→D 금지: N/NC 다음날 쉬는 날(OF·주 + V·생·법 같은 휴가 — OFF_SHIFTS), 그 다음날 D/DC 금지"""
        first_of_month = date(self.year, self.month, 1)
        x = self._training_view(x)    # 독립한 신규의 트레이닝 날 = 그날 한 근무
        pin = self._pin_view()        # 사실-클램프 + 트레이닝 날 (자기 사전입력·프리셉터 확정 칸)
        for nurse in self.nurses:
            nid = nurse["id"]
            from_ = self._rules_from(nurse, first_of_month)
            for d in range(self.T - 2):
                # 전월(역사)·트레이닝 날 내부 완결 윈도우 제외 (경계 걸침만 검사)
                if self.all_dates[d + 2] < from_:
                    continue
                # 사실-클램프: 세 셀 모두 확정 = 사용자 사실
                if (pin.get((nid, d)) and pin.get((nid, d + 1))
                        and pin.get((nid, d + 2))):
                    continue
                # 하루 한 근무라 세 합은 각각 0/1 — 합이 3 이 되는 것(N·쉼·D 가 다 서는 것)만 막는다.
                # 코드 조합마다 식을 두면 쉬는 코드가 휴가까지 12개라 식이 48배였다 (2026-10-18).
                terms = ([x[nid][d][s] for s in self.NIGHT_SHIFTS]
                         + [x[nid][d + 1][s] for s in self.OFF_SHIFTS]
                         + [x[nid][d + 2][s] for s in self.DAY_SHIFTS])
                if all(isinstance(v, (int, float)) for v in terms):
                    continue  # 전부 고정 — 사용자 입력 존중 (트레이닝 날은 프리셉터 식이라 변수 쪽)
                prob += pulp.lpSum(terms) <= 2, f"nod_{nid}_{d}"

    def _c_weekly_off(self, prob, x):
        """
        각 완전한 주에 OF 1개.
        주휴(주)는 사전입력 전용이므로 솔버 제약 없음.
        나이트킵의 날은 OF 무제한 — 날짜가 속한 달로 본다 (_of_week_days, 결정 1-33):
        달이 바뀌는 주는 일반의 날에만 OF ≤ 1 (일반의 날이 완전한 주면 == 1).
        이전달 overflow 날짜는 제외 (다른 달 야간전담 상태의 사전입력이 있을 수 있음).
        """
        of_code = "OF"
        self._off_slack = []          # 오프특근 슬랙 (목적함수에서 페널티)
        if of_code not in self.SOLVER_SHIFTS:
            return
        for nurse in self.nurses:
            nid = nurse["id"]
            for ws, we in self.weeks:
                # 이전달 overflow·전입/전출 범위 밖·나이트킵의 날 제외
                week_days = self._of_week_days(nurse, ws, we)
                if not week_days:
                    continue
                # 사실-클램프: 주 전체 확정이면 스킵, 일부 확정이면 확정 OF만큼 상향
                # (확정 OF 2회 → 자유 셀 추가 금지 + 기존 2회 수용)
                if all(self._pin.get((nid, d)) for d in week_days):
                    continue
                bound = self._of_week_bound(nurse, ws, we, week_days)
                of_sum = pulp.lpSum(x[nid][d][of_code] for d in week_days)
                if len(week_days) < 7:
                    prob += (of_sum <= bound, f"weekly_of_{nid}_{ws}")
                    continue                      # 부분 주는 상한만
                # 오프특근(제1원칙 3): 결원으로 휴무가 몰리면 남은 사람이 OF를
                # 반납하고 근무를 메꾼다 — 어쩔 수 없을 때만이다. 하드 ==1로 박으면
                # 그런 달이 통째로 실패하므로 슬랙 s + 압도적 페널티로 건다.
                sl = pulp.LpVariable(f"of_slack_{nid}_{ws}", cat="Binary")
                prob += (of_sum + sl == bound, f"weekly_of_{nid}_{ws}")
                self._off_slack.append(sl)

    def _c_pregnancy_p1_weekly(self, prob, x):
        """임산부(모성보호): P1 구간에 완전히 포함된 주마다 P1 정확히 1회 (부분 주 ≤1).
        weeklyOff와 동일 패턴. 야간 제외·생 면제는 변수 게이팅(_preg_forbids)으로 처리된다."""
        if "P1" not in self.ALL_SHIFTS:
            return
        first_of_month = date(self.year, self.month, 1)
        for nurse in self.nurses:
            if not nurse.get("is_pregnant"):
                continue
            nid = nurse["id"]
            for ws, we in self.weeks:
                # 전월(역사) 날짜 제외 — weekly OF와 동일 패턴. 누락 시 확장된
                # 전월 주의 빈 칸에 P1이 '날조' 배치된다.
                win_days = [d for d in range(ws, we + 1)
                            if self.all_dates[d] >= first_of_month
                            and self._nurse_active_idx(nurse, d)
                            and self._preg_window_on(nid, self.all_dates[d])]
                if not win_days:
                    continue
                # 상수도 합에 넣는다 (주 OF 식처럼) — 완화의 잠긴 P1(상수 1)을 빼면 같은 주에 P1 을 하나 더 강제했다
                p1_terms = [x[nid][d]["P1"] for d in win_days]
                if not any(isinstance(t, pulp.LpVariable) for t in p1_terms):
                    continue
                # 사실-클램프: 구간 전체 확정이면 스킵, 일부 확정이면 확정 P1만큼 상향
                if all(self._pin.get((nid, d)) for d in win_days):
                    continue
                bound = max(1, self._pin_nurse_count(nid, win_days, ("P1",)))
                full_week = (we - ws + 1) == len(win_days)
                if full_week and len(win_days) >= 7:
                    prob += pulp.lpSum(p1_terms) == bound, f"preg_p1_{nid}_{ws}"
                else:
                    prob += pulp.lpSum(p1_terms) <= bound, f"preg_p1_{nid}_{ws}"

    def _c_max_consecutive_work(self, prob, x, max_days: int):
        """최대 연속 근무일 제한 (전월 내부 완결 윈도우는 제외 — 역사 소급 금지).

        longRunLastResort(제1원칙 13)가 켜져 있으면 한도+1일까지는 슬랙 + 큰 감점
        (주말·공휴일이 끼면 덜 깎는다), 한도+2일 윈도우에서 한도+1을 하드 상한으로 건다."""
        first_of_month = date(self.year, self.month, 1)
        soft = self._soft_long_run()
        cap = max_days + 1 if soft else max_days
        self._long_run_slack = []     # [(감점, 슬랙)] — 목적함수·완화 1단계에서 깎는다
        x = self._training_view(x)    # 독립한 신규의 트레이닝 날 근무도 연속에 센다
        pin = self._pin_view()        # 사실-클램프 + 트레이닝 날 (자기 사전입력·프리셉터 확정 칸)
        for nurse in self.nurses:
            nid = nurse["id"]
            from_ = self._rules_from(nurse, first_of_month)
            for start in range(self.T - cap):
                if self.all_dates[start + cap] < from_:
                    continue
                window = range(start, start + cap + 1)
                if all(pin.get((nid, d)) for d in window):
                    continue  # 사실-클램프: 윈도우 전체 확정 = 사용자 사실
                prob += (
                    pulp.lpSum(x[nid][d][s] for d in window for s in self.WORK_SHIFTS) <= cap,
                    f"consec_work_{nid}_{start}"
                )
            if not soft:
                continue
            # 한도를 하루 넘김 = 마지막 수단 (파트장 확인 필요)
            for start in range(self.T - max_days):
                if self.all_dates[start + max_days] < from_:
                    continue
                window = range(start, start + max_days + 1)
                if all(pin.get((nid, d)) for d in window):
                    continue
                if self._window_has_pinned_rest(nid, window, pin):
                    continue  # 확정된 쉬는 날이 끼어 있으면 저절로 지켜진다
                sl = pulp.LpVariable(f"long_run_{nid}_{start}", cat="Binary")
                prob += (
                    pulp.lpSum(x[nid][d][s] for d in window for s in self.WORK_SHIFTS) - sl <= max_days,
                    f"consec_work_soft_{nid}_{start}"
                )
                self._long_run_slack.append((self._long_run_penalty(window), sl))

    def _c_max_consecutive_night(self, prob, x, max_nights: int):
        """최대 연속 야간 근무 제한 (전월 내부 완결 윈도우는 제외)"""
        first_of_month = date(self.year, self.month, 1)
        x = self._training_view(x)    # 독립한 신규의 트레이닝 날 야간도 연속에 센다
        pin = self._pin_view()        # 사실-클램프 + 트레이닝 날 (자기 사전입력·프리셉터 확정 칸)
        for nurse in self.nurses:
            nid = nurse["id"]
            from_ = self._rules_from(nurse, first_of_month)
            for start in range(self.T - max_nights):
                if self.all_dates[start + max_nights] < from_:
                    continue
                window = range(start, start + max_nights + 1)
                if all(pin.get((nid, d)) for d in window):
                    continue  # 사실-클램프: 윈도우 전체 확정 = 사용자 사실
                prob += (
                    pulp.lpSum(x[nid][d][s] for d in window for s in self.NIGHT_SHIFTS) <= max_nights,
                    f"consec_night_{nid}_{start}"
                )

    def _c_max_oneoff(self, prob, x, cap: int):
        """한 사람의 1오프(앞뒤가 근무인 하루짜리 휴무)를 cap 개까지 — 넘는 개수마다 목적함수에서 깎는다(_oneoff_over, 결정 1-98 · 1-108).
        창은 퐁당퐁당 배점과 같다(_score_windows).
        감점으로는 안 됐다 — 퐁당퐁당 감점은 합만 줄이고, 사람마다 넘는 수를 깎는 감점은 '최고와 2% 안'에 묻혔다
        (실제 12월: 감점을 넣어도 가장 많은 사람 5개 그대로, 한도 3으로 걸면 3개·합 40→31).
        세 칸을 모두 사람이 정한 창은 세지 않는다 — 엔진이 바꿀 수 없는 칸 때문에 표를 못 만들지 않게."""
        work, rest = self._resolve_group("work"), self._resolve_group("rest_leave")
        pin = self._pin_view()
        self._oneoff_over = []
        for nurse in self.nurses:
            nid = nurse["id"]
            zs = []
            for a, b, c in self._oneoff_windows(nid, pin):
                z = pulp.LpVariable(f"one_{nid}_{b}", lowBound=0, upBound=1)   # 아래쪽만 묶으면 된다 — 정수일 필요 없음
                prob += (z >= pulp.lpSum(x[nid][a][s] for s in work) + pulp.lpSum(x[nid][b][s] for s in rest)
                         + pulp.lpSum(x[nid][c][s] for s in work) - 2, f"one_{nid}_{b}_ge")
                zs.append(z)
            if len(zs) > cap:
                over = pulp.LpVariable(f"one_over_{nid}", lowBound=0, upBound=len(zs) - cap)
                prob += pulp.lpSum(zs) <= cap + over, f"one_cap_{nid}"
                self._oneoff_over.append(over)

    def _c_rest_after_night(self, prob, x):
        """연속 야간 후 연속 휴무 보장 — 설정 '야간 min_consec 회 이상이면 rest_days 일 휴무' (기본 2·2).
        제약: sum_N(d..) - sum_N(next) + sum_W(rest_d) <= min_consec
        첫 휴무일(next)의 N 은 야간이 이어지는 것이라 빼고(-sum_N(next)), 둘째 날부터는 N 도 근무다 —
        N N OF N 은 이틀을 쉰 게 아니다 (2026-10-17, 2 night 이후 2 휴무 보장).
        나이트킵(야간전담)도 같다 — 예전엔 빠지고 '5일 중 야간 3일'이 대신했는데, 그건 병동 규칙이 아니었다.
        """
        min_consec = getattr(self.rules, 'restAfterNightMinConsec', 2)
        rest_days = getattr(self.rules, 'restAfterNightDays', 2)
        first_of_month = date(self.year, self.month, 1)
        x = self._training_view(x)    # 독립한 신규 — 트레이닝 날 연속 야간 뒤 첫 독립 날도 쉰다
        for nurse in self.nurses:
            nid = nurse["id"]
            from_ = self._rules_from(nurse, first_of_month)
            for d in range(self.T - min_consec):
                # 연속 야간 min_consec일 체크 (마지막 야간 다음날이 야간 아닐 때)
                night_sum = [
                    x[nid][d + i][s]
                    for i in range(min_consec)
                    for s in self.NIGHT_SHIFTS
                    if not isinstance(x[nid][d + i][s], (int, float))
                ]
                night_sum_fixed = sum(
                    x[nid][d + i][s]
                    for i in range(min_consec)
                    for s in self.NIGHT_SHIFTS
                    if isinstance(x[nid][d + i][s], (int, float))
                )
                if not night_sum and night_sum_fixed < min_consec:
                    continue  # 모든 변수가 고정이고 야간이 아님 → 스킵

                next_d = d + min_consec  # 연속야간 바로 다음날
                if next_d >= self.T:
                    continue
                # next_d가 야간이면 아직 연속 중이므로 패스 (다음 d에서 처리)
                night_next = [
                    x[nid][next_d][s]
                    for s in self.NIGHT_SHIFTS
                    if not isinstance(x[nid][next_d][s], (int, float))
                ]

                for k in range(rest_days):
                    rest_d = next_d + k
                    if rest_d >= self.T:
                        break
                    # 전월(역사)·트레이닝 날에는 휴식 강제를 소급하지 않음
                    if self.all_dates[rest_d] < from_:
                        continue
                    # 휴무일 칸을 사람이 **근무**로 정해 두었으면(잠근 D1·사전입력 등) 그 칸은 못 바꾼다 — 그 앞에 연속 야간을
                    # 놓지 못하게 건다. 예전엔 이 칸을 건너뛰어, 잠근 D1 이틀 앞까지 N N N 을 놓았다 (2026-11-23).
                    # 야간까지 사람이 넣은 것이면 사실끼리의 어긋남이라 걸지 않는다 — 안내(_pinned_rule_notes ⑧)만.
                    fact_work = self._rest_day_fact_work(nurse, rest_d, k)
                    if fact_work:
                        if not night_sum or self._nights_all_facts(nurse, d, min_consec):
                            continue
                        work_vars = [1]
                    else:
                        # 사실-클램프: 확정된 휴식일 셀(쉬는 코드)은 사용자 선택 그대로
                        if self._pin.get((nid, rest_d)):
                            continue
                        work_vars = [
                            x[nid][rest_d][s]
                            for s in self.WORK_SHIFTS
                            if (k > 0 or s not in self.NIGHT_SHIFTS)
                            and not isinstance(x[nid][rest_d][s], (int, float))
                        ]
                        if not work_vars:
                            continue
                    # sum_N(d..d+min_consec-1) - sum_N(next_d) + sum_W(rest_d) <= min_consec
                    lhs = pulp.lpSum(night_sum) + night_sum_fixed
                    if night_next:
                        lhs -= pulp.lpSum(night_next)
                    else:
                        # night_next 고정값 빼기
                        lhs -= sum(
                            x[nid][next_d][s]
                            for s in self.NIGHT_SHIFTS
                            if isinstance(x[nid][next_d][s], (int, float))
                        )
                    lhs += pulp.lpSum(work_vars)
                    prob += (
                        lhs <= min_consec,
                        f"rest_after_night_{nid}_{d}_{k}"
                    )

    def _c_max_v_per_month(self, prob, x):
        """V(연차) 당월 최대 사용 횟수 (hard constraint) + 익월에서 V 사용 금지
        unlimited_v=True일 때는 당월 V 상한 제거 (목적함수 페널티로 대체)"""
        if "V" not in self.ALL_SHIFTS:
            return   # 근무 정의에서 V 를 지웠으면 걸 칸이 없다 — x[..]["V"] KeyError 500 (CP-SAT 과 같게, 리뷰 2026-10-21)
        month_idx = [d for d, dt in enumerate(self.all_dates)
                     if dt.month == self.month and dt.year == self.year]
        for nurse in self.nurses:
            nid = nurse["id"]
            # 당월 V 제한 (unlimited_v면 상한 제거 · 0 은 자동으로 넣지 않는다 — _v_month_cap, 결정 1-115)
            # 사실-클램프: 확정 V만큼 상한 상향 (자유 셀 추가는 여전히 한도 내) — 독립한 신규의 트레이닝 날 V 도 센다
            cap = self._v_month_cap(nurse, month_idx)
            v_vars = [x[nid][d]["V"] for d in month_idx]
            if cap is not None and v_vars:
                prob += pulp.lpSum(v_vars) <= cap, f"max_v_{nid}"
            # 이전달 overflow: V 금지 — 단 사전입력으로 확정된 전월 기록(V)은
            # 존중한다. 무조건 금지하면 1일1근무(==1)와 모순돼 전체 infeasible.
            first_of_month = date(self.year, self.month, 1)
            for d, dt in enumerate(self.all_dates):
                if dt < first_of_month and "V" in self.ALL_SHIFTS:
                    v = x[nid][d]["V"]
                    pre = self.prev.get(nid, {}).get(dt.strftime("%Y-%m-%d"))
                    if isinstance(v, pulp.LpVariable) and pre != "V":
                        prob += v == 0, f"no_v_overflow_{nid}_{d}"
            # 이후달 overflow: V 최대 1회 (확정 V만큼 상향)
            next_idx = [d for d, dt in enumerate(self.all_dates)
                        if (dt.month != self.month or dt.year != self.year) and dt >= first_of_month]
            next_v_vars = [x[nid][d]["V"] for d in next_idx]
            if next_v_vars:
                cap = self._v_cap(nurse, next_idx, self._v_tail_base())
                prob += pulp.lpSum(next_v_vars) <= cap, f"max_v_next_{nid}"

    def _c_max_night_per_month(self, prob, x):
        """월 최대 야간 횟수 제한 (수면OFF 최소화) — 야간전담 제외"""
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
                prob += pulp.lpSum(night_vars) <= cap, f"max_night_month_{nid}"

    def _c_shift_pref_caps(self, prob, x):
        """간호사별 시간대 상한 — 그 달 D·E·N(차지 포함) 횟수 ≤ 정한 수. 사람이 넣은 칸이 이미 넘으면 그 수까지 (사실-클램프)."""
        month_idx = self._shift_pref_month_idx()
        for nurse, key, shifts, cap, _sign in self._shift_pref_items():
            if cap is None:
                continue
            nid = nurse["id"]
            vs = [x[nid][d][s] for d in month_idx for s in shifts]
            if vs:
                prob += pulp.lpSum(vs) <= max(cap, self._pin_nurse_count(nid, month_idx, shifts)), f"shift_pref_cap_{key}_{nid}"

    def _c_max_night_two_month(self, prob, x):
        """홀짝월 합산 야간 제한 (이전달 야간 + 당월 야간 <= maxNightTwoMonthCount) — 야간전담 제외"""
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
                # RHS 음수 클램프 포함 (공용 헬퍼) + 사실-클램프 (확정 야간만큼 상향)
                cap = max(self._two_month_rhs(nid),
                          self._pin_nurse_count(nid, month_idx, self.NIGHT_SHIFTS))
                prob += pulp.lpSum(night_vars) <= cap, f"max_night_2mo_{nid}"

    def _c_menstrual_leave(self, prob, x):
        """생리휴가: 여성 간호사당 당월 최대 1회 + 지난달 칸 금지 + 끝에 붙은 다음 달 며칠은 미리 넣은 생만.
        규칙 '여성 생휴'가 켜져 있으면 한 번은 놓게 하되 꼭은 아니다 — 못 놓은 사람마다 목적함수에서 깎는다(_saeng_miss, 결정 1-108)."""
        self._saeng_miss = []
        if "생" not in self.ALL_SHIFTS:
            return
        for nurse in self.nurses:
            nid = nurse["id"]
            if nurse.get("gender") != "female":
                continue
            # 당월만 최대 1회 (항상 하드 제약, 확정 생만큼 상향)
            month_idx = [d for d, dt in enumerate(self.all_dates)
                         if dt.month == self.month and dt.year == self.year]
            month_vars = [x[nid][d]["생"] for d in month_idx]
            if month_vars:
                cap = self._cap_with_training(nurse, month_idx, "생", 1)   # 트레이닝 날 생도 그 달 몫
                prob += pulp.lpSum(month_vars) <= cap, f"menstrual_{nid}"
                if self._saeng_required(nurse, cap) and any(isinstance(v, pulp.LpVariable) for v in month_vars):
                    miss = pulp.LpVariable(f"saeng_miss_{nid}", lowBound=0, upBound=1)
                    prob += pulp.lpSum(month_vars) + miss >= 1, f"menstrual_min_{nid}"
                    self._saeng_miss.append(miss)
            # 이전달 overflow: 생 금지 — 사전입력된 전월 확정 기록은 존중
            first_of_month = date(self.year, self.month, 1)
            for d, dt in enumerate(self.all_dates):
                if dt < first_of_month:
                    v = x[nid][d]["생"]
                    pre = self.prev.get(nid, {}).get(dt.strftime("%Y-%m-%d"))
                    if isinstance(v, pulp.LpVariable) and pre != "생":
                        prob += v == 0, f"no_menstrual_overflow_{nid}_{d}"
            # 이후달 overflow: 미리 넣은 생만 (자유 생 0) — 다음 달 몫이라 쉬는 칸 메우기로 쓰지 않는다
            next_idx = [d for d, dt in enumerate(self.all_dates)
                        if (dt.month != self.month or dt.year != self.year) and dt >= first_of_month]
            next_m_vars = [x[nid][d]["생"] for d in next_idx]
            if next_m_vars:
                cap = self._tail_saeng_cap(nurse, next_idx)
                prob += pulp.lpSum(next_m_vars) <= cap, f"max_menstrual_next_{nid}"

    def _c_night_shift_nurses(self, prob, x):
        """
        야간전담 간호사 전용 제약 (is_night_shift=True):
          1. N/NC만 배정 (낮·저녁·중간번·상근 모두 금지)
          2. 야간 뒤 휴무는 _c_rest_after_night 가 일반과 같게 맡는다 (2026-10-17 — 예전 '5일 중 3일'은 병동 규칙이 아니었다)
          3. 당월 정확히 14일 근무 (N+NC)
        (생리휴가는 강제하지 않음 — 월 ≤1 상한만, _c_menstrual_leave)
        주휴는 _c_weekly_off 에서 일반과 동일하게 처리.
        OF는 _c_weekly_off 에서 야간전담은 제외 → 무제한.
        """
        night_nurses = [n for n in self.nurses if n.get("is_night_shift")]
        if not night_nurses:
            return

        import calendar
        month_days = calendar.monthrange(self.year, self.month)[1]
        month_idxs = [d for d, dt in enumerate(self.all_dates)
                      if dt.month == self.month and dt.year == self.year]

        # 야간 제외 근무 코드 목록 (휴무·휴가 제외, 근무 shift만)
        non_night_work = [
            s["code"] for s in self._shifts
            if s["period"] not in ("night", "rest", "leave")
        ]

        for nurse in night_nurses:
            nid = nurse["id"]
            active_days, night_target = self._night_dedicated_quota(
                nurse, month_idxs, month_days)
            if active_days <= 0:
                continue  # 당월 재적 없음 — ==14를 걸면 무조건 infeasible

            # ── 1. N/NC 외 모든 근무 금지 (당월만, overflow 제외) ──────────
            for d in month_idxs:
                if self._pin.get((nid, d)):
                    continue  # 사실-클램프: 확정 셀은 코드 그대로 (소급 검증 안 함)
                for s in non_night_work:
                    v = x[nid][d].get(s)
                    if isinstance(v, pulp.LpVariable):
                        prob += v == 0, f"night_only_{nid}_{d}_{s}"

            # ── 3. 당월 야간 근무 일수 — 재적 비례 + N 가용일 클램프 (공용 헬퍼)
            #       + 사실-클램프: 확정분이 목표를 넘으면 실측 존중, 자유 일수가
            #       모자라면 달성 가능한 만큼만 요구 ──────────────────────────
            pin_n = self._pin_nurse_count(nid, month_idxs, self.NIGHT_SHIFTS)
            free_days = sum(1 for d in month_idxs     # 사실 칸(완화에선 잠긴 칸)은 자유 일수가 아니다
                            if self._nurse_active_idx(nurse, d) and not self._fact_code(nurse, d))
            eff_target = min(max(night_target, pin_n), pin_n + free_days)
            night_sum = pulp.lpSum(
                x[nid][d][s]
                for d in month_idxs
                for s in self.NIGHT_SHIFTS
            )
            prob += (night_sum == eff_target, f"night_monthly_{nid}")
            leave = self._keeper_month_leave(nurse, active_days, month_days)     # 31일 달 — 여자 생휴 · 남자 V 하나 (결정 1-102)
            if leave:
                prob += pulp.lpSum(x[nid][d][leave] for d in month_idxs) >= 1, f"keeper_leave_{nid}"

            # (과거 규칙 4 '여성+31일달 생 정확히 1회'는 제거 — 생휴는 보장이
            #  아니라 '주어질 수 있다'는 원칙. 월 ≤1 상한은
            #  _c_menstrual_leave가 모든 여성에게 동일하게 적용한다.)

    # ── period 그룹 → shift 코드 목록 해석 ──────────────────────────────────

    # ── 목적함수 (Soft Constraints) ──────────────────────────────────────────

    def _build_objective(self, prob, x) -> pulp.LpAffineExpression:
        """
        최대화 목적함수 구성 — scoring_rules 기반 동적 생성.
        소프트 제약 보조변수는 당월 날짜 쌍에만 적용 (인접 월 제외) → 문제 크기 최소화.
        """
        terms = []

        # 당월 날짜 — 달 예산(V·생·법)·공정성(달 횟수) 항목
        month_days = [d for d, dt in enumerate(self.all_dates)
                      if dt.month == self.month and dt.year == self.year]
        # 전환·연속·패턴·주말·공휴일 항목은 끝에 붙은 다음 달 며칠과 1일 이음새까지 (_score_days, 2026-10-18)
        score_days = self._score_days()
        score_pairs = [(w[0], w[1]) for w in self._score_windows(2)]

        for rule in self.scoring_rules:
            rt  = rule.rule_type
            p   = rule.params
            sc  = rule.score
            rid = rule.id if rule.id is not None else rule.sort_order  # unique prefix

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
                to_shifts   = self._resolve_group(p.get("to", ""))
                if not from_shifts or not to_shifts:
                    continue
                for nurse in self.nurses:
                    nid = nurse["id"]
                    for d, d1 in score_pairs:
                        if not self._score_window_ok(nid, (d, d1)):
                            continue
                        f_sum = pulp.lpSum(x[nid][d][s]  for s in from_shifts if s in self.ALL_SHIFTS)
                        t_sum = pulp.lpSum(x[nid][d1][s] for s in to_shifts   if s in self.ALL_SHIFTS)
                        tag = f"tr{rid}_{nid}_{d}"
                        v = pulp.LpVariable(tag, cat="Binary")
                        prob += v <= f_sum,               f"{tag}_a"
                        prob += v <= t_sum,               f"{tag}_b"
                        prob += v >= f_sum + t_sum - 1,   f"{tag}_c"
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
                        g1 = pulp.lpSum(x[nid][d][s]  for s in period_shifts if s in self.ALL_SHIFTS)
                        g2 = pulp.lpSum(x[nid][d1][s] for s in period_shifts if s in self.ALL_SHIFTS)
                        tag = f"cs{rid}_{nid}_{d}"
                        v = pulp.LpVariable(tag, cat="Binary")
                        prob += v <= g1,           f"{tag}_a"
                        prob += v <= g2,           f"{tag}_b"
                        prob += v >= g1 + g2 - 1,  f"{tag}_c"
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
                        sums = [
                            pulp.lpSum(x[nid][window[k]][s]
                                       for s in groups[k] if s in self.ALL_SHIFTS)
                            for k in range(n_steps)
                        ]
                        tag = f"pat{rid}_{nid}_{start_d}"
                        v = pulp.LpVariable(tag, cat="Binary")
                        for k, s_expr in enumerate(sums):
                            prob += v <= s_expr,           f"{tag}_le{k}"
                        prob += v >= pulp.lpSum(sums) - (n_steps - 1), f"{tag}_ge"
                        terms.append(sc * v)

            elif rt == "wish":
                for nurse in self.nurses:
                    nid = nurse["id"]
                    # 위시 공정성 보정 — 직전 달 거절 누적이 큰 간호사의 위시 가중 상향
                    wsc = int(round(sc * float(self.wish_boosts.get(nid, 1.0))))
                    for day_str, wish_shift in nurse.get("wishes", {}).items():
                        try:
                            ds = str(day_str)
                            # 일(day) 숫자 키와 'YYYY-MM-DD' 키 모두 허용
                            # (프론트 dayKey는 ISO 포맷으로 저장)
                            if "-" in ds:
                                wish_date = date.fromisoformat(ds)
                            else:
                                wish_date = date(self.year, self.month, int(ds))
                            if wish_date not in self.date_to_idx or wish_date < date(self.year, self.month, 1):
                                continue   # 지난달 칸은 기록 — 거기 남은 위시가 숨은 변수를 끌면 1일 배정이 흔들린다
                            d = self.date_to_idx[wish_date]
                            if wish_shift == "OFF":
                                terms.append(wsc * pulp.lpSum(
                                    x[nid][d][s] for s in self.REST_SHIFTS + self.LEAVE_SHIFTS))
                            elif wish_shift in self.ALL_SHIFTS:
                                terms.append(wsc * x[nid][d][wish_shift])
                        except (ValueError, KeyError):
                            pass

            elif rt == "shift_balance":
                # 낮·저녁 고르게 (결정 1-107) — 한 사람의 그 달 낮 수와 저녁 수의 차이가 tolerance 를 넘는 만큼 감점.
                # '같은 근무 이어가기'는 묶음을 길게 만들 뿐 누구의 낮·저녁이 얼마인지는 보지 않아, 원티드가 없는 사람이
                # 한 달 내내 낮(또는 저녁)만 받았다 (실제 12월: 낮 15·저녁 3). 깎이는 값이라 아래쪽만 묶는다
                if sc >= 0:
                    continue
                tol = self._balance_tolerance(p)
                day, eve = self._resolve_group("day"), self._resolve_group("evening")
                for nurse in self._shift_balance_pool():
                    nid = nurse["id"]
                    diff = (pulp.lpSum(x[nid][d][s] for d in month_days for s in day)
                            - pulp.lpSum(x[nid][d][s] for d in month_days for s in eve))
                    over = pulp.LpVariable(f"debal{rid}_{nid}", lowBound=0)
                    prob += over >= diff - tol, f"debal{rid}_{nid}_d"
                    prob += over >= -diff - tol, f"debal{rid}_{nid}_e"
                    terms.append(sc * over)

            elif rt == "night_fairness":
                # 공정성 풀에서 제외: 야간전담(월 14회 고정 → max 핀),
                # N 비자격·임산부(야간 0 고정 → min 핀). 포함하면 range가
                # 상수화되어 일반 간호사 간 편차를 전혀 벌점하지 못한다.
                # 야간 횟수가 구조적으로 고정된 간호사 제외 (공용 헬퍼)
                fairness_pool = self._night_fairness_pool()
                if len(fairness_pool) >= 2:
                    night_counts = {
                        nurse["id"]: pulp.lpSum(
                            x[nurse["id"]][d][s]
                            for d in month_days
                            for s in self.NIGHT_SHIFTS
                        )
                        for nurse in fairness_pool
                    }
                    # 위 한계는 CP-SAT 과 같게 — 점수를 양수로 두면 range 를 끝없이 키워 모델이 무한대(→ '원인 불명' 실패)였다
                    ub_fair = max(1, len(month_days)) + max(
                        (int(self.fairness_offsets.get(n["id"], 0)) for n in fairness_pool), default=0)
                    max_n = pulp.LpVariable(f"max_nights_{rid}", lowBound=0, upBound=ub_fair, cat="Integer")
                    min_n = pulp.LpVariable(f"min_nights_{rid}", lowBound=0, upBound=ub_fair, cat="Integer")
                    for nurse in fairness_pool:
                        nid = nurse["id"]
                        # 공정성 원장: (직전 달 누적 + 당월)의 편차를 최소화 —
                        # 지난달 야간이 많았던 간호사는 이번 달 적게 받는다
                        off = int(self.fairness_offsets.get(nid, 0))
                        prob += max_n >= night_counts[nid] + off, f"max_n_{rid}_{nid}"
                        prob += min_n <= night_counts[nid] + off, f"min_n_{rid}_{nid}"
                    range_var = pulp.LpVariable(f"night_range_{rid}", lowBound=0, upBound=ub_fair, cat="Integer")
                    prob += range_var >= max_n - min_n, f"night_range_def_{rid}"
                    terms.append(sc * range_var)
                    # 이 달 안에서도 고르게 — 위 range 는 (누적 + 당월)의 최대·최소 두 사람만 본다. 누적 차이가 한 달 야간 수보다
                    # 크면 그 사이에 있는 사람은 이번 달 0회여도 6회여도 감점이 같았다. 풀 평균에서 벗어난 만큼 감점 (결정 1-65)
                    w_even = self._night_even_weight(sc, len(fairness_pool))
                    if w_even:
                        k = len(fairness_pool)
                        total = pulp.lpSum(night_counts.values())
                        for nid, cnt in night_counts.items():
                            dev = pulp.LpVariable(f"night_dev_{rid}_{nid}", lowBound=0, upBound=k * max(1, len(month_days)))
                            prob += dev >= k * cnt - total, f"night_dev_hi_{rid}_{nid}"
                            prob += dev >= total - k * cnt, f"night_dev_lo_{rid}_{nid}"
                            terms.append(w_even * dev)

            elif rt == "weekend_fairness":
                # 주말·공휴일 근무 공정 배분 (M6 P3②): 부담일(토·일·법정공휴일) 근무일 수의
                # (직전 달 누적 + 당월) range 최소화 — night_fairness와 같은 선형 패턴.
                # 풀에서 야간전담(14일 고정)·당월 부분 재적은 제외 (공용 헬퍼, CP-SAT 패리티).
                fairness_pool = self._weekend_fairness_pool()
                burden_days = [d for d in month_days
                               if self._is_weekend_or_holiday(self.all_dates[d])]
                if len(fairness_pool) >= 2 and burden_days:
                    wh_counts = {
                        nurse["id"]: pulp.lpSum(
                            x[nurse["id"]][d][s]
                            for d in burden_days
                            for s in self.WORK_SHIFTS
                        )
                        for nurse in fairness_pool
                    }
                    ub_wh = len(burden_days) + max(     # 위 한계는 CP-SAT 과 같게 (night_fairness 와 같은 이유)
                        (int(self.weekend_offsets.get(n["id"], 0)) for n in fairness_pool), default=0)
                    max_w = pulp.LpVariable(f"max_wh_{rid}", lowBound=0, upBound=ub_wh, cat="Integer")
                    min_w = pulp.LpVariable(f"min_wh_{rid}", lowBound=0, upBound=ub_wh, cat="Integer")
                    for nurse in fairness_pool:
                        nid = nurse["id"]
                        # 공정성 원장: 지난달 주말·공휴일을 많이 뛴 사람은 이번 달 적게 받는다
                        off = int(self.weekend_offsets.get(nid, 0))
                        prob += max_w >= wh_counts[nid] + off, f"max_wh_{rid}_{nid}"
                        prob += min_w <= wh_counts[nid] + off, f"min_wh_{rid}_{nid}"
                    range_w = pulp.LpVariable(f"wh_range_{rid}", lowBound=0, upBound=ub_wh, cat="Integer")
                    prob += range_w >= max_w - min_w, f"wh_range_def_{rid}"
                    terms.append(sc * range_w)

            elif rt == "holiday_work":
                # 법정공휴일 근무 보상: 공휴일에 근무(WORK_SHIFTS)하면 가점
                for nurse in self.nurses:
                    nid = nurse["id"]
                    for d in score_days:
                        dt = self.all_dates[d]
                        if dt.strftime("%Y-%m-%d") in self.holidays:
                            for s in self.WORK_SHIFTS:
                                terms.append(sc * x[nid][d][s])

            elif rt == "weekend_work":
                # 주말 특정 시간대 근무 보상
                # params.slots: [{"weekday": 5, "periods": ["evening","night"]}, ...]
                slots = p.get("slots", [])
                for nurse in self.nurses:
                    nid = nurse["id"]
                    for d in score_days:
                        dt = self.all_dates[d]
                        wd = dt.weekday()  # 0=월 ~ 6=일
                        for slot in slots:
                            if wd == slot.get("weekday"):
                                target_shifts = []
                                for period in slot.get("periods", []):
                                    target_shifts.extend(self._resolve_group(period))
                                for s in target_shifts:
                                    if s in self.ALL_SHIFTS:
                                        terms.append(sc * x[nid][d][s])

            elif rt == "holiday_off":
                # 공휴일에 OF 부여 시 페널티
                if "OF" in self.ALL_SHIFTS:
                    for nurse in self.nurses:
                        nid = nurse["id"]
                        for d in score_days:
                            dt = self.all_dates[d]
                            if self._keeper_on(nurse, dt):
                                continue   # 나이트킵은 공휴일에도 OF (제1원칙 10) — 날짜가 속한 달로
                            if dt.strftime("%Y-%m-%d") in self.holidays:
                                terms.append(sc * x[nid][d]["OF"])

        # ── 이후달 overflow V 사용 페널티 (scoring_rules 무관, 항상 적용) ────
        first_of_month = date(self.year, self.month, 1)
        overflow_days = [d for d, dt in enumerate(self.all_dates)
                         if (dt.month != self.month or dt.year != self.year) and dt >= first_of_month]
        if overflow_days and "V" in self.ALL_SHIFTS:
            for nurse in self.nurses:
                nid = nurse["id"]
                for d in overflow_days:
                    terms.append(-500 * x[nid][d]["V"])

        # ── 다음 달 나이트킵 — 끝에 붙은 며칠의 야간 몫 (_tail_keeper_targets, 2026-10-18) ──
        for nurse, tail, eff in self._tail_keeper_targets():
            nid = nurse["id"]
            short = pulp.LpVariable(f"tail_keeper_short_{nid}", lowBound=0)
            prob += short >= eff - pulp.lpSum(x[nid][d][s] for d in tail for s in self.NIGHT_SHIFTS), \
                f"tail_keeper_{nid}"
            terms.append(-_TAIL_KEEPER_SHORT_PENALTY * short)

        # ── 신규가 '/D·/E·/N' 으로 넣은 날 — 프리셉터도 그 근무로 (_trainee_pair_targets, 2026-10-19) ──
        for pid, d, codes in self._trainee_pair_targets():
            terms.append(_TRAINEE_PAIR_BONUS * pulp.lpSum(x[pid][d][s] for s in codes if s in x[pid][d]))

        # ── 간호사별 근무 성향 — 선호 근무는 한 번마다 가점, 기피 근무는 감점 (_shift_pref_items, 결정 1-70) ──
        for nurse, _key, shifts, _cap, sign in self._shift_pref_items():
            if sign:
                terms.append(sign * self._SHIFT_PREF_SCORE * pulp.lpSum(x[nurse["id"]][d][s] for d in month_days for s in shifts))

        # ── 간호사 그룹 — 한 근무에 그룹원 최대·최소 n명 (_nurse_group_limits, 2026-11-12) ──
        for i, (kind, bound, nids, d, codes) in enumerate(self._nurse_group_limits()):
            cnt = pulp.lpSum(x[nid][d][s] for nid in nids for s in codes if s in x[nid][d])
            miss = pulp.LpVariable(f"grp_miss_{i}", lowBound=0)
            prob += (miss >= cnt - bound) if kind == "max" else (miss >= bound - cnt), f"grp_lim_{i}"
            terms.append(-_GROUP_LIMIT_PENALTY * miss)

        # ── 팀 고르게 (결정 1-129, _team_balance_items) — 막내 팀이 나머지보다 많은 만큼 · 팀 사이 차이가 _TEAM_SPREAD_FREE 를 넘는 만큼 ──
        self._team_junior, self._team_spread = [], []
        cap = len(self.nurses)
        for i, (d, codes, act, junior) in enumerate(self._team_balance_items()):
            cnt = {g: pulp.lpSum(x[nid][d][s] for nid in nids for s in codes if s in x[nid][d]) for g, nids in act.items()}
            if junior in cnt:
                ex = pulp.LpVariable(f"team_jr_{i}", lowBound=0, upBound=cap)
                prob += ex >= cnt[junior] - pulp.lpSum(c for g, c in cnt.items() if g != junior), f"team_jr_{i}_d"
                terms.append(-_TEAM_JUNIOR_PENALTY * ex)
                self._team_junior.append(ex)
            hi = pulp.LpVariable(f"team_hi_{i}", lowBound=0, upBound=cap)
            lo = pulp.LpVariable(f"team_lo_{i}", lowBound=0, upBound=cap)
            over = pulp.LpVariable(f"team_over_{i}", lowBound=0, upBound=cap)
            for g, c in cnt.items():
                prob += hi >= c, f"team_hi_{i}_{g}"
                prob += lo <= c, f"team_lo_{i}_{g}"
            prob += over >= hi - lo - _TEAM_SPREAD_FREE, f"team_over_{i}_d"
            terms.append(-_TEAM_SPREAD_PENALTY * over)
            self._team_spread.append(over)

        # ── V 무제한 모드: 점진적 페널티 (1번째 -500, 2번째 -1000, 3번째+ -5000) ──
        if self.unlimited_v and "V" in self.ALL_SHIFTS:
            for nurse in self.nurses:
                nid = nurse["id"]
                v_month = [x[nid][d]["V"] for d, dt in enumerate(self.all_dates)
                           if dt.month == self.month and dt.year == self.year]
                if not v_month:
                    continue
                v_total = pulp.lpSum(v_month)
                # v2 = max(0, v_total - 1): 2번째 이상 V 수
                v2 = pulp.LpVariable(f"v2_{nid}", lowBound=0, cat="Integer")
                prob += v2 >= v_total - 1, f"v2_ge_{nid}"
                # v3 = max(0, v_total - 2): 3번째 이상 V 수
                v3 = pulp.LpVariable(f"v3_{nid}", lowBound=0, cat="Integer")
                prob += v3 >= v_total - 2, f"v3_ge_{nid}"
                # 1번째: -500 (기존 specific_shift 규칙에서 처리)
                # 2번째: 추가 -500 (총 -1000)
                terms.append(-500 * v2)
                # 3번째+: 추가 -4000 (총 -5000)
                terms.append(-4000 * v3)

        # ── 생리휴가 2회 이상 방지 페널티 (항상 적용, 하드제약 <= 1과 별개 안전장치) ──
        if "생" in self.ALL_SHIFTS:
            for nurse in self.nurses:
                if nurse.get("gender") != "female":
                    continue
                nid = nurse["id"]
                m_vars = [x[nid][d]["생"] for d, dt in enumerate(self.all_dates)
                          if dt.month == self.month and dt.year == self.year]
                if not m_vars:
                    continue
                m_total = pulp.lpSum(m_vars)
                m2 = pulp.LpVariable(f"m2_{nid}", lowBound=0, cat="Integer")
                prob += m2 >= m_total - 1, f"m2_ge_{nid}"
                # 2회부터: -20000 (1회 +100 보상 대비 압도적 감점)
                terms.append(-20100 * m2)

        # ── 오프특근 페널티 (제1원칙 3) ─────────────────────────────────────
        # 주 1회 OF는 최대한 지킨다. 다른 어떤 배점보다 큰 페널티라, 슬랙이 켜지는
        # 것은 '그러지 않으면 근무표가 성립하지 않을 때'뿐이다.
        for sl in getattr(self, "_off_slack", []):
            terms.append(-_OFF_TEUKGEUN_PENALTY * sl)

        # ── 원티드 다음으로 먼저 맞추는 것 (결정 1-108) — 생휴 없음 · 한 사람의 1오프 한도 넘김 ──
        for sl in getattr(self, "_saeng_miss", []):
            terms.append(-_SAENG_MISS_PENALTY * sl)
        for sl in getattr(self, "_oneoff_over", []):
            terms.append(-_ONEOFF_OVER_PENALTY * sl)

        # ── 파트장 확인 마지막 수단 (제1원칙 13) ───────────────────────────
        # 연속 근무 한도+1 · E→D1 · 중→D — 그러지 않으면 근무표가 안 나올 때만 쓴다.
        for pen, sl in self._last_resort_terms():
            terms.append(-pen * sl)

        return pulp.lpSum(terms)

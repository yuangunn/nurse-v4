"""팀 고르게 (결정 1-129) — 한 근무에 막내 팀이 나머지 팀보다 많이 서지 않게, 팀 사이 차이는 2 까지.

팀 = 명부의 팀(Nurse.group). 막내 팀 = 명부 순서의 평균이 가장 아래인 팀. 하드가 아니라 감점이고(생성이 막히지 않는다),
CP-SAT 은 막내 팀 몰림을 모양보다 먼저 줄여 못 박는다. 이름은 가명(간호01…), 자료는 모두 지어낸 것.
"""
from __future__ import annotations

from datetime import date, timedelta

import pytest

from server.scheduler_cpsat import CpSatScheduler

from .test_month_tail import _engine, _request

LO, HI = date(2026, 11, 29), date(2026, 12, 5)
KEYS = [(LO + timedelta(i)).isoformat() for i in range((HI - LO).days + 1)]
PERIODS = {"D": ("DC", "D"), "E": ("EC", "E"), "N": ("NC", "N")}
TEAMS = {"A": ["a0", "a1", "a2"], "B": ["a3", "a4"], "C": ["a5", "a6"]}


def _req():
    r = _request({}, mip_gap=0.0)                      # 7명 · 매일 D2 E2 N1
    for n in r.nurses:
        n.group = next(g for g, ids in TEAMS.items() if n.id in ids)
    return r


def _junior_excess(sch):
    """근무마다 막내 팀(C)이 나머지보다 많은 인원의 합"""
    out = 0
    for k in KEYS:
        for codes in PERIODS.values():
            cnt = {g: sum(1 for n in ids if sch[n].get(k) in codes) for g, ids in TEAMS.items()}
            out += max(0, cnt["C"] - cnt["A"] - cnt["B"]) if sum(cnt.values()) >= 2 else 0
    return out


def test_items_name_the_youngest_team_and_skip_wards_without_teams():
    s = _engine("highs", LO, HI)(_req())
    items = s._team_balance_items()
    assert items and {j for *_, j in items} == {"C", None}, "명부 아래쪽 팀이 막내 팀 — 한 명만 서는 근무(N1)에는 보지 않는다"
    assert all(set(act) == {"A", "B", "C"} for _, _, act, _ in items)
    one = _request({}, mip_gap=0.0)                            # 팀이 하나뿐인 병동에는 걸지 않는다
    assert _engine("highs", LO, HI)(one)._team_balance_items() == []


@pytest.mark.parametrize("solver", ["highs", "cpsat"])
def test_the_youngest_team_does_not_outnumber_the_rest(solver):
    r = _engine(solver, LO, HI)(_req()).solve()
    assert r["success"], r.get("message")
    assert _junior_excess(r["schedule"]) == 0, "D2 · E2 · N1 이면 막내 팀이 한 근무의 절반을 넘지 않게 짤 수 있다"


def test_cpsat_fixes_it_before_the_shape(monkeypatch):
    """막내 팀 몰림은 모양보다 먼저 줄여 못 박는다 — 단계를 끄면 감점만 남는다."""
    seen = []
    orig = CpSatScheduler._priority_pass

    def spy(self, model, x):
        seen.append(len(getattr(self, "_team_junior", [])))
        return orig(self, model, x)
    monkeypatch.setattr(CpSatScheduler, "_priority_pass", spy)
    assert _engine("cpsat", LO, HI)(_req()).solve()["success"] and seen and seen[0] > 0

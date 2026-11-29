"""CP-SAT 도 찾는 도중의 표를 보낸다 (결정 1-130) — 기본 풀이 방식이 되면서, 끝날 때까지 화면에 표가 없으면 안 된다.

더 나은 답이 나올 때마다(몰려 나오면 4초에 하나), 그리고 먼저 맞추기 단계가 끝날 때마다 표를 보낸다.
이름은 가명(간호01…), 자료는 모두 지어낸 것.
"""
from __future__ import annotations

from server import solver_progress
from server.models import Rules

from .conftest import _mini_nurses, make_limited


def test_tables_are_pushed_while_searching(build_request, monkeypatch):
    seen = []
    monkeypatch.setattr(solver_progress, "push_table", lambda t: seen.append(t))
    s = make_limited(build_request(nurses=_mini_nurses(6), rules=Rules(maxConsecutiveWorkDays=6, autoMenstrualLeave=True), days=7), days=7, solver="cpsat")
    r = s.solve()
    assert r["success"], r.get("message")
    assert seen, "풀이가 끝나기 전에 표가 적어도 하나 나온다"
    t = seen[0]
    assert t["partial"] and t["success"] and set(t["schedule"]) == set(r["schedule"]) and t["stage"] in ("priority", "score", "keep")
    assert {x["stage"] for x in seen} & {"priority"}, "먼저 맞추기 단계가 낸 표도 보낸다"

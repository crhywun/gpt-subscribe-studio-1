from gss_core.team_flow import PHASES, TeamFlow, TeamFlowError


def test_phase_order_matches_the_capture():
    assert PHASES[:5] == ["create", "read", "update_email",
                          "elements_before_update", "update_seats"]
    assert PHASES[-1] == "ready"


def test_flow_runs_in_order_and_resumes():
    seen = []
    handlers = {phase: (lambda flow, p=phase: seen.append(p)) for phase in PHASES if phase != "ready"}
    flow = TeamFlow(handlers=handlers)
    flow.run()
    assert seen == PHASES[:-1]
    # 再次运行不会重复执行
    flow.run()
    assert seen == PHASES[:-1]


def test_missing_handler_fails_closed():
    flow = TeamFlow(handlers={})
    try:
        flow.run()
    except TeamFlowError as exc:
        assert exc.phase == "create"
    else:
        raise AssertionError("expected TeamFlowError")


def test_reset_after_rewinds_progress():
    handlers = {phase: (lambda flow: None) for phase in PHASES if phase != "ready"}
    flow = TeamFlow(handlers=handlers)
    flow.run(until="update_seats")
    flow.reset_after("update_seats")
    assert flow.next_phase == "update_seats"

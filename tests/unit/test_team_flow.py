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


class _FakeDriver:
    def __init__(self):
        self.calls = []

    def create(self, seats):
        self.calls.append(("create", seats)); return {"checkout_id": "oaics_x", "seats": seats}

    def read(self):
        self.calls.append(("read",)); return {}

    def update_email(self):
        self.calls.append(("update_email",))

    def elements(self):
        self.calls.append(("elements",)); return {}

    def update_seats(self, seats):
        self.calls.append(("update_seats", seats)); return {"seats": seats}

    def consumers(self):
        self.calls.append(("consumers",))

    def taxes(self):
        self.calls.append(("taxes",)); return {}

    def update_tax_id(self):
        self.calls.append(("update_tax_id",)); return {}


def test_handlers_reproduce_the_capture_order():
    from gss_core.team_flow import build_handlers

    driver = _FakeDriver()
    flow = TeamFlow(handlers=build_handlers(driver))
    flow.run()
    assert driver.calls == [
        ("create", 5), ("read",), ("update_email",), ("elements",),
        ("update_seats", 1), ("elements",), ("consumers",), ("taxes",), ("update_tax_id",),
    ]
    assert flow.checkpoint["checkout_id"] == "oaics_x"

from gss_core.team_flow import PHASES, TeamFlow, TeamFlowError, build_handlers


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


class _FakeClient:
    def __init__(self):
        self.email = "a@b.c"
        self.device = type("D", (), {"stripe_js_id": "js_x"})()
        self.timeout = 10
        self.posts = []
        self.updates = []
        self.elements = []

    def _route_headers(self, route, page_url=""):
        return {"X-Route": route}

    class _Http:
        def __init__(self, outer):
            self.outer = outer

        def post(self, url, json=None, headers=None, timeout=None):
            self.outer.posts.append((url, json))
            return type("R", (), {"status_code": 200, "json": lambda self=None: {
                "checkout_session_id": "oaics_x", "publishable_key": "pk_x",
                "checkout_state": {"total": {"total": {"minorUnitsAmount": 524400}}}}})()

        def get(self, url, params=None, headers=None, timeout=None):
            return type("R", (), {"status_code": 200, "json": lambda self=None: {
                "checkout_state": {"total": {"total": {"minorUnitsAmount": 524400}}},
                "business_minimum_seats": 1}})()

    @property
    def http(self):
        return _FakeClient._Http(self)

    def _update_checkout_email(self, session_id, email, page_url=""):
        self.updates.append(("email", session_id, email))

    def _fetch_elements_session(self, **kwargs):
        self.elements.append(kwargs)
        return {}

    def _update_team_checkout(self, session_id, **kwargs):
        self.updates.append(("seats", kwargs.get("seat_quantity")))
        return {"checkout_session": {"checkout_state": {"total": {"total": {"minorUnitsAmount": 92000}}}}}


def test_real_driver_maps_phases_to_client_calls():
    from gss_core.team_driver import ChatGPTTeamDriver

    client = _FakeClient()
    driver = ChatGPTTeamDriver(client, country="EG", currency="EGP", workspace_name="W")
    flow = TeamFlow(handlers=build_handlers(driver))
    flow.run(until="taxes")
    assert client.updates[0] == ("email", "oaics_x", "a@b.c")
    assert ("seats", 1) in client.updates
    assert len(client.elements) == 2
    assert flow.checkpoint["create_total_minor"] == 524400


def test_flow_entry_returns_a_payable_checkout():
    from gss_core.team_driver import create_team_checkout_via_flow

    client = _FakeClient()
    client.account_id = "acc_x"
    created = create_team_checkout_via_flow(client, country="EG", currency="EGP",
                                            workspace_name="W", billing={"country": "US"})
    assert created.checkout_session_id == "oaics_x"
    assert str(created.amount) == "920.00"
    assert created.checkout_url.endswith("/oaics_x")


def test_flow_switch_defaults_off(monkeypatch):
    from gss_core.team_driver import team_flow_enabled

    monkeypatch.delenv("GSS_TEAM_FLOW", raising=False)
    assert team_flow_enabled() is False
    monkeypatch.setenv("GSS_TEAM_FLOW", "flow")
    assert team_flow_enabled() is True
    monkeypatch.setenv("GSS_TEAM_FLOW", "off")
    assert team_flow_enabled() is False

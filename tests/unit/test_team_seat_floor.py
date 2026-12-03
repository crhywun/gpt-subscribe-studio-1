"""Team seat floor is per account: create provisionally, then update down."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from gss_contracts.errors import DomainError
from gss_core.chatgpt import _TEAM_MIN_SEATS, ChatGPTClient, _checkout_body


def _body(**overrides):
    values = dict(plan="team", country="EG", currency="EGP", workspace_name="An Workspace",
                  seat_quantity=1, price_interval="month")
    values.update(overrides)
    return _checkout_body(**values)


def test_create_uses_the_provisional_seat_count():
    body = _body(seat_quantity=1, provisional_seats=2)
    plan = body["team_plan_data"]
    assert plan["seat_quantity"] == 2
    assert plan["seat_quantities"][0] == {"seat_type": "default", "quantity": 2}
    assert body["entry_point"] == "team_workspace_purchase_modal"


def test_create_uses_requested_seats_when_no_provisional_count():
    plan = _body(seat_quantity=3)["team_plan_data"]
    assert plan["seat_quantity"] == 3
    assert plan["seat_quantities"][0]["quantity"] == 3


@pytest.mark.parametrize("text,expected", [
    ('{"detail":"must purchase a minimum of 2 seats"}', "2"),
    ('{"detail":"must purchase a minimum of 5 seats"}', "5"),
    ('{"detail":"seat_quantity must be at least 2"}', "2"),
])
def test_seat_floor_sentence_is_parsed(text, expected):
    match = _TEAM_MIN_SEATS.search(text)
    assert match and match[1] == expected


def test_update_rejection_reports_the_account_minimum():
    client = ChatGPTClient.from_raw_session('{"accessToken":"header.eyJ9.sig"}')
    client._http = SimpleNamespace(post=lambda *a, **k: SimpleNamespace(
        status_code=400, text='{"detail":"must purchase a minimum of 2 seats"}', json=lambda: {}))
    with pytest.raises(DomainError) as caught:
        client._update_team_checkout("oaics_fixture", processor_entity="openai_llc",
                                     plan_name="chatgptteamplan", price_interval="month",
                                     seat_quantity=1, page_url="https://chatgpt.com/")
    assert "最低 2 席" in str(caught.value)


def test_single_seat_rule_is_exposed_as_its_own_error_code():
    """The payment entry point rejects multi-seat Team orders with a stable code."""
    from gss_contracts.errors import ErrorCode

    assert ErrorCode.TEAM_SINGLE_SEAT_ONLY == "team_single_seat_only"

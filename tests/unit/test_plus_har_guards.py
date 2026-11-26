"""Offline Plus regressions for original-quote binding and unsent confirmation."""
from copy import deepcopy
from pathlib import Path
import runpy
import socket

import httpx
import pytest
from curl_cffi import requests

Scenario = runpy.run_path(str(Path(__file__).with_name('test_har_payment_recovery.py')))['RecoveryScenario']


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError('Unexpected live transport in Plus guard tests')
    monkeypatch.setattr(socket.socket, 'connect', blocked)
    monkeypatch.setattr(requests.Session, 'request', blocked)
    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', blocked)
    monkeypatch.setenv('GSS_CHECKOUT_TELEMETRY_DELIVERY', 'off')
    monkeypatch.delenv('GSS_HAR_CAPTURE', raising=False)


def mutate_pages(flow, change, *, taxes=False):
    request = flow.app.request
    def wrapped(method, url, **kwargs):
        response = request(method, url, **kwargs)
        if taxes and url.endswith('/checkout/taxes'):
            change(response.json()['checkout_session'])
        elif not taxes and method == 'GET' and '/backend-api/payments/checkout/' in url:
            change(response.json())
        return response
    flow.app.request = wrapped


def test_fresh_requires_payment_method_confirms_once(monkeypatch):
    flow = Scenario(monkeypatch)
    flow.state.intent_status = 'requires_payment_method'
    assert flow.run()['state'] == 'pending'
    assert flow.writes() == {'token':1, 'app':1, 'intent':1}


@pytest.mark.parametrize('lost_app', [False, True])
def test_unsent_requires_payment_method_recovers_without_false_terminal(monkeypatch, lost_app):
    flow = Scenario(monkeypatch)
    flow.state.intent_status = 'requires_payment_method'
    if lost_app:
        flow.state.fail_at = 'app'
    else:
        flow.state.stop_before_intent = True
    assert flow.run()['state'] == 'unknown'
    flow.state.reveal_intent = True
    flow.state.fail_at = ''
    ready = flow.run(True)
    assert ready['state'] == 'pending'
    assert ready.get('resume_allowed') is True
    assert 'har_terminal_result' not in flow.context
    assert flow.writes() == {'token':1, 'app':1, 'intent':0}
    assert flow.run()['intent_status'] == 'succeeded'
    flow.run(True)
    flow.run()
    assert flow.writes() == {'token':1, 'app':1, 'intent':1}


def test_requires_payment_method_with_real_error_stays_terminal(monkeypatch):
    flow = Scenario(monkeypatch)
    flow.state.intent_status = 'requires_payment_method'
    flow.state.stop_before_intent = True
    assert flow.run()['state'] == 'unknown'
    retrieve = flow.Client.retrieve_stripe_intent
    def declined(self, **kwargs):
        return {**retrieve(self, **kwargs), 'last_payment_error':{
            'code':'card_declined', 'decline_code':'insufficient_funds', 'message':'Fixture decline'}}
    monkeypatch.setattr(flow.Client, 'retrieve_stripe_intent', declined)
    result = flow.run(True)
    assert result['state'] == 'card_declined'
    assert result['decline_code'] == 'insufficient_funds'
    flow.state.complete = True
    assert flow.run(True) == flow.run() == result
    assert flow.writes() == {'token':1, 'app':1, 'intent':0}


@pytest.mark.parametrize('field,value', [('amount_override',2000), ('currency_override','usd')])
def test_fresh_intent_quote_mismatch_stops_before_confirm(monkeypatch, field, value):
    flow = Scenario(monkeypatch)
    setattr(flow.state, field, value)
    result = flow.run()
    assert result['state'] == 'unknown'
    assert flow.writes() == {'token':1, 'app':1, 'intent':0}


@pytest.mark.parametrize('field,value', [('amount_override',2000), ('currency_override','usd')])
def test_read_only_succeeded_intent_must_match_original_quote(monkeypatch, field, value):
    flow = Scenario(monkeypatch)
    flow.run()
    setattr(flow.state, field, value)
    result = flow.run(True)
    assert result['state'] == 'unknown'
    assert flow.writes() == {'token':1, 'app':1, 'intent':1}


@pytest.mark.parametrize('kind', ['checkout_id', 'currency', 'publishable_key'])
def test_tax_quote_binding_mismatch_stops_before_token(monkeypatch, kind):
    flow = Scenario(monkeypatch)
    def change(page):
        if kind == 'checkout_id':
            page['checkout_session_id'] = 'oaics_other_fixture'
        elif kind == 'currency':
            page['checkout_state']['currency'] = 'usd'
        else:
            page['publishable_key'] = 'pk_other_fixture'
    mutate_pages(flow, change, taxes=True)
    result = flow.run()
    assert result['state'] == 'unknown'
    assert flow.writes() == {'token':0, 'app':0, 'intent':0}


@pytest.mark.parametrize('kind', ['checkout_id', 'currency', 'amount', 'intent_id', 'publishable_key', 'account_id'])
def test_paid_checkout_mismatch_is_not_a_success(monkeypatch, kind):
    flow = Scenario(monkeypatch)
    flow.run()
    flow.state.complete = True
    def change(page):
        if kind == 'checkout_id':
            page['checkout_session_id'] = 'oaics_other_fixture'
        elif kind == 'currency':
            page['checkout_state']['currency'] = 'usd'
        elif kind == 'amount':
            page['checkout_state']['total']['total']['minorUnitsAmount'] = 2000
        elif kind == 'intent_id':
            page['client_secret'] = 'pi_other_fixture_secret_fixture'
        elif kind == 'publishable_key':
            page['publishable_key'] = 'pk_other_fixture'
        else:
            page['account_id'] = 'account_other_fixture'
    mutate_pages(flow, change)
    before = (len(flow.app.calls), len(flow.stripe.calls))
    result = flow.run(True)
    assert result['state'] == 'unknown'
    assert not any(method == 'POST' for method, *_ in flow.app.calls[before[0]:])
    assert not any(method == 'POST' for method, *_ in flow.stripe.calls[before[1]:])


@pytest.mark.parametrize('patch', [
    {'is_active':False},
    {'entitlement':{'has_active_subscription':False}},
    {'is_delinquent':True},
    {'entitlement':{'has_active_subscription':True,'is_delinquent':True}},
])
def test_explicit_inactive_or_delinquent_plus_is_not_delivered(monkeypatch, patch):
    flow = Scenario(monkeypatch)
    flow.run()
    flow.state.complete = True
    payload = {'plan_type':'plus','is_active':True,'entitlement':{'has_active_subscription':True}}
    payload.update(deepcopy(patch))
    monkeypatch.setattr(flow.Client, 'subscription_payload', lambda self: deepcopy(payload))
    result = flow.run(True)
    assert result['state'] == 'pending'
    assert flow.writes() == {'token':1, 'app':1, 'intent':1}


@pytest.mark.parametrize('field,value', [('amount_override',2000), ('currency_override','usd'), ('intent_status','requires_payment_method')])
def test_paid_page_still_requires_the_bound_intent_to_settle(monkeypatch, field, value):
    flow = Scenario(monkeypatch)
    flow.run()
    flow.state.complete = True
    setattr(flow.state, field, value)
    assert flow.run(True)['state'] == 'unknown'
    assert flow.writes() == {'token':1, 'app':1, 'intent':1}


@pytest.mark.parametrize('status,expected', [('succeeded','pending'), ('requires_action','challenge_required'), ('processing','pending')])
def test_fresh_flow_does_not_reconfirm_an_advanced_intent(monkeypatch, status, expected):
    flow = Scenario(monkeypatch)
    flow.state.intent_status = status
    assert flow.run()['state'] == expected
    assert flow.writes() == {'token':1, 'app':1, 'intent':0}


def test_checkout_completing_before_intent_dispatch_prevents_confirmation(monkeypatch):
    flow = Scenario(monkeypatch)
    request = flow.app.request
    def completed(method, url, **kwargs):
        response = request(method, url, **kwargs)
        if url.endswith('/checkout/confirm'):
            flow.state.complete = True
        return response
    flow.app.request = completed
    assert flow.run()['state'] == 'unknown'
    assert flow.writes() == {'token':1, 'app':1, 'intent':0}


@pytest.mark.parametrize('field,value', [('payment_method','pm_prior'), ('latest_charge','ch_prior'), ('latest_attempt','setatt_prior')])
def test_unverified_requires_payment_method_history_is_not_a_fresh_attempt(monkeypatch, field, value):
    flow = Scenario(monkeypatch)
    flow.state.intent_status = 'requires_payment_method'
    retrieve = flow.Client.retrieve_stripe_intent
    monkeypatch.setattr(flow.Client, 'retrieve_stripe_intent', lambda self, **kwargs: {
        **retrieve(self, **kwargs), field:value})
    assert flow.run()['state'] == 'unknown'
    assert 'har_terminal_result' not in flow.context
    assert flow.writes() == {'token':1, 'app':1, 'intent':0}


def test_setup_intent_error_keeps_actual_decline_after_dispatch(monkeypatch):
    flow = Scenario(monkeypatch, setup=True, minor=0)
    flow.state.after_confirm = 'requires_payment_method'
    post = flow.stripe.post
    def declined(url, **kwargs):
        response = post(url, **kwargs)
        if url.endswith('/confirm'):
            response.json()['last_setup_error'] = {'code':'card_declined',
                'decline_code':'generic_decline', 'message':'Fixture setup decline'}
        return response
    flow.stripe.post = declined
    result = flow.run()
    assert result['state'] == 'card_declined'
    assert result['decline_code'] == 'generic_decline'
    assert flow.run(True) == result
    assert flow.writes() == {'token':1, 'app':1, 'intent':1}


def test_default_plus_route_calls_independent_solver_and_binds_its_token(monkeypatch):
    import gss_core.plus_har_protocol as protocol
    from gss_core.checkout_protocol import run_checkout_protocol
    radar = protocol.PlusHarProtocol._radar_token
    flow = Scenario(monkeypatch)
    monkeypatch.setattr(protocol.PlusHarProtocol, '_radar_token', radar)
    monkeypatch.delenv('GSS_PLUS_ENGINE', raising=False)
    monkeypatch.setenv('GSS_HAR_TELEMETRY', 'full')
    monkeypatch.setenv('GSS_LLM_SOLVER_URL', 'http://solver.fixture.invalid')
    monkeypatch.setenv('GSS_SOLVER_PROXY', 'http://proxy.fixture.invalid:8080')
    calls = []
    def solve(url, **kwargs):
        calls.append((url, kwargs['json']))
        return httpx.Response(200, json={'token':'P1_plus_independent_fixture'})
    monkeypatch.setattr(httpx, 'post', solve)
    result = run_checkout_protocol(flow.Client(), flow.context, flow.spec,
        card=flow.card, billing=flow.billing)
    assert result['state'] == 'pending'
    assert len(calls) == 1
    assert calls[0][0] == 'http://solver.fixture.invalid/solve'
    assert calls[0][1]['sitekey'] == 'sitekey_fixture'
    assert calls[0][1]['rqdata'] == 'rqdata_fixture'
    assert calls[0][1]['ua'] == flow.instances[0].device.ua
    form = next(values for (route, _), values in flow.stripe.forms.items()
                if route == '/v1/confirmation_tokens')
    assert form['payment_method_data[radar_options][hcaptcha_token]'] == ['P1_plus_independent_fixture']
    assert flow.writes() == {'token':1, 'app':1, 'intent':1}


@pytest.mark.parametrize('conflict', ['declined', 'amount'])
def test_completed_checkout_conflict_stays_unverified_on_the_actual_pay_path(monkeypatch, conflict):
    flow = Scenario(monkeypatch)
    flow.state.fail_at = 'intent'
    flow.state.after_confirm = 'requires_payment_method' if conflict == 'declined' else 'succeeded'
    assert flow.run()['state'] == 'unknown'
    flow.state.complete = True
    if conflict == 'declined':
        retrieve = flow.Client.retrieve_stripe_intent
        monkeypatch.setattr(flow.Client, 'retrieve_stripe_intent', lambda self, **kwargs: {
            **retrieve(self, **kwargs), 'last_payment_error':{'code':'card_declined',
                'decline_code':'insufficient_funds', 'message':'Fixture bank decline'}})
    else:
        flow.state.amount_override = 2000
    before = (len(flow.app.calls), len(flow.stripe.calls))
    result = flow.run(True)
    assert result['state'] == 'unknown'
    assert flow.run()['state'] == 'unknown'
    assert not any(method == 'POST' for method, *_ in flow.app.calls[before[0]:])
    assert not any(method == 'POST' for method, *_ in flow.stripe.calls[before[1]:])
    assert flow.writes() == {'token':1, 'app':1, 'intent':1}


@pytest.mark.parametrize('marker', [0, 0.0, '', 'false', [], {}],
                         ids=['integer_zero','float_zero','empty_text','text_false','list','dict'])
def test_false_like_dispatch_markers_are_not_proof_of_an_unsent_confirm(monkeypatch, marker):
    flow = Scenario(monkeypatch)
    flow.state.stop_before_intent = True
    assert flow.run()['state'] == 'unknown'
    flow.context['stripe_confirmation_started'] = marker
    ready = flow.run(True)
    assert ready.get('resume_allowed') is not True
    flow.run()
    assert flow.writes() == {'token':1, 'app':1, 'intent':0}


@pytest.mark.parametrize('marker', [None, False])
def test_only_explicit_boolean_false_or_none_can_represent_unsent_confirm(monkeypatch, marker):
    flow = Scenario(monkeypatch)
    flow.state.stop_before_intent = True
    assert flow.run()['state'] == 'unknown'
    flow.context['stripe_confirmation_started'] = marker
    assert flow.run(True).get('resume_allowed') is True
    flow.run()
    flow.run()
    assert flow.writes() == {'token':1, 'app':1, 'intent':1}

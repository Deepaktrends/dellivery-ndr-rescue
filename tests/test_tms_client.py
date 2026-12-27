import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from email.utils import format_datetime
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from backend import tms_client as t


def make_client(handler, *, key=None, attempts=3, timeout=3.0):
    client = t.TMSClient(api_key=key or uuid.uuid4().hex, max_attempts=attempts, total_timeout=timeout)
    client.client.close()
    client.client = httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=False,
        headers={"Authorization": f"Bearer {client.api_key}", "Accept": "application/json"},
    )
    # Shorten only in isolated unit tests; public configuration forbids this.
    client.min_request_gap = 0.05
    client._sleep_backoff = lambda attempt, deadline: time.monotonic() < deadline
    return client


def call_write(client):
    return client.schedule_reattempt("AWB-1", "2026-12-28", "morning", "", "stable-key")


def test_fetch_ndr_page_request_and_awb():
    seen = []
    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"data": [], "next_page": None})
    with make_client(handler) as c:
        assert c.get_ndr_page(2, "open", 80)["next_page"] is None
        assert c.get_ndr_by_awb("AWB-1")["data"] == []
    assert seen[0].url.params["per_page"] == "50"
    assert seen[0].url.params["page"] == "2"
    assert seen[1].url.params["awb"] == "AWB-1"


def test_success_response_is_returned_without_inventing_semantics():
    with make_client(lambda r: httpx.Response(200, json={"success": False})) as c:
        assert call_write(c) == {"success": False}


def test_write_requires_idempotency_key_before_network():
    def should_not_call(request):
        pytest.fail("network must not be called")
    with make_client(should_not_call) as c:
        with pytest.raises(ValueError):
            c.opt_out("AWB-1", "")


def test_lost_response_retry_reuses_key_and_one_remote_action():
    observed, writes = [], set()
    def handler(request):
        key = request.headers["Idempotency-Key"]
        observed.append(key)
        writes.add(key)  # Fake TMS deduplicates logical writes by key.
        if len(observed) == 1:
            raise httpx.ReadTimeout("response lost", request=request)
        return httpx.Response(200, json={"status": "scheduled"})
    with make_client(handler) as c:
        assert call_write(c) == {"status": "scheduled"}
    assert observed == ["stable-key", "stable-key"]
    assert len(writes) == 1


def test_uncertain_500_followed_by_400_stays_unknown():
    results = iter([500, 400])
    with make_client(lambda r: httpx.Response(next(results))) as c:
        with pytest.raises(t.TMSOutcomeUnknown):
            call_write(c)


def test_timeout_followed_by_429_stays_unknown():
    attempts = 0
    def handler(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ReadTimeout("lost", request=request)
        return httpx.Response(429, headers={"Retry-After": "30"})
    with make_client(handler, timeout=1) as c:
        with pytest.raises(t.TMSOutcomeUnknown):
            call_write(c)
    assert attempts == 2


def test_first_400_is_rejected_without_prior_uncertainty():
    with make_client(lambda r: httpx.Response(400)) as c:
        with pytest.raises(t.TMSRejected) as error:
            call_write(c)
        assert error.value.status_code == 400


@pytest.mark.parametrize("status", [202, 301, 302, 307, 308])
def test_pending_or_redirect_write_is_not_success(status):
    with make_client(lambda r: httpx.Response(status)) as c:
        with pytest.raises(t.TMSOutcomeUnknown):
            call_write(c)


def test_invalid_json_write_is_unknown_read_is_unavailable():
    with make_client(lambda r: httpx.Response(200, content=b"not json")) as c:
        with pytest.raises(t.TMSOutcomeUnknown):
            call_write(c)
        with pytest.raises(t.TMSUnavailable):
            c.get_shipment("AWB-1")


def test_wrong_json_shape_is_not_success():
    with make_client(lambda r: httpx.Response(200, json=[1])) as c:
        with pytest.raises(t.TMSOutcomeUnknown):
            call_write(c)
        with pytest.raises(t.TMSUnavailable):
            c.get_shipment("AWB-1")


def test_empty_204_returns_empty_transport_payload():
    with make_client(lambda r: httpx.Response(204)) as c:
        assert call_write(c) == {}


def test_long_retry_after_not_shortened_or_retried():
    calls = []
    def handler(r):
        calls.append(time.monotonic())
        return httpx.Response(429, headers={"Retry-After": "90"})
    with make_client(handler, timeout=1) as c:
        with pytest.raises(t.TMSRateLimited) as error:
            c.get_shipment("AWB-1")
        assert error.value.retry_after == 90
    assert len(calls) == 1


def test_retry_after_parsing():
    assert t.parse_retry_after("120") == 120
    assert t.parse_retry_after("nan") == 5
    assert t.parse_retry_after("inf") == 5
    assert t.parse_retry_after("-1") == 5
    assert t.parse_retry_after("garbage") == 5
    date = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=60), usegmt=True)
    assert 57 <= t.parse_retry_after(date) <= 60


def test_constructor_rejects_unsafe_inputs():
    for value in (0, -1, 1.5, True):
        with pytest.raises(ValueError):
            t.TMSClient(api_key="k", max_attempts=value)
    for value in (0, 2.0, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            t.TMSClient(api_key="k", min_request_gap=value)
    for value in (0, -1, float("inf")):
        with pytest.raises(ValueError):
            t.TMSClient(api_key="k", total_timeout=value)
    with pytest.raises(ValueError):
        t.TMSClient(api_key="k", base_url="http://example.com")
    with pytest.raises(ValueError):
        t.TMSClient(api_key="k", base_url="https://user:secret@example.com")


def test_same_key_clients_serialize_and_space_actual_requests():
    key = uuid.uuid4().hex
    starts, finishes = [], []
    first_entered = threading.Event()
    def handler(r):
        starts.append(time.monotonic())
        first_entered.set()
        time.sleep(0.04)
        finishes.append(time.monotonic())
        return httpx.Response(200, json={"ok": True})
    with make_client(handler, key=key) as a, make_client(handler, key=key) as b:
        with t._lease_rate_gate(a.api_key, a.min_request_gap) as ga:
            with t._lease_rate_gate(b.api_key, b.min_request_gap) as gb:
                assert ga is gb
        with ThreadPoolExecutor(max_workers=2) as ex:
            x = ex.submit(a.get_shipment, "A")
            assert first_entered.wait(1)
            y = ex.submit(b.get_shipment, "B")
            assert x.result(timeout=2) == {"ok": True}
            assert y.result(timeout=2) == {"ok": True}
    assert len(starts) == 2
    assert starts[1] >= finishes[0] + 0.04


def test_default_2_1_second_gap_is_applied():
    starts = []
    def handler(r):
        starts.append(time.monotonic())
        return httpx.Response(200, json={})
    with make_client(handler, timeout=5) as c:
        c.min_request_gap = 2.1
        c.get_shipment("A")
        c.get_shipment("B")
    assert starts[1] - starts[0] >= 2.09


def test_shared_429_cooldown_delays_other_client():
    key = uuid.uuid4().hex
    hits = []
    def first(r):
        hits.append(("first", time.monotonic()))
        return httpx.Response(429, headers={"Retry-After": "0.12"})
    def second(r):
        hits.append(("second", time.monotonic()))
        return httpx.Response(200, json={})
    with make_client(first, key=key, attempts=1) as a, make_client(second, key=key) as b:
        with pytest.raises(t.TMSRateLimited):
            a.get_shipment("A")
        b.get_shipment("B")
    assert hits[1][1] - hits[0][1] >= 0.11


def test_deadline_during_wait_does_not_send():
    hits = []
    with make_client(lambda r: (hits.append(r) or httpx.Response(200, json={}))) as c:
        with t._lease_rate_gate(c.api_key, c.min_request_gap) as gate:
            gate.retry_after_until = time.monotonic() + 1
        with pytest.raises(t.TMSRateLimited):
            c.request("GET", "/v1/ndr", total_timeout=0.01)
    assert not hits


def test_sandbox_ndr_uses_caller_key():
    hits = []
    def handler(r):
        hits.append(r.headers["Idempotency-Key"])
        return httpx.Response(200, json={})
    with make_client(handler) as c:
        c.create_sandbox_ndr("ADDRESS_ISSUE", "en", "Test", "caller-key")
    assert hits == ["caller-key"]


def test_error_messages_do_not_echo_supplied_key_or_body():
    with make_client(lambda r: httpx.Response(401, content=b"private-phone"), key="fake-secret-token") as c:
        with pytest.raises(t.TMSRejected) as err:
            c.opt_out("AWB-1", "test-key")
    assert "fake-secret-token" not in str(err.value)
    assert "private-phone" not in str(err.value)


def test_distinct_keys_get_independent_gates():
    with make_client(lambda r: httpx.Response(200, json={}), key="key-A") as a, \
         make_client(lambda r: httpx.Response(200, json={}), key="key-B") as b:
        with t._lease_rate_gate(a.api_key, a.min_request_gap) as ga:
            with t._lease_rate_gate(b.api_key, b.min_request_gap) as gb:
                assert ga is not gb


def test_timeout_then_400_remains_unknown():
    calls = 0
    def handler(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ReadTimeout("lost", request=request)
        return httpx.Response(400)
    with make_client(handler) as c:
        with pytest.raises(t.TMSOutcomeUnknown):
            call_write(c)
    assert calls == 2


def test_408_followed_by_400_remains_unknown_for_write():
    statuses = iter([408, 400])
    with make_client(lambda r: httpx.Response(next(statuses))) as c:
        with pytest.raises(t.TMSOutcomeUnknown):
            call_write(c)



def test_transport_result_exposes_status_without_asserting_business_success():
    with make_client(lambda r: httpx.Response(200, json={"success": False})) as c:
        result = c.schedule_reattempt("AWB-1", "2026-12-28", "morning", "", "key", return_result=True)
        assert isinstance(result, t.TMSResponse)
        assert result.status_code == 200
        assert result.body == {"success": False}
        assert result.body_present is True


def test_transport_result_distinguishes_empty_body():
    with make_client(lambda r: httpx.Response(204)) as c:
        result = c.opt_out("AWB-1", "key", return_result=True)
        assert result.status_code == 204 and result.body == {} and not result.body_present


def test_official_host_restriction_and_explicit_test_override():
    with pytest.raises(ValueError):
        t.TMSClient(api_key="k", base_url="https://evil.example")
    with pytest.raises(ValueError):
        t.TMSClient(api_key="k", base_url="https://d2fx6o52qv8n2b.cloudfront.net.evil.example")
    with pytest.raises(ValueError):
        t.TMSClient(api_key="k", base_url="https://d2fx6o52qv8n2b.cloudfront.net:444")
    with pytest.raises(ValueError):
        t.TMSClient(api_key="k", base_url="https://d2fx6o52qv8n2b.cloudfront.net/other")
    with t.TMSClient(api_key="k", base_url="https://test.example:8443", allow_test_hosts=True):
        pass
    with pytest.raises(ValueError):
        t.TMSClient(api_key="k", base_url="http://test.example", allow_test_hosts=True)


def test_same_key_conflicting_gap_rejected():
    key = uuid.uuid4().hex
    with make_client(lambda r: httpx.Response(200, json={}), key=key) as a, \
         make_client(lambda r: httpx.Response(200, json={}), key=key) as b:
        a.get_shipment("A")
        b.min_request_gap = 0.02
        with pytest.raises(t.TMSUnavailable, match="Inconsistent rate policy"):
            b.get_shipment("B")


def test_capacity_never_evicts_a_leased_gate(monkeypatch):
    from collections import OrderedDict
    monkeypatch.setattr(t, "_rate_gates", OrderedDict())
    monkeypatch.setattr(t, "_MAX_GATES", 1)
    monkeypatch.setattr(t, "_GATE_IDLE_TTL_SECONDS", 0)
    with t._lease_rate_gate("A", 0.01) as first:
        with t._lease_rate_gate("A", 0.01) as same:
            assert same is first
        with pytest.raises(t.TMSUnavailable):
            with t._lease_rate_gate("B", 0.01):
                pass
    with t._lease_rate_gate("B", 0.01) as second:
        assert second is not first


def test_capacity_never_evicts_cooldown_until_it_expires(monkeypatch):
    from collections import OrderedDict
    monkeypatch.setattr(t, "_rate_gates", OrderedDict())
    monkeypatch.setattr(t, "_MAX_GATES", 1)
    monkeypatch.setattr(t, "_GATE_IDLE_TTL_SECONDS", 0)
    with t._lease_rate_gate("A", 0.01) as a:
        a.retry_after_until = time.monotonic() + 0.12
    with pytest.raises(t.TMSUnavailable):
        with t._lease_rate_gate("B", 0.01):
            pass
    with t._lease_rate_gate("A", 0.01) as same:
        assert same is a
    time.sleep(0.14)
    with t._lease_rate_gate("B", 0.01) as b:
        assert b is not a


def test_capacity_never_evicts_unexpired_request_gap(monkeypatch):
    from collections import OrderedDict
    monkeypatch.setattr(t, "_rate_gates", OrderedDict())
    monkeypatch.setattr(t, "_MAX_GATES", 1)
    monkeypatch.setattr(t, "_GATE_IDLE_TTL_SECONDS", 0)
    with t._lease_rate_gate("A", 0.1) as a:
        a.last_completed = time.monotonic()
        a.next_allowed = a.last_completed + a.min_gap
    with pytest.raises(t.TMSUnavailable):
        with t._lease_rate_gate("B", 0.01):
            pass
    time.sleep(0.11)
    with t._lease_rate_gate("B", 0.01):
        pass


def test_active_waiter_prevents_eviction(monkeypatch):
    from collections import OrderedDict
    monkeypatch.setattr(t, "_rate_gates", OrderedDict())
    monkeypatch.setattr(t, "_MAX_GATES", 1)
    monkeypatch.setattr(t, "_GATE_IDLE_TTL_SECONDS", 0)
    entered = threading.Event()
    release = threading.Event()
    def hold():
        with t._lease_rate_gate("A", 0.01):
            entered.set()
            release.wait(1)
    with ThreadPoolExecutor(max_workers=1) as ex:
        f = ex.submit(hold)
        assert entered.wait(1)
        with pytest.raises(t.TMSUnavailable):
            with t._lease_rate_gate("B", 0.01):
                pass
        release.set()
        f.result(timeout=1)


def test_ttl_evicts_idle_gates(monkeypatch):
    from collections import OrderedDict
    monkeypatch.setattr(t, "_rate_gates", OrderedDict())
    monkeypatch.setattr(t, "_GATE_IDLE_TTL_SECONDS", 0)
    with t._lease_rate_gate("A", 0.01) as first:
        pass
    with t._lease_rate_gate("A", 0.01) as second:
        assert second is not first


def test_429_updates_cooldown_before_waiting_thread_sends():
    key = uuid.uuid4().hex
    entered = threading.Event()
    times = {}
    def throttled(request):
        entered.set()
        time.sleep(0.03)
        times['response'] = time.monotonic()
        return httpx.Response(429, headers={'Retry-After': '0.12'})
    def other(request):
        times['other'] = time.monotonic()
        return httpx.Response(200, json={})
    with make_client(throttled, key=key, attempts=1) as a, make_client(other, key=key) as b:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(a.get_shipment, 'A')
            assert entered.wait(1)
            second = pool.submit(b.get_shipment, 'B')
            with pytest.raises(t.TMSRateLimited):
                first.result(timeout=2)
            assert second.result(timeout=2) == {}
    assert times['other'] - times['response'] >= 0.11


def test_uncertainty_survives_rate_policy_error_on_later_attempt():
    key = uuid.uuid4().hex
    client_ref = []
    def handler(request):
        # Simulate a misconfigured change while an operation is being retried.
        client_ref[0].min_request_gap = 0.02
        raise httpx.ReadTimeout('lost', request=request)
    with make_client(handler, key=key) as c:
        client_ref.append(c)
        with pytest.raises(t.TMSOutcomeUnknown):
            call_write(c)


@pytest.mark.parametrize('method,args', [
    ('update_address', ('AWB', '1 Street', 'Shop', 'Delhi', '110001', 'key')),
    ('convert_to_prepaid', ('AWB', 'key')),
    ('mark_rto', ('AWB', 'refused', 'key')),
    ('opt_out', ('AWB', 'key')),
    ('register_webhook', ('https://example.com/hook', 'key')),
    ('create_sandbox_ndr', ('ADDRESS_ISSUE', 'en', 'Test', 'key')),
])
def test_write_wrappers_can_return_transport_result(method, args):
    with make_client(lambda r: httpx.Response(201, json={'ok': True})) as c:
        result = getattr(c, method)(*args, return_result=True)
        assert isinstance(result, t.TMSResponse)
        assert result.status_code == 201 and result.body == {'ok': True}


def test_503_retry_after_is_shared_and_does_not_retry_early():
    requests = []
    def handler(r):
        requests.append(r)
        return httpx.Response(503, headers={'Retry-After': '90'})
    with make_client(handler, timeout=1) as c:
        with pytest.raises(t.TMSOutcomeUnknown):
            call_write(c)
    assert len(requests) == 1

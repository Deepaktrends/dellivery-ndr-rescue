"""TMS HTTP client. Limitations and application responsibilities are in README.txt.

The per-key dispatcher is shared by threads in *this Python process only*.
HTTPX phase timeouts and the best-effort deadline are not a hard wall-clock limit.
A returned 2xx payload is a transport result, not proof of a completed business action.
"""
from __future__ import annotations

import hashlib
import math
import os
import random
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote, urlsplit

import httpx
from dotenv import load_dotenv

load_dotenv()


class TMSUnavailable(Exception):
    """A read or an unsent request could not be completed."""


class TMSOutcomeUnknown(Exception):
    """A write may have been applied; retain its key and reconcile if possible."""


class TMSRateLimited(Exception):
    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class TMSRejected(Exception):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class TMSResponse:
    """A transport-level response, not a confirmed business outcome."""
    status_code: int
    body: dict
    body_present: bool


@dataclass
class RateGate:
    lock: threading.Lock = field(default_factory=threading.Lock)
    next_allowed: float = 0.0
    retry_after_until: float = 0.0
    last_completed: float | None = None
    min_gap: float = 0.0
    references: int = 0  # Updated only under _rate_gates_lock.
    last_used: float = 0.0  # Updated only under _rate_gates_lock.


_rate_gates: OrderedDict[str, RateGate] = OrderedDict()
_rate_gates_lock = threading.Lock()
_MAX_GATES = 4096
_GATE_IDLE_TTL_SECONDS = 300.0
_MIN_GAP = 2.1
_OFFICIAL_HOST = "d2fx6o52qv8n2b.cloudfront.net"


def _eligible_for_eviction(gate: RateGate, now: float) -> bool:
    # References include callers waiting on the gate, not just active sends.
    # With no references, no thread can mutate this gate's timing state.
    last_gap_end = (gate.last_completed + gate.min_gap) if gate.last_completed is not None else 0.0
    return (gate.references == 0 and now >= gate.next_allowed
            and now >= gate.retry_after_until and now >= last_gap_end)


def _evict_idle_locked(now: float) -> None:
    for fingerprint, gate in list(_rate_gates.items()):
        if (_eligible_for_eviction(gate, now)
                and now - gate.last_used >= _GATE_IDLE_TTL_SECONDS):
            del _rate_gates[fingerprint]


@contextmanager
def _lease_rate_gate(api_key: str, min_gap: float):
    """Lease a gate per attempt, preventing eviction while held or awaited."""
    fingerprint = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
    with _rate_gates_lock:
        now = time.monotonic()
        _evict_idle_locked(now)
        gate = _rate_gates.get(fingerprint)
        if gate is None:
            if len(_rate_gates) >= _MAX_GATES:
                # Evict the least recently used *eligible* gate under pressure.
                for old_key, old_gate in list(_rate_gates.items()):
                    if _eligible_for_eviction(old_gate, now):
                        del _rate_gates[old_key]
                        break
                else:
                    raise TMSUnavailable("TMS client capacity reached; all gates are active or cooling down")
            gate = RateGate(last_used=now, min_gap=min_gap)
            _rate_gates[fingerprint] = gate
        elif gate.min_gap != min_gap:
            raise TMSUnavailable("Inconsistent rate policy for the same TMS key")
        gate.references += 1
        gate.last_used = now
        _rate_gates.move_to_end(fingerprint)
    try:
        yield gate
    finally:
        with _rate_gates_lock:
            gate.references -= 1
            gate.last_used = time.monotonic()
            # Entry cannot have been evicted while this lease was active.
            _rate_gates.move_to_end(fingerprint)


def parse_retry_after(value: str | None) -> float:
    """Return seconds for a valid delta or HTTP date; use 5s for invalid values."""
    if not value:
        return 5.0
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        seconds = None
    if seconds is not None:
        return seconds if math.isfinite(seconds) and seconds >= 0 else 5.0
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        seconds = (date - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, seconds) if math.isfinite(seconds) else 5.0
    except (TypeError, ValueError, OverflowError):
        return 5.0


class TMSClient:
    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        attempt_timeout: float = 12.0,
        total_timeout: float = 25.0,
        min_request_gap: float = 2.1,
        max_attempts: int = 4,
        *,
        allow_test_hosts: bool = False,
    ):
        for name, value in (("attempt_timeout", attempt_timeout),
                            ("total_timeout", total_timeout)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be a positive finite number")
        if (isinstance(min_request_gap, bool) or not isinstance(min_request_gap, (int, float))
                or not math.isfinite(min_request_gap) or min_request_gap < _MIN_GAP):
            raise ValueError("min_request_gap must be at least 2.1 seconds")
        if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or not 1 <= max_attempts <= 10:
            raise ValueError("max_attempts must be an integer from 1 to 10")

        if not isinstance(allow_test_hosts, bool):
            raise ValueError("allow_test_hosts must be a boolean")

        self.api_key = api_key if api_key is not None else os.getenv("TMS_API_KEY")
        if not isinstance(self.api_key, str) or not self.api_key.strip():
            raise ValueError("TMS API key is missing")
        selected_url = base_url if base_url is not None else os.getenv(
            "TMS_BASE_URL", "https://d2fx6o52qv8n2b.cloudfront.net"
        )
        if not isinstance(selected_url, str):
            raise ValueError("TMS base URL must be an HTTPS URL")
        try:
            parsed = urlsplit(selected_url)
            if (parsed.scheme.lower() != "https" or not parsed.hostname or
                    parsed.username is not None or parsed.password is not None or
                    parsed.query or parsed.fragment):
                raise ValueError
            port = parsed.port
            if not allow_test_hosts and (
                parsed.hostname != _OFFICIAL_HOST or port not in (None, 443)
                or parsed.path not in ("", "/")
            ):
                raise ValueError
        except ValueError:
            raise ValueError("TMS base URL must be the approved HTTPS origin, or an explicitly enabled HTTPS test host") from None
        self.base_url = selected_url.rstrip("/")
        self.attempt_timeout = float(attempt_timeout)
        self.total_timeout = float(total_timeout)
        self.min_request_gap = float(min_request_gap)
        self.max_attempts = max_attempts
        self.client = httpx.Client(
            timeout=self.attempt_timeout,
            follow_redirects=False,
            headers={"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"},
        )

    def _send_once(self, method, url, params, payload, headers, deadline):
        """Serialize per key; this lock is not FIFO and does not prioritize STOP.

        Hold the gate through the HTTP call; the next gap starts after completion.
        This avoids close sends even if a thread is paused before entering HTTPX.
        """
        with _lease_rate_gate(self.api_key, self.min_request_gap) as gate:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not gate.lock.acquire(timeout=min(remaining, threading.TIMEOUT_MAX)):
                raise TMSUnavailable("TMS deadline exceeded while waiting for dispatcher")
            try:
                # The registry enforces one policy for this key.
                while True:
                    now = time.monotonic()
                    last_gap_end = (
                        gate.last_completed + gate.min_gap
                        if gate.last_completed is not None else 0.0
                    )
                    ready_at = max(
                        gate.next_allowed,
                        gate.retry_after_until,
                        last_gap_end,
                    )
                    wait = ready_at - now

                    if wait <= 0:
                        break

                    if wait >= deadline - now:
                        raise TMSRateLimited(
                            "TMS request deferred beyond deadline",
                            retry_after=wait,
                        )

                    time.sleep(wait)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TMSUnavailable("TMS deadline exceeded before send")
                try:
                    response = self.client.request(
                        method, url, params=params, json=payload, headers=headers,
                        timeout=min(self.attempt_timeout, remaining),
                    )
                finally:
                    gate.last_completed = time.monotonic()
                    gate.next_allowed = gate.last_completed + gate.min_gap
                if (response.status_code == 429 or
                        (response.status_code == 503 and response.headers.get("Retry-After"))):
                    delay = parse_retry_after(response.headers.get("Retry-After"))
                    gate.retry_after_until = max(gate.retry_after_until, time.monotonic() + delay)
                return response
            finally:
                gate.lock.release()

    @staticmethod
    def _sleep_backoff(attempt: int, deadline: float) -> bool:
        delay = (2 ** (attempt - 1)) + random.uniform(0.0, 0.5)
        if time.monotonic() + delay >= deadline:
            return False
        time.sleep(delay)
        return True

    def request(self, method: str, path: str, params: dict | None = None,
                payload: dict | None = None, idempotency_key: str | None = None,
                total_timeout: float | None = None, *,
                return_result: bool = False) -> dict | TMSResponse:
        if not isinstance(return_result, bool):
            raise ValueError("return_result must be a boolean")
        method = method.upper()
        is_write = method not in ("GET", "HEAD")
        if is_write and (not isinstance(idempotency_key, str) or not idempotency_key.strip()):
            raise ValueError("Every TMS write requires an Idempotency-Key")
        if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
            raise ValueError("TMS path must be an absolute API path")
        if total_timeout is not None and (
            isinstance(total_timeout, bool) or not isinstance(total_timeout, (int, float))
            or not math.isfinite(total_timeout) or total_timeout <= 0
        ):
            raise ValueError("total_timeout must be a positive finite number")
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
        deadline = time.monotonic() + (total_timeout if total_timeout is not None else self.total_timeout)
        uncertain_write = False

        for attempt in range(1, self.max_attempts + 1):
            try:
                response = self._send_once(method, self.base_url + path, params, payload, headers, deadline)
            except (TMSUnavailable, TMSRateLimited):
                if uncertain_write:
                    raise TMSOutcomeUnknown("Earlier TMS write may have succeeded; reconcile") from None
                raise
            except httpx.TransportError:
                if is_write:
                    uncertain_write = True
                if attempt == self.max_attempts or not self._sleep_backoff(attempt, deadline):
                    if uncertain_write:
                        raise TMSOutcomeUnknown("TMS write outcome is unknown after a transport error") from None
                    raise TMSUnavailable("TMS read failed after a transport error") from None
                continue

            status = response.status_code
            if status == 429:
                delay = parse_retry_after(response.headers.get("Retry-After"))
                if attempt == self.max_attempts or time.monotonic() + delay >= deadline:
                    if uncertain_write:
                        raise TMSOutcomeUnknown("Earlier TMS write may have succeeded; retry was rate-limited")
                    raise TMSRateLimited("TMS rate limit reached", retry_after=delay)
                continue
            if status == 408 or status >= 500:
                if is_write:
                    uncertain_write = True
                if attempt == self.max_attempts or not self._sleep_backoff(attempt, deadline):
                    if uncertain_write:
                        raise TMSOutcomeUnknown("TMS write outcome is unknown after a server error")
                    raise TMSUnavailable(f"TMS read failed: HTTP {status}")
                continue
            if 400 <= status < 500:
                if uncertain_write:
                    raise TMSOutcomeUnknown("Earlier TMS write may have succeeded; later request was rejected")
                raise TMSRejected(f"TMS rejected request: HTTP {status}", status_code=status)
            if status == 202:
                if is_write:
                    raise TMSOutcomeUnknown("TMS accepted the write but has not confirmed completion")
                raise TMSUnavailable("TMS read is not yet complete")
            if not 200 <= status < 300:
                if is_write:
                    raise TMSOutcomeUnknown(f"Unexpected TMS write response: HTTP {status}")
                raise TMSUnavailable(f"Unexpected TMS read response: HTTP {status}")
            if not response.content:
                result = TMSResponse(status_code=status, body={}, body_present=False)
                return result if return_result else result.body
            try:
                result = response.json()
            except ValueError:
                if is_write:
                    raise TMSOutcomeUnknown("TMS write response was not valid JSON") from None
                raise TMSUnavailable("TMS returned invalid JSON") from None
            if not isinstance(result, dict):
                if is_write:
                    raise TMSOutcomeUnknown("TMS write response had an unexpected JSON shape")
                raise TMSUnavailable("TMS read response had an unexpected JSON shape")
            # A 2xx JSON body is not proof of a completed business action.
            transport = TMSResponse(status_code=status, body=result, body_present=True)
            return transport if return_result else transport.body
        raise TMSOutcomeUnknown("TMS write outcome is unknown") if uncertain_write else TMSUnavailable("TMS request failed")

    def get_ndr_page(self, page: int = 1, status: str = "open", per_page: int = 50) -> dict:
        return self.request("GET", "/v1/ndr", params={
            "status": status, "page": max(1, int(page)), "per_page": min(max(1, int(per_page)), 50)
        })

    def get_ndr_by_awb(self, awb: str) -> dict:
        return self.request("GET", "/v1/ndr", params={"awb": awb})

    def get_shipment(self, awb: str) -> dict:
        return self.request("GET", f"/v1/shipments/{quote(awb, safe='')}")

    def check_pincode(self, pincode: str | int) -> dict:
        return self.request("GET", f"/v1/pincodes/{quote(str(pincode), safe='')}")

    def schedule_reattempt(self, awb: str, date: str, slot: str, note: str,
                           idempotency_key: str, *, return_result: bool = False) -> dict | TMSResponse:
        return self.request("POST", f"/v1/shipments/{quote(awb, safe='')}/reattempt",
                            payload={"date": date, "slot": slot, "note": note},
                            idempotency_key=idempotency_key, return_result=return_result)

    def update_address(self, awb: str, line1: str, landmark: str, city: str,
                       pincode: str | int, idempotency_key: str, *,
                       return_result: bool = False) -> dict | TMSResponse:
        return self.request("POST", f"/v1/shipments/{quote(awb, safe='')}/address",
                            payload={"line1": line1, "landmark": landmark, "city": city, "pincode": str(pincode)},
                            idempotency_key=idempotency_key, return_result=return_result)

    def convert_to_prepaid(self, awb: str, idempotency_key: str, *,
                           return_result: bool = False) -> dict | TMSResponse:
        return self.request("POST", f"/v1/shipments/{quote(awb, safe='')}/payment-mode",
                            payload={"mode": "prepaid"}, idempotency_key=idempotency_key, return_result=return_result)

    def mark_rto(self, awb: str, reason: str, idempotency_key: str, *,
                 return_result: bool = False) -> dict | TMSResponse:
        return self.request("POST", f"/v1/shipments/{quote(awb, safe='')}/rto",
                            payload={"reason": reason}, idempotency_key=idempotency_key, return_result=return_result)

    def opt_out(self, awb: str, idempotency_key: str, *,
                return_result: bool = False) -> dict | TMSResponse:
        return self.request("POST", f"/v1/shipments/{quote(awb, safe='')}/opt-out",
                            payload={}, idempotency_key=idempotency_key, return_result=return_result)

    def register_webhook(self, url: str, idempotency_key: str, *,
                         return_result: bool = False) -> dict | TMSResponse:
        return self.request("POST", "/v1/webhooks", payload={"url": url},
                            idempotency_key=idempotency_key, return_result=return_result)

    def create_sandbox_ndr(self, reason_code: str, language: str, customer_name: str,
                           idempotency_key: str, *, return_result: bool = False) -> dict | TMSResponse:
        return self.request("POST", "/v1/sandbox/ndr",
                            payload={"reason_code": reason_code, "language": language, "customer_name": customer_name},
                            idempotency_key=idempotency_key, return_result=return_result)

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> TMSClient:
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

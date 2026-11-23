"""Повторы и circuit breaker для внешних сервисов (PRD §7.3, §7.4). Чистая логика без HTTP:
время и сон подменены, ошибки сервисов изображают httpx-исключения и `ServiceHTTPError`."""

import httpx
import pytest
import redis

from resilience import (
    CircuitBreaker,
    CircuitOpenError,
    Deadline,
    ServiceHTTPError,
    call_with_retries,
    check_status,
)

DELAYS = (1.0, 2.0)


class Clock:
    """Ручные часы: сон двигает время, как настоящий."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def flaky(*errors: Exception, result: str = "ok"):
    """Операция, которая по очереди бросает заданные ошибки, а потом возвращает результат."""
    queue = list(errors)
    calls: list[int] = []

    def operation() -> str:
        calls.append(1)
        if queue:
            raise queue.pop(0)
        return result

    operation.calls = calls  # type: ignore[attr-defined]
    return operation


def status_error(status: int, retry_after: float | None = None) -> ServiceHTTPError:
    return ServiceHTTPError(status, retry_after)


# --- повторы ---


def test_two_transient_errors_and_a_third_success():
    clock = Clock()
    operation = flaky(status_error(503), status_error(503))

    assert call_with_retries(operation, delays=DELAYS, sleep=clock.sleep) == "ok"

    assert len(operation.calls) == 3
    assert len(clock.sleeps) == 2


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(httpx.ReadTimeout("t"), id="timeout"),
        pytest.param(httpx.ConnectError("c"), id="connection"),
        pytest.param(status_error(429), id="429"),
        pytest.param(status_error(500), id="500"),
        pytest.param(status_error(503), id="503"),
    ],
)
def test_transient_errors_are_retried_until_the_attempts_run_out(error):
    clock = Clock()
    operation = flaky(error, error, error, error)

    with pytest.raises(type(error)):
        call_with_retries(operation, delays=DELAYS, sleep=clock.sleep)

    assert len(operation.calls) == 3


@pytest.mark.parametrize("status", [400, 401, 404, 422])
def test_client_errors_are_not_retried(status):
    clock = Clock()
    operation = flaky(status_error(status))

    with pytest.raises(ServiceHTTPError) as caught:
        call_with_retries(operation, delays=DELAYS, sleep=clock.sleep)

    assert caught.value.status == status
    assert len(operation.calls) == 1
    assert clock.sleeps == []


def test_delays_follow_the_table_with_a_spread_of_twenty_percent():
    delays = []
    for _ in range(200):
        clock = Clock()
        call_with_retries(
            flaky(status_error(503), status_error(503)),
            delays=DELAYS,
            sleep=clock.sleep,
        )
        delays.append(clock.sleeps)

    first = [pair[0] for pair in delays]
    second = [pair[1] for pair in delays]
    assert all(0.8 <= value <= 1.2 for value in first)
    assert all(1.6 <= value <= 2.4 for value in second)
    assert max(first) - min(first) > 0.1


def test_retry_after_raises_the_delay():
    clock = Clock()
    operation = flaky(status_error(429, retry_after=7))

    call_with_retries(operation, delays=DELAYS, sleep=clock.sleep)

    assert clock.sleeps[0] >= 7


def test_a_delay_that_does_not_fit_the_budget_stops_the_retries():
    clock = Clock()
    deadline = Deadline(1.5, clock=clock)
    operation = flaky(status_error(503), status_error(503), status_error(503))

    with pytest.raises(ServiceHTTPError):
        call_with_retries(
            operation, delays=DELAYS, sleep=clock.sleep, deadline=deadline
        )

    # Первая пауза (около 1 с) умещается в 1,5 с, вторая (около 2 с) уже нет.
    assert len(operation.calls) == 2
    assert len(clock.sleeps) == 1


def test_an_exhausted_budget_means_no_call_at_all():
    clock = Clock()
    deadline = Deadline(0, clock=clock)
    operation = flaky()

    with pytest.raises(TimeoutError):
        call_with_retries(
            operation, delays=DELAYS, sleep=clock.sleep, deadline=deadline
        )

    assert operation.calls == []


def test_the_deadline_reports_what_is_left():
    clock = Clock()
    deadline = Deadline(45, clock=clock)

    clock.now += 10

    assert deadline.remaining() == pytest.approx(35)
    assert not deadline.expired
    clock.now += 40
    assert deadline.remaining() == 0
    assert deadline.expired


def test_check_status_turns_an_error_response_into_an_exception():
    response = httpx.Response(429, headers={"Retry-After": "12"})

    with pytest.raises(ServiceHTTPError) as caught:
        check_status(response)

    assert caught.value.status == 429
    assert caught.value.retry_after == 12


def test_check_status_ignores_a_bad_retry_after():
    response = httpx.Response(503, headers={"Retry-After": "soon"})

    with pytest.raises(ServiceHTTPError) as caught:
        check_status(response)

    assert caught.value.retry_after is None


def test_check_status_passes_a_good_response():
    check_status(httpx.Response(200))


# --- circuit breaker ---


@pytest.fixture
def clock():
    return Clock()


def breaker_on(client, clock, name="svc") -> CircuitBreaker:
    return CircuitBreaker(name, client=client, clock=clock)


def fail(breaker: CircuitBreaker, times: int) -> None:
    for _ in range(times):
        assert breaker.allow()
        breaker.failure()


def test_five_failures_in_a_row_open_the_breaker(clock):
    breaker = breaker_on(None, clock)

    fail(breaker, 4)
    assert breaker.allow()
    breaker.failure()

    assert not breaker.allow()
    assert breaker.state == "open"


def test_a_success_resets_the_failure_count(clock):
    breaker = breaker_on(None, clock)

    fail(breaker, 4)
    breaker.success()
    fail(breaker, 4)

    assert breaker.allow()
    assert breaker.state == "closed"


def test_after_thirty_seconds_exactly_one_probe_goes_through(clock):
    breaker = breaker_on(None, clock)
    fail(breaker, 5)

    clock.now += 29
    assert not breaker.allow()
    clock.now += 2

    assert breaker.allow()
    assert not breaker.allow()
    assert breaker.state == "half_open"


def test_a_successful_probe_closes_the_breaker(clock):
    breaker = breaker_on(None, clock)
    fail(breaker, 5)
    clock.now += 31
    assert breaker.allow()

    breaker.success()

    assert breaker.allow()
    assert breaker.allow()
    assert breaker.state == "closed"


def test_a_failed_probe_opens_the_breaker_again_for_thirty_seconds(clock):
    breaker = breaker_on(None, clock)
    fail(breaker, 5)
    clock.now += 31
    assert breaker.allow()

    breaker.failure()

    assert not breaker.allow()
    clock.now += 29
    assert not breaker.allow()
    clock.now += 2
    assert breaker.allow()


def test_breakers_of_different_services_are_independent(clock):
    luna6 = breaker_on(None, clock, "luna6")
    llm = breaker_on(None, clock, "llm")

    fail(luna6, 5)

    assert not luna6.allow()
    assert llm.allow()


def test_state_is_shared_between_processes_through_redis(clock):
    from deps import job_queue

    first = breaker_on(job_queue.client, clock, "shared")
    second = breaker_on(job_queue.client, clock, "shared")

    fail(first, 5)

    assert not second.allow()
    clock.now += 31
    assert second.allow()
    assert not first.allow()


def test_without_redis_each_process_keeps_the_state_locally(clock):
    class BrokenRedis:
        def __getattr__(self, name):
            def fail_call(*args, **kwargs):
                raise redis.ConnectionError("down")

            return fail_call

    breaker = breaker_on(BrokenRedis(), clock)

    fail(breaker, 5)

    assert not breaker.allow()
    clock.now += 31
    assert breaker.allow()
    breaker.success()
    assert breaker.allow()


def test_transitions_are_logged(clock, caplog):
    breaker = breaker_on(None, clock, "luna6")

    with caplog.at_level("INFO", logger="resilience"):
        fail(breaker, 5)
        clock.now += 31
        breaker.allow()
        breaker.success()

    assert [record.getMessage() for record in caplog.records] == [
        "circuit breaker luna6: открыт",
        "circuit breaker luna6: полуоткрыт",
        "circuit breaker luna6: закрыт",
    ]


# --- повторы вместе с автоматом ---


def test_an_open_breaker_stops_the_call_before_it_is_made(clock):
    breaker = breaker_on(None, clock)
    fail(breaker, 5)
    operation = flaky()

    with pytest.raises(CircuitOpenError):
        call_with_retries(operation, delays=DELAYS, sleep=clock.sleep, breaker=breaker)

    assert operation.calls == []


def test_every_failed_attempt_counts_for_the_breaker(clock):
    breaker = breaker_on(None, clock)
    # Три неудачные попытки одного вызова и две следующие открывают автомат на пятой.
    for _ in range(2):
        try:
            call_with_retries(
                flaky(*[status_error(503)] * 3),
                delays=DELAYS,
                sleep=clock.sleep,
                breaker=breaker,
            )
        except (ServiceHTTPError, CircuitOpenError):
            pass

    assert breaker.state == "open"


def test_a_client_error_is_not_a_failure_of_the_service(clock):
    breaker = breaker_on(None, clock)

    for _ in range(10):
        with pytest.raises(ServiceHTTPError):
            call_with_retries(
                flaky(status_error(400)),
                delays=DELAYS,
                sleep=clock.sleep,
                breaker=breaker,
            )

    assert breaker.state == "closed"


def test_a_success_through_the_wrapper_resets_the_breaker(clock):
    breaker = breaker_on(None, clock)
    fail(breaker, 4)

    call_with_retries(flaky(), delays=DELAYS, sleep=clock.sleep, breaker=breaker)
    fail(breaker, 4)

    assert breaker.state == "closed"

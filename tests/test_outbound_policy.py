"""Holiday, timezone, hours, consent, frequency, dispatch recheck, kill switch, idempotency."""
import threading

import pytest

FIXTURE_EXPECTATIONS = {
    "fx_consent_missing": "CONSENT_MISSING",
    "fx_consent_revoked": "CONSENT_REVOKED",
    "fx_suppressed": "SUPPRESSED_OPT_OUT",
    "fx_tz_unknown": "TZ_UNKNOWN",
    "fx_outside_hours": "OUTSIDE_CONTACT_HOURS",
    "fx_frequency": "FREQUENCY_LIMIT",
    "fx_recent_conversation": "RECENT_CONVERSATION",
    "fx_duplicate": "DUPLICATE_REQUEST",
    "fx_holiday_hold": "HOLIDAY_HOLD",
}


@pytest.mark.parametrize("fixture_id,reason", FIXTURE_EXPECTATIONS.items())
def test_denied_fixtures_never_dial(h, fixture_id, reason):
    status, job = h.simulate(fixture_id, f"t-{fixture_id}")
    assert status == 200 and job["status"] == "denied" and job["reason_code"] == reason
    assert h.rt.dialer.placed == []
    assert not any(r["event"] == "dial" for r in h.sink.records)


def test_thanksgiving_hold_uses_recipient_local_date(h):
    # 00:30 Friday in New York is still 23:30 Thursday (Thanksgiving) in Chicago.
    held = h.preview("ct_holiday_17", at="2026-11-27T00:30:00-05:00")
    assert "HOLIDAY_HOLD" in held["reason_codes"]
    # ...while for a New York recipient at that instant the holiday is over (only hours apply).
    ny = h.preview("ct_holiday_10", at="2026-11-27T00:30:00-05:00")
    assert ny["reason_codes"] == ["OUTSIDE_CONTACT_HOURS"]
    friday = h.preview("ct_holiday_10", at="2026-11-27T11:00:00-05:00")
    assert friday["allowed"] is True


def test_contact_hours_are_recipient_local(h):
    # 10:00 Eastern is 07:00 Pacific
    assert h.preview("ct_pacific_06", at="2026-11-23T10:00:00-05:00")["reason_code"] == "OUTSIDE_CONTACT_HOURS"
    assert h.preview("ct_pacific_06", at="2026-11-23T13:00:00-05:00")["allowed"] is True


def test_unknown_timezone_gives_a_reason(h):
    result = h.preview("ct_notz_05", at="2026-11-23T12:00:00-05:00")
    assert result["allowed"] is False and result["reason_code"] == "TZ_UNKNOWN"
    assert result["recipient_local_time"] is None


def test_holiday_list_is_configuration_not_code():
    from tests.conftest import Harness
    harness = Harness(outbound={"holiday_holds": []})
    assert harness.preview("ct_holiday_10", at="2026-11-26T11:00:00-05:00")["allowed"] is True
    harness.rt.close()


def test_policy_is_rechecked_at_dispatch(h):
    status, job = h.simulate("fx_dispatch_recheck", "t-dispatch-1")
    assert [c["allowed"] for c in job["checks"]] == [True, False]
    assert job["denied_at"] == "dispatch" and job["reason_code"] == "OUTSIDE_CONTACT_HOURS"
    assert h.rt.dialer.placed == []


def test_kill_switch_flipped_between_queue_and_dispatch_stops_the_call(h):
    h.rt.outbound.before_dispatch = lambda job_id: h.rt.store.set_kill_switch(True)
    status, job = h.simulate("fx_approved_lab", "t-kill-1")
    assert job["status"] == "denied" and job["denied_at"] == "dispatch" and job["reason_code"] == "KILL_SWITCH"
    assert h.rt.dialer.placed == []


def test_kill_switch_endpoint(h):
    assert h.call("POST", "/v1/admin/kill-switch", {"engaged": True})[0] == 200
    assert h.preview("ct_lab_01", at="2026-11-23T10:30:00-05:00")["reason_code"] == "KILL_SWITCH"
    h.call("POST", "/v1/admin/kill-switch", {"engaged": False})
    assert h.preview("ct_lab_01", at="2026-11-23T10:30:00-05:00")["allowed"] is True


def test_upstream_timeout_is_marked_simulated(h):
    status, job = h.simulate("fx_upstream_timeout", "t-timeout-1")
    assert job["status"] == "failed" and job["reason_code"] == "UPSTREAM_TIMEOUT"
    dial = [r for r in h.sink.records if r["event"] == "dial"]
    assert dial and dial[0]["simulated"] is True and dial[0]["sim_fault"] == "upstream_timeout"


def test_replay_with_same_key_cannot_create_a_second_call(h):
    first = h.simulate("fx_approved_lab", "same-key-0001")[1]
    second = h.simulate("fx_approved_lab", "same-key-0001")[1]
    assert first["status"] == "completed" and second["replayed"] is True
    assert second["job_id"] == first["job_id"]
    assert len(h.rt.dialer.placed) == 1
    assert sum(r["event"] == "dial" for r in h.sink.records) == 1


def test_concurrent_replays_dial_once(h):
    results = []
    threads = [threading.Thread(target=lambda: results.append(h.simulate("fx_approved_lab", "race-key-0001")[1]))
               for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(h.rt.dialer.placed) == 1
    assert len({r["job_id"] for r in results}) == 1


def test_same_key_for_another_fixture_is_rejected(h):
    h.simulate("fx_approved_lab", "shared-key-001")
    status, body = h.simulate("fx_voicemail", "shared-key-001")
    assert status == 409


def test_unknown_fixture_and_bad_key(h):
    assert h.simulate("fx_nope", "valid-key-001")[0] == 404
    assert h.simulate("fx_approved_lab", "x")[0] == 400

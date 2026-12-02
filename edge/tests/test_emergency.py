import pytest

from semaphor_edge.emergency import EmergencyParams, ProximityDetector

P = EmergencyParams(road="N", enter_dbm=-60, exit_dbm=-72, lost_s=3, max_hold_s=30, alpha=0.5)


def feed(det, rssis, start=0.0, dt=0.1):
    t = start
    for r in rssis:
        det.observe(r, t)
        t = round(t + dt, 6)
    return t


def test_far_phone_does_not_request():
    det = ProximityDetector(P)
    t = feed(det, [-80] * 20)
    assert not det.active(t)
    assert det.requested_group(t) is None


def test_near_phone_requests_its_group():
    det = ProximityDetector(P)
    t = feed(det, [-55] * 5)
    assert det.active(t)
    assert det.requested_group(t) == "A"  # N pertence à via A
    det_b = ProximityDetector(EmergencyParams(road="L"))
    det_b.observe(-50, 0.0)
    assert det_b.requested_group(0.0) == "B"


def test_isolated_spike_is_smoothed_out():
    det = ProximityDetector(P)
    t = feed(det, [-85] * 10 + [-40])  # média: 0,5 × -40 + 0,5 × -85 = -62,5
    assert not det.active(t)


def test_hysteresis_keeps_request_between_thresholds():
    det = ProximityDetector(P)
    t = feed(det, [-55] * 5)
    assert det.active(t)
    t = feed(det, [-68] * 20, start=t)  # abaixo da entrada, acima da saída
    assert det.active(t)
    t = feed(det, [-80] * 5, start=t)
    assert not det.active(t)
    t = feed(det, [-68] * 20, start=t)  # voltar ao meio não religa
    assert not det.active(t)


def test_lost_signal_ends_request():
    det = ProximityDetector(P)
    t = feed(det, [-50] * 5)
    assert det.active(t + 2.9)
    assert not det.active(t + 3.5)
    assert det.smoothed is None  # a média recomeça no próximo anúncio


def test_request_is_capped_and_latched_until_phone_leaves():
    det = ProximityDetector(P)
    det.observe(-50, 0.0)
    for t in range(1, 30):
        det.observe(-50, float(t))
        assert det.requested_group(float(t)) == "A"
    det.observe(-50, 30.0)
    assert det.requested_group(30.0) is None  # passou de max_hold_s
    for t in range(31, 41):
        det.observe(-50, float(t))
        assert det.active(float(t)) and det.requested_group(float(t)) is None  # travado
    assert not det.active(44.0)  # celular sumiu
    det.observe(-50, 45.0)
    assert det.requested_group(45.0) == "A"  # novo pedido


@pytest.mark.parametrize(
    "kwargs",
    [
        {"road": "X"},
        {"name": ""},
        {"enter_dbm": -70, "exit_dbm": -60},
        {"lost_s": 0},
        {"max_hold_s": -1},
        {"alpha": 0},
    ],
)
def test_invalid_params(kwargs):
    with pytest.raises(ValueError):
        EmergencyParams(**kwargs)

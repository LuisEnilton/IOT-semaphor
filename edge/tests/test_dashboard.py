"""Painel web (run --painel): estado, linha do tempo e servidor HTTP, sem câmera nem MQTT."""

import json
import logging
import urllib.request

import pytest

from semaphor_edge.dashboard import DashboardServer, DashboardState, EventLogHandler
from semaphor_edge.emergency import EmergencyParams, ProximityDetector
from semaphor_edge.phases import Phase, PhaseController, Timing
from semaphor_edge.policy import QueueParams, QueuePolicy
from semaphor_edge.traffic import BackgroundCounter

T = Timing(green_s=5, yellow_s=2, all_red_s=1)


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def make_state(clock=None):
    return DashboardState("cruzamento1", T, clock=clock or Clock(), wall=lambda: 0.0)


def test_snapshot_phase_and_remaining_time():
    clock = Clock()
    st = make_state(clock)
    ctrl = PhaseController(0.0, T, start=Phase.A_GREEN)
    clock.t = 2.0
    st.update_control(2.0, ctrl, last_sent_at=1.5)
    c = st.snapshot()["control"]
    assert c["phase"] == "A_GREEN" and c["kind"] == "green" and c["group"] == "A"
    assert c["elapsed"] == 2.0 and c["duration"] == 5 and not c["holding"]
    assert c["roads"]["N"] == "green" and c["heartbeat_age"] == 0.5
    ctrl.set_priority("A")  # ambulância: verde segurado, sem duração
    st.update_control(3.0, ctrl)
    c = st.snapshot()["control"]
    assert c["holding"] and c["duration"] is None and c["priority"] == "A"
    json.dumps(st.snapshot())  # tudo serializável


def test_esp32_following_only_when_state_matches_command():
    st = make_state()
    ctrl = PhaseController(0.0, T, start=Phase.B_GREEN)
    st.update_control(0.0, ctrl)
    st.set_esp32_online(True)
    st.set_esp32_state("remote", dict(ctrl.roads))
    assert st.snapshot()["esp32"]["following"]
    st.set_esp32_state("local", dict(ctrl.roads))
    assert not st.snapshot()["esp32"]["following"]


def test_queue_decision_explains_green():
    st = make_state()
    policy = QueuePolicy(
        type("C", (), {"counts": lambda self: {"N": 2, "S": 1, "L": 5, "O": 0}})(),
        QueueParams(2, 12, 4),
    )
    st.attach_policy(policy, "simulado", lambda: {"N": 2, "S": 1, "L": 5, "O": 0})
    assert policy("A") == 8
    st.update_control(0.0, PhaseController(0.0, T, start=Phase.A_GREEN))
    snap = st.snapshot()
    assert snap["decision"] == {
        "group": "A",
        "queues": {"N": 2, "S": 1},
        "green": 8,
        "fallback": None,
        "min": 2,
        "max": 12,
        "sec_per_vehicle": 4,
    }
    assert snap["queue"]["counts"]["L"] == 5 and snap["queue"]["source"] == "simulado"


def test_queue_decision_fallback_and_stale_camera():
    clock = Clock()
    st = make_state(clock)
    policy = QueuePolicy(BackgroundCounter(lambda: ({}, None)), QueueParams(2, 12, 4), 5.0)
    st.attach_policy(policy, "câmera")
    assert policy("B") == 5.0
    snap = st.snapshot()
    assert snap["decision"]["fallback"] and snap["queue"]["stale"]  # nunca leu
    st.set_camera({"N": 1, "L": 0, "S": 0, "O": 0}, 900.0, b"\xff\xd8jpeg")
    assert not st.snapshot()["queue"]["stale"] and st.snapshot()["camera"]
    clock.t = 6.0  # leitura velha
    assert st.snapshot()["queue"]["stale"]


def test_ambulance_states_and_rssi_history():
    p = EmergencyParams(road="L", enter_dbm=-60, exit_dbm=-72, lost_s=3, max_hold_s=10, alpha=1)
    det = ProximityDetector(p)
    clock = Clock()
    st = make_state(clock)
    st.attach_emergency(det)
    ctrl = PhaseController(0.0, T)

    def at(t, rssi=None):
        clock.t = t
        if rssi is not None:
            det.observe(rssi, t)
        st.update_control(t, ctrl)
        return st.snapshot()["emergency"]

    assert at(0.0)["state"] == "sem_sinal"
    assert at(1.0, -80)["state"] == "longe"
    e = at(2.0, -55)
    assert e["state"] == "prioridade" and e["group"] == "B" and e["hold_elapsed"] == 0.0
    for t in range(3, 13):
        e = at(float(t), -55)
    assert e["state"] == "expirou" and e["hold_elapsed"] == 10.0  # chegou a max_hold_s
    hist = e["history"]
    assert hist[-1] == [0.0, -55.0] and hist[0][0] < 0 and len(hist) >= 10


def test_log_handler_feeds_timeline():
    st = make_state()
    handler = EventLogHandler(st)
    log = logging.getLogger("semaphor_edge")
    log.addHandler(handler)
    try:
        log.warning("EMERGÊNCIA: prioridade para a via B (L/O)")
        logging.getLogger("picamera2").warning("ignorado")
    finally:
        log.removeHandler(handler)
    events = st.snapshot()["events"]
    assert (
        len(events) == 1 and events[0]["level"] == "warning" and "EMERGÊNCIA" in events[0]["text"]
    )


@pytest.fixture
def server():
    st = make_state()
    st.update_control(0.0, PhaseController(0.0, T, start=Phase.A_GREEN))
    st.set_camera({"N": 0, "L": 0, "S": 0, "O": 0}, 10.0, b"\xff\xd8quadro")
    srv = DashboardServer(st, "127.0.0.1", 0)
    srv.start()
    yield f"http://127.0.0.1:{srv.port}"
    srv.stop()


def test_http_page_state_and_camera(server):
    with urllib.request.urlopen(server + "/", timeout=5) as r:
        assert r.headers["Content-Type"].startswith("text/html")
        assert "Semáforo inteligente" in r.read().decode()
    with urllib.request.urlopen(server + "/api/estado", timeout=5) as r:
        data = json.loads(r.read())
        assert data["id"] == "cruzamento1" and data["control"]["phase"] == "A_GREEN"
    with urllib.request.urlopen(server + "/camera.mjpg", timeout=5) as r:
        assert r.headers["Content-Type"].startswith("multipart/x-mixed-replace")
        assert b"\xff\xd8quadro" in r.read(65)  # cabeçalho da parte (57 bytes) + quadro (8)


def test_http_unknown_path_is_404(server):
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(server + "/nada", timeout=5)
    assert e.value.code == 404

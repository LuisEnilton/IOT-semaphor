import pytest

from semaphor_edge.phases import Phase, PhaseController, Timing, roads_for, start_phase_for
from semaphor_edge.protocol import has_conflict


def run_cycle(ctrl: PhaseController, until: float, dt: float = 0.05):
    """Simula o loop e devolve [(instante, fase)] a cada troca."""
    t, changes = 0.0, [(0.0, ctrl.phase)]
    while t < until:
        t = round(t + dt, 6)
        if ctrl.update(t):
            changes.append((t, ctrl.phase))
    return changes


def test_no_phase_has_conflict():
    for phase in Phase:
        assert not has_conflict(roads_for(phase)), phase


def test_cycle_order_and_durations():
    ctrl = PhaseController(0.0, Timing(green_s=5, yellow_s=2, all_red_s=1))
    changes = run_cycle(ctrl, 17.5)
    assert [p for _, p in changes] == [
        Phase.RED_AFTER_B,
        Phase.A_GREEN,
        Phase.A_YELLOW,
        Phase.RED_AFTER_A,
        Phase.B_GREEN,
        Phase.B_YELLOW,
        Phase.RED_AFTER_B,
        Phase.A_GREEN,
    ]
    times = [t for t, _ in changes]
    assert times == pytest.approx([0, 1, 6, 8, 9, 14, 16, 17])


def test_green_always_followed_by_yellow_then_all_red():
    ctrl = PhaseController(0.0)
    seq = [p for _, p in run_cycle(ctrl, 100)]
    for prev, nxt in zip(seq, seq[1:], strict=False):
        if prev in (Phase.A_GREEN, Phase.B_GREEN):
            assert nxt in (Phase.A_YELLOW, Phase.B_YELLOW)
        if prev in (Phase.A_YELLOW, Phase.B_YELLOW):
            assert roads_for(nxt) == dict.fromkeys(roads_for(nxt), "red")


def test_advances_at_most_one_phase_per_update():
    ctrl = PhaseController(0.0)
    assert ctrl.update(1000.0)  # loop atrasou muito
    assert ctrl.phase is Phase.A_GREEN  # não pulou direto para outra fase


def test_green_policy_sets_green_duration_per_group():
    ctrl = PhaseController(0.0, Timing(), green_policy=lambda g: 3.0 if g == "A" else 7.0)
    changes = dict((p, t) for t, p in run_cycle(ctrl, 15))
    assert changes[Phase.A_YELLOW] - changes[Phase.A_GREEN] == pytest.approx(3.0)
    assert changes[Phase.B_YELLOW] - changes[Phase.B_GREEN] == pytest.approx(7.0)


def test_invalid_timing_rejected():
    with pytest.raises(ValueError):
        Timing(green_s=0)
    with pytest.raises(ValueError):
        PhaseController(0.0, green_policy=lambda _g: -1, start=Phase.RED_AFTER_B).update(2.0)


@pytest.mark.parametrize(
    ("roads", "expected"),
    [
        (None, Phase.RED_AFTER_B),
        ({"N": "red", "S": "red", "L": "red", "O": "red"}, Phase.RED_AFTER_B),
        ({"N": "green", "S": "green", "L": "red", "O": "red"}, Phase.A_YELLOW),
        ({"N": "red", "S": "red", "L": "yellow", "O": "yellow"}, Phase.B_YELLOW),
        ({"N": "flash_yellow", "L": "flash_yellow"}, Phase.RED_AFTER_B),
    ],
)
def test_start_phase_never_cuts_green(roads, expected):
    assert start_phase_for(roads) is expected


# --- Prioridade (veículo de emergência) ---

T = Timing(green_s=5, yellow_s=2, all_red_s=1)
GREENS = (Phase.A_GREEN, Phase.B_GREEN)
YELLOWS = (Phase.A_YELLOW, Phase.B_YELLOW)
ALL_RED_PHASES = (Phase.RED_AFTER_A, Phase.RED_AFTER_B)


def run_until(ctrl: PhaseController, t: float, until: float, dt: float = 0.05):
    """Avança o relógio e devolve (instante final, fases visitadas)."""
    seen = []
    while t < until:
        t = round(t + dt, 6)
        if ctrl.update(t):
            seen.append(ctrl.phase)
    return t, seen


def test_priority_holds_own_green():
    ctrl = PhaseController(0.0, T, start=Phase.A_GREEN)
    ctrl.set_priority("A")
    t, seen = run_until(ctrl, 0.0, 60.0)
    assert seen == [] and ctrl.phase is Phase.A_GREEN and ctrl.holding


def test_priority_cuts_other_green_through_yellow_and_all_red():
    ctrl = PhaseController(0.0, T, start=Phase.B_GREEN)
    t, _ = run_until(ctrl, 0.0, 1.0)
    ctrl.set_priority("A")
    t, seen = run_until(ctrl, t, 20.0)
    assert seen == [Phase.B_YELLOW, Phase.RED_AFTER_B, Phase.A_GREEN]
    assert ctrl.holding


@pytest.mark.parametrize(
    ("start", "expected"),
    [
        (Phase.B_YELLOW, [Phase.RED_AFTER_B, Phase.A_GREEN]),
        (Phase.RED_AFTER_B, [Phase.A_GREEN]),
        # A já estava fechando: termina o amarelo e o vermelho geral e volta para A
        (Phase.A_YELLOW, [Phase.RED_AFTER_A, Phase.A_GREEN]),
        (Phase.RED_AFTER_A, [Phase.A_GREEN]),
    ],
)
def test_priority_from_yellow_and_all_red_reaches_requested_green(start, expected):
    ctrl = PhaseController(0.0, T, start=start)
    ctrl.set_priority("A")
    _, seen = run_until(ctrl, 0.0, 20.0)
    assert seen == expected


def test_yellow_and_all_red_keep_full_duration_under_priority():
    ctrl = PhaseController(0.0, T, start=Phase.B_YELLOW)
    ctrl.set_priority("A")
    assert not ctrl.update(1.99)  # amarelo não é encurtado
    assert ctrl.update(2.0) and ctrl.phase is Phase.RED_AFTER_B
    assert not ctrl.update(2.99)
    assert ctrl.update(3.0) and ctrl.phase is Phase.A_GREEN


def test_release_after_priority_green_resumes_cycle_with_other_group():
    ctrl = PhaseController(0.0, T, start=Phase.RED_AFTER_B, priority="A")
    t, _ = run_until(ctrl, 0.0, 30.0)
    assert ctrl.phase is Phase.A_GREEN
    ctrl.set_priority(None)
    _, seen = run_until(ctrl, t, t + 10.0)
    assert seen[:3] == [Phase.A_YELLOW, Phase.RED_AFTER_A, Phase.B_GREEN]


def test_release_keeps_normal_green_if_it_was_not_over():
    ctrl = PhaseController(0.0, T, start=Phase.A_GREEN)
    ctrl.set_priority("A")
    assert not ctrl.update(2.0)
    ctrl.set_priority(None)
    assert not ctrl.update(4.9)  # devolve os 5 s normais do verde
    assert ctrl.update(5.0) and ctrl.phase is Phase.A_YELLOW


def test_invalid_priority_group():
    with pytest.raises(ValueError):
        PhaseController(0.0).set_priority("N")


def test_random_priority_never_breaks_safety():
    """Com a prioridade mudando ao acaso: sem conflito A × B, todo verde termina num amarelo
    do mesmo grupo com duração cheia, seguido de vermelho geral com duração cheia."""
    import random

    rng = random.Random(42)
    ctrl = PhaseController(0.0, T)
    t, entered = 0.0, 0.0
    prev = ctrl.phase
    for _ in range(40_000):
        t = round(t + 0.05, 6)
        if rng.random() < 0.01:
            ctrl.set_priority(rng.choice([None, None, "A", "B"]))
        if not ctrl.update(t):
            assert not has_conflict(ctrl.roads)
            continue
        cur, spent = ctrl.phase, t - entered
        assert not has_conflict(ctrl.roads)
        if prev in GREENS:
            assert cur is (Phase.A_YELLOW if prev is Phase.A_GREEN else Phase.B_YELLOW)
        if prev in YELLOWS:
            assert cur in ALL_RED_PHASES
            assert spent == pytest.approx(T.yellow_s, abs=0.06)
        if prev in ALL_RED_PHASES:
            assert cur in GREENS
            assert spent == pytest.approx(T.all_red_s, abs=0.06)
        prev, entered = cur, t

"""Visão: delimitação automática das vias e contagem, numa maquete sintética desenhada aqui.

A maquete imita a real (docs/visao-viabilidade.md): pista clara e lisa, quadras escuras com
hachura, tracejado no meio das vias e fundo escuro em volta.
"""

import numpy as np
import pytest

cv2 = pytest.importorskip("cv2")

from semaphor_edge.lanes import ascii_text, detect_layout, draw_layout, road_for_angle  # noqa: E402
from semaphor_edge.protocol import ROADS  # noqa: E402
from semaphor_edge.vision import (  # noqa: E402
    Calibration,
    LaneCounter,
    Smoother,
    YoloLaneCounter,
    car_boxes,
    count_boxes,
    draw_calibration,
    draw_counts,
    draw_live_counts,
    lane_capacity,
)

W, H = 640, 480
X1, X2 = 235, 405  # via vertical (N/S)
Y1, Y2 = 155, 325  # via horizontal (L/O)
MARGIN = 12  # fundo escuro em volta do papel
CAR_LEN, CAR_W = 112, 56


def maquete(seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    img = np.empty((H, W, 3), np.uint8)
    img[:] = (55, 20, 50)  # fundo roxo escuro
    img[MARGIN : H - MARGIN, MARGIN : W - MARGIN] = (185, 192, 178)  # papel/pista
    for ys, xs in [
        (slice(MARGIN, Y1), slice(MARGIN, X1)),
        (slice(MARGIN, Y1), slice(X2, W - MARGIN)),
        (slice(Y2, H - MARGIN), slice(MARGIN, X1)),
        (slice(Y2, H - MARGIN), slice(X2, W - MARGIN)),
    ]:  # quadras hachuradas: escuras e com muita textura
        blk = img[ys, xs]
        noise = rng.normal(65, 28, blk.shape[:2])
        blk[:] = np.clip(noise, 0, 255).astype(np.uint8)[..., None]
    cx, cy = (X1 + X2) // 2, (Y1 + Y2) // 2
    for t in range(MARGIN + 10, Y1 - 15, 40):  # tracejado N e S
        cv2.rectangle(img, (cx - 2, t), (cx + 2, t + 20), (70, 80, 60), -1)
        cv2.rectangle(img, (cx - 2, H - t - 20), (cx + 2, H - t), (70, 80, 60), -1)
    for t in range(MARGIN + 10, X1 - 15, 40):  # tracejado O e L
        cv2.rectangle(img, (t, cy - 2), (t + 20, cy + 2), (70, 80, 60), -1)
        cv2.rectangle(img, (W - t - 20, cy - 2), (W - t, cy + 2), (70, 80, 60), -1)
    noise = rng.normal(0, 2, img.shape)
    return np.clip(img + noise, 0, 255).astype(np.uint8)


def car(img: np.ndarray, center, vertical: bool, color=(40, 40, 210)) -> None:
    """Carrinho visto de cima: carroceria colorida com para-brisa e vidro traseiro escuros."""
    cx, cy = center
    hl, hw = (CAR_W // 2, CAR_LEN // 2) if vertical else (CAR_LEN // 2, CAR_W // 2)
    cv2.rectangle(img, (cx - hl, cy - hw), (cx + hl, cy + hw), color, -1)
    if vertical:
        for oy in (-hw + 10, hw - 25):
            cv2.rectangle(
                img, (cx - hl + 6, cy + oy), (cx + hl - 6, cy + oy + 15), (30, 30, 30), -1
            )
    else:
        for ox in (-hl + 10, hl - 25):
            cv2.rectangle(
                img, (cx + ox, cy - hw + 6), (cx + ox + 15, cy + hw - 6), (30, 30, 30), -1
            )


# Faixas de chegada (mão direita): N à esquerda, S à direita, L em cima, O embaixo.
CX, CY = (X1 + X2) // 2, (Y1 + Y2) // 2
IN_N, OUT_N = (CX - 42, Y1 - 70), (CX + 42, Y1 - 70)
IN_O = (X1 - 70, CY + 42)
IN_L = (X2 + 70, CY - 42)


@pytest.fixture(scope="module")
def calib() -> Calibration:
    img = maquete()
    layout = detect_layout(img)
    assert layout.ok, layout.reason
    return Calibration.from_layout(layout, img)


def test_finds_four_roads_with_corners():
    layout = detect_layout(maquete())
    assert layout.ok, layout.reason
    assert sorted(layout.arms) == sorted(ROADS)
    expected = np.array([(X1, Y1), (X2, Y1), (X1, Y2), (X2, Y2)], float)
    for p in expected:  # cada quina a poucos pixels (a janela de textura recua a borda ~5 px)
        assert np.linalg.norm(layout.corners - p, axis=1).min() < 10
    for arm in layout.arms.values():
        assert arm.dashes >= 2  # linha central pelo tracejado
        assert 150 < arm.width < 190


def test_labels_and_incoming_lane_follow_right_hand_traffic():
    layout = detect_layout(maquete())
    c = layout.corners.mean(axis=0)
    mid = {r: a.incoming.mean(axis=0) for r, a in layout.arms.items()}
    assert mid["N"][1] < c[1] and mid["N"][0] < c[0]  # braço de cima, metade esquerda
    assert mid["S"][1] > c[1] and mid["S"][0] > c[0]  # braço de baixo, metade direita
    assert mid["L"][0] > c[0] and mid["L"][1] < c[1]  # braço da direita, metade de cima
    assert mid["O"][0] < c[0] and mid["O"][1] > c[1]  # braço da esquerda, metade de baixo
    for arm in layout.arms.values():  # direção aponta para o cruzamento
        assert (c - arm.center) @ arm.direction > 0


def test_rotation_relabels_roads():
    up = np.array([0.0, -1.0])
    assert road_for_angle(up) == "N"
    assert road_for_angle(np.array([1.0, 0.0])) == "L"
    assert road_for_angle(up, rotation_deg=90) == "O"  # câmera girada 90° no sentido horário
    rotated = detect_layout(maquete(), rotation_deg=90)
    plain = detect_layout(maquete())
    assert rotated.ok
    np.testing.assert_allclose(rotated.arms["O"].incoming, plain.arms["N"].incoming)


def test_refuses_image_without_crossing():
    blank = np.full((H, W, 3), 180, np.uint8)
    layout = detect_layout(blank)
    assert not layout.ok and layout.reason
    draw_layout(blank, layout)  # a imagem de conferência sai mesmo na recusa


def test_empty_maquete_counts_zero(calib):
    counts, _ = LaneCounter(calib).count(maquete(seed=1))
    assert counts == dict.fromkeys(ROADS, 0)


def test_counts_cars_only_in_incoming_lanes(calib):
    img = maquete(seed=2)
    car(img, IN_N, vertical=True)
    car(img, OUT_N, vertical=True, color=(200, 90, 30))  # faixa de saída: não conta
    car(img, (CX, CY), vertical=False)  # no meio do cruzamento: não conta
    car(img, IN_L, vertical=False, color=(235, 235, 235))  # carro branco
    counts, fg = LaneCounter(calib).count(img)
    assert counts == {"N": 1, "L": 1, "S": 0, "O": 0}
    out = draw_counts(img, calib, counts, fg)
    assert out.shape == img.shape
    live = draw_live_counts(img, calib, counts, fg, ms=35)
    assert live.shape[1] == img.shape[1] and live.shape[0] > img.shape[0]  # barra da fila


def test_touching_cars_count_by_length(calib):
    img = maquete(seed=3)
    x = X1 - CAR_LEN // 2 - 4
    car(img, (x, IN_O[1]), vertical=False, color=(45, 45, 45))  # preto
    car(img, (x - CAR_LEN, IN_O[1]), vertical=False, color=(45, 45, 45))  # encostado atrás
    counts, _ = LaneCounter(calib).count(img)
    assert counts["O"] == 2


def test_lighting_change_after_calibration(calib):
    img = maquete(seed=4)
    car(img, IN_N, vertical=True)
    darker = (img.astype(np.float32) * 0.7).astype(np.uint8)  # luz caiu 30%
    counts, _ = LaneCounter(calib).count(darker)
    assert counts == {"N": 1, "L": 0, "S": 0, "O": 0}


def test_calibration_roundtrip(calib, tmp_path):
    calib.save(tmp_path)
    loaded = Calibration.load(tmp_path)
    assert sorted(loaded.lanes) == sorted(ROADS)
    assert loaded.width == pytest.approx(calib.width, abs=0.1)
    img = maquete(seed=5)
    car(img, IN_N, vertical=True)
    assert LaneCounter(loaded).count(img)[0] == LaneCounter(calib).count(img)[0]


def test_load_without_calibration_explains(tmp_path):
    with pytest.raises(FileNotFoundError, match="calibrar"):
        Calibration.load(tmp_path)


def test_frame_size_must_match_calibration(calib):
    with pytest.raises(ValueError, match="diferente da calibração"):
        LaneCounter(calib).count(np.zeros((240, 320, 3), np.uint8))


def test_lane_capacity_in_cars():
    cap = lane_capacity(detect_layout(maquete()))
    # faixas de chegada da maquete sintética: ~140 px (N/S) e ~220 px (L/O); carro = 0,66 × via
    assert sorted(cap) == sorted(ROADS)
    assert 1.0 < cap["N"] < 1.6 and 1.0 < cap["S"] < 1.6
    assert 1.7 < cap["L"] < 2.4 and 1.7 < cap["O"] < 2.4


def test_calibration_screen_ok_and_refused():
    img = maquete()
    ok = draw_calibration(img, detect_layout(img))
    assert ok.shape[1] == img.shape[1] and ok.shape[0] > img.shape[0]  # barra de status embaixo
    blank = np.full((H, W, 3), 180, np.uint8)
    refused = draw_calibration(blank, detect_layout(blank), rotation_deg=90)
    assert refused.shape == ok.shape


def test_ascii_text_for_opencv_fonts():
    assert ascii_text("não há cantos côncavos") == "nao ha cantos concavos"


def box(center, vertical=False, name="car"):
    cx, cy = center
    hl, hw = (CAR_W / 2, CAR_LEN / 2) if vertical else (CAR_LEN / 2, CAR_W / 2)
    return (cx - hl, cy - hw, cx + hl, cy + hw, 0.8, name)


def test_yolo_boxes_count_by_incoming_lane(calib):
    boxes = [
        box(IN_N, vertical=True),
        box(OUT_N, vertical=True),  # faixa de saída: não conta
        box((CX, CY)),  # cruzamento: não conta
        box(IN_O),
        box((IN_O[0] - CAR_LEN, IN_O[1])),  # segundo da fila em O
        (5, 5, 630, 470, 0.3, "dining table"),  # maquete inteira: grande demais, ignorada
        (IN_L[0] - 3, IN_L[1] - 10, IN_L[0] + 3, IN_L[1] + 10, 0.2, "hinge"),  # traço: pequeno
        (IN_L[0] - 60, IN_L[1] - 42, IN_L[0] + 60, IN_L[1] + 42, 0.5, "cabinet"),  # pista: larga
    ]
    assert count_boxes(boxes, calib) == {"N": 1, "L": 0, "S": 0, "O": 2}
    assert len(car_boxes(boxes, calib)) == 5  # só o que tem tamanho de carrinho é desenhado


def test_smoother_ignores_single_frame_misses():
    sm = Smoother(5)
    seq = [2, 2, 0, 2, 3, 2]  # detector perde o carro num quadro e vê um a mais noutro
    out = [sm.update({"N": n})["N"] for n in seq]
    assert out[-1] == 2 and out[2] == 2


def test_yolo_lane_counter_with_fake_detector(calib):
    class Fake:
        def detect(self, _frame):
            return [box(IN_L), box(IN_N, vertical=True, name="truck")]

    counts, boxes = YoloLaneCounter(calib, Fake(), smooth=1).count(maquete())
    assert counts == {"N": 1, "L": 1, "S": 0, "O": 0}
    live = draw_live_counts(maquete(), calib, counts, None, 60, boxes=boxes)
    assert live.shape[0] > H
    lights = {"N": "green", "S": "green", "L": "red", "O": "red"}
    ctrl = draw_live_counts(maquete(), calib, counts, None, 60, boxes, lights, "verde fixo")
    assert ctrl.shape == live.shape and not np.array_equal(ctrl, live)
    amb = draw_live_counts(maquete(), calib, counts, None, 60, boxes, lights, "AMBULÂNCIA", True)
    assert tuple(amb[2, W // 2]) == (40, 40, 255)  # borda vermelha durante a emergência

"""Contagem de veículos por via com a câmera (E4): calibração salva em disco e contador clássico.

- Calibration: faixas de chegada, tracejado e foto de referência da maquete vazia. Gerada por
  `semaphor-edge calibrar` a partir de lanes.detect_layout(); salva numa pasta (padrão calibracao/).
- LaneCounter: conta veículos por faixa de chegada sem rede neural ("modelo de pista"): é veículo o
  que tem textura, saturação acima da pista ou é bem mais escuro que ela; o tracejado é descontado.
  Cada mancha conta comprimento / comprimento de um carro (carros encostados contam 2).
- YoloDetector: Ultralytics YOLO (extra `yolo`) com rastreamento ByteTrack e memória (TrackHold).
  YoloLaneCounter conta as caixas nas faixas da calibração (comando `contar`); YoloCounter conta nas
  ROIs manuais de rois.json (comando `count`).
- Camera: picamera2 (só no Pi, vem do apt). O run --camera lê numa thread (BackgroundCounter).

Depende do extra `vision` (OpenCV). Estudos: docs/visao.md e docs/visao-viabilidade.md.
"""

import json
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from .counting import Polygon, Smoother, TrackHold, anchor, count_by_roi
from .lanes import ROAD_COLORS, Layout, ascii_text, draw_layout, texture_cv
from .protocol import ROADS

FRAME_SIZE = (640, 480)
# Comprimento do carrinho em frações da largura da via (medido na maquete: 109 px / 164 px).
DEFAULT_CAR_LEN_FRAC = 0.66

REFERENCE_FILE = "vazia.png"
LANES_FILE = "faixas.json"
DASHES_FILE = "tracejado.png"
PREVIEW_FILE = "conferencia.png"


@dataclass
class Lane:
    road: str
    incoming: np.ndarray  # polígono da faixa de chegada, Nx2 em pixels
    arm: np.ndarray  # polígono do braço inteiro
    direction: np.ndarray  # vetor unitário rumo ao cruzamento
    dashes: int


@dataclass
class Calibration:
    reference: np.ndarray  # foto da maquete vazia (BGR)
    lanes: dict[str, Lane]
    width: float  # largura da via em pixels
    corners: np.ndarray
    dash_mask: np.ndarray
    rotation_deg: float = 0.0

    @classmethod
    def from_layout(cls, layout: Layout, reference: np.ndarray, rotation_deg: float = 0.0):
        if not layout.ok:
            raise ValueError(f"calibração recusada: {layout.reason}")
        lanes = {
            r: Lane(r, a.incoming, a.polygon, a.direction, a.dashes) for r, a in layout.arms.items()
        }
        width = float(np.mean([a.width for a in layout.arms.values()]))
        dash = layout.dash_mask if layout.dash_mask is not None else np.zeros(reference.shape[:2])
        return cls(reference, lanes, width, layout.corners, dash.astype(np.uint8), rotation_deg)

    def save(self, folder: Path) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        data = {
            "_comentario": "Gerado por 'semaphor-edge calibrar'. Polígonos [x, y] em pixels.",
            "tamanho": [int(self.reference.shape[1]), int(self.reference.shape[0])],
            "rotacao": self.rotation_deg,
            "largura_via": round(self.width, 1),
            "cantos": np.round(self.corners, 1).tolist(),
            "faixas": {
                r: {
                    "chegada": np.round(lane.incoming, 1).tolist(),
                    "braco": np.round(lane.arm, 1).tolist(),
                    "direcao": np.round(lane.direction, 4).tolist(),
                    "tracos": lane.dashes,
                }
                for r, lane in self.lanes.items()
            },
        }
        (folder / LANES_FILE).write_text(json.dumps(data, indent=1, ensure_ascii=False))
        cv2.imwrite(str(folder / REFERENCE_FILE), self.reference)
        cv2.imwrite(str(folder / DASHES_FILE), self.dash_mask)

    @classmethod
    def load(cls, folder: Path) -> "Calibration":
        path = folder / LANES_FILE
        if not path.is_file():
            raise FileNotFoundError(f"{path} não existe: rode 'semaphor-edge calibrar' antes")
        data = json.loads(path.read_text())
        ref = cv2.imread(str(folder / REFERENCE_FILE))
        dash = cv2.imread(str(folder / DASHES_FILE), cv2.IMREAD_GRAYSCALE)
        if ref is None:
            raise FileNotFoundError(f"{folder / REFERENCE_FILE} não existe ou não abre")
        if dash is None:
            dash = np.zeros(ref.shape[:2], np.uint8)
        lanes = {}
        for road, f in data["faixas"].items():
            if road not in ROADS:
                raise ValueError(f"via inválida em {path}: {road!r}")
            lanes[road] = Lane(
                road,
                np.array(f["chegada"], float),
                np.array(f["braco"], float),
                np.array(f["direcao"], float),
                int(f.get("tracos", 0)),
            )
        return cls(
            ref,
            lanes,
            float(data["largura_via"]),
            np.array(data.get("cantos", []), float),
            dash,
            float(data.get("rotacao", 0.0)),
        )


class LaneCounter:
    """Conta veículos nas faixas de chegada de uma Calibration ("modelo de pista")."""

    def __init__(self, calib: Calibration, car_len_frac: float = DEFAULT_CAR_LEN_FRAC) -> None:
        if car_len_frac <= 0:
            raise ValueError("comprimento do carro precisa ser > 0")
        self.calib = calib
        h, w = calib.reference.shape[:2]
        self.masks: dict[str, np.ndarray] = {}
        for road, lane in calib.lanes.items():
            m = np.zeros((h, w), np.uint8)
            cv2.fillPoly(m, [lane.incoming.astype(np.int32)], 255)
            self.masks[road] = m > 0
        self.car_len = car_len_frac * calib.width
        self.min_area = 0.1 * self.car_len * self.car_len  # ~20% da área de um carro
        self.dash = cv2.dilate(calib.dash_mask, np.ones((5, 5), np.uint8)) > 0
        s = cv2.cvtColor(calib.reference, cv2.COLOR_BGR2HSV)[..., 1]
        self.ref_s = {r: float(np.median(s[m])) if m.any() else 0.0 for r, m in self.masks.items()}

    def foreground(self, frame: np.ndarray) -> np.ndarray:
        """Máscara (uint8) do que não é pista dentro das faixas de chegada."""
        if frame.shape[:2] != self.calib.reference.shape[:2]:
            raise ValueError(
                f"imagem {frame.shape[1]}x{frame.shape[0]} diferente da calibração "
                f"{self.calib.reference.shape[1]}x{self.calib.reference.shape[0]}"
            )
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        v = cv2.GaussianBlur(hsv[..., 2], (3, 3), 0)
        s = cv2.GaussianBlur(hsv[..., 1], (3, 3), 0)
        tex = texture_cv(v) > 0.06
        fg = np.zeros(v.shape, bool)
        for road, lm in self.masks.items():
            if not lm.any():
                continue
            road_v = np.percentile(v[lm], 85)  # a pista é o mais claro da faixa, mesmo com carros
            fg |= lm & (tex | (s > self.ref_s[road] + 35) | (v < 0.55 * road_v))
        fg &= ~self.dash
        m = fg.astype(np.uint8) * 255
        m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        return cv2.morphologyEx(
            m, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9))
        )

    def count(self, frame: np.ndarray) -> tuple[dict[str, int], np.ndarray]:
        """Veículos por via e a máscara usada (para depuração)."""
        fg = self.foreground(frame)
        counts = dict.fromkeys(ROADS, 0)
        for road, lm in self.masks.items():
            n, lab, st, _ = cv2.connectedComponentsWithStats(((fg > 0) & lm).astype(np.uint8))
            d = self.calib.lanes[road].direction
            for i in range(1, n):
                if st[i, cv2.CC_STAT_AREA] < self.min_area:
                    continue
                ys, xs = np.where(lab == i)
                proj = np.column_stack([xs, ys]) @ d
                length = np.percentile(proj, 98) - np.percentile(proj, 2)
                counts[road] += max(1, int(round(length / self.car_len)))
        return counts, fg


Detection = tuple[float, float, float, float, float, str]  # x1, y1, x2, y2, confiança, classe


def car_boxes(
    boxes: Sequence[Detection],
    calib: Calibration,
    max_side_frac: float = 1.2,
    min_side_frac: float = 0.25,
    max_short_frac: float = 0.45,
) -> list[Detection]:
    """Só as caixas com tamanho de carrinho, em frações da largura da via (carrinho ~0,6 × 0,3).

    O nome da classe é ignorado (o detector "qualquer objeto" dá nomes sem sentido ao carrinho).
    Lado maior acima de `max_side_frac` é a maquete/mesa; abaixo de `min_side_frac`, um traço do
    tracejado; lado menor acima de `max_short_frac`, um trecho de pista ou quadra visto como objeto.
    """
    max_side = max_side_frac * calib.width
    min_side = min_side_frac * calib.width
    max_short = max_short_frac * calib.width
    out = []
    for d in boxes:
        w, h = d[2] - d[0], d[3] - d[1]
        if min_side <= max(w, h) <= max_side and min(w, h) <= max_short:
            out.append(d)
    return out


def count_boxes(boxes: Sequence[Detection], calib: Calibration) -> dict[str, int]:
    """Cada caixa de carrinho conta para a via cuja faixa de chegada contém o centro dela."""
    counts = dict.fromkeys(ROADS, 0)
    polys = {r: lane.incoming.astype(np.float32) for r, lane in calib.lanes.items()}
    for x1, y1, x2, y2, *_ in car_boxes(boxes, calib):
        c = ((x1 + x2) / 2, (y1 + y2) / 2)
        for road, poly in polys.items():
            if cv2.pointPolygonTest(poly, c, False) >= 0:
                counts[road] += 1
                break
    return counts


# Limiar mínimo que o rastreador recebe: detecções fracas só servem para manter quem já é seguido.
TRACK_LOW_CONF = 0.1


def _write_tracker_cfg(conf: float, buffer_frames: int) -> str:
    """YAML do ByteTrack com histerese: entra com `conf`, se mantém com TRACK_LOW_CONF.

    O caminho é fixo por configuração (sobrescrito a cada execução), então não acumula arquivos.
    """
    cfg = {
        "tracker_type": "bytetrack",
        "track_high_thresh": conf,  # 1ª associação (detecções confiáveis)
        "track_low_thresh": min(TRACK_LOW_CONF, conf),  # 2ª associação: só para tracks existentes
        "new_track_thresh": conf,  # para começar a contar um objeto novo
        "track_buffer": buffer_frames,  # frames em que um track perdido ainda pode ser retomado
        "match_thresh": 0.8,
        "fuse_score": True,
    }
    path = Path(tempfile.gettempdir()) / f"semaphor-bytetrack-{conf:g}-{buffer_frames}.yaml"
    path.write_text("".join(f"{k}: {v}\n" for k, v in cfg.items()))
    return str(path)


class YoloDetector:
    """Ultralytics YOLO / YOLOE. Depende do extra `yolo`.

    O padrão é o YOLOE-26 *prompt-free* (yoloe-26n-seg-pf.pt): detecta qualquer objeto, sem treino.
    O YOLO COCO não reconhece o carrinho visto de cima; o YOLOE o localiza (com nome sem sentido,
    por isso a classe é ignorada na contagem). `exclude` descarta classes pelo nome (ex.: mãos).
    Com track=True: NMS agnóstico, rastreamento ByteTrack (só conta objeto confirmado, com histerese
    de confiança) e TrackHold (objeto rastreado continua por `hold_frames` frames sem detecção).
    """

    def __init__(
        self,
        model: str,
        classes: Sequence[str] = (),
        conf: float = 0.25,
        imgsz: int = 640,
        track: bool = True,
        hold_frames: int = 5,
        exclude: Sequence[str] = (),
    ) -> None:
        try:
            from ultralytics import YOLO, YOLOE
        except ImportError:
            raise RuntimeError(
                "ultralytics não instalado: rode 'make setup-vision' (ver docs/visao.md)"
            ) from None
        # YOLOE (vocabulário aberto) precisa da própria classe; o resto (COCO, NCNN) é YOLO comum
        self.model = YOLOE(model) if "yoloe" in Path(model).name else YOLO(model, task="detect")
        self.exclude = {e.strip().lower() for e in exclude if e.strip()}
        self.conf, self.imgsz, self.track = conf, imgsz, track
        names = {n: i for i, n in self.model.names.items()}
        missing = [c for c in classes if c not in names]
        if missing:
            raise ValueError(f"classes desconhecidas pelo modelo {model}: {missing}")
        self.class_ids = [names[c] for c in classes] or None  # vazio = todas as classes
        self.hold = TrackHold(hold_frames)
        self.tracker_cfg = _write_tracker_cfg(conf, max(30, 2 * hold_frames)) if track else None

    def detect(self, frame: np.ndarray) -> list[Detection]:
        common = dict(imgsz=self.imgsz, classes=self.class_ids, agnostic_nms=True, verbose=False)
        if not self.track:
            r = self.model.predict(frame, conf=self.conf, **common)[0]
            return self._detections(r)
        r = self.model.track(
            frame,
            conf=min(TRACK_LOW_CONF, self.conf),
            persist=True,
            tracker=self.tracker_cfg,
            **common,
        )[0]
        ids = r.boxes.id
        tracks = []
        if ids is not None:  # None quando nenhum objeto está confirmado neste frame
            pairs = zip(ids.int().tolist(), self._detections(r, keep_all=True), strict=True)
            tracks = [(tid, d) for tid, d in pairs if d[5].lower() not in self.exclude]
        return self.hold.update(tracks)

    def _detections(self, r, keep_all: bool = False) -> list[Detection]:
        b, s, c = r.boxes.xyxy.tolist(), r.boxes.conf.tolist(), r.boxes.cls.tolist()
        dets = [
            (*map(float, box), float(conf), self.model.names[int(cls)])
            for box, conf, cls in zip(b, s, c, strict=True)
        ]
        return dets if keep_all else [d for d in dets if d[5].lower() not in self.exclude]


class YoloLaneCounter:
    """Contagem por via com YOLO sobre as faixas calibradas; mesmo formato do LaneCounter."""

    def __init__(self, calib: Calibration, detector: YoloDetector, smooth: int = 5) -> None:
        self.calib, self.detector = calib, detector
        self.smoother = Smoother(smooth)

    def count(self, frame: np.ndarray) -> tuple[dict[str, int], list[Detection]]:
        boxes = car_boxes(self.detector.detect(frame), self.calib)  # o resto nem é desenhado
        return self.smoother.update(count_boxes(boxes, self.calib)), boxes


def draw_boxes(img: np.ndarray, boxes: Sequence[Detection]) -> np.ndarray:
    for x1, y1, x2, y2, conf, name in boxes:
        p1, p2 = (int(x1), int(y1)), (int(x2), int(y2))
        cv2.rectangle(img, p1, p2, (255, 255, 255), 2)
        cv2.circle(img, ((p1[0] + p2[0]) // 2, (p1[1] + p2[1]) // 2), 4, (0, 255, 255), -1)
        label = f"{ascii_text(name)} {conf:.2f}"
        cv2.putText(
            img,
            label,
            (p1[0], max(12, p1[1] - 4)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.45,
            (255, 255, 255),
            1,
            cv2.LINE_AA,
        )
    return img


class YoloCounter:
    """VehicleCounter com câmera + YOLO e ROIs manuais (rois.json), para o comando `count`.

    Uma caixa conta para a via cuja ROI contém o seu ponto de apoio (centro da base da caixa).
    """

    def __init__(
        self,
        model_path: str,
        rois: dict[str, Polygon],
        classes: Sequence[str],
        conf: float = 0.25,
        imgsz: int = 640,
        smooth_window: int = 9,
        track: bool = True,
        hold_frames: int = 5,
        camera: "Camera | None" = None,
        exclude: Sequence[str] = (),
    ) -> None:
        self.detector = YoloDetector(
            model_path, classes, conf, imgsz, track, hold_frames, exclude=exclude
        )
        self.rois = rois
        self.camera = camera or Camera()
        self.smoother = Smoother(smooth_window)
        self.last_frame: np.ndarray | None = None
        self.last_boxes: list[tuple[float, float, float, float]] = []

    def detect(self, frame: np.ndarray) -> list[tuple[float, float, float, float]]:
        return [d[:4] for d in self.detector.detect(frame)]

    def counts(self) -> dict[str, int]:
        self.last_frame = self.camera.read()
        self.last_boxes = self.detect(self.last_frame)
        return self.smoother.update(count_by_roi(self.last_boxes, self.rois))

    def close(self) -> None:
        self.camera.close()


def draw_rois(frame: np.ndarray, rois: dict[str, Polygon], boxes, counts: dict[str, int]):
    """Desenha ROIs manuais, caixas e contagem sobre uma cópia do frame (para calibrar as ROIs)."""
    img = frame.copy()
    for road, poly in rois.items():
        color = ROAD_COLORS.get(road, (255, 255, 255))
        pts = np.array(poly, dtype=np.int32)
        cv2.polylines(img, [pts], isClosed=True, color=color, thickness=2)
        x, y = pts[0]
        org = (int(x), int(y) - 6)
        cv2.putText(
            img, f"{road}: {counts.get(road, 0)}", org, cv2.FONT_HERSHEY_SIMPLEX, 0.6, color, 2
        )
    for box in boxes:
        x1, y1, x2, y2 = map(int, box[:4])
        cv2.rectangle(img, (x1, y1), (x2, y2), (255, 255, 255), 1)
        ax, ay = map(int, anchor(box[:4]))
        cv2.circle(img, (ax, ay), 4, (0, 255, 255), -1)
    return img


def lane_capacity(layout: Layout, car_len_frac: float = DEFAULT_CAR_LEN_FRAC) -> dict[str, float]:
    """Quantos carrinhos cabem enfileirados na faixa de chegada visível de cada via."""
    out = {}
    for road, arm in layout.arms.items():
        proj = arm.incoming @ arm.direction
        out[road] = float((proj.max() - proj.min()) / (car_len_frac * arm.width))
    return out


# Abaixo disso o algoritmo de fila não tem o que medir (ver docs/visao-viabilidade.md, seção 3).
MIN_CARS_PER_LANE = 2.0


def draw_calibration(
    frame: np.ndarray,
    layout: Layout,
    rotation_deg: float = 0.0,
    car_len_frac: float = DEFAULT_CAR_LEN_FRAC,
) -> np.ndarray:
    """Tela da calibração ao vivo: vias achadas + barra de status para posicionar a câmera."""
    img = draw_layout(frame, layout, show_reason=False)
    h, w = img.shape[:2]
    bar = 62
    out = np.zeros((h + bar, w, 3), np.uint8)
    out[:h] = img
    font = cv2.FONT_HERSHEY_SIMPLEX
    if layout.ok:
        cap = lane_capacity(layout, car_len_frac)
        tight = min(cap.values()) < MIN_CARS_PER_LANE
        color = (0, 200, 255) if tight else (0, 220, 0)
        line1 = "OK: 4 vias. Cabem " + "  ".join(f"{r} {cap[r]:.1f}" for r in ROADS) + " carros"
        line2 = "pouco espaco: afaste/suba a camera" if tight else "enquadramento bom"
    else:
        color = (0, 0, 255)
        line1 = "Vias nao encontradas: " + layout.reason
        line2 = "maquete vazia, inteira na imagem, luz uniforme"
    keys = f"rot {rotation_deg:.0f}  |  s salvar  r girar  t tela cheia  q sair"
    cv2.putText(out, ascii_text(line1), (8, h + 22), font, 0.5, color, 1, cv2.LINE_AA)
    cv2.putText(out, ascii_text(line2), (8, h + 48), font, 0.45, color, 1, cv2.LINE_AA)
    size = cv2.getTextSize(keys, font, 0.45, 1)[0][0]
    cv2.putText(out, keys, (w - size - 8, h + 48), font, 0.45, (200, 200, 200), 1, cv2.LINE_AA)
    return out


def draw_counts(
    frame: np.ndarray, calib: Calibration, counts: dict[str, int], fg: np.ndarray | None = None
) -> np.ndarray:
    """Faixas de chegada, o que foi visto como veículo (vermelho) e a contagem por via."""
    out = frame.copy()
    if fg is not None:
        sel = fg > 0
        out[sel] = (0.5 * out[sel] + np.array([0, 0, 127])).astype(np.uint8)
    for road, lane in calib.lanes.items():
        color = ROAD_COLORS[road]
        cv2.polylines(out, [lane.incoming.astype(np.int32)], True, color, 2)
        cx, cy = lane.incoming.mean(axis=0).astype(int)
        text = f"{road}: {counts.get(road, 0)}"
        org = (int(cx) - 25, int(cy) + 8)
        cv2.putText(out, text, org, cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 0, 0), 4)
        cv2.putText(out, text, org, cv2.FONT_HERSHEY_SIMPLEX, 0.8, color, 2)
    return out


# Cor (BGR) da bolinha de cada estado do semáforo na barra da janela do run --camera.
LIGHT_COLORS = {
    "red": (40, 40, 230),
    "yellow": (0, 210, 255),
    "flash_yellow": (0, 210, 255),
    "green": (60, 200, 60),
    "off": (90, 90, 90),
}


def draw_live_counts(
    frame: np.ndarray,
    calib: Calibration,
    counts: dict[str, int],
    fg: np.ndarray | None = None,
    ms: float | None = None,
    boxes: Sequence[Detection] | None = None,
    lights: dict[str, str] | None = None,
    note: str | None = None,
    alert: bool = False,
) -> np.ndarray:
    """Tela da contagem ao vivo: draw_counts (+ caixas do YOLO) + barra com a fila de cada via.

    `lights` (estado de cada via) desenha uma bolinha com a cor do semáforo antes da fila;
    `note` é um aviso no topo da imagem (ex.: câmera sem leitura), em amarelo, ou em vermelho com
    borda vermelha na imagem se `alert` (ex.: ambulância interrompendo o ciclo).
    """
    img = draw_counts(frame, calib, counts, fg)
    if boxes is not None:
        draw_boxes(img, boxes)
    h, w = img.shape[:2]
    bar = 40
    out = np.zeros((h + bar, w, 3), np.uint8)
    out[:h] = img
    font = cv2.FONT_HERSHEY_SIMPLEX
    x = 8
    cv2.putText(out, "Fila:", (x, h + 27), font, 0.6, (230, 230, 230), 1, cv2.LINE_AA)
    x += 58
    for road in ROADS:
        if lights is not None:
            color = LIGHT_COLORS.get(lights.get(road, "off"), LIGHT_COLORS["off"])
            cv2.circle(out, (x + 8, h + 20), 8, color, -1, cv2.LINE_AA)
            x += 22
        text = f"{road} {counts.get(road, 0)}"
        cv2.putText(out, text, (x, h + 27), font, 0.7, ROAD_COLORS[road], 2, cv2.LINE_AA)
        x += cv2.getTextSize(text, font, 0.7, 2)[0][0] + 22
    info = (f"{ms:.0f} ms  |  " if ms is not None else "") + "f foto  t tela cheia  q sair"
    size = cv2.getTextSize(info, font, 0.45, 1)[0][0]
    cv2.putText(out, info, (w - size - 8, h + 26), font, 0.45, (200, 200, 200), 1, cv2.LINE_AA)
    if alert:
        cv2.rectangle(out, (0, 0), (w - 1, h - 1), (40, 40, 255), 8)
    if note:
        text = ascii_text(note)
        tw = cv2.getTextSize(text, font, 0.6, 2)[0][0]
        cv2.rectangle(out, (0, 0), (tw + 16, 30), (0, 0, 0), -1)
        color = (60, 60, 255) if alert else (0, 220, 255)
        cv2.putText(out, text, (8, 21), font, 0.6, color, 2, cv2.LINE_AA)
    return out


def draw_camera_frame(
    frame: np.ndarray, calib: Calibration, counts: dict[str, int], extra
) -> np.ndarray:
    """Quadro da câmera para o painel web: faixas com a fila e as caixas (sem a barra de baixo).
    `extra` = caixas do YOLO (lista) ou máscara do detector clássico."""
    if isinstance(extra, list):
        return draw_boxes(draw_counts(frame, calib, counts, None), extra)
    return draw_counts(frame, calib, counts, extra)


def encode_jpeg(img: np.ndarray, quality: int = 80) -> bytes:
    """JPEG para o MJPEG do painel (o dashboard.py não importa o OpenCV)."""
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        raise ValueError("falha ao codificar o quadro em JPEG")
    return buf.tobytes()


class Camera:
    """Picamera2 entregando frames BGR (formato do OpenCV). Só no Pi (picamera2 vem do apt)."""

    def __init__(self, size: tuple[int, int] = FRAME_SIZE, warmup_s: float = 1.0) -> None:
        import os
        import time

        os.environ.setdefault("LIBCAMERA_LOG_LEVELS", "WARN")  # sem as linhas INFO do libcamera
        try:
            from picamera2 import Picamera2
        except ImportError:
            raise RuntimeError(
                "picamera2 indisponível: rode no Pi (make setup-pi) ou use --imagem ARQUIVO"
            ) from None
        self._cam = Picamera2()
        # "RGB888" no picamera2 = bytes em ordem BGR, que é o que o OpenCV usa.
        cfg = self._cam.create_video_configuration(main={"size": size, "format": "RGB888"})
        self._cam.configure(cfg)
        self._cam.start()
        time.sleep(warmup_s)  # exposição e balanço de branco automáticos se acomodam

    def read(self) -> np.ndarray:
        return self._cam.capture_array()

    def close(self) -> None:
        self._cam.stop()
        self._cam.close()

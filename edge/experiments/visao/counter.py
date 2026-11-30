"""Protótipo: contagem de veículos por faixa de chegada usando o layout calibrado (sem rede neural).

Método "road" (modelo de pista): veículo = o que não é pista lisa e pouco saturada dentro da faixa,
descontando o tracejado conhecido da calibração. Não depende de um quadro de referência.
Método "bg" (subtração de fundo): diferença para o quadro vazio da calibração, com ganho de luz
estimado por faixa (compensa variação global de iluminação, não sombras locais).

Contagem por mancha = comprimento ao longo da faixa / comprimento de um carro
(separa carros colados).
"""

import cv2
import numpy as np
from autoroi import Layout, texture_cv


class LaneCounter:
    def __init__(
        self,
        layout: Layout,
        reference: np.ndarray,
        car_len_frac: float = 0.66,
        method: str = "road",
    ):
        self.layout = layout
        self.method = method
        h, w = reference.shape[:2]
        self.lanes = {}
        for road, arm in layout.arms.items():
            m = np.zeros((h, w), np.uint8)
            cv2.fillPoly(m, [arm.incoming.astype(np.int32)], 255)
            self.lanes[road] = (m > 0, arm.center_line[1], arm.width)
        self.car_len = car_len_frac * np.mean([a.width for a in layout.arms.values()])
        self.min_area = 0.2 * self.car_len * self.car_len * 0.5
        self.dash = (
            cv2.dilate(layout.dash_mask, np.ones((5, 5), np.uint8)) > 0
            if layout.dash_mask is not None
            else None
        )
        self.ref = reference.astype(np.float32)
        hsv = cv2.cvtColor(reference, cv2.COLOR_BGR2HSV)
        self.ref_s = {r: float(np.median(hsv[..., 1][lm])) for r, (lm, _, _) in self.lanes.items()}
        self.ref_tex = texture_cv(hsv[..., 2])

    def foreground(self, img: np.ndarray) -> np.ndarray:
        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
        v = cv2.GaussianBlur(hsv[..., 2], (3, 3), 0)
        s = cv2.GaussianBlur(hsv[..., 1], (3, 3), 0)
        fg = np.zeros(v.shape, bool)
        if self.method == "road":
            tex = texture_cv(v) > 0.06
            for road, (lm, _, _) in self.lanes.items():
                road_v = np.percentile(v[lm], 85)  # pista é o mais claro da faixa, mesmo com carros
                lane_fg = tex | (s > self.ref_s[road] + 35) | (v < 0.55 * road_v)
                fg |= lane_fg & lm
        else:
            cur = img.astype(np.float32)
            for lm, _, _ in self.lanes.values():
                gain = np.median(cur[lm].sum(1) / (self.ref[lm].sum(1) + 1))
                diff = np.abs(cur - gain * self.ref).max(axis=2)
                fg |= (diff > 40) & lm
        if self.dash is not None:
            fg &= ~self.dash
        m = fg.astype(np.uint8) * 255
        m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        m = cv2.morphologyEx(
            m, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9))
        )
        return m

    def counts(self, img: np.ndarray):
        fg = self.foreground(img)
        out, blobs = {}, []
        for road, (lm, d, _) in self.lanes.items():
            lane_fg = (fg > 0) & lm
            n, lab, st, _ = cv2.connectedComponentsWithStats(lane_fg.astype(np.uint8))
            total = 0
            for i in range(1, n):
                if st[i, cv2.CC_STAT_AREA] < self.min_area:
                    continue
                ys, xs = np.where(lab == i)
                proj = np.column_stack([xs, ys]) @ d
                length = np.percentile(proj, 98) - np.percentile(proj, 2)
                k = max(1, int(round(length / self.car_len)))
                total += k
                blobs.append((road, st[i, :4].tolist(), k))
            out[road] = total
        return out, blobs, fg

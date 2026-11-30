"""Contagem: calibra na maquete vazia (câmera/luz aleatórias) e conta cenas com filas conhecidas.

Uso: python avalia_contagem.py <pasta com empty.png e car_sprite.png> [N]
"""

import sys
import time

import cv2
import numpy as np
from autoroi import ROADS, detect_layout, draw_layout
from counter import LaneCounter
from synth import lane_slots, load, paste_car, photometric, random_homography, warp_pts

D = sys.argv[1]
N = int(sys.argv[2]) if len(sys.argv) > 2 else 150
empty, sprite, gt = load(D)
h, w = empty.shape[:2]
CAR_LEN = 109
TINTS = {
    "amarelo": None,
    "vermelho": (40, 40, 210),
    "azul": (200, 90, 30),
    "verde": (60, 170, 60),
    "preto": (45, 45, 45),
    "branco": (235, 235, 235),
}


def make_scene(rng, kmax=3, colors=None):
    img = empty.copy()
    centers = []  # (centro, cor)
    for road in ROADS:
        arm = gt.arms[road]
        ang = np.degrees(np.arctan2(arm.direction[1], arm.direction[0]))
        k = int(rng.integers(0, kmax + 1))
        p0, d = arm.center_line
        right = np.array([-d[1], d[0]])
        stop = None
        pos = []
        t = 0.0
        for i in range(k):
            gap = rng.choice([0.0, rng.uniform(2, 35)], p=[0.3, 0.7])  # 30% colados no da frente
            if i == 0:
                c = lane_slots(arm, CAR_LEN, 0, 1)[0]
                stop = c
            else:
                t += CAR_LEN + gap
                c = stop - d * t
            pos.append(c + right * rng.uniform(-5, 5))
        # distrator: carro na faixa de saída (não deve contar)
        if rng.random() < 0.3:
            pos_out = lane_slots(arm, CAR_LEN, 10, 1)[0] - right * arm.width / 2
            name = rng.choice(list(TINTS)) if colors is None else rng.choice(colors)
            paste_car(img, sprite, pos_out, ang + 180, rng.uniform(0.9, 1.1), TINTS[name])
        for c in pos:
            name = rng.choice(list(TINTS)) if colors is None else rng.choice(colors)
            paste_car(img, sprite, c, ang + rng.uniform(-7, 7), rng.uniform(0.9, 1.1), TINTS[name])
            centers.append((road, c, name))
    return img, centers


def run(name, rng, method, strength=0.6, rot=15, colors=None, save=None):
    exact = tot = calib_fail = 0
    errs, ms = [], []
    by_color = {}
    examples = []
    for _ in range(N):
        hm = random_homography(rng, w, h, rot=rot, persp=0.04, scale=(0.85, 1.15))
        bval = tuple(int(v) for v in rng.uniform(20, 70, 3))
        ref = photometric(cv2.warpPerspective(empty, hm, (w, h), borderValue=bval), rng, 0.3)
        lay = detect_layout(ref)
        if not lay.ok:
            calib_fail += 1
            continue
        counter = LaneCounter(lay, ref, method=method)
        scene, centers = make_scene(rng, colors=colors)
        scene = photometric(cv2.warpPerspective(scene, hm, (w, h), borderValue=bval), rng, strength)
        # gabarito: carros cujo centro (transformado) cai na faixa de chegada verdadeira e na imagem
        truth = dict.fromkeys(ROADS, 0)
        for road, c, cname in centers:
            p = warp_pts([c], hm)[0]
            poly = warp_pts(gt.arms[road].incoming, hm)
            if (
                0 <= p[0] < w
                and 0 <= p[1] < h
                and cv2.pointPolygonTest(poly, tuple(map(float, p)), False) >= 0
            ):
                truth[road] += 1
                by_color.setdefault(cname, [0, 0])
        t0 = time.perf_counter()
        got, blobs, fg = counter.counts(scene)
        ms.append((time.perf_counter() - t0) * 1000)
        for road in ROADS:
            tot += 1
            exact += got[road] == truth[road]
            errs.append(got[road] - truth[road])
        # acerto por cor: faixas com 1 carro só
        for road, _, cname in centers:
            if truth[road] == 1 and sum(1 for r, _, _ in centers if r == road) == 1:
                by_color.setdefault(cname, [0, 0])
                by_color[cname][1] += 1
                by_color[cname][0] += got[road] == 1
        if save and len(examples) < 4 and got != truth:
            vis = draw_layout(scene, lay)
            vis[fg > 0] = (0.5 * vis[fg > 0] + [0, 0, 127]).astype(np.uint8)
            txt = " ".join(f"{r}:{got[r]}/{truth[r]}" for r in ROADS)
            cv2.putText(
                vis,
                "obtido/real " + txt,
                (10, 470),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.55,
                (255, 255, 255),
                2,
            )
            examples.append(vis)
    e = np.array(errs)
    colors_txt = " ".join(f"{k}={100 * a / b:.0f}%" for k, (a, b) in sorted(by_color.items()) if b)
    print(
        f"{name:44s} faixas={tot} exata={100 * exact / tot:5.1f}% MAE={np.abs(e).mean():.2f} "
        f"viés={e.mean():+.2f} |erro|>=2: {100 * (np.abs(e) >= 2).mean():.1f}% "
        f"calib_falhou={calib_fail} ms={np.median(ms):.0f}"
    )
    print(f"{'':44s} acerto com 1 carro na faixa, por cor: {colors_txt}")
    if save and examples:
        while len(examples) < 4:
            examples.append(np.zeros_like(examples[0]))
        cv2.imwrite(save, np.vstack([np.hstack(examples[:2]), np.hstack(examples[2:])]))


if __name__ == "__main__":
    for method in ("road", "bg"):
        run(
            f"[{method}] luz igual à calibração (0.3)",
            np.random.default_rng(7),
            method,
            strength=0.3,
        )
        run(
            f"[{method}] luz/sombras mudaram (0.8)",
            np.random.default_rng(7),
            method,
            strength=0.8,
            save=f"{D}/count_fails_{method}.png",
        )
        run(
            f"[{method}] só amarelos, luz 0.6",
            np.random.default_rng(7),
            method,
            strength=0.6,
            colors=["amarelo"],
        )

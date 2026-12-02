"""Robustez da delimitação automática: N cenas com câmera/luz/carros aleatórios vs. gabarito.

Uso: python avalia_autoroi.py <pasta com empty.png e car_sprite.png> [N]
"""

import sys

import cv2
import numpy as np
from autoroi import ROADS, detect_layout, draw_layout
from synth import lane_slots, load, paste_car, photometric, random_homography, warp_pts

D = sys.argv[1]
N = int(sys.argv[2]) if len(sys.argv) > 2 else 300
empty, sprite, gt = load(D)
h, w = empty.shape[:2]
rng = np.random.default_rng(42)
CORNER_TOL = 10  # px (~5% da largura da via, 184 px)
LINE_TOL = 8  # px de erro da linha central (meio da faixa tem ~46 px de folga)


def scenario(name, rot, persp, scale, strength, cars, border):
    res = {
        "ok": 0,
        "labels": 0,
        "corners": 0,
        "center": 0,
        "n": 0,
        "err": [],
        "lerr": [],
        "silent": 0,
    }
    fails = []
    for it in range(N):
        img = empty.copy()
        if cars:  # carros na pista durante a calibração
            for road in ROADS:
                k = int(rng.integers(0, cars + 1))
                arm = gt.arms[road]
                ang = np.degrees(np.arctan2(arm.direction[1], arm.direction[0]))
                for c in lane_slots(arm, 109, rng.uniform(5, 40), k):
                    paste_car(img, sprite, c, ang)
        hm = random_homography(rng, w, h, rot=rot, persp=persp, scale=scale)
        bval = tuple(
            int(v)
            for v in (rng.uniform(20, 70, 3) if border == "escuro" else rng.uniform(150, 200, 3))
        )
        img = cv2.warpPerspective(img, hm, (w, h), borderMode=cv2.BORDER_CONSTANT, borderValue=bval)
        img = photometric(img, rng, strength)
        lay = detect_layout(img)
        res["n"] += 1
        if not lay.ok:
            fails.append((it, lay.reason, img, lay))
            continue
        res["ok"] += 1
        gt_c = warp_pts(gt.corners, hm)
        dist = np.linalg.norm(gt_c[:, None] - lay.corners[None], axis=2)
        e = dist.min(axis=1).max()
        res["err"].append(e)
        res["corners"] += e < CORNER_TOL
        good_labels = True
        lerrs = []
        for road in ROADS:
            g_mid = warp_pts([gt.arms[road].polygon.mean(axis=0)], hm)[0]
            if (
                cv2.pointPolygonTest(
                    lay.arms[road].polygon.astype(np.float32), tuple(map(float, g_mid)), False
                )
                < 0
            ):
                good_labels = False
            # erro da linha central: distância de 3 pontos da linha do gabarito à linha detectada
            p0, d = gt.arms[road].center_line
            gpts = warp_pts([p0 + d * t for t in (-60, 0, 60)], hm)
            q0, qd = lay.arms[road].center_line
            n_ = np.array([-qd[1], qd[0]])
            lerrs.append(np.abs((gpts - q0) @ n_).max())
        res["labels"] += good_labels
        le = max(lerrs)
        res["lerr"].append(le)
        res["center"] += le < LINE_TOL
        if not (good_labels and e < CORNER_TOL and le < LINE_TOL):
            res["silent"] += 1
            fails.append((it, f"rótulos={good_labels} canto={e:.1f} linha={le:.1f}", img, lay))
    n = res["n"]
    pct = lambda k: f"{100 * res[k] / n:5.1f}%"  # noqa: E731
    err = np.array(res["err"]) if res["err"] else np.array([np.nan])
    lerr = np.array(res["lerr"]) if res["lerr"] else np.array([np.nan])
    print(
        f"{name:42s} n={n} achou={pct('ok')} rótulos={pct('labels')} "
        f"cantos<{CORNER_TOL}px={pct('corners')} linha<{LINE_TOL}px={pct('center')} "
        f"ACEITOU_ERRADO={pct('silent')} | "
        f"erro canto med/p95={np.median(err):.1f}/{np.percentile(err, 95):.1f} "
        f"linha med/p95={np.median(lerr):.1f}/{np.percentile(lerr, 95):.1f}"
    )
    return fails


ALL = {}
ALL["A"] = scenario(
    "A. calibração típica (rot±15,persp4%,luz .6)", 15, 0.04, (0.85, 1.15), 0.6, 0, "escuro"
)
ALL["B"] = scenario("B. câmera torta (rot±30, persp 8%)", 30, 0.08, (0.8, 1.15), 0.6, 0, "escuro")
ALL["C"] = scenario(
    "C. luz difícil (sombras fortes, luz 1.3)", 15, 0.04, (0.85, 1.15), 1.3, 0, "escuro"
)
ALL["D"] = scenario("D. carros na pista (até 2/via)", 15, 0.04, (0.85, 1.15), 0.6, 2, "escuro")
ALL["E"] = scenario("E. mesa clara ao redor da maquete", 15, 0.04, (0.85, 1.15), 0.6, 0, "claro")

# salva até 4 falhas por cenário para inspeção
for k, fails in ALL.items():
    tiles = [draw_layout(img, lay) for _, _, img, lay in fails[:4]]
    for (_, why, _, _), t in zip(fails[:4], tiles, strict=False):
        cv2.putText(t, why, (10, 470), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 2)
    if tiles:
        while len(tiles) < 4:
            tiles.append(np.zeros_like(tiles[0]))
        cv2.imwrite(f"{D}/fails_{k}.png", np.vstack([np.hstack(tiles[:2]), np.hstack(tiles[2:])]))

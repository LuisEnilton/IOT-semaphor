"""Matriz de confusão da contagem (real × obtido) e checagem na foto real de 30/11.

Uso: python matriz_confusao.py <pasta com empty.png, clean.png e car_sprite.png>
"""

import sys

import cv2
import numpy as np
from autoroi import ROADS, detect_layout, draw_layout
from counter import LaneCounter
from synth import lane_slots, load, paste_car, photometric, random_homography, warp_pts


def main(d: str) -> None:
    import avalia_contagem as tc  # reaproveita o gerador de cenas

    empty, sprite, gt = load(d)
    tc.empty, tc.sprite, tc.gt = empty, sprite, gt
    h, w = empty.shape[:2]
    rng = np.random.default_rng(11)
    conf = np.zeros((4, 5), int)
    for _ in range(120):
        hm = random_homography(rng, w, h, rot=15, persp=0.04, scale=(0.85, 1.15))
        warped = cv2.warpPerspective(empty, hm, (w, h), borderValue=(40, 30, 40))
        ref = photometric(warped, rng, 0.3)
        lay = detect_layout(ref)
        if not lay.ok:
            continue
        cnt = LaneCounter(lay, ref)
        scene, centers = tc.make_scene(rng)
        scene = cv2.warpPerspective(scene, hm, (w, h), borderValue=(40, 30, 40))
        scene = photometric(scene, rng, 0.6)
        truth = dict.fromkeys(ROADS, 0)
        for road, c, _ in centers:
            p = warp_pts([c], hm)[0]
            poly = warp_pts(gt.arms[road].incoming, hm)
            inside = cv2.pointPolygonTest(poly, tuple(map(float, p)), False) >= 0
            if 0 <= p[0] < w and 0 <= p[1] < h and inside:
                truth[road] += 1
        got = cnt.counts(scene)[0]
        for r in ROADS:
            conf[min(truth[r], 3), min(got[r], 4)] += 1
    print("matriz de confusão (linhas = real 0..3, colunas = obtido 0..4)")
    print(conf)
    for t in range(4):
        if conf[t].sum():
            print(f"real={t}: n={conf[t].sum()} acerto={100 * conf[t, t] / conf[t].sum():.1f}%")

    # foto real: calibra no fundo vazio e conta a foto limpa (carro no cruzamento)
    clean = cv2.imread(f"{d}/clean.png")
    lay = detect_layout(empty)
    c = LaneCounter(lay, empty)
    got, _, fg = c.counts(clean)
    print("foto real 30/11 (carro no cruzamento, fora das faixas de chegada):", got)
    vis = draw_layout(clean, lay)
    vis[fg > 0] = (0.5 * vis[fg > 0] + [0, 0, 127]).astype(np.uint8)
    # o mesmo carrinho real colado nas faixas de chegada: O = 2 encostados, L = 1
    sc = empty.copy()
    for road, n in (("O", 2), ("L", 1)):
        arm = lay.arms[road]
        ang = np.degrees(np.arctan2(arm.direction[1], arm.direction[0]))
        for p in lane_slots(arm, 109, 0, n):
            paste_car(sc, sprite, p, ang)
    got2, _, fg2 = c.counts(sc)
    print("carro real colado: O=2 (encostados) e L=1 ->", got2)
    v2 = draw_layout(sc, lay)
    v2[fg2 > 0] = (0.5 * v2[fg2 > 0] + [0, 0, 127]).astype(np.uint8)
    cv2.imwrite(f"{d}/count_real.png", np.hstack([vis, v2]))


if __name__ == "__main__":
    sys.argv += ["0"]  # avalia_contagem lê N do argv ao ser importado
    main(sys.argv[1])

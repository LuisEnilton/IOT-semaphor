"""Cenas sintéticas a partir da foto real: transforma câmera/luz e cola carrinhos nas faixas."""

import cv2
import numpy as np
from autoroi import detect_layout


def load(dirname):
    empty = cv2.imread(f"{dirname}/empty.png")
    sprite = cv2.imread(f"{dirname}/car_sprite.png", cv2.IMREAD_UNCHANGED)
    gt = detect_layout(empty)  # verificado visualmente (layout.png)
    assert gt.ok
    return empty, sprite, gt


def random_homography(rng, w, h, rot=30, scale=(0.8, 1.15), shift=40, persp=0.06):
    th = np.radians(rng.uniform(-rot, rot))
    s = rng.uniform(*scale)
    cx, cy = w / 2, h / 2
    a = np.array(
        [[s * np.cos(th), -s * np.sin(th), 0], [s * np.sin(th), s * np.cos(th), 0], [0, 0, 1]]
    )
    t1 = np.array([[1, 0, -cx], [0, 1, -cy], [0, 0, 1]])
    t2 = np.array(
        [
            [1, 0, cx + rng.uniform(-shift, shift)],
            [0, 1, cy + rng.uniform(-shift, shift)],
            [0, 0, 1],
        ]
    )
    hm = t2 @ a @ t1
    src = np.float32([[0, 0], [w, 0], [w, h], [0, h]])
    dst = cv2.perspectiveTransform(src[None], hm)[0]
    dst += rng.uniform(-persp, persp, dst.shape).astype(np.float32) * np.float32([w, h])
    return cv2.getPerspectiveTransform(src, dst)


def warp_pts(pts, hm):
    return cv2.perspectiveTransform(np.asarray(pts, np.float32).reshape(1, -1, 2), hm)[0]


def photometric(img, rng, strength=1.0):
    f = img.astype(np.float32) / 255
    f = f ** rng.uniform(1 - 0.3 * strength, 1 + 0.4 * strength)
    f *= rng.uniform(1 - 0.45 * strength, 1 + 0.35 * strength)
    f *= rng.uniform(1 - 0.1 * strength, 1 + 0.1 * strength, 3)  # temperatura de cor
    h, w = img.shape[:2]
    for _ in range(rng.integers(0, 3)):  # sombras (mão, câmera, objetos)
        poly = (rng.uniform(0, 1, (4, 2)) * [w, h]).astype(np.int32)
        hull = cv2.convexHull(poly)
        m = np.zeros((h, w), np.float32)
        cv2.fillPoly(m, [hull], 1.0)
        m = cv2.GaussianBlur(m, (31, 31), 0)
        f *= 1 - m[..., None] * rng.uniform(0.15, 0.45 * strength + 0.05)
    k = int(rng.integers(0, 2)) * 2 + 1
    if k > 1:
        f = cv2.GaussianBlur(f, (k, k), 0)
    f += rng.normal(0, rng.uniform(0, 0.03 * strength), f.shape)
    return np.clip(f * 255, 0, 255).astype(np.uint8)


def paste_car(img, sprite, center, angle_deg, scale=1.0, tint=None):
    """Cola o sprite (alpha) centrado em `center`, girado; tint = cor BGR para variar o carro."""
    rgb, a = sprite[..., :3].astype(np.float32), sprite[..., 3].astype(np.float32) / 255
    if tint is not None:
        # troca o matiz preservando a luminância (carros de outras cores);
        # as janelas escuras continuam escuras
        lum = cv2.cvtColor(sprite[..., :3], cv2.COLOR_BGR2GRAY).astype(np.float32)[..., None] / 255
        rgb = np.clip(np.array(tint, np.float32) * (lum * 1.6), 0, 255)
    h, w = a.shape
    m = cv2.getRotationMatrix2D((w / 2, h / 2), -angle_deg, scale)
    cos, sin = abs(m[0, 0]), abs(m[0, 1])
    nw, nh = int(w * cos + h * sin) + 2, int(w * sin + h * cos) + 2
    m[0, 2] += nw / 2 - w / 2
    m[1, 2] += nh / 2 - h / 2
    rgb = cv2.warpAffine(rgb, m, (nw, nh))
    a = cv2.warpAffine(a, m, (nw, nh))
    x0, y0 = int(center[0] - nw / 2), int(center[1] - nh / 2)
    H, W = img.shape[:2]
    xs, ys = max(0, x0), max(0, y0)
    xe, ye = min(W, x0 + nw), min(H, y0 + nh)
    if xe <= xs or ye <= ys:
        return img
    sub = img[ys:ye, xs:xe].astype(np.float32)
    aa = a[ys - y0 : ye - y0, xs - x0 : xe - x0, None]
    # sombra leve do carro
    sh = cv2.GaussianBlur(a, (9, 9), 0)[ys - y0 : ye - y0, xs - x0 : xe - x0, None]
    sub *= 1 - 0.25 * sh
    sub = sub * (1 - aa) + rgb[ys - y0 : ye - y0, xs - x0 : xe - x0] * aa
    img[ys:ye, xs:xe] = sub.astype(np.uint8)
    return img


def lane_slots(arm, car_len, gap, n):
    """Centros de n carros enfileirados na faixa de chegada, a partir da linha de retenção."""
    p0, d = arm.center_line
    right = np.array([-d[1], d[0]])
    # faixa de chegada: meio caminho entre a linha central e a borda (largura/4)
    lane_c = p0 + right * arm.width / 4
    # linha de retenção: projeção do lado do cruzamento (ponto do polígono mais avançado em d)
    stop = max((arm.polygon - lane_c) @ d)
    out = []
    for i in range(n):
        t = stop - car_len / 2 - 4 - i * (car_len + gap)
        out.append(lane_c + d * t)
    return out

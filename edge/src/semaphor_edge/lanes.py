"""Delimitação automática das vias da maquete a partir de uma foto (E4.1).

Funciona com a maquete VAZIA, vista de cima: pista clara e lisa, quadras hachuradas (escuras e com
textura), tracejado no meio de cada via e fundo escuro em volta. Estudo e números:
docs/visao-viabilidade.md.

1. pista = região lisa (textura baixa, invariante à luz) e clara; o fechamento morfológico apaga o
   tracejado; a maior região conexa é a cruz;
2. cantos côncavos do contorno da cruz = quinas internas das quadras, refinadas pela interseção das
   duas bordas; entre até 8 candidatos, vale o quadrilátero convexo de lados parecidos;
3. trecho do contorno entre dois cantos consecutivos = braço de uma via;
4. tracejado -> linha central -> faixa de chegada (mão direita) e faixa de saída;
5. rótulo N/L/S/O pelo ângulo do braço (cima = N), corrigido por `rotation_deg`.

Se a geometria não fecha, `Layout.ok` é False e `reason` explica: a calibração recusa em vez de
devolver vias erradas.
"""

import itertools
import unicodedata
from dataclasses import dataclass, field

import cv2
import numpy as np

from .protocol import ROADS

ROAD_COLORS = {"N": (0, 0, 255), "L": (0, 200, 0), "S": (255, 0, 0), "O": (0, 200, 200)}


def ascii_text(text: str) -> str:
    """Remove acentos: as fontes do cv2.putText só desenham ASCII (o resto vira '?')."""
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()


@dataclass
class Arm:
    road: str
    polygon: np.ndarray  # braço inteiro (as duas faixas), Nx2 em pixels
    incoming: np.ndarray  # faixa de chegada (onde a fila se forma), Nx2
    direction: np.ndarray  # vetor unitário da ponta do braço para o cruzamento
    center: np.ndarray  # um ponto da linha central
    dashes: int  # traços do tracejado usados (0 = linha central geométrica)
    width: float  # largura da via em pixels


@dataclass
class Layout:
    road_mask: np.ndarray
    corners: np.ndarray  # 4x2, quinas internas das quadras
    arms: dict[str, Arm] = field(default_factory=dict)
    dash_mask: np.ndarray | None = None
    ok: bool = True
    reason: str = ""


def texture_cv(gray: np.ndarray, win: int = 9) -> np.ndarray:
    """Coeficiente de variação local (desvio/média): ~0 na pista lisa, alto na hachura das quadras.

    Não muda com o ganho de luz: uma sombra suave multiplica média e desvio pelo mesmo fator.
    """
    g = cv2.GaussianBlur(gray, (3, 3), 0).astype(np.float32)
    mu = cv2.blur(g, (win, win))
    sd = np.sqrt(np.maximum(cv2.blur(g * g, (win, win)) - mu * mu, 0))
    return sd / (mu + 1)


def road_mask(img: np.ndarray, close_frac: float = 0.03, cv_max: float = 0.035) -> np.ndarray:
    """Máscara da pista (a cruz), com buracos (carros, sujeira) preenchidos."""
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    v = cv2.GaussianBlur(hsv[..., 2], (5, 5), 0)
    s = cv2.GaussianBlur(hsv[..., 1], (5, 5), 0)
    smooth = texture_cv(v) < cv_max
    if smooth.sum() < 100:
        return np.zeros(v.shape, np.uint8)
    # entre os pixels lisos, Otsu separa pista (clara) de fundo (escuro);
    # as quadras já saíram pela textura
    t, _ = cv2.threshold(v[smooth].reshape(-1, 1), 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    bright = smooth & (v > t)
    ref_v = float(np.median(v[bright])) if bright.any() else 255.0
    ref_s = float(np.median(s[bright])) if bright.any() else 0.0
    # pista sombreada: lisa, com saturação de pista (o fundo roxo é saturado) e não escura demais
    shaded = smooth & (v > 0.35 * ref_v) & (s < ref_s + 25)
    m = (bright | shaded).astype(np.uint8) * 255
    k = max(3, int(close_frac * max(img.shape[:2])) | 1)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, kernel)
    m = cv2.morphologyEx(m, cv2.MORPH_OPEN, kernel)
    n, lab, st, _ = cv2.connectedComponentsWithStats(m)
    if n < 2:
        return np.zeros_like(m)
    big = 1 + int(np.argmax(st[1:, cv2.CC_STAT_AREA]))
    m = np.where(lab == big, 255, 0).astype(np.uint8)
    cnts, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    filled = np.zeros_like(m)
    cv2.drawContours(filled, cnts, -1, 255, -1)
    return filled


def _concave_candidates(contour: np.ndarray, min_depth: float, keep: int = 8):
    hull = cv2.convexHull(contour, returnPoints=False)
    defects = cv2.convexityDefects(contour, hull)
    if defects is None:
        return []
    d = defects.reshape(-1, 4)
    d = d[d[:, 3] / 256.0 > min_depth]
    d = d[np.argsort(-d[:, 3])][:keep]
    return [(int(r[2]), r[3] / 256.0) for r in d]


def _corner_from_edges(pts: np.ndarray, i: int, width: float):
    """Canto = interseção das retas ajustadas às duas bordas da quadra que saem do canto côncavo.

    Usa só pontos entre 10% e 45% da largura da via a partir do canto: o fechamento morfológico
    arredonda o canto, e o ponto mais fundo do defeito desliza por esse arco.
    Devolve (canto, ok, (direção da borda para frente, direção da borda para trás)).
    """
    n = len(pts)
    a, b = max(3, int(0.10 * width)), max(8, int(0.45 * width))
    fwd = pts[[(i + k) % n for k in range(a, b)]].astype(np.float32)
    bwd = pts[[(i - k) % n for k in range(a, b)]].astype(np.float32)
    l1 = cv2.fitLine(fwd, cv2.DIST_HUBER, 0, 0.01, 0.01).ravel()
    l2 = cv2.fitLine(bwd, cv2.DIST_HUBER, 0, 0.01, 0.01).ravel()
    d1, p1, d2, p2 = l1[:2], l1[2:], l2[:2], l2[2:]
    den = d1[0] * d2[1] - d1[1] * d2[0]
    if abs(den) < np.sin(np.radians(45)):  # bordas quase paralelas: não é quina de quadra
        return pts[i].astype(float), False, None
    t = ((p2[0] - p1[0]) * d2[1] - (p2[1] - p1[1]) * d2[0]) / den
    c = p1 + t * d1
    if np.linalg.norm(c - pts[i]) > 0.2 * width:
        return pts[i].astype(float), False, None
    return c.astype(float), True, (d1.astype(float), d2.astype(float))


def _find_dashes(v: np.ndarray, arm_poly: np.ndarray, width: float):
    """Traços do tracejado no braço: manchas escuras (vs. pista ao redor), pequenas e alongadas."""
    m = np.zeros(v.shape, np.uint8)
    cv2.fillPoly(m, [arm_poly.astype(np.int32)], 255)
    m = cv2.erode(m, np.ones((7, 7), np.uint8))  # ignora a borda das quadras
    k = min(255, max(15, int(0.2 * width)) | 1)
    local = cv2.medianBlur(v, k)
    dark = ((v.astype(np.float32) < 0.75 * local) & (m > 0)).astype(np.uint8) * 255
    n, lab, st, cen = cv2.connectedComponentsWithStats(dark)
    pts, comps = [], []
    for i in range(1, n):
        area = st[i, cv2.CC_STAT_AREA]
        if not (0.0004 * width**2 < area < 0.03 * width**2):
            continue
        x, y, w, h = st[i, :4]
        ys, xs = np.where(lab[y : y + h, x : x + w] == i)
        (_, _), (rw, rh), _ = cv2.minAreaRect(np.column_stack([xs, ys]).astype(np.float32))
        long_, short = max(rw, rh), max(1.0, min(rw, rh))
        if long_ > 0.35 * width or long_ < 1.8 * short:  # traço: curto em relação à via e alongado
            continue
        pts.append(cen[i])
        comps.append(i)
    return np.array(pts, float).reshape(-1, 2), lab, comps


def _fit_center(pts: np.ndarray, direction: np.ndarray, fallback: np.ndarray):
    """Linha central: RANSAC sobre os centros dos traços, com direção ~paralela ao braço."""
    if len(pts) >= 2:
        best, best_in = None, []
        for i in range(len(pts)):
            for j in range(i + 1, len(pts)):
                d = pts[j] - pts[i]
                nd = np.linalg.norm(d)
                if nd < 1e-6:
                    continue
                d = d / nd
                if abs(d @ direction) < 0.94:  # mais de ~20° do eixo do braço
                    continue
                nrm = np.array([-d[1], d[0]])
                inl = np.where(np.abs((pts - pts[i]) @ nrm) < 6)[0]
                if len(inl) > len(best_in):
                    best, best_in = (pts[i], d), inl
        if best is not None and len(best_in) >= 2:
            sel = pts[best_in].astype(np.float32)
            vx, vy, x0, y0 = cv2.fitLine(sel, cv2.DIST_L2, 0, 0.01, 0.01).ravel()
            d = np.array([vx, vy], float)
            if d @ direction < 0:
                d = -d
            return np.array([x0, y0], float), d, len(best_in)
    return np.asarray(fallback, float), direction, 0


def _clip_halfplane(poly: np.ndarray, p0: np.ndarray, normal: np.ndarray) -> np.ndarray:
    """Parte do polígono com (x - p0)·normal >= 0 (Sutherland-Hodgman)."""
    out = []
    n = len(poly)
    for i in range(n):
        a, b = poly[i], poly[(i + 1) % n]
        da, db = (a - p0) @ normal, (b - p0) @ normal
        if da >= 0:
            out.append(a)
        if (da >= 0) != (db >= 0):
            out.append(a + da / (da - db) * (b - a))
    return np.array(out, float)


def road_for_angle(outward: np.ndarray, rotation_deg: float = 0.0) -> str:
    """Rótulo da via cujo braço aponta para `outward` (y para baixo): cima N, direita L..."""
    ang = np.degrees(np.arctan2(outward[0], -outward[1]))  # 0 = cima, 90 = direita
    ang = (ang - rotation_deg) % 360
    return ROADS[int(((ang + 45) % 360) // 90)]


def detect_layout(img: np.ndarray, rotation_deg: float = 0.0) -> Layout:
    """Acha as 4 vias na foto da maquete vazia.

    rotation_deg: quanto a câmera está girada (graus, sentido horário); 0 = norte no topo da imagem.
    """
    h, w = img.shape[:2]
    mask = road_mask(img)
    v = cv2.GaussianBlur(cv2.cvtColor(img, cv2.COLOR_BGR2HSV)[..., 2], (3, 3), 0)
    empty = np.zeros((0, 2))
    cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    if not cnts:
        return Layout(mask, empty, ok=False, reason="pista não encontrada")
    c = max(cnts, key=cv2.contourArea)
    pts = c[:, 0, :].astype(float)
    cands = _concave_candidates(c, min_depth=0.04 * min(h, w))
    if len(cands) < 4:
        return Layout(mask, empty, ok=False, reason=f"{len(cands)} cantos de quadra (esperado 4)")

    # Entre os candidatos (quinas de quadra, mas também entalhes de carros/sujeira), escolhe os 4
    # que formam o quadrilátero mais consistente: convexo, lados parecidos, bordas retas.
    best = None
    for combo in itertools.combinations(sorted(cands), 4):
        idx = [ci for ci, _ in combo]
        rough = np.array([pts[i] for i in idx])
        width = float(np.mean([np.linalg.norm(rough[i] - rough[(i + 1) % 4]) for i in range(4)]))
        refined = [_corner_from_edges(pts, i, width) for i in idx]
        if not all(ok for _, ok, _ in refined):
            continue
        corners = np.array([p for p, _, _ in refined])
        sides = [np.linalg.norm(corners[i] - corners[(i + 1) % 4]) for i in range(4)]
        quad = corners.astype(np.float32).reshape(-1, 1, 2)
        if not cv2.isContourConvex(quad) or max(sides) > 1.8 * min(sides):
            continue
        score = sum(dep for _, dep in combo) - 2.0 * (max(sides) - min(sides))
        if best is None or score > best[0]:
            best = (score, idx, corners, refined, float(np.mean(sides)))
    if best is None:
        return Layout(mask, empty, ok=False, reason="cruzamento com geometria inconsistente")

    _, idx, corners, refined, width = best
    layout = Layout(mask, corners)
    dash_mask = np.zeros(mask.shape, np.uint8)
    for k in range(4):
        i0, i1 = idx[k], idx[(k + 1) % 4]
        seg = pts[i0 : i1 + 1] if i1 > i0 else np.vstack([pts[i0:], pts[: i1 + 1]])
        seg = seg.copy()
        seg[0], seg[-1] = corners[k], corners[(k + 1) % 4]
        approx = cv2.approxPolyDP(seg.astype(np.float32).reshape(-1, 1, 2), 2.0, True)
        poly = approx.reshape(-1, 2).astype(float)
        mid_side = (corners[k] + corners[(k + 1) % 4]) / 2
        far = seg[np.argmax(np.linalg.norm(seg - mid_side, axis=1))]
        # eixo do braço = bissetriz das duas bordas (a "para frente" do canto k e a "para trás"
        # do canto k+1, ambas ao longo deste braço)
        e1 = refined[k][2][0]
        e2 = refined[(k + 1) % 4][2][1]
        e1 = e1 if (far - mid_side) @ e1 > 0 else -e1
        e2 = e2 if (far - mid_side) @ e2 > 0 else -e2
        outward = (e1 + e2) / (np.linalg.norm(e1 + e2) + 1e-9)
        road = road_for_angle(outward, rotation_deg)
        dpts, lab, comps = _find_dashes(v, poly, width)
        p0, d, ndash = _fit_center(dpts, -outward, mid_side)
        if ndash:
            nrm = np.array([-d[1], d[0]])
            for ci in comps:
                cc = np.column_stack(np.where(lab == ci)[::-1])
                if np.min(np.abs((cc - p0) @ nrm)) < 6:
                    dash_mask[lab == ci] = 255
        # mão direita: para quem anda na direção `d`, a direita na imagem (y para baixo) é (-dy, dx)
        right = np.array([-d[1], d[0]])
        incoming = _clip_halfplane(poly, p0, right)
        layout.arms[road] = Arm(road, poly, incoming, d, p0, ndash, width)
    if len(layout.arms) != 4:
        layout.ok = False
        layout.reason = f"rótulos repetidos {sorted(layout.arms)}: confira a rotação da câmera"
    layout.dash_mask = cv2.dilate(dash_mask, np.ones((5, 5), np.uint8))
    return layout


def draw_layout(img: np.ndarray, layout: Layout, show_reason: bool = True) -> np.ndarray:
    """Imagem de conferência: faixas de chegada preenchidas, braços, linhas centrais e cantos."""
    out = img.copy()
    if not layout.ok:
        cnts, _ = cv2.findContours(layout.road_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        cv2.drawContours(out, cnts, -1, (0, 0, 255), 2)
        if show_reason:
            text = ascii_text(layout.reason)
            cv2.putText(out, text, (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 255), 2)
    over = out.copy()
    for road, arm in layout.arms.items():
        cv2.fillPoly(over, [arm.incoming.astype(np.int32)], ROAD_COLORS[road])
    out = cv2.addWeighted(over, 0.3, out, 0.7, 0)
    for road, arm in layout.arms.items():
        cv2.polylines(out, [arm.polygon.astype(np.int32)], True, ROAD_COLORS[road], 2)
        a = (arm.center - arm.direction * 2000).astype(int)
        b = (arm.center + arm.direction * 2000).astype(int)
        cv2.line(out, (int(a[0]), int(a[1])), (int(b[0]), int(b[1])), (255, 255, 255), 1)
        cx, cy = arm.incoming.mean(axis=0).astype(int)
        cv2.putText(
            out, road, (int(cx) - 8, int(cy) + 8), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 0, 0), 3
        )
    for p in layout.corners:
        cv2.circle(out, (int(p[0]), int(p[1])), 5, (255, 0, 255), -1)
    return out

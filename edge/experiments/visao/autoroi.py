"""Protótipo: delimitação automática das vias da maquete a partir da imagem (sem ROIs manuais).

Pipeline:
1. pista = região lisa (textura baixa, invariante à luz) e clara; o fechamento morfológico apaga o
   tracejado;
2. maior componente conexo = a cruz; buracos (carros) preenchidos;
3. defeitos de convexidade do contorno da cruz = cantos internos das quadras (refinados pela
   interseção das bordas) = quadrilátero do cruzamento;
4. trecho do contorno entre dois cantos consecutivos = um braço (via);
5. tracejado (manchas escuras pequenas e alongadas dentro do braço) -> linha central ->
   faixa de chegada (mão direita, trânsito brasileiro) e faixa de saída;
6. rótulo N/L/S/O pelo ângulo do braço (cima = N), com rotação configurável.
"""

import itertools
from dataclasses import dataclass, field

import cv2
import numpy as np

ROADS = ("N", "L", "S", "O")


@dataclass
class Arm:
    road: str
    polygon: np.ndarray  # braço inteiro (as duas faixas)
    incoming: np.ndarray  # faixa de chegada (fila)
    direction: np.ndarray  # vetor unitário da ponta do braço para o cruzamento
    center_line: tuple  # (ponto, direção) da linha central
    dashes: int  # quantos traços do tracejado foram achados
    width: float  # largura da via em px


@dataclass
class Layout:
    road_mask: np.ndarray
    corners: np.ndarray  # 4x2, cantos internos das quadras
    arms: dict = field(default_factory=dict)
    dash_mask: np.ndarray | None = None
    ok: bool = True
    reason: str = ""


def texture_cv(gray: np.ndarray, win: int = 9) -> np.ndarray:
    """Coeficiente de variação local (desvio/média): ~0 na pista lisa, alto na hachura das quadras.

    É invariante a ganho de luz (sombra suave multiplica média e desvio pelo mesmo fator).
    """
    g = cv2.GaussianBlur(gray, (3, 3), 0).astype(np.float32)
    mu = cv2.blur(g, (win, win))
    sd = np.sqrt(np.maximum(cv2.blur(g * g, (win, win)) - mu * mu, 0))
    return sd / (mu + 1)


def road_mask(img: np.ndarray, close_frac: float = 0.03, cv_max: float = 0.035) -> np.ndarray:
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    v = cv2.GaussianBlur(hsv[..., 2], (5, 5), 0)
    s = cv2.GaussianBlur(hsv[..., 1], (5, 5), 0)
    smooth = texture_cv(v) < cv_max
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
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
    m = cv2.morphologyEx(m, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
    n, lab, st, _ = cv2.connectedComponentsWithStats(m)
    if n < 2:
        return np.zeros_like(m)
    big = 1 + int(np.argmax(st[1:, cv2.CC_STAT_AREA]))
    m = np.where(lab == big, 255, 0).astype(np.uint8)
    # preenche buracos (carros, sujeira) que não tocam a borda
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


def _corner_from_edges(pts, i, width):
    """Canto = interseção das retas ajustadas às duas bordas da quadra que saem do canto côncavo.

    Usa só pontos entre 10% e 45% da largura da via a partir do canto: o fechamento morfológico
    arredonda o canto, e o ponto mais fundo do defeito desliza por esse arco.
    """
    n = len(pts)
    a, b = max(3, int(0.10 * width)), max(8, int(0.45 * width))
    fwd = pts[[(i + k) % n for k in range(a, b)]].astype(np.float32)
    bwd = pts[[(i - k) % n for k in range(a, b)]].astype(np.float32)
    l1 = cv2.fitLine(fwd, cv2.DIST_HUBER, 0, 0.01, 0.01).ravel()
    l2 = cv2.fitLine(bwd, cv2.DIST_HUBER, 0, 0.01, 0.01).ravel()
    d1, p1, d2, p2 = l1[:2], l1[2:], l2[:2], l2[2:]
    den = d1[0] * d2[1] - d1[1] * d2[0]
    if abs(den) < np.sin(np.radians(45)):  # bordas quase paralelas: não é canto de quadra
        return pts[i].astype(float), False, None
    t = ((p2[0] - p1[0]) * d2[1] - (p2[1] - p1[1]) * d2[0]) / den
    c = p1 + t * d1
    if np.linalg.norm(c - pts[i]) > 0.2 * width:
        return pts[i].astype(float), False, None
    # retas: (ponto, direção) da borda que segue o contorno para frente e para trás
    return c.astype(float), True, ((p1, d1), (p2, d2))


def find_dashes(v, arm_poly, width):
    """Traços do tracejado no braço: manchas escuras (vs. pista ao redor), pequenas e alongadas."""
    m = np.zeros(v.shape, np.uint8)
    cv2.fillPoly(m, [arm_poly.astype(np.int32)], 255)
    m = cv2.erode(m, np.ones((7, 7), np.uint8))  # ignora a borda das quadras
    k = max(15, int(0.2 * width)) | 1
    local = cv2.medianBlur(v, min(k, 255))
    dark = ((v.astype(np.float32) < 0.75 * local) & (m > 0)).astype(np.uint8) * 255
    n, lab, st, cen = cv2.connectedComponentsWithStats(dark)
    pts, comps = [], []
    for i in range(1, n):
        a = st[i, cv2.CC_STAT_AREA]
        if not (0.0004 * width**2 < a < 0.03 * width**2):
            continue
        ys, xs = np.where(lab[st[i, 1] : st[i, 1] + st[i, 3], st[i, 0] : st[i, 0] + st[i, 2]] == i)
        (_, _), (rw, rh), _ = cv2.minAreaRect(np.column_stack([xs, ys]).astype(np.float32))
        long_, short = max(rw, rh), max(1.0, min(rw, rh))
        if long_ > 0.35 * width or long_ < 1.8 * short:  # traço: curto em relação à via e alongado
            continue
        pts.append(cen[i])
        comps.append(i)
    return np.array(pts, float).reshape(-1, 2), lab, comps


def _fit_center(pts, direction, fallback_point):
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
                if abs(d @ direction) < 0.94:  # > ~20° do eixo do braço: descarta
                    continue
                nrm = np.array([-d[1], d[0]])
                inl = np.where(np.abs((pts - pts[i]) @ nrm) < 6)[0]
                if len(inl) > len(best_in):
                    best, best_in = (pts[i], d), inl
        if best is not None and len(best_in) >= 2:
            sel = pts[best_in].astype(np.float32)
            vx, vy, x0, y0 = cv2.fitLine(sel, cv2.DIST_L2, 0, 0.01, 0.01).ravel()
            d = np.array([vx, vy])
            if d @ direction < 0:
                d = -d
            return np.array([x0, y0]), d, len(best_in)
    return np.asarray(fallback_point, float), direction, 0


def _clip_halfplane(poly, p0, normal):
    """Parte do polígono com (x - p0)·normal >= 0 (Sutherland-Hodgman)."""
    out = []
    n = len(poly)
    for i in range(n):
        a, b = poly[i], poly[(i + 1) % n]
        da, db = (a - p0) @ normal, (b - p0) @ normal
        if da >= 0:
            out.append(a)
        if (da >= 0) != (db >= 0):
            t = da / (da - db)
            out.append(a + t * (b - a))
    return np.array(out, float)


def detect_layout(img: np.ndarray, rotation_deg: float = 0.0) -> Layout:
    """rotation_deg: giro da câmera (graus, horário); 0 = norte no topo da imagem."""
    h, w = img.shape[:2]
    mask = road_mask(img)
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    v = cv2.GaussianBlur(hsv[..., 2], (3, 3), 0)
    cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    if not cnts:
        return Layout(mask, np.zeros((0, 2)), ok=False, reason="pista não encontrada")
    c = max(cnts, key=cv2.contourArea)
    pts = c[:, 0, :].astype(float)
    cands = _concave_candidates(c, min_depth=0.04 * min(h, w))
    if len(cands) < 4:
        return Layout(
            mask, np.zeros((0, 2)), ok=False, reason=f"{len(cands)} cantos côncavos (esperado 4)"
        )
    # Entre os candidatos (cantos de quadra, mas também entalhes de carros/sujeira), escolhe os 4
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
        if not cv2.isContourConvex(corners.astype(np.float32).reshape(-1, 1, 2)) or max(
            sides
        ) > 1.8 * min(sides):
            continue
        score = sum(dep for _, dep in combo) - 2.0 * (max(sides) - min(sides))
        if best is None or score > best[0]:
            best = (score, idx, corners, refined, float(np.mean(sides)))
    if best is None:
        return Layout(
            mask, np.zeros((0, 2)), ok=False, reason="cruzamento com geometria inconsistente"
        )
    _, idx, corners, refined, width = best
    layout = Layout(mask, corners)
    dash_mask = np.zeros(mask.shape, np.uint8)

    for k in range(4):
        i0, i1 = idx[k], idx[(k + 1) % 4]
        seg = pts[i0 : i1 + 1] if i1 > i0 else np.vstack([pts[i0:], pts[: i1 + 1]])
        seg[0], seg[-1] = corners[k], corners[(k + 1) % 4]
        poly = (
            cv2.approxPolyDP(seg.astype(np.float32).reshape(-1, 1, 2), 2.0, True)
            .reshape(-1, 2)
            .astype(float)
        )
        mid_side = (corners[k] + corners[(k + 1) % 4]) / 2
        far = seg[np.argmax(np.linalg.norm(seg - mid_side, axis=1))]
        # eixo do braço = bissetriz das duas bordas (a "para frente" do canto k e a "para trás"
        # do canto k+1)
        e1 = refined[k][2][0][1]
        e2 = refined[(k + 1) % 4][2][1][1]
        e1 = e1 if (far - mid_side) @ e1 > 0 else -e1
        e2 = e2 if (far - mid_side) @ e2 > 0 else -e2
        outward = (e1 + e2) / (np.linalg.norm(e1 + e2) + 1e-9)
        direction = -outward  # da ponta para o cruzamento
        ang = np.degrees(np.arctan2(outward[0], -outward[1]))  # 0 = braço para cima, 90 = direita
        ang = (ang - rotation_deg) % 360
        road = ROADS[int(((ang + 45) % 360) // 90)]  # cima N, direita L, baixo S, esquerda O
        dpts, lab, comps = find_dashes(v, poly, width)
        p0, d, ndash = _fit_center(dpts, direction, mid_side)
        if ndash:
            for ci in comps:
                cc = np.array(np.where(lab == ci)[::-1]).T
                if np.min(np.abs((cc - p0) @ np.array([-d[1], d[0]]))) < 6:
                    dash_mask[lab == ci] = 255
        # mão direita: para quem vai na direção `d`, a direita na imagem (y para baixo) é (-dy, dx)
        right = np.array([-d[1], d[0]])
        incoming = _clip_halfplane(poly, p0, right)
        layout.arms[road] = Arm(road, poly, incoming, d, (p0, d), ndash, width)
    if len(layout.arms) != 4:
        layout.ok, layout.reason = False, f"rótulos repetidos: {sorted(layout.arms)}"
    layout.dash_mask = cv2.dilate(dash_mask, np.ones((5, 5), np.uint8))
    return layout


COLORS = {"N": (0, 0, 255), "L": (0, 200, 0), "S": (255, 0, 0), "O": (0, 200, 200)}


def draw_layout(img, layout: Layout):
    out = img.copy()
    if not layout.ok:
        cv2.putText(out, layout.reason, (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 255), 2)
    over = out.copy()
    for road, arm in layout.arms.items():
        cv2.fillPoly(over, [arm.incoming.astype(np.int32)], COLORS[road])
    out = cv2.addWeighted(over, 0.3, out, 0.7, 0)
    for road, arm in layout.arms.items():
        cv2.polylines(out, [arm.polygon.astype(np.int32)], True, COLORS[road], 2)
        p0, d = arm.center_line
        a, b = (p0 - d * 400).astype(int), (p0 + d * 400).astype(int)
        cv2.line(out, tuple(map(int, a)), tuple(map(int, b)), (255, 255, 255), 1)
        c = arm.incoming.mean(axis=0).astype(int)
        cv2.putText(
            out,
            f"{road} ({arm.dashes})",
            tuple(map(int, c)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.6,
            (0, 0, 0),
            2,
        )
    for p in layout.corners:
        cv2.circle(out, tuple(map(int, p)), 5, (255, 0, 255), -1)
    return out

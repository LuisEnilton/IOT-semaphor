"""Prepara os dados de teste a partir da captura de 30/11.

Remove o overlay (ROIs desenhadas), extrai o carrinho (sprite com alpha) e gera o fundo vazio.
Uso: python prep.py <captura.png> <pasta de saída>
"""

import sys

import cv2
import numpy as np

src, out = sys.argv[1], sys.argv[2]
im = cv2.imread(src)
over = np.zeros(im.shape[:2], np.uint8)
for c in [(0, 0, 255), (0, 200, 0), (255, 0, 0), (0, 200, 200)]:
    d = np.abs(im.astype(int) - c).max(axis=2)
    over |= (d < 60).astype(np.uint8) * 255
# só pixels muito saturados (o overlay), para não pegar o carrinho
hsv = cv2.cvtColor(im, cv2.COLOR_BGR2HSV)
over &= (hsv[..., 1] > 200).astype(np.uint8) * 255
over = cv2.dilate(over, np.ones((3, 3), np.uint8), 2)
clean = cv2.inpaint(im, over, 3, cv2.INPAINT_TELEA)
cv2.imwrite(f"{out}/clean.png", clean)
cv2.imwrite(f"{out}/overlay_mask.png", over)
# carrinho: caixa aproximada e máscara do que não é pista clara
x0, y0, x1, y1 = 212, 158, 332, 222
roi = clean[y0:y1, x0:x1]
h = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
m = ((h[..., 1] > 55) | (h[..., 2] < 150)).astype(np.uint8) * 255
m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
n, lab, st, _ = cv2.connectedComponentsWithStats(m)
k = 1 + np.argmax(st[1:, cv2.CC_STAT_AREA])
m = np.where(lab == k, 255, 0).astype(np.uint8)
m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
cnts, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
m[:] = 0
cv2.drawContours(m, cnts, -1, 255, -1)
bx, by, bw, bh = cv2.boundingRect(m)
print("carro bbox", (x0 + bx, y0 + by, bw, bh), "area", int((m > 0).sum()))
sprite = np.dstack([roi, m])[by : by + bh, bx : bx + bw]
cv2.imwrite(f"{out}/car_sprite.png", sprite)
full = np.zeros(im.shape[:2], np.uint8)
full[y0:y1, x0:x1] = m
empty = cv2.inpaint(clean, cv2.dilate(full, np.ones((7, 7), np.uint8)), 7, cv2.INPAINT_TELEA)
cv2.imwrite(f"{out}/empty.png", empty)

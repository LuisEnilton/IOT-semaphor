# Visão computacional: fila de veículos por via

O Pi conta quantos veículos esperam em cada via (`N`, `L`, `S`, `O`) com a câmera e o
[Ultralytics YOLO26](https://docs.ultralytics.com/guides/raspberry-pi/). O controlador de fases vai usar
essa contagem para decidir o tempo de verde.

```
câmera -> YOLO26n NCNN -> ByteTrack -> memória (TrackHold) -> caixa na faixa/ROI -> mediana -> {N: 3, ...}
vision.py   vision.py      vision.py      counting.py          vision/counting.py    counting.py
```

Há duas formas de dizer onde fica cada via:

- **Automática (recomendada):** `make calibrar` acha as 4 vias e as faixas de chegada na foto da maquete
  vazia (`lanes.py`), e `make contar` conta as caixas do YOLO cujo **centro** cai na faixa de chegada.
  Detalhes e números: [visao-viabilidade.md](visao-viabilidade.md).
- **Manual:** ROIs desenhadas em `rois.json` (seção 3), usadas pelo `make count` (ponto de apoio na ROI).

- `counting.py` é lógica pura e testada no CI. Contém `VehicleCounter`, `count_by_roi`, `TrackHold`,
  `Smoother` e `SimulatedCounter`.
- `vision.py` depende do hardware e do extra `vision`. Contém `Camera`, `YoloCounter` e `draw`.

## 1. Câmera

A câmera atual é uma OV5647 (Camera Module v1.3), ligada no conector CSI do Pi 5. Uma Camera Module 3
precisaria de um cabo adaptador de 15 para 22 pinos.

```
rpicam-hello --list-cameras     # deve listar a câmera
rpicam-hello -t 5000            # preview (precisa de tela)
```

Posicione a câmera **de cima**, enquadrando as 4 aproximações do cruzamento.

## 2. Instalação (no Pi)

```
make setup-pi        # se ainda não fez (venv com --system-site-packages, para enxergar o picamera2)
make setup-vision    # pip install -e "edge[dev,vision]" (ultralytics + torch CPU) e cria edge/rois.json
make vision-export   # baixa o yolo26n.pt e exporta para edge/yolo26n_ncnn_model/
```

Usamos o venv do projeto, e não o Docker do artigo da Raspberry Pi. Assim o picamera2 do apt continua
acessível.

Se aparecer `Illegal instruction` ou um torch com CUDA, reinstale o torch CPU:
`edge/.venv/bin/pip install --force-reinstall torch torchvision --index-url https://download.pytorch.org/whl/cpu`.

**Por que NCNN?** Benchmark da Ultralytics no Pi 5, YOLO26n com imgsz 640:

| Formato | Tempo por imagem |
|---|---|
| PyTorch | ~299 ms |
| ONNX | ~126 ms |
| **NCNN** | **~67 ms** |

Medido no nosso Pi 5 (nov/2026, com o desktop, VS Code e Chromium abertos): de 100 a 400 ms por leitura,
incluindo captura, pré e pós-processamento. Para medir fila isso basta. Sem a interface gráfica, fica
mais rápido.

Só os tamanhos `n` e `s` são viáveis no Pi. Para ganhar velocidade, use `VISION_IMGSZ=320`.

## 3. ROIs manuais (uma região por via)

Só para o `make count`. O `make contar` dispensa este passo (usa o `make calibrar`).

1. `make snapshot` (ou `semaphor-edge snapshot`) salva um frame em `edge/snapshots/`.
2. Abra a imagem num editor qualquer (GIMP, por exemplo) e anote os cantos da área de **espera** de cada
   via, em pixels. O frame padrão tem 640×480.
3. Edite `edge/rois.json`, que tem o mesmo formato de `rois.example.json`. Esse arquivo é local e
   ignorado pelo git.
4. `make count` abre a janela com as caixas detectadas, o ponto de apoio de cada veículo (o centro da
   base da caixa) e as ROIs com a contagem. Ajuste até a contagem bater. Pressione `q` para sair.

Uma detecção conta para a via cuja ROI contém o seu ponto de apoio. Detecções fora de todas as ROIs são
ignoradas.

### Estabilização da contagem

O detector às vezes perde um objeto por um ou dois frames, ou o vê com outra classe. Para a fila não
oscilar, a contagem passa por quatro filtros:

1. **NMS agnóstico:** se o modelo vê o mesmo objeto como `mouse` e como `remote`, fica só uma caixa.
2. **Rastreamento (ByteTrack):** cada objeto ganha um ID. Para **começar** a ser contado, ele precisa de
   confiança ≥ `VISION_CONF`. Depois de rastreado, detecções fracas (até 0,1) bastam para mantê-lo.
3. **Memória (`TrackHold`):** um objeto rastreado continua contando por `VISION_HOLD` frames mesmo sem
   nenhuma detecção.
4. **Mediana:** a contagem final é a mediana das últimas `VISION_SMOOTH` leituras (cerca de 2 s no Pi 5).

O preço é um atraso: um veículo que sai da via demora até `VISION_HOLD` frames mais metade da janela da
mediana para sair da contagem. Num semáforo isso não atrapalha, porque a fila muda devagar.

| Sintoma | Ajuste |
|---|---|
| Objeto some e volta | Aumente `VISION_HOLD` (ex.: 10) ou baixe `VISION_CONF` (ex.: 0,3) |
| Contagem demora a reagir | Diminua `VISION_SMOOTH` (ex.: 5) e `VISION_HOLD` (ex.: 3) |
| Objetos inexistentes aparecem | Aumente `VISION_CONF` (ex.: 0,5) |
| Mesmo objeto troca de classe | Liste todas as classes que ele recebe em `VISION_CLASSES` |

Para comparar com a detecção crua, use `VISION_TRACK=0`.

Nenhum ajuste de software compensa uma imagem ruim. Antes de mexer nos números, confira o foco (a
OV5647 tem foco fixo e borra objetos próximos), a luz constante, o fundo fosco e contrastante e o
tamanho dos objetos (pelo menos uns 40 px no frame de 640×480).

## 4. O que conta como veículo

Isso é configurado no `edge/.env`:

```
VISION_MODEL=yoloe-26n-seg-pf.pt # YOLOE "prompt-free": detecta qualquer objeto (baixa sozinho)
VISION_CLASSES=                  # vazio = todas (padrão)
VISION_EXCLUDE=person,hand,arm,glove,man,woman,child,skin   # descartadas (a mão que põe o carro)
VISION_CONF=0.3                  # confiança para começar a contar um objeto
VISION_IMGSZ=480                 # ~1 s por leitura no Pi 5 (640 = ~1,7 s; 320 perde carrinhos)
VISION_TRACK=1                   # rastreamento ByteTrack (0 = detecção crua)
VISION_HOLD=2                    # leituras que um objeto rastreado conta sem ser detectado
VISION_SMOOTH=3                  # tamanho da mediana, em leituras
```

**Por que YOLOE?** O YOLO COCO (`yolo26n_ncnn_model`) não reconhece o Hot Wheels visto de cima: ele
detecta a mão que posiciona o carrinho, mas não o carrinho. O YOLOE-26 *prompt-free* tem vocabulário de
~4.500 classes e **localiza** o carrinho com caixa justa (conf. 0,4–0,75), mas com nomes sem sentido
("magnet", "toy gun", "electricity"). Por isso o `contar` ignora o nome e filtra pelo **tamanho** da
caixa em relação à largura da via (carrinho ≈ 0,6 × 0,3): lado maior entre 0,25 e 1,2 e lado menor até
0,45. Isso descarta o tracejado, as quadras e trechos de pista que o modelo também vê como objetos.
Prompts de texto ("toy car", "car") no YOLOE **não** funcionaram. O export NCNN do YOLOE não ficou mais
rápido e duplicou caixas; use o `.pt`.

Com o YOLO COCO (`VISION_MODEL=yolo26n_ncnn_model`, ~170 ms) volte `VISION_IMGSZ=640`,
`VISION_HOLD=5` e `VISION_SMOOTH=9`. Se nenhum detector servir, há duas saídas:

- **Simular:** use objetos que o COCO detecta bem, por exemplo `VISION_CLASSES=bottle,cup`, e coloque
  garrafas ou copos na via.
- **Fine-tuning:**
  1. colete de 150 a 300 frames com `semaphor-edge snapshot`, variando posição, quantidade e luz;
  2. anote os frames no formato YOLO, com a classe `car` (Roboflow ou CVAT);
  3. treine **no notebook ou no Colab**, não no Pi:
     `yolo train model=yolo26n.pt data=maquete.yaml epochs=100 imgsz=640`;
  4. copie o `runs/detect/train/weights/best.pt` para `edge/` no Pi;
  5. exporte com `yolo export model=best.pt format=ncnn`;
  6. aponte `VISION_MODEL=best_ncnn_model` e `VISION_CLASSES=car`.

Pesos (`*.pt`, `*_ncnn_model/`), datasets e snapshots não vão para o git.

## 5. Sem câmera

`semaphor-edge count --sim` gera filas simuladas: cada via varia ±1 veículo por leitura. Isso permite
desenvolver o controlador no notebook. No código, qualquer classe com `counts() -> dict[str, int]` serve
como `VehicleCounter`.

## 6. Controlador com a câmera (`make run-camera`)

```
make calibrar                      # uma vez, maquete VAZIA (s salva)
make run-camera                    # câmera + algoritmo de fila + janela ao vivo
make run-camera ARGS=--tela-cheia  # já em tela cheia (t alterna)
semaphor-edge run --camera --sem-janela   # sem tela (ssh)
make run-camera-amb                # + ambulância pelo celular (docs/veiculo-de-emergencia.md)
```

O verde de cada grupo vem da fila contada pela câmera, pelo mesmo algoritmo do `run-sim` (maior fila ×
`SEC_PER_VEHICLE`, entre `MIN_GREEN_S` e `MAX_GREEN_S`; ver [algoritmo-de-fila.md](algoritmo-de-fila.md)).
A janela mostra a câmera, as caixas dos carrinhos, a fila de cada via e uma bolinha com a cor atual de cada
semáforo. Teclas: `t` tela cheia, `f` salva foto em `edge/calibracao/fotos/`, `q`/Esc para o controlador
(o ESP32 volta ao ciclo local em ~10 s).

Como funciona:

- A câmera e o YOLO (~1 s por leitura no Pi 5) rodam numa **thread** (`traffic.BackgroundCounter`). O
  controlador lê só a **última contagem**, então o heartbeat de 1 s (regra 3) não atrasa: medido no Pi, o
  laço de 50 ms do controlador ficou em no máximo 56 ms com o YOLO rodando.
- Ao iniciar, espera a primeira leitura (o modelo leva ~3 s para carregar).
- **Sem contagem** (câmera travada, erro ou leitura com mais de 5 s): aquele verde usa o tempo fixo
  `GREEN_S`, com aviso no log e na janela. As vias A e B continuam alternando, então nenhuma fica sem verde.
- As opções do detector vêm do `.env` (`VISION_*`); a calibração, de `edge/calibracao/` (`--pasta`).
- Com `make run-camera-amb`, o celular da ambulância (Bluetooth, `EMERGENCY_*`) interrompe o ciclo da
  fila: a janela ganha borda vermelha e o aviso `AMBULÂNCIA na via L (RSSI -63 dBm): verde para o grupo
  B`. Se o Bluetooth falhar, a janela avisa e o controlador segue só com a câmera.

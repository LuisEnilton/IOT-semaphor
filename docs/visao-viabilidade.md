# Visão computacional: viabilidade (ROIs automáticas, detecção e contagem)

Estudo de 30/11/2026 para o E4 do [BACKLOG](BACKLOG.md). Pergunta: dá para **delimitar as vias
automaticamente** a partir das linhas da maquete e, em seguida, **detectar e contar** os carrinhos por via?

**Resposta curta:** sim, com um detector clássico (OpenCV, sem rede neural), desde que a calibração
seja feita com a maquete vazia. O YOLO26n pré-treinado (COCO) **não** serve para os carrinhos. A maior
limitação encontrada não está no algoritmo, e sim no **enquadramento**: hoje cabem só 1 ou 2 carros por
faixa de chegada na imagem.

Protótipo e scripts de avaliação: [`edge/experiments/visao/`](../edge/experiments/visao/). Imagens dos
resultados: [`edge/experiments/visao/resultados/`](../edge/experiments/visao/resultados/).

## Dados usados

- `edge/semaphor_screenshot_30.11.2026.png`: única foto real da maquete (640×480, câmera OV5647 de
  cima), com as ROIs manuais desenhadas por cima. O overlay foi removido por inpainting (`prep.py`).
- Dessa foto saíram: o **fundo vazio** (carro removido) e um **sprite do carrinho** (recorte com alpha).
- Durante o estudo, a câmera não estava apontada para a maquete. Por isso a robustez foi medida com
  **cenas sintéticas** geradas a partir da foto real: homografia aleatória (rotação, zoom, perspectiva),
  luz (ganho, gama, temperatura de cor), ruído, desfoque, sombras e carrinhos colados nas faixas
  (6 cores, ±7°, escala ±10%, 30% encostados no carro da frente). O gabarito é a transformação conhecida.

## 1. Delimitação automática das vias

### Algoritmo (`autoroi.py`)

1. **Pista = região lisa e clara.** A hachura das quadras tem textura forte: coeficiente de variação
   local de ~0,10–0,13, contra ~0,004 na pista. Essa medida não muda com o ganho de luz. Entre os
   pixels lisos, Otsu separa a pista (clara) do fundo (escuro). Um fechamento morfológico apaga o tracejado.
2. **Cruz = maior componente.** Os buracos (carros) são preenchidos.
3. **Cantos do cruzamento** = defeitos de convexidade do contorno da cruz (as 4 quinas internas das
   quadras). Cada canto é refinado pela **interseção das retas ajustadas às duas bordas da quadra**. Entre
   até 8 candidatos, o algoritmo escolhe o quadrilátero convexo com lados parecidos.
4. **Braço (via)** = trecho do contorno entre dois cantos consecutivos. O eixo é a bissetriz das duas bordas.
5. **Linha central** = RANSAC sobre os traços do tracejado (manchas escuras, pequenas e alongadas). Ela
   divide o braço em **faixa de chegada** (mão direita) e faixa de saída. Sem tracejado, usa o eixo geométrico.
6. **Rótulo N/L/S/O** pelo ângulo do braço (cima = N), com um parâmetro de rotação da câmera.
7. **Sanidade:** se a geometria não fecha, a calibração **recusa**, em vez de devolver ROIs erradas.

Na foto real, o algoritmo acerta os 4 cantos e acha 3 a 5 traços por via, em ~60–100 ms no Pi 5
(`resultados/01_layout_foto_real.png`). A sombra diagonal e a emenda do papel não atrapalham.

### Robustez (150 cenas por cenário, `avalia_autoroi.py`)

Acerto = 4 vias com rótulo certo, todos os cantos a menos de 10 px (~6% da largura da via, de ~165 px)
e linha central a menos de 8 px. "Aceitou errado" = devolveu ROIs sem acusar erro, mas fora dessas
tolerâncias. É o pior caso.

| Cenário | Achou as 4 vias | Cantos < 10 px | Linha central < 8 px | Aceitou errado | Erro do canto (mediana / p95) |
|---|---|---|---|---|---|
| A. Calibração típica (rot ±15°, persp. 4%, luz moderada) | **96%** | 89% | 95% | 8% | 2,0 / 11,9 px |
| B. Câmera torta (rot ±30°, persp. 8%) | **96%** | 87% | 95% | 9% | 2,4 / 14,6 px |
| C. Luz difícil (sombras fortes e duras) | 59% | 50% | 57% | 9% | 2,4 / 38,7 px |
| D. Carros na pista durante a calibração | 10% | 3% | 3% | 7% | — |
| E. Mesa clara em volta da maquete | 70% | 65% | 70% | 5% | 1,7 / 11,5 px |

- Os "aceitou errado" de A e B são quase todos limítrofes: um canto a 10–15 px, com as ROIs ainda
  utilizáveis (`resultados/02_falhas_calibracao_tipica.png`).
- **D:** carros encostados na borda da faixa se fundem com a quadra e escondem o canto real
  (`resultados/05_calibracao_com_carros.png`). Na maioria desses casos o algoritmo **recusa**. Por isso a
  calibração deve ser feita com a maquete **vazia**, o que também dá o quadro de referência.
- **C e E:** sombras duras sobre a cruz e fundo claro ao redor da maquete são as condições a evitar.
  O fundo escuro atual é bom.

Evolução durante o estudo (cenário A): a 1ª versão (limiar de brilho + defeito bruto) tinha erro mediano
de canto de ~11 px e aceitava errado em 54% dos casos. A textura e o refino por retas trouxeram o erro
para 2 px.

**Conclusão 1: a delimitação automática é viável** como passo de calibração. A maquete vazia é
fotografada uma vez, o algoritmo propõe as ROIs e mostra uma imagem para alguém conferir. O
`rois.json` manual continua como plano B.

## 2. Detecção e contagem

### YOLO26n pré-treinado (COCO): não serve

Na foto real (carrinho bem visível, ~109×56 px), nenhuma detecção de `car`, `truck` ou `bus`, nem com
confiança de 0,05. As detecções que aparecem são `refrigerator` (0,20) e `person` (0,17), sobre a
imagem toda. Com zoom de 3×, o carrinho vira `suitcase` (0,40). Visto de cima, ele fica fora da
distribuição do COCO. Isso explica o `O: 0` da captura de 30/11. Tempo: ~200 ms/quadro (640 e 320 px,
com o desktop aberto). Para usar YOLO, só com fine-tuning (E4.4).

### Detector clássico sobre o layout calibrado (`counter.py`)

- **R, modelo de pista (recomendado):** dentro da faixa de chegada, é veículo o que tem textura,
  saturação acima da pista ou brilho abaixo de 55% da pista. O tracejado conhecido da calibração é
  descontado. Não precisa de quadro de referência e tolera sombras suaves, já que a textura não muda com a luz.
- **B, subtração de fundo:** diferença para o quadro vazio da calibração, com ganho de luz por faixa.
- **Contagem por mancha** = comprimento ao longo da faixa ÷ comprimento de um carro. Assim, dois
  carros encostados contam 2.

Resultado (`avalia_contagem.py`, 100 cenas = 400 faixas por linha; câmera aleatória, calibração com
luz diferente da cena):

| Método | Luz | Contagem exata por faixa | Erro médio | Tempo no Pi 5 |
|---|---|---|---|---|
| **R** | igual à calibração | **98,8%** | 0,01 | **31 ms** |
| **R** | luz/sombras mudaram | **96,0%** | 0,04 | 34 ms |
| B | igual à calibração | 94,8% | 0,05 | 116 ms |
| B | luz/sombras mudaram | 86,2% | 0,14 | 113 ms |

Com o método R e um carro sozinho na faixa, o acerto por cor ficou entre 94% e 100% (amarelo,
vermelho, azul, verde, preto e branco). Matriz de confusão (R, `matriz_confusao.py`, 480 faixas):
fila real 0 → 96,7%, 1 → 98,0%, 2 (encostados ou não) → 100%. Os erros são falsos positivos de **carro
cortado na borda da imagem** e de **borda dura de sombra** (`resultados/04_falhas_contagem.png`).

Na foto real, a calibração no fundo vazio seguida da contagem dá `N=0 L=0 S=0 O=0`, o que está certo:
o carro está no cruzamento, fora das faixas de chegada. Com o mesmo carrinho colado (2 encostados em
O e 1 em L), dá `O=2 L=1` (`resultados/03_contagem_foto_real.png`).

**Conclusão 2: a detecção clássica é viável e ~6× mais rápida que o YOLO.** Ela cabe no E4.2 como
implementação de `VehicleCounter`.

## 3. Limitação principal: cabem poucos carros na imagem

Com o enquadramento atual, as faixas de chegada visíveis medem 133 px (N), 208 px (L), 137 px (S) e
221 px (O), e o carrinho mede ~109 px. **Cabem de 1,2 a 2 carros por faixa.** Com o algoritmo de fila
atual (`verde = fila × 1 s`, entre 3 e 15 s), o verde ficaria sempre no mínimo de 3 s.

Opções (decisão da equipe):

1. Afastar a câmera ou usar uma lente mais aberta, para enquadrar braços mais longos. É a melhor opção,
   mas a resolução por carro cai: com o carro em ~50 px ainda funciona, porque o método R não depende de detalhes.
2. Alongar os braços da maquete ou usar carrinhos menores.
3. Ajustar o algoritmo: `SEC_PER_VEHICLE` maior (ex.: 4–5 s) ou ocupação da faixa (0–100%) em vez de
   contagem.

## 4. O que o estudo **não** prova

- Só há **uma** foto real. As cenas sintéticas usam sempre o mesmo carrinho (só muda a cor), sem
  oclusão real, reflexo ou variação de altura e perspectiva do carro. Os números de contagem são
  **otimistas**.
- As sombras sintéticas são polígonos borrados. Sombras reais (pessoas em volta da maquete) precisam de teste.
- A borda da imagem é ambígua: um carro meio visível conta ou não?

## 5. Próximos passos sugeridos

1. **Validar com a câmera real (E4.3):** fotografar a maquete vazia e, depois, ~30 cenas com 0, 1 e 2
   carros por faixa, usando os carrinhos reais e a luz da apresentação, e anotar a fila real de cada uma.
   Os scripts já servem: é só trocar o gerador sintético pelas fotos.
2. **Decidir o enquadramento** (seção 3) antes de mexer no algoritmo de fila.
3. ~~Levar o protótipo para o pacote~~ (feito: `make calibrar` e `make contar`, ver abaixo). Falta ligar o
   `vision.CameraCounter` ao `run` numa thread, para não atrasar o heartbeat de 1 s (regra 3).
4. Reavaliar o YOLO com fine-tuning (E4.4) só se a validação real do método R falhar.

## Testar na maquete

O algoritmo agora faz parte do pacote (`edge/src/semaphor_edge/lanes.py` e `vision.py`):

```
make calibrar   # janela ao vivo: posicione a câmera sobre a maquete VAZIA até ficar verde; s salva
make contar     # janela ao vivo: carros vistos em vermelho e a fila por via; f salva foto, q sai
```

A barra embaixo da janela mostra se as 4 vias foram achadas e **quantos carrinhos cabem em cada faixa de
chegada**. Fica amarela abaixo de 2: afaste ou suba a câmera. Teclas: `s`/Enter salva, `r` gira os rótulos
90°, `q`/Esc sai sem salvar. Sem tela (SSH), `semaphor-edge calibrar` tira uma foto só.

Antes de salvar (ou depois, em `conferencia.png`), confira três coisas: os pontos rosa estão nas quinas das quadras, a área preenchida
é a faixa de chegada (mão direita) e os rótulos N/L/S/O estão certos. Se o norte não estiver no topo da
imagem, use `semaphor-edge calibrar --rotacao 90` (ou 180, 270). A câmera precisa ficar **fixa** (num suporte):
as faixas valem só para a posição em que foi calibrada. Recalibre sempre que mexer na câmera ou na
maquete. Deixe a câmera alinhada com as vias: perto de 45° os rótulos N/L/S/O ficam ambíguos. Opções úteis, rodando de dentro de `edge/`: `semaphor-edge contar --imagem foto.jpg`, `--uma-vez`,
`--intervalo 0.5` e `--comprimento-carro 0.66` (comprimento do carrinho ÷ largura da via, usado para separar
carros encostados).

### Detector YOLO no `contar` (padrão)

O `make contar` usa o YOLO (`VISION_MODEL`, `VISION_CLASSES`, `VISION_CONF`, `VISION_SMOOTH` no `.env`)
sobre as faixas da calibração: cada caixa conta para a via cuja faixa de chegada contém o centro dela, e a
fila é a mediana das últimas leituras. `--detector classico` volta ao detector sem rede neural.

O COCO pré-treinado não reconheceu o carrinho (seção 2): detectava a mão, não o Hot Wheels. O padrão
agora é o **YOLOE-26n prompt-free** (`yoloe-26n-seg-pf.pt`), que detecta qualquer objeto sem treino. Teste
em 2026-12-02, com a calibração da foto vazia correspondente:

| Imagem | Esperado | Contagem | Observação |
|---|---|---|---|
| 4 carrinhos (cena sintética sobre a foto real) | N1 L1 S0 O2 | N1 L1 S0 O2 | os 4 com conf. 0,37–0,63 |
| Foto de 30/11 (carro no cruzamento) | 0 | 0 | trecho de pista visto como "cabinet" descartado pelo tamanho |
| Maquete vazia | 0 | 0 | só traços e quadras, descartados pelo tamanho |

Os nomes das classes não têm sentido ("magnet", "toy gun"), então a contagem usa só posição e tamanho da
caixa (carrinho ≈ 0,6 × 0,3 da largura da via; pista e quadras têm o lado menor ≥ 0,48). Custo: ~1 s por
leitura a 480 px no Pi 5 (o 1º quadro leva ~3 s, carregando o modelo); a 320 px perdeu o carrinho cinza.
Ainda falta validar ao vivo, com a câmera fixa sobre a maquete e recalibrada.

Se nem o YOLOE servir, a saída é o fine-tuning (descartado por enquanto):
1. `make contar` com os carrinhos em posições variadas e `f` para salvar fotos (150–300) em
   `edge/calibracao/fotos/` (use os `.png` sem `-contagem`);
2. anotar com a classe `car` (Roboflow ou CVAT, formato YOLO);
3. treinar no notebook/Colab: `yolo train model=yolo26n.pt data=maquete.yaml epochs=100 imgsz=640`;
4. no Pi: `yolo export model=best.pt format=ncnn` e no `.env` `VISION_MODEL=best_ncnn_model`,
   `VISION_CLASSES=car`.

## Como reproduzir o estudo

```
cd edge/experiments/visao
P=../../.venv/bin/python
$P prep.py ../../semaphor_screenshot_30.11.2026.png /tmp/visao   # clean.png, empty.png, car_sprite.png
$P avalia_autoroi.py /tmp/visao 150                              # ~2 min no Pi 5
$P avalia_contagem.py /tmp/visao 100                             # ~3,5 min
$P matriz_confusao.py /tmp/visao
```

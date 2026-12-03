# Veículo de emergência (prioridade por Bluetooth)

Quando uma ambulância chega perto do cruzamento, o semáforo abre a via dela. Na maquete, a ambulância é um
**celular (iPhone) com o nRF Connect** anunciando Bluetooth LE com um nome fixo. O **Raspberry Pi** escaneia
os anúncios, estima a distância pela intensidade do sinal (RSSI) e, quando o celular está perto, dá
prioridade à via configurada.

```
iPhone (nRF Connect, nome "AMB-1")
   └─ anúncio BLE ─▶ Pi: ble.py (bleak, thread própria)
                        └─ RSSI ─▶ emergency.ProximityDetector (média + histerese + timeout)
                                      └─ grupo da via (N → A) ─▶ PhaseController.set_priority()
                                                                  └─ Runner publica cmd (MQTT, como sempre)
```

**Nada muda no ESP32 nem no contrato MQTT:** o Pi continua mandando comandos `cmd` comuns, com o
heartbeat de 1 s. A prioridade é só mais uma decisão do controlador de fases.

## Como usar

1. No `edge/.env` (modelo em `edge/.env.example`):

   | Variável | Padrão | Significado |
   |---|---|---|
   | `EMERGENCY_NAME` | `AMB-1` | Nome anunciado pelo celular |
   | `EMERGENCY_ROAD` | `N` | Via de onde a ambulância vem (`N`, `L`, `S`, `O`); o grupo dela (A ou B) recebe o verde |
   | `EMERGENCY_ENTER_DBM` | `-60` | RSSI médio a partir do qual o celular conta como **perto** |
   | `EMERGENCY_EXIT_DBM` | `-72` | RSSI médio abaixo do qual volta a contar como **longe** (menor que o de entrada) |
   | `EMERGENCY_LOST_S` | `3` | Segundos sem anúncio para considerar que o veículo foi embora |
   | `EMERGENCY_MAX_S` | `30` | Duração máxima de um pedido de prioridade |

2. Configure o celular (abaixo) e calibre os limiares com `make ble-scan`.
3. `make run-amb` (controlador com prioridade). Combina com o algoritmo de fila:
   `edge/.venv/bin/semaphor-edge run --ambulancia --simulado` (rode dentro de `edge/`), ou com a fila
   contada pela câmera e o painel web: `make run-camera-amb` (gráfico do RSSI com os limiares, estado da
   prioridade e faixa vermelha durante a emergência; ver [painel.md](painel.md)).

A via é **fixa** porque um único receptor Bluetooth no Pi mede a distância, mas não a direção.

## Configurar o nRF Connect no iPhone

1. Instale o **nRF Connect for Mobile** (Nordic Semiconductor) pela App Store e permita o Bluetooth.
2. Na aba **Advertiser**, crie um novo anúncio e adicione o registro **Local Name** (nome local completo)
   com o valor de `EMERGENCY_NAME` (ex.: `AMB-1`). Os nomes dos menus podem mudar entre versões do app.
3. Ligue o anúncio.
4. Deixe o app **em primeiro plano e com a tela ligada** (desative o bloqueio automático durante a demo).
   Em segundo plano, o iOS tira o nome do anúncio e o Pi deixa de reconhecer o celular.

O Pi identifica o celular **pelo nome**, não pelo endereço: o iPhone usa um endereço Bluetooth aleatório que
muda de tempos em tempos.

## Calibração (`make ble-scan`)

No Pi, com o celular anunciando:

```
make ble-scan                 # só o EMERGENCY_NAME: RSSI bruto, média e PERTO/longe
make ble-scan ARGS=--todos    # lista também os outros dispositivos (para achar o celular)
```

Roteiro:

1. Anote o RSSI médio com o celular a ~10 cm, ~50 cm e ~1 m do Pi, na posição real da maquete.
2. Escolha `EMERGENCY_ENTER_DBM` um pouco abaixo do valor em que a ambulância "chegou" ao cruzamento e
   `EMERGENCY_EXIT_DBM` uns 10 dB abaixo dele (a folga evita que o estado fique piscando).
3. Confira se os anúncios chegam com frequência (várias linhas por segundo). Se vierem esparsos, aumente
   `EMERGENCY_LOST_S`.

O RSSI varia bastante com a posição da mão, o corpo, obstáculos e outros aparelhos. Os limiares vêm da
calibração, não do código.

## Como o detector decide

`edge/src/semaphor_edge/emergency.py` (lógica pura, testada em `edge/tests/test_emergency.py`):

- **Média exponencial** do RSSI (`alpha` = 0,3): um pico isolado não dispara.
- **Histerese:** liga com a média ≥ `EMERGENCY_ENTER_DBM`; só desliga com a média < `EMERGENCY_EXIT_DBM`
  ou sem anúncio por `EMERGENCY_LOST_S`.
- **Limite de tempo:** um pedido dura no máximo `EMERGENCY_MAX_S`. Depois disso fica travado até o celular
  se afastar (ou sumir) e voltar, para um celular esquecido perto do Pi não deixar a outra via sem verde.

## O que acontece nas fases

`PhaseController.set_priority()` em `edge/src/semaphor_edge/phases.py`. Com `G` = grupo da ambulância e
`X` = o outro grupo:

| Fase quando o pedido chega | O que acontece |
|---|---|
| `G` verde | O verde fica **segurado** enquanto o pedido durar |
| `X` verde | O verde de `X` acaba na hora: `X` amarelo → vermelho geral → `G` verde |
| `X` amarelo ou vermelho geral após `X` | Termina normalmente; o próximo verde é o de `G` |
| `G` amarelo ou vermelho geral após `G` | Termina normalmente e **volta** para `G` verde (desvio da alternância) |

Quando o pedido acaba (celular longe, sumiu ou passou do tempo máximo), o verde segurado vai para o amarelo e
o ciclo normal continua pela via `X`, que estava esperando. Se o pedido acabar antes do fim do verde normal,
o verde cumpre o tempo normal.

**Segurança:** amarelo e vermelho geral **nunca** são pulados nem encurtados; o controlador avança uma fase
por vez; o heartbeat continua durante o verde segurado. Um teste com a prioridade ligando e desligando ao
acaso confere que não há conflito A × B e que toda troca passa por amarelo e vermelho geral com a duração
cheia (`test_random_priority_never_breaks_safety`).

No log do `run`:

```
celular 'AMB-1' PERTO (RSSI médio -57 dBm)
EMERGÊNCIA: prioridade para a via A (N/S)
fase B_YELLOW       2.0 s  ...
fase RED_AFTER_B    1.0 s  ...
fase A_GREEN     segurado  ...
celular 'AMB-1' longe (RSSI médio -74 dBm)
emergência encerrada; retomando o ciclo
```

## Teste na maquete

Com `EMERGENCY_ROAD=N`, `make run-amb` num terminal e `make monitor` em outro:

1. Aproxime o celular durante o verde de L/O: L/O amarelo → vermelho geral → N/S verde.
2. Mantenha perto: N/S continua verde; o `state` segue em `remote`, sem aviso de divergência.
3. Afaste: N/S amarelo → vermelho geral → L/O verde, e o ciclo normal segue.
4. Deixe perto por mais de `EMERGENCY_MAX_S`: o ciclo volta ao normal e só há nova prioridade depois de
   afastar e aproximar o celular.

## Limitações

- **Sem autenticação:** qualquer aparelho que anuncie `AMB-1` ganha prioridade. Num sistema real, o anúncio
  precisaria de um código assinado ou rotativo.
- **Distância aproximada:** o RSSI é ruidoso; serve para "perto/longe", não para medir metros.
- **Uma via fixa** por configuração (um receptor não sabe a direção).
- **Só com o Pi:** se o Pi cair, o ESP32 volta ao ciclo local, que não tem prioridade.
- No Pi 5, Wi-Fi e Bluetooth dividem o mesmo rádio. Se o scan contínuo atrapalhar o MQTT, o `run` avisa
  (ESP32 em modo `local` ou `state` divergente).
- Se o Bluetooth não estiver disponível, o `run --ambulancia` registra o erro e continua sem prioridade.
  Confira com `bluetoothctl show` (`Powered: yes`).

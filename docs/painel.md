# Painel web do controlador

Página servida pelo próprio Raspberry Pi que mostra, ao vivo, o que o semáforo está fazendo e por quê.
Foi feita para a apresentação a um avaliador externo. Também ajuda a depurar.

```
make calibrar            # uma vez, com a maquete VAZIA (s salva)
make run-camera-amb      # câmera + ambulância pelo celular + painel
make painel-sim          # ensaio sem câmera: fila simulada + ambulância pelo celular
```

O terminal mostra os endereços:

```
Painel web: http://localhost:8080
            http://10.13.73.98:8080  (outros aparelhos na mesma rede)
```

- **No Pi:** abra `http://localhost:8080` no navegador e aperte F11 (tela cheia). Para abrir sozinho, use
  `make run-camera-amb ARGS=--abrir`. No modo quiosque, sem barras:
  `chromium --kiosk http://localhost:8080`.
- **Notebook, projetor ou celular do avaliador:** na mesma rede, use o segundo endereço. O painel só
  **mostra**: não tem botões e não comanda nada.
- **Outra porta:** `DASHBOARD_PORT` no `edge/.env` ou `ARGS=--porta 8090`. Para aceitar só o próprio Pi,
  use `ARGS=--host 127.0.0.1`.

A página não usa nada da internet (nem fontes, nem bibliotecas), então funciona numa rede fechada.

## O que cada parte mostra

| Parte | O que é |
|---|---|
| Selos no topo | **Broker MQTT** conectado; **ESP32 seguindo o Pi** (o `state` que ele publica bate com o comando enviado, em modo `remote`); **origem da fila** (câmera e tempo por leitura, ou SIMULADA) |
| Câmera | Imagem ao vivo com as faixas de chegada calibradas e as caixas dos carrinhos detectados (~1 quadro/s). Embaixo, a fila de cada via com a cor do semáforo dela |
| Semáforos | Cruzamento visto de cima com os 4 semáforos. A cor é a **confirmada pelo ESP32**; sem confirmação, mostra a cor comandada e avisa. Ao lado: a fase atual, a contagem regressiva, a sequência de fases e **o porquê** do tempo de verde (ex.: "maior fila 2 × 4 s por carro = 8 s de verde") |
| Veículo de emergência | Estado (longe, **prioridade ativa**, limite atingido, sem sinal, erro no Bluetooth), RSSI médio do celular, gráfico dos últimos 60 s com as linhas de **entrada** e **saída** (histerese) e o tempo de prioridade usado |
| Linha do tempo | Últimos eventos do controlador: fases, decisões de verde, ambulância e ESP32 |

Durante a prioridade da ambulância, aparece uma faixa vermelha no topo ("PRIORIDADE PARA AMBULÂNCIA ·
via L") e o quadro da emergência fica destacado. Também aparecem avisos amarelos quando a câmera fica
sem leitura (o verde volta ao tempo fixo), o ESP32 sai do modo `remote`, o Bluetooth falha ou o pedido da
ambulância passa do tempo máximo.

## Roteiro sugerido para a demonstração

1. **Ciclo normal.** Maquete vazia: os verdes ficam no mínimo (`MIN_GREEN_S`), e o painel explica
   "maior fila 0".
2. **Fila.** Coloque 2 carrinhos na via L com ela no vermelho. Quando o verde de B abrir, o painel
   mostra a conta (2 × `SEC_PER_VEHICLE`) e a barra de tempo fica mais longa.
3. **Segurança.** Mostre a sequência de fases: entre um verde e outro sempre há amarelo e vermelho
   geral, e o selo "ESP32 seguindo o Pi" confirma que a maquete obedece.
4. **Ambulância.** Aproxime o celular (nRF Connect anunciando `EMERGENCY_NAME`). O RSSI sobe e cruza a
   linha de entrada, a faixa vermelha aparece e a outra via fecha pelo amarelo. A via da ambulância fica
   verde, com "segurado pela ambulância".
5. **Fim da emergência.** Afaste o celular: o RSSI cai abaixo da linha de saída e o ciclo pela câmera
   volta. Se o celular ficar perto além de `EMERGENCY_MAX_S`, o painel mostra "limite atingido" e o ciclo
   volta mesmo assim, para a outra via não ficar sem verde.
6. **Falha segura (opcional).** Tape a câmera ou pare o broker: os avisos aparecem e o sistema segue
   seguro (verde fixo; sem comandos, o ESP32 volta ao ciclo local em 10 s).

## Como funciona (para quem mantém)

- `edge/src/semaphor_edge/dashboard.py`: `DashboardState` (retrato do estado, thread-safe),
  `EventLogHandler` (logs viram a linha do tempo) e `DashboardServer` (`ThreadingHTTPServer` da
  biblioteca padrão numa thread). Rotas: `/` (página), `/api/estado` (JSON) e `/camera.mjpg`.
- `edge/src/semaphor_edge/dashboard.html`: página única (HTML, CSS e JS) que lê `/api/estado` 4 vezes
  por segundo.
- O laço do controlador só copia números para o `DashboardState` (`run(dashboard=...)`). O quadro da
  câmera vira JPEG na thread da câmera (`vision.encode_jpeg`). Assim o painel não atrasa o heartbeat
  (regra 3 do AGENTS).
- Funciona com qualquer modo do `run`: `--camera`, `--simulado`, `--ambulancia` ou nenhum.

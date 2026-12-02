.PHONY: setup setup-pi setup-vision vision-export broker lint test fw-build fw-upload fw-test \
	fw-monitor monitor run run-sim run-camera run-camera-amb painel-sim run-amb ble-scan simular demo calibrar contar count \
	snapshot
VENV := $(CURDIR)/edge/.venv

setup:        ## notebook: venv isolado + dependências
	python3 -m venv $(VENV) && $(VENV)/bin/pip install -U pip && $(VENV)/bin/pip install -e "edge[dev,vision]"
	@test -f edge/.env || cp edge/.env.example edge/.env
	@test -f firmware/include/secrets.h || cp firmware/include/secrets.example.h firmware/include/secrets.h

setup-pi:     ## Raspberry Pi: venv com acesso aos pacotes do apt (picamera2/libcamera)
	sudo apt install -y mosquitto mosquitto-clients python3-picamera2 bluez
	python3 -m venv --system-site-packages $(VENV) && $(VENV)/bin/pip install -e "edge[dev,vision]"
	@test -f edge/.env || cp edge/.env.example edge/.env
	printf 'listener 1883\nallow_anonymous true\n' | sudo tee /etc/mosquitto/conf.d/dev.conf
	sudo systemctl enable --now mosquitto && sudo systemctl restart mosquitto

setup-vision: ## Raspberry Pi: OpenCV + Ultralytics (YOLO26) no venv e copia o modelo de ROIs
	$(VENV)/bin/pip install torch torchvision --index-url https://download.pytorch.org/whl/cpu  # sem CUDA
	$(VENV)/bin/pip install -e "edge[dev,vision,yolo]"
	@test -f edge/rois.json || cp edge/rois.example.json edge/rois.json
vision-export: ## baixa o YOLO26n e exporta para NCNN (formato mais rápido no CPU do Pi)
	cd edge && $(VENV)/bin/yolo export model=yolo26n.pt format=ncnn imgsz=640

broker:       ## broker local via Docker (notebook)
	docker compose up -d

lint:
	$(VENV)/bin/ruff check edge && $(VENV)/bin/ruff format --check edge
test:
	cd edge && $(VENV)/bin/pytest
fw-build:
	cd firmware && $(VENV)/bin/pio run
fw-upload:
	cd firmware && $(VENV)/bin/pio run -t upload
fw-test:      ## grava o firmware de teste de montagem (LEDs em sequência, em repetição)
	cd firmware && $(VENV)/bin/pio run -e teste -t upload
fw-monitor:
	cd firmware && $(VENV)/bin/pio device monitor
monitor:
	cd edge && $(VENV)/bin/semaphor-edge monitor
run:          ## controlador de fases (Pi comanda o ESP32); Ctrl+C para parar
	cd edge && $(VENV)/bin/semaphor-edge run
run-sim:      ## controlador com tráfego simulado e algoritmo de fila (verde dinâmico)
	cd edge && $(VENV)/bin/semaphor-edge run --simulado
run-camera:   ## controlador com a fila contada pela câmera + janela ao vivo (requer make calibrar)
	cd edge && $(VENV)/bin/semaphor-edge run --camera $(ARGS)
run-camera-amb: ## câmera + ambulância pelo celular, com o painel web em http://<pi>:8080 (docs/painel.md)
	cd edge && $(VENV)/bin/semaphor-edge run --camera --ambulancia --painel --sem-janela $(ARGS)
painel-sim:   ## ensaio do painel sem câmera: fila simulada + ambulância pelo celular
	cd edge && $(VENV)/bin/semaphor-edge run --simulado --ambulancia --painel $(ARGS)
run-amb:      ## controlador com prioridade para ambulância (celular por Bluetooth, EMERGENCY_* no .env)
	cd edge && $(VENV)/bin/semaphor-edge run --ambulancia
ble-scan:     ## calibração: RSSI do celular da ambulância; use ARGS=--todos para ver todos os dispositivos
	cd edge && $(VENV)/bin/semaphor-edge ble-scan $(ARGS)
simular:      ## compara ciclo fixo x algoritmo de fila (offline, ~1 min)
	cd edge && $(VENV)/bin/semaphor-edge simular
demo: run     ## nome antigo do run
calibrar:     ## visão: câmera ao vivo para posicionar; maquete VAZIA, "s" salva as vias em edge/calibracao/, t = tela cheia
	cd edge && $(VENV)/bin/semaphor-edge calibrar --ao-vivo $(ARGS)
contar:       ## visão: janela ao vivo com a fila de cada via (f foto, t tela cheia, q sai); requer make calibrar
	cd edge && $(VENV)/bin/semaphor-edge contar --ao-vivo $(ARGS)
count:        ## visão: YOLO com ROIs manuais (rois.json), janela; q sai
	cd edge && $(VENV)/bin/semaphor-edge count --show
snapshot:     ## salva um frame da câmera em edge/snapshots/
	cd edge && $(VENV)/bin/semaphor-edge snapshot

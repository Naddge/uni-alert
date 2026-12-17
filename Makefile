.PHONY: install test lint fmt demo deploy destroy

CHAT_ID ?=
MODEL_ID ?=
EMAIL ?=

install:
	python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements-dev.txt

test:
	pytest -v

lint:
	ruff check . && ruff format --check .

fmt:
	ruff check --fix . && ruff format .

# Serves examples/demo_board.html on :8000 and polls it every 10s.
# While it runs, uncomment the third <li> in examples/demo_board.html and save.
demo:
	@cd examples && python3 -m http.server 8000 >/dev/null 2>&1 & echo $$! > /tmp/unialert-demo.pid
	@sleep 1
	-cd src && python3 -m unialert.local --sources ../examples/sources.demo.yaml --loop 10
	@kill `cat /tmp/unialert-demo.pid` 2>/dev/null || true

deploy:
	@test -n "$(CHAT_ID)" || (echo "usage: make deploy CHAT_ID=@yourchannel [MODEL_ID=...] [EMAIL=...]"; exit 1)
	npx --yes aws-cdk@2 deploy -c telegramChatId=$(CHAT_ID) \
		$(if $(MODEL_ID),-c bedrockModelId=$(MODEL_ID)) \
		$(if $(EMAIL),-c alarmEmail=$(EMAIL))

destroy:
	npx --yes aws-cdk@2 destroy -c telegramChatId=unused

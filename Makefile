# NewsEngine make targets (the CI equivalent, BUILD_PLAN section 0.2)

VENV   ?= .venv
BIN    := $(VENV)/bin
PY     := $(BIN)/python
UV     := $(shell command -v uv 2>/dev/null || echo $(HOME)/.local/bin/uv)

.PHONY: install lint format typecheck test test-fast test-integration check check-all secrets run demo replay-demo compare-demo score-news feed ui-install ui-test ui-demo docker-lint clean

install:
	@if [ -x "$(UV)" ]; then \
		[ -x "$(PY)" ] || "$(UV)" venv "$(VENV)" || exit 1; \
		"$(UV)" pip install --python "$(PY)" -e ".[dev,yahoo]"; \
	else \
		[ -x "$(PY)" ] || python3 -m venv "$(VENV)" || exit 1; \
		"$(PY)" -m pip install -U pip && "$(PY)" -m pip install -e ".[dev,yahoo]"; \
	fi

lint:
	$(BIN)/ruff check src tests scripts
	$(BIN)/ruff format --check src tests scripts

format:
	$(BIN)/ruff check --fix src tests
	$(BIN)/ruff format src tests

typecheck:
	$(BIN)/mypy src

# Unit + contract(memory) tests, sockets disabled (D-23). Integration tests run separately
# with loopback only; exit code 5 (no tests collected) is fine until P8 adds some.
# Keep each module together so replay tests can share their cached day.
# Four workers, or one per core on a smaller machine: more workers than cores only add
# start-up and switching time.
TEST_WORKERS ?= $(shell n=$$(nproc 2>/dev/null || echo 4); [ "$$n" -lt 4 ] && echo $$n || echo 4)
COV_ENV :=
COV_CONFIG :=
test test-fast:
	$(COV_ENV) $(BIN)/pytest -q -n $(TEST_WORKERS) --dist loadfile -m "$(TEST_FILTER)" --disable-socket --allow-unix-socket \
		--cov=newsengine $(COV_CONFIG) --cov-report=term --cov-fail-under=85
	$(MAKE) test-integration

test-integration:
	$(BIN)/pytest -q -m integration --allow-unix-socket --allow-hosts=127.0.0.1 -p no:cacheprovider \
		|| [ $$? -eq 5 ]

TEST_FILTER := not integration
# Keep full-day fake-clock simulations and the 60-day retention run in check-all.
test-fast: TEST_FILTER := not integration and not slow
# The fast run measures line coverage (coverage-fast.toml); check-all measures branches.
test-fast: COV_ENV := COVERAGE_CORE=sysmon
test-fast: COV_CONFIG := --cov-config=coverage-fast.toml
check: lint
	$(MAKE) -j2 typecheck test-fast

check-all: lint
	$(MAKE) -j2 typecheck test

secrets:
	$(PY) scripts/check_secrets.py

# Going live (O-90). setup asks for the keys, tests each one and saves them in .env
.PHONY: setup doctor service service-off status logs
setup:
	@$(PY) -m newsengine setup

doctor:
	@$(PY) -m newsengine doctor

# Mac only, and not yet tried on one: start now and at every login. Also restarts it.
service:
	@$(PY) -m newsengine service install

service-off:
	@$(PY) -m newsengine service uninstall

status:
	@$(PY) -m newsengine service status

logs:
	@$(PY) -m newsengine service logs

# Mac only, and never run on one: build the pill at the notch, start it now and at every login
.PHONY: notch notch-off
notch:
	@$(PY) -m newsengine notch install

notch-off:
	@$(PY) -m newsengine notch uninstall

run:
	$(PY) -m newsengine serve

# Keyless demo: replays the recorded fixture day at 60x on http://127.0.0.1:8787 (P8a)
demo:
	$(PY) -m newsengine serve --demo --speed 60

# Replay the recorded fixture day on simulated time and score it against its labels (P9a, D-14)
replay-demo:
	$(PY) -m newsengine replay --dir tests/fixtures/recorded/fixture-day \
		--labels tests/fixtures/labels/fixture-day.yaml

# "Change 4% to 3%, replay, compare" on the fixture day (P9a, D-14; grid sweep cut by O-46)
compare-demo:
	$(PY) -m newsengine compare --dir tests/fixtures/recorded/fixture-day \
		--labels tests/fixtures/labels/fixture-day.yaml --set price.trigger_pct=3

# Is the second opinion worth switching on? Needs the Claude key, shows the cost and asks first.
# Without a key it scores the rules alone [O-96]
score-news:
	@$(PY) -m newsengine score-news --with-claude

feed:
	$(PY) -m newsengine feed

# The page in a real browser. Not part of `make check`: it needs Playwright (ui-install) and
# Chromium, and skips with a message when there is none.
UI_TEST := $(BIN)/pytest -q -p no:cacheprovider
ui-install:
	@if [ -x "$(UV)" ]; then "$(UV)" pip install --python "$(PY)" -e ".[ui]"; \
	else "$(PY)" -m pip install -e ".[ui]"; fi
	$(BIN)/playwright install chromium

ui-test:
	$(UI_TEST) tests/ui/browser_pill.py tests/ui/browser_terminal.py tests/ui/browser_states.py \
		tests/ui/browser_notch.py

# One whole demo day with the page open (about 12 minutes)
ui-demo:
	$(UI_TEST) -s tests/ui/browser_demo.py

# Static Dockerfile check (P8b). Docker itself is not needed; build the image with
# `docker compose up -d --build` on the laptop.
docker-lint:
	@if [ -x "$(BIN)/hadolint" ]; then $(BIN)/hadolint Dockerfile; \
	elif command -v hadolint >/dev/null 2>&1; then hadolint Dockerfile; \
	else echo "Skipping Dockerfile lint: install hadolint in $(BIN) or on PATH."; fi

clean:
	rm -rf .pytest_cache .mypy_cache .ruff_cache .coverage htmlcov

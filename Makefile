# Developer shortcuts. On Windows use:
#   make PYTHON=.venv/Scripts/python.exe test
PYTHON ?= python3
VENV ?= .venv
PIP := $(PYTHON) -m pip
SANDBOX_IMAGE ?= ci-triage-sandbox:latest

.PHONY: help venv install test demo demo-pagination evals serve docker-image clean

help:
	@echo "make venv            create $(VENV) and install runtime + dev dependencies"
	@echo "make test            run the test suite"
	@echo "make demo            triage the recorded pricing failure (offline, local sandbox)"
	@echo "make demo-pagination triage the recorded pagination failure"
	@echo "make evals           run the 22-case benchmark in replay mode"
	@echo "make serve           start the webhook service on 127.0.0.1:8787"
	@echo "make docker-image    build the sandbox image used by SANDBOX_MODE=docker"
	@echo "make clean           remove caches, reports and the virtualenv"

venv:
	python3 -m venv $(VENV)
	$(PIP) install --upgrade pip
	$(PIP) install -r requirements-dev.txt

install:
	$(PIP) install -r requirements-dev.txt

test:
	$(PYTHON) -m pytest

demo:
	$(PYTHON) main.py --repo acme/pricing-service --run-id 4821 --offline --sandbox local

demo-pagination:
	$(PYTHON) main.py --repo acme/catalog-service --run-id 4822 --offline --sandbox local

evals:
	$(PYTHON) evals/run_evals.py --mode replay

serve:
	$(PYTHON) main.py --serve --host 127.0.0.1 --port 8787

docker-image:
	docker build -f Dockerfile.sandbox -t $(SANDBOX_IMAGE) .

clean:
	rm -rf $(VENV) reports .pytest_cache
	find . -name "__pycache__" -type d -prune -exec rm -rf {} +

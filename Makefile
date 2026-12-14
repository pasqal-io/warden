include config.mk dev.mk

# install + run targets
.PHONY: check-python install run config.yaml

# cluster admin commands to operate Warden
.PHONY: set-accessible \
 ping get-logs get-status

# Mock QPU when the actual QPU is not available
.PHONY: start-mock-qpu start-qutip-qpu

VENV=.venv
PIP_VERSION ?= 26.1
ifeq ($(WITH_PG),1)
INSTALL_FLAGS  += -r requirements-pg.txt
endif
ifeq ($(WITH_MARIADB),1)
INSTALL_FLAGS  += -r requirements-mariadb.txt
endif

# cluster admin commands

check-python:
	@if [ -z "$(PYTHON)" ]; then \
		echo "Usage: make install PYTHON=/path/to/python"; \
		exit 1; \
	fi
	@python_version="$$( $(PYTHON) -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null )"; \
	if [ -z "$$python_version" ]; then \
		echo "Error: PYTHON is set to '$(PYTHON)', but that interpreter could not be executed."; \
		exit 1; \
	fi; \
	case "$$python_version" in \
		3.11|3.12|3.13|3.14) \
			echo "Detected supported Python $$python_version from PYTHON=$(PYTHON)."; \
			;; \
		*) \
			echo "Error: PYTHON=$(PYTHON) resolves to Python $$python_version. Please use Python 3.11, 3.12, 3.13 or 3.14."; \
			exit 1; \
			;; \
	esac

# Generates a fresh config.yaml, migrates existing settings
config.yaml: $(VENV)/bin/python
	$(VENV)/bin/python -m warden.lib.config.generate_config --migrate

# Note: the --copies flag is used to create a copy of the binaries, since a symlink may not always work
$(VENV)/bin/python: check-python
	@if [ -d ./venv ]; then \
		echo "Removing legacy ./venv"; \
		rm -rf ./venv; \
	fi
	@if [ -d $(VENV) ] && [ -d $(VENV)/bin ] && [ -f $(VENV)/bin/python ]; then \
		echo "$(VENV) already created"; \
	else \
		echo "Creating $(VENV) with $(PYTHON)"; \
		$(PYTHON) -m venv --copies $(VENV); \
		echo "Virtualenv created in $(VENV) using $(PYTHON)"; \
	fi
	$(VENV)/bin/python -m pip install -U pip~=$(PIP_VERSION)

install: $(VENV)/bin/python
	$(VENV)/bin/python -m pip install -r requirements.txt $(INSTALL_FLAGS)
	# Editable: `make run` executes this checkout; the install only provides version metadata
	$(VENV)/bin/python -m pip install --no-deps -e .
	$(MAKE) config.yaml

run: migrate
	@bash -c '\
	set -uo pipefail; \
	PIDS=(); \
	cleanup() { \
		trap - SIGINT SIGTERM EXIT; \
		if [ "$${#PIDS[@]}" -gt 0 ]; then \
			kill -TERM "$${PIDS[@]}" 2>/dev/null || true; \
			for pid in "$${PIDS[@]}"; do \
				wait "$$pid" 2>/dev/null || true; \
			done; \
		fi; \
	}; \
	on_signal() { \
		cleanup; \
		exit 0; \
	}; \
	trap on_signal SIGINT SIGTERM; \
	trap cleanup EXIT; \
	$(VENV)/bin/python -m warden.api.main & PIDS+=($$!); \
	$(VENV)/bin/python -m warden.scheduler & PIDS+=($$!); \
	set +e; \
	wait -n "$${PIDS[@]}"; \
	STATUS=$$?; \
	set -e; \
	cleanup; \
	exit $$STATUS'


migrate:
	$(MAKE) alembic ARGS="upgrade head"

# cluster admin warden requests 
URL ?= http://localhost:8006
MESSAGE ?= Update
# Pipe the munge credential to curl via stdin (-H @-) so it never appears in process argv.
MUNGE_HEADER = munge -n | sed 's/^/X-Munge-Cred: /'

define ACCESSIBLE_POST_JSON_PAYLOAD
{"is_accessible": $(IS_ACCESSIBLE), "message": "$(MESSAGE)"}
endef

set-accessible:

	@if [ -z "$(IS_ACCESSIBLE)" ]; then \
		echo "ERROR 'IS_ACCESSIBLE' is required."; \
		echo "Usage: make set-accessible IS_ACCESSIBLE=[true|false] MESSAGE=\"Update\""; \
		exit 1; \
	fi

	$(MUNGE_HEADER) | curl -X POST $(URL)/accessible \
		-H @- \
		-H "Content-Type: application/json" \
		-d '$(ACCESSIBLE_POST_JSON_PAYLOAD)'

get-logs:

	$(MUNGE_HEADER) | curl -X GET $(URL)/jobs/$(ID)/logs \
		-H @-

get-status:

	$(MUNGE_HEADER) | curl -s -X GET $(URL)/status \
		-H @-

ping:
	curl $(URL)


# Mock QPU when the actual QPU is not available
# Set shot duration with the MOCK_QPU_SHOT_DURATION_S environment variable

start-mock-qpu:
	$(VENV)/bin/python -m uvicorn mock_qpu_api.app:app --app-dir tests

start-qutip-qpu:
	MOCK_QPU_API_EMUL=true $(MAKE) start-mock-qpu

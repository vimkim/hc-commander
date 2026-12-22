host := env_var_or_default("HOST", "0.0.0.0")
port := env_var_or_default("PORT", "8776")
archify := env_var_or_default("ARCHIFY", env_var("HOME") + "/.agents/skills/archify")

[private]
default:
    @just --list

# Run lint, format check, tests, and package build
check: lint test build

# Run ruff lint and format checks
lint:
    uv run ruff check .
    uv run ruff format --check .

# Format Python files with ruff
fmt:
    uv run ruff format .

# Run all unit and integration tests
test:
    uv run pytest -v

# Run unit tests only
test-unit:
    uv run pytest tests/unit -v

# Run live isolated herdr-core integration tests
test-integration:
    uv run pytest tests/integration -v

# Run hcc-web in the foreground on HOST:PORT
serve:
    uv run hcc-web --host {{host}} --port {{port}}

# Build the public demo (real web UI, made-up data) into dist/demo
demo-build:
    python3 scripts/build_demo.py dist/demo

# Run the supervision daemon in the foreground
daemon-run:
    uv run hcc daemon run

# Render and register systemd user units without starting them
setup:
    bash scripts/setup-systemd.sh

# Run prerequisite health checks
doctor:
    uv run hcc auto doctor

# Start systemd user services
up:
    bash scripts/service-ctl.sh up

# Stop systemd user services
down:
    bash scripts/service-ctl.sh down

# Restart systemd user services
restart:
    bash scripts/service-ctl.sh restart

# Show systemd user service status
status:
    bash scripts/service-ctl.sh status

# Show recent systemd user service logs
logs:
    bash scripts/service-ctl.sh logs

# Build wheel and source distribution
build:
    uv build

# Regenerate light and dark README architecture SVGs from Archify source
readme-diagrams:
    ARCHIFY={{archify}} bash scripts/render-readme-diagrams.sh

# Sync dependencies, reinstall CLI and skills, and restart running services
sync:
    bash scripts/sync.sh

# Install hcc skills into ~/.agents/skills and agent skill directories
install-skills:
    bash scripts/install-skills.sh

# Remove build and test caches
clean:
    rm -rf dist .pytest_cache .ruff_cache

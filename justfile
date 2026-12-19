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

# Build wheel and source distribution
build:
    uv build

# Install hcc and hc-commander globally with uv tool
sync:
    uv tool install --force --reinstall .

# Remove build and test caches
clean:
    rm -rf dist .pytest_cache .ruff_cache

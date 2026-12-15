# Test, lint and release hermes-zulip. `make help` lists the targets.

NAME  := hermes-zulip
PYTHON ?= python3
IMAGE ?= ghcr.io/directionless/$(NAME)

# The released version lives in zulip/plugin.yaml, because `hermes plugins
# install` reads it straight from git. scripts/version.py reads and writes it;
# `make release-*` writes it, commits and tags.
VERSION := $(shell $(PYTHON) scripts/version.py)
# For images built locally: the version, the commit and "-dirty".
BUILD_VERSION ?= $(VERSION)-$(or $(shell git describe --always --dirty 2>/dev/null),dev)

# The ruff version CI installs. Locally it comes from Homebrew, which doesn't
# pin, so `make lint` warns when yours differs. To move it, change it here and
# in .github/workflows/*.yml.
RUFF_VERSION := 0.17.7
# The same for the workflow linters, installed by the workflows job in
# .github/workflows/test.yml.
ACTIONLINT_VERSION := 1.7.12
ZIZMOR_VERSION     := 1.33.1

.PHONY: help hooks test lint workflows fmt guard vuln check image release-major release-minor release-patch

help:
	@echo "make hooks    use .githooks/ in this clone (once per clone)"
	@echo "make test     run the tests (dev mode, warnings are errors)"
	@echo "make lint     ruff check, ruff format --check, and the import allowlist"
	@echo "make fmt      ruff format and the safe ruff fixes"
	@echo "make workflows  actionlint and zizmor on .github/workflows"
	@echo "make guard    no secrets, home paths or big files in git"
	@echo "make vuln     pip-audit the dependencies, if there are any (needs the network)"
	@echo "make check    lint, workflows, guard, test and vuln: everything CI checks"
	@echo "make image    build the plugin image (docker buildx)"
	@echo "make release-patch|minor|major   write the next version, commit, tag and push"
	@echo "version: $(VERSION)"

# Git then runs .githooks/pre-commit (make lint workflows guard) and .githooks/pre-push
# (make test vuln).
hooks:
	git config core.hooksPath .githooks

# Dev mode turns on asyncio debugging and resource warnings; -W error makes
# any warning (an unclosed socket, a deprecation) fail the test.
test:
	$(PYTHON) -X dev -W error -m unittest discover -s tests

lint:
	@command -v ruff >/dev/null || { echo "ruff not found: brew install ruff"; exit 1; }
	@v=$$(ruff --version | cut -d' ' -f2); [ "$$v" = "$(RUFF_VERSION)" ] || \
		echo "warning: ruff $$v here, CI uses $(RUFF_VERSION)"
	ruff check .
	ruff format --check .
	$(PYTHON) scripts/check_imports.py

fmt:
	ruff check --fix .
	ruff format .

# actionlint finds broken workflows, zizmor insecure ones. Offline, so it's
# fast enough for every commit.
workflows:
	@for t in actionlint zizmor; do command -v $$t >/dev/null || { echo "$$t not found: brew install $$t"; exit 1; }; done
	@v=$$(actionlint --version | head -1); [ "$$v" = "$(ACTIONLINT_VERSION)" ] || \
		echo "warning: actionlint $$v here, CI uses $(ACTIONLINT_VERSION)"
	@v=$$(zizmor --version | cut -d' ' -f2); [ "$$v" = "$(ZIZMOR_VERSION)" ] || \
		echo "warning: zizmor $$v here, CI uses $(ZIZMOR_VERSION)"
	actionlint
	zizmor --offline --quiet .github/workflows

guard:
	scripts/guard

# Nothing to audit while the project is standard library only. With
# dependencies, they're pinned in requirements.txt and pip-audit checks them.
vuln:
	@if [ -f requirements.txt ]; then \
		command -v pip-audit >/dev/null || { echo "pip-audit not found: brew install pip-audit"; exit 1; }; \
		pip-audit --strict -r requirements.txt; \
	else echo "vuln: no requirements.txt, nothing to audit"; fi

check: lint workflows guard test vuln

# The image is the plugin folder on its own; .dockerignore keeps caches out.
# Locally this loads a single-platform image; the release workflow builds
# both platforms and pushes them.
image:
	docker buildx build --load -t $(IMAGE):$(BUILD_VERSION) .

# Cut a release: bump the newest vX.Y.Z tag, write it with scripts/version.py,
# commit, tag, and push main and the tag together. The tag starts
# .github/workflows/release.yml, which checks the file matches, pushes the
# image and publishes the GitHub release.
#
# Only from main, matching origin/main, so the release commit sits directly on
# what's already pushed. The push is atomic: if it's refused, nothing moves on
# GitHub; undo locally with `git tag -d vX.Y.Z && git reset --hard origin/main`.
# It also warns when the repo doesn't have immutable releases on (needs gh,
# signed in with admin on the repo).
release-major release-minor release-patch:
	@[ "$$(git rev-parse --abbrev-ref HEAD)" = main ] || { echo "releases are cut from main"; exit 1; }
	@[ -z "$$(git status --porcelain --untracked-files=no)" ] || { echo "uncommitted changes"; exit 1; }
	git fetch --tags origin main
	@[ "$$(git rev-parse HEAD)" = "$$(git rev-parse origin/main)" ] || { echo "local main doesn't match origin/main: pull or push first"; exit 1; }
	@gh api 'repos/{owner}/{repo}/immutable-releases' >/dev/null 2>&1 || \
		echo "warning: couldn't confirm immutable releases are on. Turn them on with: gh api -X PUT 'repos/{owner}/{repo}/immutable-releases'"
	@set -e; \
	last=$$(git describe --tags --abbrev=0 --match 'v[0-9]*' 2>/dev/null || echo v0.0.0); \
	next=$$(echo "$$last" | awk -F. -v part=$(@:release-%=%) '{ \
		sub(/^v/, "", $$1); \
		if (part == "major") { $$1++; $$2 = 0; $$3 = 0 } \
		else if (part == "minor") { $$2++; $$3 = 0 } \
		else { $$3++ } \
		printf "v%d.%d.%d", $$1, $$2, $$3 }'); \
	echo "$$last -> $$next"; \
	$(PYTHON) scripts/version.py "$$next"; \
	git add -u; \
	git diff --cached --quiet || git commit -m "Release $$next"; \
	git tag -a "$$next" -m "$$next"; \
	git push --atomic origin main "$$next"

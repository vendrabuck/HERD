# Lock-faithful image build (issue #593): the workspace uv.lock is the single
# source of truth for third-party dependency versions, for host installs AND
# for every service image. `uv export --frozen` turns the lock into a plain
# requirements.txt for this service's package alone (no workspace members,
# no dev-only groups), which `uv pip install` then installs verbatim: no
# fresh dependency resolution happens at image build time. The two editable
# installs that follow use `--no-deps`, so they register the local packages
# without touching resolution again.
#
# Practical effect: a Dependabot PR that bumps a pyproject specifier without
# regenerating uv.lock now fails BOTH `uv lock --check` (CI's backend job)
# and this image build (`uv export --frozen` refuses to run against a stale
# lock), so drift between what CI tests and what ships in a container is
# structurally impossible. Regenerate with `uv lock` to fix either failure.
# The uv binary comes from a named stage, not `COPY --from=<image>`: Dependabot's
# docker ecosystem reads only FROM lines, so this is the form it keeps current
# (issue #1300). Tag and digest are bumped together, by Dependabot or by hand.
FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv

FROM python:3.12.16-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

WORKDIR /app

COPY --from=uv /uv /usr/local/bin/uv

# Workspace lock and pyprojects live under /lock, kept out of /app so they
# never collide with the service's own pyproject.toml-driven package
# discovery below. This layer only invalidates when a dependency actually
# changes, not on every source edit.
WORKDIR /lock
COPY pyproject.toml uv.lock ./
COPY services/common/pyproject.toml services/common/pyproject.toml
COPY services/ai-orchestrator/pyproject.toml services/ai-orchestrator/pyproject.toml

RUN uv export --frozen --package herd-ai-orchestrator --no-hashes --no-emit-workspace \
    --no-default-groups --no-header -o requirements.txt \
    && uv pip install --system -r requirements.txt

WORKDIR /app

COPY services/common/ /app/common/
COPY services/ai-orchestrator/pyproject.toml .
COPY services/ai-orchestrator/alembic.ini .
COPY services/ai-orchestrator/migrations/ migrations/
COPY services/ai-orchestrator/app/ app/

# The built-in `herd-manual` documentation source (ADR 0015, issue #31). The
# build context is the repo root, so the published manual ships in the image
# and the assistant can answer HERD how-to questions offline. Only the pages
# are copied: the corpus reads `.md`, `.txt`, and `.html` files
# (TEXT_EXTENSIONS in app/services/docs_sources.py), and the manual has only
# top-level `.html` pages, so `assets/` (scripts, styles, and the screenshots
# under assets/shots/) would only add weight. The dev override bind-mounts the
# checkout's whole `docs/manual/` over this path so an edit shows up without a
# rebuild; this service has no code dev mount, so nothing else here is live.
COPY docs/manual/*.html /app/docs/manual/

RUN uv pip install --system --no-deps -e /app/common \
    && uv pip install --system --no-deps --no-sources -e .

RUN useradd --no-create-home --shell /bin/false appuser

# Build identifier (issue #846), stamped in as late as possible so a changed
# build string invalidates only this metadata layer, never the uv export /
# pip install or source COPY layers above. Computed on the host by the
# Makefile and passed in as build args; the ENV line is what makes the value
# visible to the running process, since an ARG does not persist on its own.
ARG HERD_BUILD=dev
ARG HERD_BUILD_DATE=
ENV HERD_BUILD=${HERD_BUILD} HERD_BUILD_DATE=${HERD_BUILD_DATE}

USER appuser

EXPOSE 8000

# On SIGTERM uvicorn gives the requests in flight this many seconds, then cancels them,
# so an assistant turn is recorded before the process ends (AI-TURN-12). Without the
# flag it waits for them with no bound, until the runtime kills the process.
# docker-compose.yml's stop_grace_period leaves room for the whole of the shutdown.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "10"]

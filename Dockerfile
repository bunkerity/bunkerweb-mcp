# syntax=docker/dockerfile:1.29@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183

# Lightweight MCP server image (no ML dependencies)
# Search is handled by a separate bunkerweb-search-service

FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /build

COPY requirements-build.txt requirements.txt ./
COPY pyproject.toml README.md ./
COPY src ./src

# Build tools come from the hash-pinned lock; only the project itself is built here
RUN pip install --no-cache-dir --require-hashes --no-deps -r requirements-build.txt && \
    pip wheel --no-cache-dir --no-deps --no-build-isolation --wheel-dir /wheels .

# Runtime stage
FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS runtime

LABEL io.modelcontextprotocol.server.name="io.github.bunkerity/bunkerweb-mcp"

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Fix CVEs
RUN apt-get update && apt-get install -y --no-install-recommends apt libapt-pkg7.0 libpcre2-8-0 libzstd1 zlib1g && rm -rf /var/lib/apt/lists/* # still shipped vulnerable by the base image: pcre2 10.46-1~deb13u2 -> 10.46-1~deb13u3 (CVE-2026-103111), apt and libapt-pkg7.0 3.0.3 -> 3.0.4 (CVE-2026-109518), libzstd1 1.5.7+dfsg-1 -> 1.5.7+dfsg-1+deb13u1 (CVE-2026-124851), zlib1g 1:1.3.dfsg+really1.3.1-1+b1 -> 1:1.3.dfsg+really1.3.1-1+deb13u1 (CVE-2026-85091)

# Install Python packages from builder
COPY --from=builder /wheels /wheels
COPY requirements.txt ./
RUN pip install --no-cache-dir --require-hashes --no-deps -r requirements.txt && \
    pip install --no-cache-dir --no-deps /wheels/*.whl && \
    pip check && \
    pip uninstall -y setuptools wheel pip && \
    rm -rf /wheels requirements.txt ~/.cache/pip

# Search configuration (optional)
# Set SEARCH_MODE=remote and SEARCH_API_URL to use search service
# Set SEARCH_MODE=disabled to disable search entirely
ENV SEARCH_MODE=remote \
    SEARCH_API_URL=http://localhost:8000 \
    SEARCH_TIMEOUT=10.0

# Performance configuration (can be increased for high-traffic deployments)
ENV WORKERS=1

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8080/health', timeout=5).close()"]

# Import main once first: its startup guard then fails the container once, instead of each of the
# WORKERS processes dying and being respawned forever.
CMD ["sh", "-c", "python -c \"import bunkerweb_mcp.main\" && exec uvicorn bunkerweb_mcp.main:app --host 0.0.0.0 --port 8080 --workers ${WORKERS}"]

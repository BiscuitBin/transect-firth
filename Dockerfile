# ghcr.io/astral-sh/uv tag: 0.13.13 (Dockerfile syntax forbids inline comments on FROM)
FROM ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af AS uv

# cgr.dev/chainguard/wolfi-base tag: latest (Dockerfile syntax forbids inline comments on FROM)
FROM cgr.dev/chainguard/wolfi-base:latest@sha256:d755c5d7723c17bc9a1baed5b1461ebf50e94a39c7b306dfee2862eeb8ff4dcc AS builder

ARG WHEEL_FILENAME

COPY --from=uv /uv /usr/local/bin/uv

# Wolfi is a rolling apk repository; pinning an exact apk revision breaks rebuilds when
# Chainguard prunes superseded revisions and blocks rolling security fixes.
# hadolint ignore=DL3018
RUN apk add --no-cache python-3.15-base

COPY requirements.txt /build/requirements.txt
COPY ${WHEEL_FILENAME} /build/

RUN test -n "${WHEEL_FILENAME}" \
  && test -f "/build/${WHEEL_FILENAME}" \
  && uv venv --python /usr/bin/python3.15 --no-python-downloads /opt/venv \
  && if grep -Eq '^[[:space:]]*[^[:space:]#]' /build/requirements.txt; then \
    uv pip install --python /opt/venv/bin/python --no-cache --compile-bytecode --no-deps --require-hashes -r /build/requirements.txt; \
  fi \
  && uv pip install --python /opt/venv/bin/python --no-cache --compile-bytecode --no-deps "/build/${WHEEL_FILENAME}" \
  && uv pip check --python /opt/venv/bin/python \
  && rm -f \
    /opt/venv/bin/activate \
    /opt/venv/bin/activate.* \
    /opt/venv/bin/activate_this.py \
    /opt/venv/bin/deactivate.bat \
    /opt/venv/bin/pydoc.bat \
    /opt/venv/.gitignore \
    /opt/venv/.lock \
    /opt/venv/CACHEDIR.TAG \
    /opt/venv/lib/python*/site-packages/*.dist-info/direct_url.json \
    /opt/venv/lib/python*/site-packages/*.dist-info/uv_cache.json \
    /opt/venv/lib/python*/site-packages/*.dist-info/REQUESTED \
  && chmod -R go-w /opt/venv

# cgr.dev/chainguard/wolfi-base tag: latest (Dockerfile syntax forbids inline comments on FROM)
FROM cgr.dev/chainguard/wolfi-base:latest@sha256:d755c5d7723c17bc9a1baed5b1461ebf50e94a39c7b306dfee2862eeb8ff4dcc AS runtime

# Wolfi is a rolling apk repository; pinning an exact apk revision breaks rebuilds when
# Chainguard prunes superseded revisions and blocks rolling security fixes.
# DuckDB's extension module links to libstdc++.
# hadolint ignore=DL3018
RUN apk add --no-cache libstdc++ python-3.15-base \
  && rm -rf \
    /usr/lib/python3.15/ensurepip \
    /usr/lib/python3.15/turtledemo \
    /usr/bin/pydoc3.15 \
    /usr/share/python-wheels \
    /var/lib/db/sbom/py3-pip-wheel-*.spdx.json \
    /usr/bin/apk \
    /sbin/apk \
    /usr/lib/libapk.so* \
    /lib/apk \
    /usr/lib/apk \
    /etc/apk \
    /usr/share/apk \
    /usr/share/doc/apk \
    /var/cache/apk \
    /var/lib/apk \
    /var/lib/db/sbom/apk-tools-*.spdx.json

COPY --from=builder --chown=0:0 /opt/venv /opt/venv

LABEL org.opencontainers.image.title="transect-firth" \
  org.opencontainers.image.description="MVP HTTP receiver for Transect DuckDB database files." \
  org.opencontainers.image.authors="Steven Cutting" \
  org.opencontainers.image.vendor="BiscuitBin" \
  org.opencontainers.image.url="https://github.com/BiscuitBin/transect-firth" \
  org.opencontainers.image.source="https://github.com/BiscuitBin/transect-firth" \
  org.opencontainers.image.licenses="Apache-2.0"

ENV PATH="/opt/venv/bin:${PATH}" \
  PYTHONDONTWRITEBYTECODE="1" \
  PYTHONNOUSERSITE="1" \
  PYTHONSAFEPATH="1" \
  PYTHONUNBUFFERED="1"

# Wolfi's built-in nonroot account (uid=65532, gid=65532); numeric ID lets Kubernetes
# verify runAsNonRoot statically without reading /etc/passwd.
USER 65532:65532
WORKDIR /

ENTRYPOINT ["/opt/venv/bin/transect-firth"]

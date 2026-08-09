FROM python:3.13-alpine AS builder

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app

# Install dependencies in a cache layer
RUN --mount=type=cache,target=/root/.cache/uv \
  --mount=type=bind,source=uv.lock,target=uv.lock \
  --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
  uv sync --locked --no-install-project --no-editable

# Copy the project into the intermediate image
COPY . /app

# Sync the project and install it
RUN --mount=type=cache,target=/root/.cache/uv \
  uv sync --locked --no-editable --no-dev && \
  chmod +x /app/.venv/bin/*

FROM python:3.13-alpine

ARG TARGETARCH
ARG SUPERCRONIC_VERSION=0.2.48

# Install PID 1/reaping and timezone support plus a verified Supercronic binary.
RUN apk add --no-cache ca-certificates tini tzdata && \
  case "${TARGETARCH}" in \
    amd64) supercronic_sha256="88c1b66b94c486f972fdd1a4d1f901e3e75ff04f749cddd60c5db573e3a33c6c" ;; \
    arm64) supercronic_sha256="50ae8755e04fa72812d0a1bc47a112a856811cc91cce7b6c875c378a850788bc" ;; \
    386) supercronic_sha256="100971e7f36d6a70f1cf30cfcb05bf0949716e6828923b0d906082204ad6a546" ;; \
    arm) supercronic_sha256="8a2eb0edfccd55778e006c33d69e9634f4ef42a73053d6522e79292f70029134" ;; \
    *) echo "Unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
  esac && \
  wget -q -O /usr/local/bin/supercronic \
    "https://github.com/aptible/supercronic/releases/download/v${SUPERCRONIC_VERSION}/supercronic-linux-${TARGETARCH}" && \
  echo "${supercronic_sha256}  /usr/local/bin/supercronic" | sha256sum -c - && \
  chmod 0755 /usr/local/bin/supercronic && \
  addgroup -S -g 1000 app && adduser -S -u 1000 -G app app

# Copy the virtual environment
COPY --from=builder --chown=app:app /app/.venv /app/.venv

USER app

# Tini is always PID 1/reaper; the CLI remains one-shot unless schedule is explicit.
ENTRYPOINT ["/sbin/tini", "-g", "--", "/app/.venv/bin/whoop-scraper"]
CMD ["--help"]

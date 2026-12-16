FROM public.ecr.aws/docker/library/python:3.13-slim-bookworm

# Set the version of gh-token to install
# Version string, not a secret despite the "TOKEN" in the name.
# hadolint ignore=DL3064
ENV GHTOKEN_VERSION=v2.0.2

# Install Github Cli
RUN apt-get update -y \
    && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    gh \
    git \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir "commitizen>=3.12.0,<4.0.0"

COPY entrypoint.sh /entrypoint.sh

RUN chmod +x /entrypoint.sh

# GitHub Actions container actions run as root by design so the entrypoint can
# access the mounted workspace and $HOME. See GitHub's Dockerfile support docs,
# which recommend against setting USER for container actions.
# nosemgrep: dockerfile.security.missing-user-entrypoint.missing-user-entrypoint
ENTRYPOINT ["/entrypoint.sh"]

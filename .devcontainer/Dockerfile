FROM mcr.microsoft.com/devcontainers/base:ubuntu

# uv installs Python and the test tools, from pyproject.toml.
COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /uvx /usr/local/bin/

# Comes before the real gh, /usr/bin/gh, on PATH.
COPY --chmod=755 .devcontainer/gh /usr/local/bin/gh


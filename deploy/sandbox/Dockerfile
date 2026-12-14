# Image for Kite's per-task sandbox. Built by `kite sandbox build`, which copies the host's
# OpenCode binary (the version that was tested on the host) and its package cache into the
# build context, because the agent has no Internet access at run time.
FROM python:3.12-slim@sha256:a0e2dd78cc679ddfffea960fe45ecfcff9ac2f68d67917a0edfcde5c2100151b

RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates ripgrep nodejs npm \
 && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir "pip==26.2.0" && pip install --no-cache-dir "pytest==9.2.0" "uv==0.13.10"
# Aider as the alternative coding agent (sandbox engine "aider"): the commit Kite's bench compares
# against. Its own venv, so its dependencies never mix with the task's Python packages.
RUN python -m venv /opt/aider \
 && /opt/aider/bin/pip install --no-cache-dir \
      "aider-chat @ git+https://github.com/Aider-AI/aider@5dc9490bb35f9729ef2c95d00a19ccd30c26339c" \
 && ln -s /opt/aider/bin/aider /usr/local/bin/aider

ARG KITE_UID=1000
RUN useradd --create-home --uid ${KITE_UID} kite \
 && mkdir -p /home/kite/.config/opencode /home/kite/.config/aider /home/kite/.local/share/opencode /home/kite/.cache /deps \
 && git config --system user.name "Kite sandbox" \
 && git config --system user.email "kite@sandbox.invalid" \
 && git config --system --add safe.directory '*'

COPY opencode-cache /home/kite/.cache/opencode
COPY opencode /usr/local/bin/opencode
RUN chmod 0755 /usr/local/bin/opencode && chown -R kite:kite /home/kite /deps

USER kite
WORKDIR /work
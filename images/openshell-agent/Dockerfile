# PenguinTech OpenShell Agent Sandbox Image (Ubuntu 24.04 LTS, multi-arch amd64/arm64)
# Ported from penguintechinc/experiments (config/openshell/Dockerfile + chore/openshell-image-tools).
FROM nvcr.io/nvidia/base/ubuntu:24.04@sha256:83f1b064a50512287718d82b40a56aa22f8bf79d3031aa966cc82ae863bfa01d

ARG TARGETARCH

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
      bubblewrap \
      ca-certificates \
      cargo \
      curl \
      dbus \
      gcc \
      gh \
      git \
      gnome-keyring \
      jq \
      libc6-dev \
      libsecret-tools \
      nodejs \
      npm \
      openssh-client \
      python3 \
      python3-pip \
      python3-venv \
      python3-yaml \
      ripgrep \
      rustc \
      rustfmt \
      shellcheck \
    && rm -rf /var/lib/apt/lists/*

# hadolint ignore=DL3013
RUN pip3 install --no-cache-dir --break-system-packages uv ruff checkov

# hadolint ignore=DL3016
RUN npm install -g --no-audit --no-fund @anthropic-ai/claude-code @openai/codex \
    && npm cache clean --force

# SHA256-verified multi-arch security & linting tools (hadolint v2.16.1, trivy v0.69.3, gitleaks v8.30.1).
RUN set -euo pipefail; \
    arch="${TARGETARCH:-$(dpkg --print-architecture)}"; \
    case "${arch}" in \
      amd64) \
        hadolint_arch="x86_64"; hadolint_sha="a61d39d96e6567f80066a978f37374116392ebae7024f1e09130eb1c96402244"; \
        trivy_arch="64bit"; trivy_sha="1816b632dfe529869c740c0913e36bd1629cb7688bd5634f4a858c1d57c88b75"; \
        gitleaks_arch="x64"; gitleaks_sha="551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb"; \
        ;; \
      arm64) \
        hadolint_arch="arm64"; hadolint_sha="1456de767eff1cdd566a4a2f73d600f98d9f7af7e010212de98b40a02e02802e"; \
        trivy_arch="ARM64"; trivy_sha="7e3924a974e912e57b4a99f65ece7931f8079584dae12eb7845024f97087bdfd"; \
        gitleaks_arch="arm64"; gitleaks_sha="e4a487ee7ccd7d3a7f7ec08657610aa3606637dab924210b3aee62570fb4b080"; \
        ;; \
      *) echo "Unsupported architecture: ${arch}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL "https://github.com/hadolint/hadolint/releases/download/v2.16.1/hadolint-linux-${hadolint_arch}" -o /tmp/hadolint; \
    echo "${hadolint_sha}  /tmp/hadolint" | sha256sum -c -; \
    install -m 0755 /tmp/hadolint /usr/local/bin/hadolint; \
    curl -fsSL "https://github.com/aquasecurity/trivy/releases/download/v0.69.3/trivy_0.69.3_Linux-${trivy_arch}.tar.gz" -o /tmp/trivy.tar.gz; \
    echo "${trivy_sha}  /tmp/trivy.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/trivy.tar.gz -C /tmp trivy; \
    install -m 0755 /tmp/trivy /usr/local/bin/trivy; \
    curl -fsSL "https://github.com/gitleaks/gitleaks/releases/download/v8.30.1/gitleaks_8.30.1_linux_${gitleaks_arch}.tar.gz" -o /tmp/gitleaks.tar.gz; \
    echo "${gitleaks_sha}  /tmp/gitleaks.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/gitleaks.tar.gz -C /tmp gitleaks; \
    install -m 0755 /tmp/gitleaks /usr/local/bin/gitleaks; \
    rm -f /tmp/hadolint /tmp/trivy /tmp/trivy.tar.gz /tmp/gitleaks /tmp/gitleaks.tar.gz

COPY bin/ /usr/local/bin/
RUN chmod 0755 /usr/local/bin/* \
    && if [ -x /usr/local/bin/agy ]; then /usr/local/bin/agy update; fi

RUN git config --system safe.directory '*' \
    && git config --system credential.helper '!gh auth git-credential'

RUN set -euo pipefail; \
    if id -u ubuntu >/dev/null 2>&1; then \
      usermod -l sandbox -d /home/sandbox -m ubuntu; \
      groupmod -n sandbox ubuntu; \
    else \
      groupadd --gid 1000 sandbox; \
      useradd --uid 1000 --gid 1000 --create-home --shell /bin/bash sandbox; \
    fi; \
    mkdir -p /workspace /sandbox; \
    chown -R 1000:1000 /workspace /sandbox

# Sandbox rootfs image invoked per-session by OpenShell Gateway (not a daemon),
# so no container HEALTHCHECK is defined here.
USER sandbox
WORKDIR /workspace

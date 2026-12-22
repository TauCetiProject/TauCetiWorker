# Shared Mathlib builds need bubblewrap with --overlay support (0.12 or newer); Bookworm ships
# 0.8, so build a pinned release from source and copy only the binary into the runtime image.
FROM debian:bookworm-slim AS bubblewrap
ARG BUBBLEWRAP_VERSION=0.13.1
ARG BUBBLEWRAP_SHA256=0e85c8702248b8dd64144f594147553650cdd0e4c951690345faace79c217c4d
# hadolint ignore=DL3008
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        gcc \
        libc6-dev \
        libcap-dev \
        meson \
        ninja-build \
        pkg-config \
        xz-utils \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
RUN curl -fsSL "https://github.com/containers/bubblewrap/releases/download/v${BUBBLEWRAP_VERSION}/bubblewrap-${BUBBLEWRAP_VERSION}.tar.xz" \
        -o bubblewrap.tar.xz \
    && echo "${BUBBLEWRAP_SHA256}  bubblewrap.tar.xz" | sha256sum -c - \
    && tar -xJf bubblewrap.tar.xz --strip-components=1 \
    && meson setup build --prefix=/usr/local -Dman=disabled -Dtests=false -Dselinux=disabled \
    && meson compile -C build \
    && meson install -C build --destdir /out

# A disposable Linux host for the Tau Ceti worker. The agent runs in host mode inside this
# container; it does not use the more restrictive Bubble sandbox.
FROM node:22-bookworm

SHELL ["/bin/bash", "-o", "pipefail", "-c"]
ARG TAUCETI_LEAN_TOOLCHAIN=leanprover/lean4:v4.32.0

# Runtime tools for tauceti and its agents, plus a native toolchain for Lean builds. Debian
# package revisions deliberately track Bookworm's security repository instead of being frozen.
# hadolint ignore=DL3008
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        build-essential \
        ca-certificates \
        curl \
        git \
        jq \
        libcap2 \
        python3 \
        python3-requests \
        ripgrep \
        xz-utils \
    && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
        -o /usr/share/keyrings/githubcli-archive-keyring.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
        > /etc/apt/sources.list.d/github-cli.list \
    && apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends gh \
    && rm -rf /var/lib/apt/lists/*

COPY --from=bubblewrap /out/usr/local/bin/bwrap /usr/local/bin/bwrap

# Lean (elan/lake) and uv/uvx. Both installers select binaries for the build architecture.
RUN curl -fsSL https://elan.lean-lang.org/elan-init.sh | sh -s -- -y \
    && /root/.elan/bin/elan toolchain install "$TAUCETI_LEAN_TOOLCHAIN" \
    && /root/.elan/bin/elan default "$TAUCETI_LEAN_TOOLCHAIN" \
    && curl -LsSf https://astral.sh/uv/install.sh | sh

# Subscription authentication is performed at runtime and persisted by compose.yaml. Pin the
# clients so rebuilding a deployment uses known client versions; the scheduled image build detects
# when a pinned client or its service contract stops working. Keep this after Lean so a client-version
# bump does not invalidate the much larger toolchain layer.
# The default Claude model (claude-opus-5-6, tauceti_worker/constants.py) needs Claude Code 2.1.354 or later;
# older clients report it as unrecognized_model and some review sessions then fail.
ARG CLAUDE_CODE_VERSION=2.1.355
# The default Codex model (gpt-6.2-sol) needs Codex 0.166.0 or later; 0.169.1 is the first release whose
# bundled model catalog lists it.
ARG CODEX_VERSION=0.169.1
RUN npm install -g \
    "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
    "@openai/codex@${CODEX_VERSION}"

# Kiro publishes native, architecture-specific bundles rather than an npm package. Pin both
# supported checksums and select the archive from Debian's build architecture. The arm64 musl
# bundle avoids the newer glibc required by Kiro's GNU arm64 build.
ARG KIRO_CLI_VERSION=2.16.1
ARG KIRO_CLI_SHA256_X64=6aeb89363c2c0b999cd1ad54449d632fa054ecce1dbba5ce175961877b3e0166
ARG KIRO_CLI_SHA256_ARM64=ad7c7e0c769bf89ae56d424811c83917a1130aa7f6559a133c5cdfc30c2f7c21
RUN case "$(dpkg --print-architecture)" in \
        amd64) archive=kirocli-x86_64-linux.tar.xz; sha="$KIRO_CLI_SHA256_X64" ;; \
        arm64) archive=kirocli-aarch64-linux-musl.tar.xz; sha="$KIRO_CLI_SHA256_ARM64" ;; \
        *) echo "unsupported Kiro CLI architecture: $(dpkg --print-architecture)" >&2; exit 1 ;; \
    esac \
    && curl -fsSL "https://prod.download.cli.kiro.dev/stable/${KIRO_CLI_VERSION}/${archive}" \
        -o /tmp/kiro-cli.tar.xz \
    && echo "${sha}  /tmp/kiro-cli.tar.xz" | sha256sum -c - \
    && tar -xJf /tmp/kiro-cli.tar.xz -C /tmp \
    && install -m 0755 /tmp/kirocli/bin/kiro-cli /usr/local/bin/kiro-cli \
    && install -m 0755 /tmp/kirocli/bin/kiro-cli-chat /usr/local/bin/kiro-cli-chat \
    && install -m 0755 /tmp/kirocli/bin/kiro-cli-term /usr/local/bin/kiro-cli-term \
    && rm -rf /tmp/kirocli /tmp/kiro-cli.tar.xz

ENV PATH="/root/.elan/bin:/root/.local/bin:${PATH}" \
    ELAN_HOME=/root/.elan \
    UV_CACHE_DIR=/root/.cache/uv \
    DISABLE_AUTOUPDATER=1 \
    IS_SANDBOX=1 \
    PYTHONUNBUFFERED=1

# Keep the toolchain layers reusable while making every image contain the exact checked-out
# worker revision under test (including pull-request changes).
WORKDIR /opt/tauceti
COPY tauceti pyproject.toml ./
COPY prompts ./prompts
COPY scripts ./scripts
COPY tauceti_worker ./tauceti_worker

# The refresher is a symlink, not a copy: it imports the rotation core from tauceti_worker, and
# resolving its own path back to /opt/tauceti is how it finds the package in an image that runs the
# worker from a checkout rather than an installed wheel.
# Bare-Python helper entrypoints (including the OAuth refresher) also import the
# worker package, so install its shared Tools dependency outside the uv-script env.
RUN uv pip install --system --break-system-packages . \
    && ln -s /opt/tauceti/scripts/oauth_refresh_loop.py /usr/local/bin/tauceti-oauth-refresh \
    && install -m 0755 scripts/docker-entrypoint /usr/local/bin/tauceti-entrypoint \
    && chmod 0755 tauceti scripts/oauth_refresh_loop.py scripts/claim.sh scripts/gh-safe-pr-create scripts/git-safe-push \
    && ./tauceti --help >/dev/null \
    && git config --system user.name "TauCeti Worker" \
    && git config --system user.email "tauceti-worker@users.noreply.github.com" \
    && git config --system credential.https://github.com.helper "" \
    && git config --system --add credential.https://github.com.helper "!gh auth git-credential"

ENTRYPOINT ["/usr/local/bin/tauceti-entrypoint"]
CMD ["./tauceti", "work", "--loop"]

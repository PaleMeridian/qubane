# The base image all chats share. Node comes from its official image, everything else from Debian.
ARG BASE=debian:trixie-slim
ARG NODE=node:24-trixie-slim
FROM ${NODE} AS node
FROM ${BASE}

COPY packages.txt extra-packages.tx[t] /etc/qubane/
RUN apt-get update \
 && awk 1 /etc/qubane/*.txt | tr -d '\r' | grep -Ev '^[[:space:]]*(#|$)' \
    | DEBIAN_FRONTEND=noninteractive xargs apt-get install -y --no-install-recommends \
 && rm -rf /var/lib/apt/lists/*

COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
COPY --from=node /usr/local/include/node /usr/local/include/node
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

# The same user number as yours in WSL, so files the model writes in shared folders belong to you.
ARG AGENT_UID=1000
ARG AGENT_GID=1000
RUN groupadd -o -g ${AGENT_GID} agent \
 && useradd -o -M -u ${AGENT_UID} -g ${AGENT_GID} -d /home/agent -s /bin/bash agent \
 && mkdir -p /home/agent /workspace /archive /shared \
 && git config --system safe.directory '*' \
 && git config --system init.defaultBranch main \
 && git config --system core.autocrlf input  # so files checked out by Git for Windows don't all look changed

# Packages installed with pip and npm go to the home folder, which is on the chat's own disk.
ENV HOME=/home/agent \
    PATH=/home/agent/.local/bin:/home/agent/.npm-global/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    NPM_CONFIG_PREFIX=/home/agent/.npm-global \
    PIP_BREAK_SYSTEM_PACKAGES=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    LANG=C.UTF-8
LABEL qubane.image=1
USER agent
WORKDIR /workspace
CMD ["sleep", "infinity"]

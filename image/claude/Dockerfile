# Claude Code, for the "Claude Code" connection. It runs in a container of its own: without files of yours, without tools of
# its own, and reached only through a socket in Qubane's folder.
ARG PYTHON=python:3.14-slim
FROM ${PYTHON}
RUN pip install --no-cache-dir --disable-pip-version-check claude-agent-sdk==0.2.205 aiohttp \
 && ln -s "$(python -c 'import claude_agent_sdk, os; print(os.path.dirname(claude_agent_sdk.__file__))')/_bundled/claude" /usr/local/bin/claude \
 && claude --version
COPY sessions.py open-page /opt/
ENV HOME=/data CLAUDE_CONFIG_DIR=/data/claude BROWSER=/opt/open-page PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DISABLE_AUTOUPDATER=1
LABEL qubane.image=1
WORKDIR /data
CMD ["python", "/opt/sessions.py"]

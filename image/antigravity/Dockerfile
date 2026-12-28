# Google's Antigravity CLI, for the "Antigravity" connection. It runs in a container of its own: without files of yours, and with
# Qubane's tools instead of its own. The program itself isn't in here. Google's own installer puts it in Qubane's folder, and it
# keeps itself up to date there.
ARG PYTHON=python:3.14-slim
FROM ${PYTHON}
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl && rm -rf /var/lib/apt/lists/*
COPY get-agy tools.py /opt/
# agy only opens its sign-in page by itself where it sees a screen and a browser. It also prints the address, and that's what
# Qubane opens, so this browser does nothing.
RUN ln -s /bin/true /usr/local/bin/open-page && ln -s /bin/true /usr/local/bin/xdg-open
ENV HOME=/data PATH=/data/bin:/usr/local/bin:/usr/bin:/bin DISPLAY=:0 BROWSER=open-page PYTHONDONTWRITEBYTECODE=1
LABEL qubane.image=1
WORKDIR /data
CMD ["sleep", "infinity"]

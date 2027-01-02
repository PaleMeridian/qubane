# The image for the browser that the model uses: Camoucat, a Firefox, with its own fonts. It has nothing else in it.
ARG BASE=debian:trixie-slim
FROM ${BASE}

RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    ca-certificates python3 python3-venv tzdata libavcodec61 libasound2t64 libatk1.0-0t64 libcairo-gobject2 libcairo2 libdbus-1-3 libdbus-glib-1-2 \
    libegl1 libfontconfig1 libfreetype6 libgbm1 libgdk-pixbuf-2.0-0 libgl1 libglib2.0-0t64 libgtk-3-0t64 libpango-1.0-0 libpangocairo-1.0-0 libpci3 \
    libx11-6 libx11-xcb1 libxcb-shm0 libxcb1 libxcomposite1 libxcursor1 libxdamage1 libxext6 libxfixes3 libxi6 libxrandr2 libxrender1 libxt6t64 libxtst6 \
 && rm -rf /var/lib/apt/lists/*

COPY get-camoucat.py /opt/
ARG CAMOUCAT=https://github.com/daijro/camoucat/releases/download/v159.0-beta.48/camoucat-159.0-beta.48-lin.x86_64.zip
ARG CAMOUCAT_SUM=712e6b1c7485e040ac12b37444730c59623b79276260b99bb7c77295ac6d170b
RUN python3 /opt/get-camoucat.py "$CAMOUCAT" "$CAMOUCAT_SUM"

# Its launcher makes up a believable PC for each start. Qubane talks with the browser itself, so Playwright's own program can go.
RUN python3 -m venv /opt/launcher \
 && /opt/launcher/bin/pip install --no-cache-dir --disable-pip-version-check camoucat==0.5.12 fpgen==1.3.0 \
 && rm -rf /opt/launcher/lib/python3*/site-packages/playwright/driver /opt/launcher/lib/python3*/site-packages/pip \
 && /opt/launcher/bin/python -c "from camoucore.fpgen_model import ensure_fpgen_model; ensure_fpgen_model()" \
 && /opt/launcher/bin/python -m compileall -q /opt/launcher/lib

LABEL qubane.image=1
WORKDIR /tmp

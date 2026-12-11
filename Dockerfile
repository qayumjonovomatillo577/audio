FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive
ENV LOCAL_API_LOCAL=1

# Build deps for telegram-bot-api + runtime deps
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential cmake gperf git ca-certificates \
    zlib1g-dev libssl-dev \
    ffmpeg curl python3 python3-venv python3-pip \
    && rm -rf /var/lib/apt/lists/*

# Build telegram-bot-api from source
RUN git clone --depth 1 --recursive https://github.com/tdlib/telegram-bot-api.git /tmp/tba \
    && mkdir -p /tmp/tba/build && cd /tmp/tba/build \
    && cmake -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX=/opt/tba-install .. \
    && cmake --build . --target install -j$(nproc) \
    && cp /opt/tba-install/bin/telegram-bot-api /usr/local/bin/telegram-bot-api \
    && chmod +x /usr/local/bin/telegram-bot-api \
    && rm -rf /tmp/tba /opt/tba-install

WORKDIR /opt/bot

COPY bot.py compressor.py config.py requirements.txt ./

RUN python3 -m venv /opt/venv && /opt/venv/bin/pip install --upgrade pip && /opt/venv/bin/pip install -r requirements.txt

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

EXPOSE 8081

ENTRYPOINT ["/entrypoint.sh"]

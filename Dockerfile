FROM eclipse-temurin:21-jdk-noble@sha256:107215954359f1ab0be058a247d7c64ed6e69c71c1682d471d38ef751ec8e964 AS zoj-jdk
FROM python:3.11.17-slim-trixie@sha256:cce12316475d7d56d605f76e1d811d0dc4e7227f2d4afd29951521264f504ff8 AS cpython311
FROM python:3.13.16-slim-trixie@sha256:cf50a4f6ac4f026458b08d5222023d700ac806410dff5e9ca8728fa44f2b850f AS toolchains
ARG ZOJ_BUILD_JOBS=4
ENV ZOJ_BUILD_JOBS=${ZOJ_BUILD_JOBS}
RUN printf '%s\n' 'deb http://deb.debian.org/debian bullseye main' > /etc/apt/sources.list.d/zoj-compat.list \
    && apt-get update && apt-get install -y --no-install-recommends \
       build-essential curl ca-certificates unzip bzip2 xz-utils libgmp-dev libmpfr-dev libmpc-dev \
       zlib1g-dev libssl-dev libbz2-dev libreadline-dev libsqlite3-dev libffi-dev liblzma-dev \
       libncurses-dev uuid-dev libgdbm-dev libicu76 libssl1.1 libffi7 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=zoj-jdk /opt/java/openjdk /usr/local/lib/zoj-jdk
COPY --from=cpython311 /usr/local /usr/local/lib/zoj-python311
COPY runtime-build/install-toolchains.py /tmp/install-toolchains.py
COPY runtime-build/toolchains.lock.json /tmp/toolchains.lock.json
RUN python3.13 /tmp/install-toolchains.py && rm /tmp/install-toolchains.py /tmp/toolchains.lock.json

FROM python:3.13.16-slim-trixie@sha256:cf50a4f6ac4f026458b08d5222023d700ac806410dff5e9ca8728fa44f2b850f AS runtime-base
RUN printf '%s\n' 'deb http://deb.debian.org/debian bullseye main' > /etc/apt/sources.list.d/zoj-compat.list \
    && apt-get update && apt-get install -y --no-install-recommends \
       curl ca-certificates gcc g++ binutils libc6-dev make libffi8 libffi7 libncursesw6 libtinfo6 \
       libssl1.1 libicu76 libunwind8 libgomp1 libatomic1 libsqlite3-0 libreadline8t64 \
       libbz2-1.0 liblzma5 libgdbm6t64 libuuid1 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=toolchains /opt/zoj/toolchains /opt/zoj/toolchains
COPY --from=toolchains /usr/local/lib/zoj-jdk /usr/local/lib/zoj-jdk
COPY --from=toolchains /usr/local/lib/zoj-python311 /usr/local/lib/zoj-python311
COPY --from=toolchains /usr/local/bin /usr/local/bin
ENV PATH="/opt/zoj/toolchains/node-v16.13.1/bin:/usr/local/bin:/usr/bin:/bin" \
    DOTNET_ROOT="/opt/zoj/toolchains/dotnet-6.0.101" \
    DOTNET_CLI_TELEMETRY_OPTOUT=1 DOTNET_SKIP_FIRST_TIME_EXPERIENCE=1 \
    NUGET_PACKAGES="/opt/zoj/toolchains/nuget-packages" \
    GOPROXY=off GOSUMDB=off GOTOOLCHAIN=local
RUN mkdir -p /opt/zoj/toolchains/go-config \
    && XDG_CONFIG_HOME=/opt/zoj/toolchains/go-config /opt/zoj/toolchains/go-1.25.1/bin/go telemetry off \
    && chmod -R a+rX /opt/zoj/toolchains/go-config

FROM runtime-base AS judge-agent
RUN apt-get update && apt-get install -y --no-install-recommends docker-cli e2fsprogs util-linux \
    && mkdir -p /etc/apt/keyrings /etc/apt/sources.list.d \
    && curl -fsSL https://www.ucw.cz/isolate/debian/signing-key.asc -o /etc/apt/keyrings/isolate.asc \
    && printf '%s\n' 'Types: deb' 'URIs: http://www.ucw.cz/isolate/debian/' \
       'Suites: trixie-isolate' 'Components: main' 'Architectures: amd64' \
       'Signed-By: /etc/apt/keyrings/isolate.asc' > /etc/apt/sources.list.d/isolate.sources \
    && apt-get update && apt-get install -y --no-install-recommends isolate \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY app ./app
COPY app/go_cache_prog.py /usr/local/lib/zoj-go-cache-prog.py
RUN chmod 644 /usr/local/lib/zoj-go-cache-prog.py
COPY runtime-build/install-taskfs-flush.py /tmp/install-taskfs-flush.py
RUN python /tmp/install-taskfs-flush.py && rm /tmp/install-taskfs-flush.py
CMD ["python", "-m", "app.main"]

LABEL zoj.catalog_id="boj-2026-12-v1"
LABEL zoj.catalog_digest="f9b6de58b8caffa279232ab5c5f485f193a40a188fbd73a7c9112a072991d7af"

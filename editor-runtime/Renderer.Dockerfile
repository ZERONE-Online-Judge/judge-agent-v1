FROM debian:bookworm-slim AS native
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev && rm -rf /var/lib/apt/lists/*
COPY launch.c /tmp/launch.c
RUN gcc -O2 -Wall -Wextra -Werror /tmp/launch.c -o /tmp/editor-launch
FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends python3 texlive-xetex texlive-latex-recommended texlive-fonts-recommended texlive-latex-extra texlive-lang-korean texlive-lang-chinese fonts-noto-cjk fonts-dejavu-core && rm -rf /var/lib/apt/lists/*
COPY execute.py /opt/editor/execute.py
COPY runtime_policy.py execution_protocol.py judge_catalog.py zip_safety.py /opt/editor/app/
RUN touch /opt/editor/app/__init__.py && chmod 755 /opt/editor /opt/editor/app && chmod 644 /opt/editor/execute.py /opt/editor/app/*
COPY --from=native /tmp/editor-launch /opt/editor/launch
RUN chmod 755 /opt/editor/launch
ENV ZOJ_EDITOR_RUNTIME_ROLE=renderer
ENTRYPOINT ["python3", "/opt/editor/execute.py"]

LABEL zoj.catalog_id="boj-2026-12-v1"
LABEL zoj.catalog_digest="f9b6de58b8caffa279232ab5c5f485f193a40a188fbd73a7c9112a072991d7af"

LABEL zoj.taskfs.supervisor="v1"

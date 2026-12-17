FROM node:22-slim AS pibuild
ARG NPM_REGISTRY=https://registry.npmjs.org/
RUN npm config set registry "$NPM_REGISTRY" \
 && npm i -g @earendil-works/pi-coding-agent \
 && readlink -f $(which pi) > /usr/local/pi_entry.txt \
 && node -v && cat /usr/local/pi_entry.txt

FROM python:3.11-slim
ENV TZ=Asia/Shanghai LANG=C.UTF-8 PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends \
    git ca-certificates supervisor bubblewrap && rm -rf /var/lib/apt/lists/*
RUN git config --system --add safe.directory '*'
WORKDIR /app
COPY memapp/requirements.txt /app/requirements.txt
ARG PIP_INDEX_URL=
ARG PIP_TRUSTED_HOST=
RUN if [ -n "$PIP_INDEX_URL" ]; then pip config set global.index-url "$PIP_INDEX_URL"; fi \
 && if [ -n "$PIP_TRUSTED_HOST" ]; then pip config set global.trusted-host "$PIP_TRUSTED_HOST"; fi \
 && pip install --no-cache-dir -r /app/requirements.txt
COPY memapp/ /app/
COPY --from=pibuild /usr/local/bin/node /usr/local/bin/node
COPY --from=pibuild /usr/local/lib/node_modules /usr/local/lib/node_modules
COPY --from=pibuild /usr/local/pi_entry.txt /opt/pi_entry.txt
RUN ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -sf /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && ln -sf "$(cat /opt/pi_entry.txt)" /usr/local/bin/pi \
 && node -v && pi --version
COPY supervisord.conf /etc/supervisor/conf.d/abs-memory.conf
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
RUN mkdir -p /opt/mem-mcp /app/inbox /opt/pi-home && ln -sfn /app/inbox /opt/mem-mcp/inbox
ENV ABS_MEM_CONFIG=/app/config.json HOME=/opt/pi-home
EXPOSE 8771 8772
CMD ["/entrypoint.sh"]

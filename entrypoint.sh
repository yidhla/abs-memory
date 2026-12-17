#!/bin/sh
DATA_DIR="${DATA_DIR:-/data}"
i=0
while [ $i -lt 15 ]; do
  if [ -d "$DATA_DIR/.git" ] || [ -n "$(find "$DATA_DIR" -maxdepth 3 -name '*.md' 2>/dev/null | head -1)" ]; then
    break
  fi
  echo "[entrypoint] 等待数据就绪: $DATA_DIR ($i)"
  i=$((i+1)); sleep 2
done
if [ ! -d "$DATA_DIR/.git" ] && [ -z "$(find "$DATA_DIR" -maxdepth 3 -name '*.md' 2>/dev/null | head -1)" ]; then
  echo "[entrypoint] ERROR: $DATA_DIR 没有记忆数据（NAS 可能未挂载）。退出，交给 docker restart 策略重试。"
  exit 1
fi
echo "[entrypoint] 数据就绪，启动 supervisord"
exec supervisord -c /etc/supervisor/supervisord.conf

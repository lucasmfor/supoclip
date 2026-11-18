#!/usr/bin/env bash
# Added 2026-11-18 to SupoClip (AGPL-3.0); distributed under the AGPL-3.0.
# Run SupoClip without Docker: Postgres + Redis (micromamba env), FastAPI,
# ARQ workers and the Next.js frontend, with the LLM going through the local
# Claude Code CLI (LLM=claude-code:sonnet in .env).
#
#   scripts/local.sh start | stop | status | logs [service]
#
# Paths (override with env vars):
#   SUPOCLIP_DEPS  micromamba env with postgres, redis-server, tesseract
#                  (default ~/.local/opt/supoclip-deps)
#   SUPOCLIP_DATA  database, uploads and logs (default ~/.local/share/supoclip)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEPS="${SUPOCLIP_DEPS:-$HOME/.local/opt/supoclip-deps}"
DATA="${SUPOCLIP_DATA:-$HOME/.local/share/supoclip}"
LOGS="$DATA/logs"
RUN="$DATA/run"
PG="$DATA/pgdata"
export PATH="$DEPS/bin:$HOME/.local/bin:$PATH"

mkdir -p "$LOGS" "$RUN" "$DATA/uploads"

# Child `claude -p` calls must not think they run inside another Claude Code session.
clean_env() { env -u CLAUDECODE -u CLAUDE_CODE_ENTRYPOINT -u AI_AGENT "$@"; }

running() { [ -f "$RUN/$1.pid" ] && kill -0 "$(cat "$RUN/$1.pid")" 2>/dev/null; }

launch() { # name dir command...
  local name="$1" dir="$2"; shift 2
  if running "$name"; then echo "  $name: já rodando"; return; fi
  (
    cd "$dir"
    # Close inherited descriptors (>2) so a caller's pipe (e.g. `| tail`)
    # is not held open by the long-running service.
    for fd in /proc/$BASHPID/fd/*; do
      fd="${fd##*/}"; [ "$fd" -gt 2 ] 2>/dev/null && eval "exec $fd>&-"
    done
    # Job control gives the service its own process group (pgid == pid), so
    # `stop` can signal the whole tree (pnpm -> next -> next-server, etc.).
    set -m
    clean_env nohup "$@" </dev/null >"$LOGS/$name.log" 2>&1 &
    echo $! >"$RUN/$name.pid"
  )
  echo "  $name: iniciado (log: $LOGS/$name.log)"
}

stop_one() {
  local name="$1"
  if running "$name"; then
    local pid; pid="$(cat "$RUN/$name.pid")"
    kill -TERM -- "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true
    for _ in $(seq 1 20); do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
    kill -KILL -- "-$pid" 2>/dev/null || true
    echo "  $name: parado"
  fi
  rm -f "$RUN/$name.pid"
}

wait_http() { # url seconds
  for _ in $(seq 1 "$2"); do curl -sf -o /dev/null "$1" && return 0; sleep 1; done
  return 1
}

start() {
  [ -f "$ROOT/.env" ] || { echo "Falta $ROOT/.env (veja docs/claude-code-local.md)"; exit 1; }
  command -v claude >/dev/null || echo "Aviso: 'claude' não está no PATH; a IA vai falhar."

  if [ ! -d "$PG" ]; then
    echo "Criando banco em $PG"
    initdb -D "$PG" -U postgres --auth=trust -E UTF8 --locale=C >/dev/null
  fi
  if ! pg_ctl -D "$PG" status >/dev/null 2>&1; then
    pg_ctl -D "$PG" -l "$LOGS/postgres.log" -o "-p 5432 -k /tmp -c listen_addresses=127.0.0.1" start -w >/dev/null
    echo "  postgres: iniciado"
  else
    echo "  postgres: já rodando"
  fi
  if ! psql -h 127.0.0.1 -U postgres -tAc "select 1 from pg_database where datname='supoclip'" | grep -q 1; then
    psql -h 127.0.0.1 -U postgres -qc "CREATE USER supoclip WITH PASSWORD 'supoclip_password' SUPERUSER;"
    psql -h 127.0.0.1 -U postgres -qc "CREATE DATABASE supoclip OWNER supoclip;"
    PGPASSWORD=supoclip_password psql -h 127.0.0.1 -U supoclip -d supoclip -q -v ON_ERROR_STOP=1 -f "$ROOT/init.sql"
    # init.sql lags behind the Prisma schema; add what the frontend needs.
    PGPASSWORD=supoclip_password psql -h 127.0.0.1 -U supoclip -d supoclip -q -v ON_ERROR_STOP=1 \
      -f "$ROOT/frontend/prisma/migrations/20261106150000_stripe_account_routing/migration.sql"
    echo "  banco supoclip criado"
  fi

  if ! redis-cli -h 127.0.0.1 ping >/dev/null 2>&1; then
    redis-server --port 6379 --bind 127.0.0.1 --dir "$DATA" --save "" --daemonize yes --logfile "$LOGS/redis.log"
    echo "  redis: iniciado"
  else
    echo "  redis: já rodando"
  fi

  launch backend "$ROOT/backend" .venv/bin/uvicorn src.main:app --host 127.0.0.1 --port 8000
  wait_http http://127.0.0.1:8000/health/db 90 || { echo "Backend não respondeu; veja $LOGS/backend.log"; exit 1; }
  launch worker "$ROOT/backend" env SUPOCLIP_SERVICE=worker .venv/bin/python -m src.workers.run_workers
  launch ai-worker "$ROOT/backend" env SUPOCLIP_SERVICE=ai-worker .venv/bin/arq src.workers.ai_worker.AIWorkerSettings
  launch frontend "$ROOT/frontend" pnpm run dev
  wait_http http://127.0.0.1:3107/api/auth/get-session 120 || echo "Frontend ainda subindo; veja $LOGS/frontend.log"
  echo
  echo "SupoClip: http://localhost:3107  (API: http://localhost:8000/docs)"
}

stop() {
  for s in frontend ai-worker worker backend; do stop_one "$s"; done
  redis-cli -h 127.0.0.1 shutdown nosave >/dev/null 2>&1 && echo "  redis: parado" || true
  pg_ctl -D "$PG" stop -m fast >/dev/null 2>&1 && echo "  postgres: parado" || true
}

status() {
  pg_ctl -D "$PG" status >/dev/null 2>&1 && echo "postgres: ok" || echo "postgres: parado"
  redis-cli -h 127.0.0.1 ping >/dev/null 2>&1 && echo "redis: ok" || echo "redis: parado"
  for s in backend worker ai-worker frontend; do
    running "$s" && echo "$s: ok (pid $(cat "$RUN/$s.pid"))" || echo "$s: parado"
  done
}

case "${1:-}" in
  start) start ;;
  stop) stop ;;
  restart) stop; start ;;
  status) status ;;
  logs) tail -f "$LOGS/${2:-worker}.log" ;;
  *) echo "uso: $0 start|stop|restart|status|logs [backend|worker|ai-worker|frontend]"; exit 1 ;;
esac

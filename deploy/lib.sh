# deploy/*.sh 공통. .env 값은 source 하지 않고 한 줄씩 읽는다 (공백 있는 값: ERP_ALLOW_IPS=0.0.0.0/0 ::/0)
env_get() { grep -E "^$1=" .env 2>/dev/null | tail -1 | cut -d= -f2- || true; }
dc() { docker compose -f compose.prod.yaml "$@"; }
STACK=$(env_get STACK); STACK=${STACK:-prod}

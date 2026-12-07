#!/usr/bin/env bash
# Prueba local de FogGuard: broker MQTT + servicio fog + una fuente de lecturas,
# sin TLS y sin AWS (AWS_DESHABILITADO=1).
#
#   scripts/probar_local.sh               simulador + prueba automática de fuego (pasa/falla)
#   scripts/probar_local.sh --hivemq      datos REALES del ESP32 vía broker.hivemq.com, en vivo
#   scripts/probar_local.sh --docker      fuerza Docker (mosquitto + fog_service + fuente)
#   scripts/probar_local.sh --sin-docker  fuerza el modo Python (broker amqtt en un venv)
#   scripts/probar_local.sh --mantener    deja todo corriendo al terminar (Ctrl+C para salir)
#
# Con --hivemq, fog/puente/puente_hivemq.py escucha HIVEMQ_TOPICO (por defecto
# unsa/meral/fog/datos en broker.hivemq.com:1883), reenvía cada mensaje
# {"id","seq","t1","h1","t2","h2","llama"} al fog como lecturas de valle (t1/h1) y
# altura (t2/h2), y responde cada lectura en HIVEMQ_TOPICO_COMANDOS
# (unsa/meral/fog/comandos) con {"rociadores","ventilacion","deshumidificador","seq"}.
# Variables opcionales: HIVEMQ_HOST, HIVEMQ_PORT, HIVEMQ_TOPICO, HIVEMQ_TOPICO_COMANDOS,
# ENVIAR_COMANDOS (1; 0 = solo escuchar), ZONA_LLAMA (valle), PUERTO_HTTP (8080),
# PUERTO_MQTT (18830, solo modo Python).
# shellcheck disable=SC2329  # Las funciones se llaman desde esperar() y desde trap
set -euo pipefail

RAIZ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
FOG="$RAIZ/fog"
LOCAL="$FOG/local"
PUERTO_HTTP="${PUERTO_HTTP:-8080}"
PUERTO_MQTT="${PUERTO_MQTT:-18830}"
URL="http://127.0.0.1:$PUERTO_HTTP"
MODO=""
FUENTE="sim"
MANTENER=0

for arg in "$@"; do
  case "$arg" in
    --docker) MODO="docker" ;;
    --sin-docker) MODO="python" ;;
    --hivemq) FUENTE="hivemq" ;;
    --mantener) MANTENER=1 ;;
    -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
    *) echo "Opción desconocida: $arg" >&2; exit 2 ;;
  esac
done

if [[ -z "$MODO" ]]; then
  if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
    MODO="docker"
  else
    MODO="python"
  fi
fi

info() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
ok()   { printf '\033[1;32m[OK]\033[0m %s\n' "$*"; }
aviso() { printf '\033[1;33m[AVISO]\033[0m %s\n' "$*"; }
fallo() { printf '\033[1;31m[FALLO]\033[0m %s\n' "$*" >&2; }
aleatorio() { od -An -tx1 -N12 /dev/urandom | tr -d ' \n'; }

if [[ "$FUENTE" == "hivemq" ]]; then
  NOMBRE_FUENTE="puente HiveMQ (${HIVEMQ_HOST:-broker.hivemq.com}:${HIVEMQ_PORT:-1883}, ${HIVEMQ_TOPICO:-unsa/meral/fog/datos})"
  SERVICIO_FUENTE="puente"
else
  NOMBRE_FUENTE="simulador"
  SERVICIO_FUENTE="simulador"
fi

# Si ya hay otra prueba corriendo, no se toca nada: sus procesos usan fog/local y los puertos
puerto_ocupado() { (exec 3<>"/dev/tcp/127.0.0.1/$1") >/dev/null 2>&1; }
if puerto_ocupado "$PUERTO_HTTP" || { [[ "$MODO" == "python" ]] && puerto_ocupado "$PUERTO_MQTT"; }; then
  fallo "El puerto $PUERTO_HTTP o $PUERTO_MQTT ya está en uso: ¿hay otra ejecución de"
  fallo "probar_local.sh abierta en otra terminal? Detenla con Ctrl+C y vuelve a intentarlo."
  exit 1
fi

mkdir -p "$LOCAL"
PIDS=()

# Arranque según el modo
if [[ "$MODO" == "docker" ]]; then
  info "Modo Docker: mosquitto + fog_service + $NOMBRE_FUENTE (proyecto fogguard-local)"
  COMPOSE=(docker compose -f "$FOG/docker-compose.local.yml" --profile "$FUENTE")
  PASS_FOG="$(aleatorio)"
  PASS_ESTACION="$(aleatorio)"
  printf 'MQTT_LOCAL_PASS=%s\nMQTT_PASS=%s\n' "$PASS_FOG" "$PASS_ESTACION" > "$LOCAL/local.env"
  rm -f "$LOCAL/passwd"
  docker run --rm -v "$LOCAL:/work" eclipse-mosquitto:2.1.4-alpine sh -c \
    "mosquitto_passwd -b -c /work/passwd fog '$PASS_FOG' && \
     mosquitto_passwd -b /work/passwd estacion '$PASS_ESTACION' && chmod 0644 /work/passwd"

  logs_fog() { "${COMPOSE[@]}" logs --no-color --no-log-prefix fog_service 2>/dev/null; }
  logs_fuente() { "${COMPOSE[@]}" logs --no-color --no-log-prefix "$SERVICIO_FUENTE" 2>/dev/null; }
  seguir_logs() { "${COMPOSE[@]}" logs -f --no-color --tail 0 fog_service "$SERVICIO_FUENTE"; }
  limpiar() {
    if [[ "$MANTENER" == 1 ]]; then return; fi
    info "Deteniendo contenedores..."
    "${COMPOSE[@]}" down -v --remove-orphans >/dev/null 2>&1 || true
  }
  trap limpiar EXIT
  PUERTO_HTTP="$PUERTO_HTTP" "${COMPOSE[@]}" up -d --build
else
  info "Modo Python (sin Docker): broker amqtt + fog.py + $NOMBRE_FUENTE"
  PY=""
  for candidato in python3 python py; do
    if command -v "$candidato" >/dev/null 2>&1 && \
       "$candidato" -c 'import sys; sys.exit(sys.version_info < (3, 10))' >/dev/null 2>&1; then
      PY="$candidato"; break
    fi
  done
  if [[ -z "$PY" ]]; then fallo "Se necesita Python 3.10 o superior"; exit 1; fi

  VENV="$LOCAL/venv"
  if [[ ! -d "$VENV" ]]; then
    info "Creando entorno virtual en fog/local/venv (solo la primera vez)..."
    "$PY" -m venv "$VENV"
  fi
  if [[ -x "$VENV/Scripts/python.exe" ]]; then BIN="$VENV/Scripts"; VPY="$BIN/python.exe"
  else BIN="$VENV/bin"; VPY="$BIN/python"; fi
  "$VPY" -m pip install -q --disable-pip-version-check "paho-mqtt>=2.1,<3" "amqtt~=0.12"

  cat > "$LOCAL/amqtt.yaml" <<EOF
listeners:
  default:
    type: tcp
    bind: 127.0.0.1:$PUERTO_MQTT
plugins:
  amqtt.plugins.authentication.AnonymousAuthPlugin:
    allow_anonymous: true
EOF
  rm -rf "$LOCAL/data"
  mkdir -p "$LOCAL/data"
  cd "$LOCAL"
  export PYTHONUTF8=1  # Logs en UTF-8 también en Windows
  rm -f fog.log simulador.log puente.log broker.log

  ARCHIVO_FUENTE="$SERVICIO_FUENTE.log"
  logs_fog() { cat "$LOCAL/fog.log" 2>/dev/null; }
  logs_fuente() { cat "$LOCAL/$ARCHIVO_FUENTE" 2>/dev/null; }
  seguir_logs() {  # Muestra cada segundo las líneas nuevas de ambos registros, por hora
    local vistos_fog vistos_fuente total_fog total_fuente
    vistos_fog=$(wc -l < "$LOCAL/fog.log"); vistos_fuente=$(wc -l < "$LOCAL/$ARCHIVO_FUENTE")
    while true; do
      sleep 1
      total_fog=$(wc -l < "$LOCAL/fog.log"); total_fuente=$(wc -l < "$LOCAL/$ARCHIVO_FUENTE")
      {
        tail -n "+$((vistos_fog + 1))" "$LOCAL/fog.log" | head -n "$((total_fog - vistos_fog))"
        tail -n "+$((vistos_fuente + 1))" "$LOCAL/$ARCHIVO_FUENTE" \
          | head -n "$((total_fuente - vistos_fuente))"
      } | sort -s -k1,2
      vistos_fog=$total_fog; vistos_fuente=$total_fuente
    done
  }
  limpiar() {
    if [[ "$MANTENER" == 1 && "${1:-}" != "forzar" ]]; then
      info "Procesos en marcha (PIDs ${PIDS[*]}). Pulsa Ctrl+C para detenerlos."
      trap 'limpiar forzar' INT TERM
      wait || true
      return
    fi
    info "Deteniendo procesos..."
    for pid in "${PIDS[@]}"; do kill "$pid" >/dev/null 2>&1 || true; done
  }
  trap limpiar EXIT

  "$BIN/amqtt" -c amqtt.yaml > broker.log 2>&1 &
  PIDS+=("$!")
  sleep 2
  NODE_ID=fog-local AWS_DESHABILITADO=1 MQTT_LOCAL_HOST=127.0.0.1 MQTT_LOCAL_PORT="$PUERTO_MQTT" \
    MQTT_LOCAL_PASS=local DATA_DIR=data HTTP_PORT="$PUERTO_HTTP" \
    "$VPY" -u "$FOG/fog_service/fog.py" > fog.log 2>&1 &
  PIDS+=("$!")
  if [[ "$FUENTE" == "hivemq" ]]; then
    MQTT_HOST=127.0.0.1 MQTT_PORT="$PUERTO_MQTT" MQTT_USER=estacion MQTT_PASS=local \
      "$VPY" -u "$FOG/puente/puente_hivemq.py" > puente.log 2>&1 &
  else
    FOG_A_HOST=127.0.0.1 FOG_B_HOST=127.0.0.1 MQTT_PORT="$PUERTO_MQTT" MQTT_TLS=0 \
      MQTT_USER=estacion MQTT_PASS=local \
      "$VPY" -u "$FOG/simulador/simulador.py" > simulador.log 2>&1 &
  fi
  PIDS+=("$!")
fi

# Verificación
esperar() {  # Uso: esperar <segundos> <descripción> <comando...>
  local limite=$1 desc=$2; shift 2
  local fin=$((SECONDS + limite))
  while (( SECONDS < fin )); do
    if "$@" >/dev/null 2>&1; then ok "$desc"; return 0; fi
    sleep 1
  done
  fallo "$desc (no ocurrió en ${limite} s)"
  return 1
}
salud() { curl -fsS "$URL/health"; }
fog_conectado() { salud | grep -q '"ok": true'; }
dos_zonas() { local s; s="$(salud)"; grep -q '"valle"' <<<"$s" && grep -q '"altura"' <<<"$s"; }
alerta_fuego() { logs_fog | grep -q 'ALERTA LOCAL\] CRITICA fuego en valle'; }
panel_fuego() { logs_fuente | grep -q 'PANEL\] .* critica/fuego'; }
puente_conectado() { logs_fuente | grep -q 'PUENTE\] conectado a .*escuchando'; }

RESULTADO=0
esperar 120 "El fog responde en $URL/health y está conectado al broker" fog_conectado || RESULTADO=1

# Modo HiveMQ: datos reales en vivo
if [[ "$FUENTE" == "hivemq" ]]; then
  if [[ $RESULTADO == 0 ]]; then
    esperar 30 "El puente está conectado a ${HIVEMQ_HOST:-broker.hivemq.com}" puente_conectado \
      || RESULTADO=1
  fi
  if [[ $RESULTADO != 0 ]]; then
    info "Registros del fog:";    logs_fog | tail -n 15 || true
    info "Registros del puente:"; logs_fuente | tail -n 15 || true
    exit 1
  fi
  info "Esperando datos del ESP32 (publica cada 2 s)..."
  if esperar 20 "Llegan datos reales del ESP32 a valle y altura" dos_zonas; then
    :
  else
    aviso "Aún no llegan datos: ¿el ESP32 está encendido y publicando en" \
          "${HIVEMQ_TOPICO:-unsa/meral/fog/datos}? Sigo escuchando..."
  fi
  echo
  info "Mostrando en vivo el puente y el fog (Ctrl+C para salir)."
  info "Estado del fog en otra terminal: curl $URL/health"
  echo
  # Muestra el último [COMANDO] vigente: el puente solo lo registra cuando cambia una medida
  if [[ "${ENVIAR_COMANDOS:-1}" != 0 ]]; then
    info "[COMANDO] aparece cuando cambia una medida; el puente responde cada lectura igual."
  fi
  {
    logs_fuente | grep -F '[COMANDO]' | tail -n 1
    logs_fuente | grep -E 'PUENTE\] .* #' | tail -n 3
  } | sort -s -k1,2 || true
  trap 'exit 130' INT TERM
  seguir_logs || true
  exit 0
fi

# Modo simulador: prueba automática de fuego
if [[ $RESULTADO == 0 ]]; then
  esperar 40 "El fog recibe lecturas de valle y altura" dos_zonas || RESULTADO=1
fi
if [[ $RESULTADO == 0 ]]; then
  info "Publicando el escenario de fuego en valle (20 s)..."
  curl -fsS -X POST "$URL/escenario" -H 'Content-Type: application/json' \
    -d '{"zona":"valle","tipo":"fuego","duracion_s":20}'; echo
  esperar 20 "El fog dispara [ALERTA LOCAL] CRITICA fuego en valle" alerta_fuego || RESULTADO=1
  esperar 10 "La estación sim-valle-1 recibe la alerta en su panel" panel_fuego || RESULTADO=1
fi

echo
info "Líneas relevantes del servicio fog:"
logs_fog | grep -E 'ALERTA LOCAL|MUESTREO|BUFFER\] evento|LOCAL\] conectado|NUBE\]' | tail -n 12 || true
info "Líneas relevantes del simulador:"
logs_fuente | grep -E 'conectada|PANEL|CMD|escenario' | tail -n 8 || true
info "Estado (/health):"
salud || true
echo

if [[ $RESULTADO == 0 ]]; then
  ok "Prueba local completada: las alertas locales funcionan sin AWS."
else
  fallo "La prueba local falló. Revisa los registros de arriba."
fi
exit $RESULTADO

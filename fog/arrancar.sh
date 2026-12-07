#!/bin/bash
# Corre en cada arranque de la EC2: sincroniza código y certificados y levanta los contenedores
set -euo pipefail

BASE="${FOGGUARD_DIR:-/opt/fogguard}"   # Solo se cambia en pruebas
# shellcheck source=/dev/null
. "$BASE/nodo.env"
export AWS_REGION AWS_DEFAULT_REGION="$AWS_REGION" AWS_PAGER=""
APP="$BASE/fog"
log() { echo "[ARRANQUE] $*"; }

# Docker reinicia solo los contenedores del simulador: se apagan antes de que envíen datos
if [[ "$ROL" != "fog" ]]; then
  docker ps -aq --filter label=com.docker.compose.project=fogguard-sim \
    | xargs -r docker rm -f >/dev/null || true
fi

# Swap de 2 GB persistente: las t3.micro tienen 913 MB y la imagen con scikit-learn no se construye sin él
asegurar_swap() {
  local archivo=/swapfile libre nombre tipo
  if [[ "$EUID" -ne 0 ]] || ! command -v swapon >/dev/null; then
    return 0
  fi
  if [[ -z "$(swapon --show=NAME --noheadings)" ]]; then
    if [[ ! -f "$archivo" ]]; then
      libre="$(df -Pm / | awk 'NR == 2 {print $4}')"
      if (( libre < 3072 )); then
        log "AVISO: solo hay $libre MB libres en el disco; no se crea el swap"
        return 0
      fi
      log "creando swap de 2 GB en $archivo"
      if ! dd if=/dev/zero of="$archivo" bs=1M count=2048 status=none; then
        rm -f "$archivo"
        return 1
      fi
      chmod 0600 "$archivo"
      mkswap "$archivo" >/dev/null
    fi
    if ! swapon "$archivo" 2>/dev/null; then
      mkswap "$archivo" >/dev/null
      swapon "$archivo"
    fi
  fi
  # Todo swap en archivo que esté activo queda en /etc/fstab (también uno creado a mano)
  while read -r nombre tipo; do
    if [[ "$tipo" == file ]] && ! awk -v a="$nombre" '$1 == a && $3 == "swap" {e = 1} END {exit !e}' /etc/fstab; then
      echo "$nombre none swap defaults 0 0" >> /etc/fstab
      log "swap $nombre agregado a /etc/fstab"
    fi
  done < <(swapon --show=NAME,TYPE --noheadings)
  log "swap activo: $(swapon --show=NAME,SIZE --noheadings | tr '\n' ' ')"
}
asegurar_swap || log "AVISO: no se pudo preparar el swap; la construcción de la imagen puede fallar por memoria"

# Espera a que deploy.sh marque el despliegue como completo
until aws s3api head-object --bucket "$CONFIG_BUCKET" --key listo >/dev/null 2>&1; do
  log "esperando s3://$CONFIG_BUCKET/listo (lo crea deploy.sh)..."
  sleep 15
done

# Código y certificados de este nodo
mkdir -p "$APP"
aws s3 sync "s3://$CONFIG_BUCKET/fog/" "$APP/" --delete --only-show-errors \
  --exclude "fog.env" --exclude "certs/*" --exclude "mosquitto/passwd"
rm -rf "$APP/certs"
mkdir -p "$APP/certs"
aws s3 sync "s3://$CONFIG_BUCKET/certs/$NODE_ID/" "$APP/certs/" --only-show-errors
if [[ ! -s "$APP/certs/contrasenas.env" ]]; then
  log "ERROR: falta s3://$CONFIG_BUCKET/certs/$NODE_ID/contrasenas.env (¿terminó deploy.sh?)"
  exit 1
fi
# shellcheck source=/dev/null
. "$APP/certs/contrasenas.env"
cd "$APP"

if [[ "$ROL" == "fog" ]]; then
  # Endpoint ATS de AWS IoT Core
  ENDPOINT="$(aws iot describe-endpoint --endpoint-type iot:Data-ATS \
    --query endpointAddress --output text)"
  log "endpoint IoT: $ENDPOINT"

  # Variables del servicio fog
  umask 077
  cat > fog.env <<EOF
NODE_ID=$NODE_ID
PEER_IP=$PEER_IP
IOT_ENDPOINT=$ENDPOINT
AWS_REGION=$AWS_REGION
MODELS_BUCKET=$MODELS_BUCKET
MQTT_LOCAL_PASS=$MQTT_FOG_PASS
EOF
  umask 022

  # passwd de Mosquitto nuevo en cada arranque; contraseñas hexadecimales para no escaparlas
  # shellcheck source=/dev/null
  . "$APP/generar_passwd.sh"
  generar_passwd "$APP/mosquitto" "$MQTT_FOG_PASS" "$MQTT_ESTACION_PASS"
  chown -R 1883:1883 certs/mqtt
  chmod 0644 certs/mqtt/*.crt
  chmod 0600 certs/mqtt/server.key certs/aws/private.key
  COMPOSE=docker-compose.yml
else
  # Rol pasarela: puente HiveMQ hacia fog-a/fog-b; el simulador solo si SIMULADOR=1
  SIMULADOR=0
  if [[ -s "$APP/certs/pasarela.env" ]]; then
    # shellcheck source=/dev/null
    . "$APP/certs/pasarela.env"
  fi
  umask 077
  {
    echo "FOG_A_HOST=$FOG_A_HOST"
    echo "FOG_B_HOST=$FOG_B_HOST"
    echo "MQTT_PASS=$MQTT_ESTACION_PASS"
    for variable in HIVEMQ_HOST HIVEMQ_PORT HIVEMQ_TOPICO HIVEMQ_TOPICO_COMANDOS ENVIAR_COMANDOS ZONA_LLAMA; do
      if [[ -n "${!variable:-}" ]]; then echo "$variable=${!variable}"; fi
    done
  } > fog.env
  umask 022
  chmod 0644 certs/mqtt/ca.crt
  COMPOSE=docker-compose.pasarela.yml
  if [[ "$SIMULADOR" == 1 ]]; then
    log "SIMULADOR=1: también se levantan las estaciones simuladas"
    docker compose -f docker-compose.sim.yml up -d --build --remove-orphans
  else
    log "simulador apagado (solo datos reales del ESP32)"
  fi
fi

# Contenedores del rol: si la imagen nueva no se construye, lo dice en vez de dejar el código viejo
log "docker compose -f $COMPOSE build (rol $ROL, nodo $NODE_ID)"
for intento in 1 2 3; do
  if docker compose -f "$COMPOSE" build; then
    break
  fi
  if [[ "$intento" == 3 ]]; then
    log "ERROR: no se pudo construir la imagen tras 3 intentos; siguen los contenedores anteriores con el código viejo"
    exit 1
  fi
  log "falló la construcción (intento $intento); reintentando en 20 s..."
  sleep 20
done
docker compose -f "$COMPOSE" up -d --force-recreate --remove-orphans
log "en marcha: $(docker compose -f "$COMPOSE" ps --format '{{.Service}}={{.State}}' | tr '\n' ' ')"

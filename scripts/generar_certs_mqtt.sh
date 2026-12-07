#!/usr/bin/env bash
# CA propia, certificados TLS de Mosquitto y contraseñas MQTT; uso: IP_FOG_A IP_FOG_B [directorio]
set -euo pipefail
export MSYS_NO_PATHCONV=1   # Git Bash en Windows: evita que "/CN=..." se convierta en una ruta

IP_A="${1:-}"
IP_B="${2:-}"
DIR="${3:-secretos}"
if [[ -z "$IP_A" || -z "$IP_B" ]]; then
  echo "uso: $0 IP_FOG_A IP_FOG_B [directorio]" >&2
  exit 2
fi
for ip in "$IP_A" "$IP_B"; do
  if [[ ! "$ip" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]]; then
    echo "[CERTS] IP inválida: $ip" >&2
    exit 2
  fi
done

umask 077
mkdir -p "$DIR"

# La CA se crea una sola vez: si cambian las IP, el ESP32 conserva el mismo CA
if [[ -s "$DIR/ca.key" && -s "$DIR/ca.crt" ]]; then
  echo "[CERTS] CA existente: $DIR/ca.crt"
else
  echo "[CERTS] creando la CA propia..."
  openssl req -x509 -new -newkey rsa:2048 -nodes -sha256 -days 3650 \
    -keyout "$DIR/ca.key" -out "$DIR/ca.crt" -subj "/CN=FogGuard CA MQTT" \
    -addext "basicConstraints=critical,CA:TRUE" \
    -addext "keyUsage=critical,keyCertSign,cRLSign" \
    -addext "subjectKeyIdentifier=hash" 2>/dev/null
fi

emitir() {  # Uso: emitir <nodo> <ip>
  local nodo=$1 ip=$2 d="$DIR/$1"
  mkdir -p "$d"
  if [[ -s "$d/server.crt" && -s "$d/server.key" && "$(cat "$d/ip" 2>/dev/null)" == "$ip" ]] \
     && openssl verify -CAfile "$DIR/ca.crt" "$d/server.crt" >/dev/null 2>&1; then
    echo "[CERTS] $nodo: certificado vigente para $ip"
    return
  fi
  echo "[CERTS] $nodo: emitiendo certificado para $ip..."
  # SAN con IP y DNS: el mbedTLS 2.x del ESP32 solo compara las entradas DNS
  cat > "$d/ext.cnf" <<EOF
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=IP:$ip,DNS:$ip
subjectKeyIdentifier=hash
authorityKeyIdentifier=keyid
EOF
  openssl req -new -newkey rsa:2048 -nodes -sha256 \
    -keyout "$d/server.key" -out "$d/server.csr" -subj "/CN=$ip" 2>/dev/null
  openssl x509 -req -sha256 -days 825 -in "$d/server.csr" \
    -CA "$DIR/ca.crt" -CAkey "$DIR/ca.key" -set_serial "0x$(openssl rand -hex 16)" \
    -extfile "$d/ext.cnf" -out "$d/server.crt" 2>/dev/null
  rm -f "$d/server.csr" "$d/ext.cnf"
  printf '%s\n' "$ip" > "$d/ip"
}

emitir fog-a "$IP_A"
emitir fog-b "$IP_B"

if [[ -s "$DIR/contrasenas.env" ]]; then
  echo "[CERTS] contraseñas MQTT existentes: $DIR/contrasenas.env"
else
  printf 'MQTT_FOG_PASS=%s\nMQTT_ESTACION_PASS=%s\n' \
    "$(openssl rand -hex 16)" "$(openssl rand -hex 16)" > "$DIR/contrasenas.env"
  echo "[CERTS] contraseñas MQTT generadas en $DIR/contrasenas.env"
fi

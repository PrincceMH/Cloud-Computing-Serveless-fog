# shellcheck shell=bash
# Usuarios fog y estacion de Mosquitto; arrancar.sh lo carga con "." en cada arranque

# Versión exacta del broker; debe coincidir con docker-compose.yml y docker-compose.local.yml
MOSQUITTO_IMAGEN="eclipse-mosquitto:2.1.4-alpine"

# mosquitto_passwd -c no sobrescribe un archivo existente: se crea en una carpeta vacía y se mueve
generar_passwd() {
  local destino="$1" pass_fog="$2" pass_estacion="$3" tmp
  tmp="$(mktemp -d "$destino/.passwd.XXXXXX")"
  if ! docker run --rm -v "$tmp:/trabajo" "$MOSQUITTO_IMAGEN" sh -c \
      "mosquitto_passwd -b -c /trabajo/passwd fog '$pass_fog' && \
       mosquitto_passwd -b /trabajo/passwd estacion '$pass_estacion'"; then
    rm -rf "$tmp"
    return 1
  fi
  chown 1883:1883 "$tmp/passwd"
  chmod 0600 "$tmp/passwd"
  mv -f "$tmp/passwd" "$destino/passwd"
  rmdir "$tmp"
}

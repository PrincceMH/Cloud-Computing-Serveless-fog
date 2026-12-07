#!/usr/bin/env bash
# Certificados X.509 de AWS IoT para fog-a y fog-b; uso: scripts/crear_things_iot.sh [directorio]
set -euo pipefail

DIR="${1:-secretos}/iot"
POLITICA="${POLITICA_IOT:-fogguard-fog-policy}"
THINGS="${THINGS_IOT:-fog-a fog-b}"
export AWS_PAGER=""

umask 077
mkdir -p "$DIR"

for thing in $THINGS; do
  d="$DIR/$thing"
  mkdir -p "$d"
  arn=""
  # Reutiliza el certificado guardado si sigue ACTIVE; los attach son idempotentes
  if [[ -s "$d/cert.pem" && -s "$d/private.key" && -s "$d/cert.arn" ]]; then
    arn="$(cat "$d/cert.arn")"
    estado="$(aws iot describe-certificate --certificate-id "${arn##*/}" \
      --query certificateDescription.status --output text 2>/dev/null || echo NO_EXISTE)"
    if [[ "$estado" == "ACTIVE" ]]; then
      echo "[IOT] $thing: certificado existente ${arn##*/}"
    else
      echo "[IOT] $thing: el certificado guardado está $estado; se crea uno nuevo"
      arn=""
    fi
  fi
  if [[ -z "$arn" ]]; then
    arn="$(aws iot create-keys-and-certificate --set-as-active \
      --certificate-pem-outfile "$d/cert.pem" \
      --public-key-outfile "$d/public.key" \
      --private-key-outfile "$d/private.key" \
      --query certificateArn --output text)"
    printf '%s\n' "$arn" > "$d/cert.arn"
    echo "[IOT] $thing: certificado creado ${arn##*/}"
  fi
  aws iot attach-policy --policy-name "$POLITICA" --target "$arn"
  aws iot attach-thing-principal --thing-name "$thing" --principal "$arn"
done

if [[ ! -s "$DIR/AmazonRootCA1.pem" ]]; then
  curl -fsS --retry 3 -o "$DIR/AmazonRootCA1.pem" https://www.amazontrust.com/repository/AmazonRootCA1.pem
  echo "[IOT] descargado AmazonRootCA1.pem"
fi

#!/usr/bin/env bash
# Borra todo lo que crea deploy.sh, incluidos los certificados IoT y secretos/; uso: limpiar.sh [-y]
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
STACK="${STACK:-fogguard}"
export AWS_REGION="${AWS_REGION:-us-east-1}"
export AWS_DEFAULT_REGION="$AWS_REGION" AWS_PAGER=""
POLITICA="fogguard-fog-policy"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

CUENTA="$(aws sts get-caller-identity --query Account --output text)"
if [[ "${1:-}" != "-y" ]]; then
  echo "Se borrará el stack '$STACK', sus buckets y datos, y los certificados IoT (cuenta $CUENTA)."
  read -r -p "Escribe BORRAR para confirmar: " respuesta
  [[ "$respuesta" == "BORRAR" ]] || { echo "Cancelado."; exit 1; }
fi

vaciar_bucket() {  # Borra objetos, versiones y marcadores de borrado
  local bucket=$1
  aws s3api head-bucket --bucket "$bucket" >/dev/null 2>&1 || return 0
  echo "[LIMPIAR] vaciando s3://$bucket"
  aws s3 rm "s3://$bucket" --recursive --only-show-errors || true
  while true; do
    # shellcheck disable=SC2016  # `true` es un literal de JMESPath, no una expansión de bash
    aws s3api list-object-versions --bucket "$bucket" --max-items 1000 --output json \
      --query '{Objects: [Versions, DeleteMarkers][].{Key: Key, VersionId: VersionId}, Quiet: `true`}' \
      > "$TMP/borrar.json"
    grep -q '"Key"' "$TMP/borrar.json" || break
    aws s3api delete-objects --bucket "$bucket" --delete "file://$TMP/borrar.json" >/dev/null
  done
}

# Primero los certificados de IoT: los fog dejan de enviar datos y el stack puede borrar los things
borrar_certificado() {
  local arn=$1 id=${1##*/}
  aws iot detach-policy --policy-name "$POLITICA" --target "$arn" 2>/dev/null || true
  aws iot update-certificate --certificate-id "$id" --new-status INACTIVE 2>/dev/null || true
  for _ in 1 2 3 4 5 6 7 8 9 10; do  # detach-thing-principal es asíncrono
    if aws iot delete-certificate --certificate-id "$id" --force-delete 2>/dev/null; then
      echo "[LIMPIAR] certificado $id borrado"
      return
    fi
    sleep 3
  done
  echo "[LIMPIAR] no se pudo borrar el certificado $id (bórralo en la consola de IoT)" >&2
}
for thing in fog-a fog-b; do
  for arn in $(aws iot list-thing-principals --thing-name "$thing" --query principals \
                 --output text 2>/dev/null || true); do
    [[ "$arn" == arn:* ]] || continue
    aws iot detach-thing-principal --thing-name "$thing" --principal "$arn"
    borrar_certificado "$arn"
  done
done
for arn in $(aws iot list-targets-for-policy --policy-name "$POLITICA" --query targets \
               --output text 2>/dev/null || true); do
  [[ "$arn" == arn:* ]] && borrar_certificado "$arn"
done

# Buckets del stack
vaciar_buckets_stack() {
  for prefijo in datos modelos config web; do
    vaciar_bucket "fogguard-$prefijo-$CUENTA"
  done
}
vaciar_buckets_stack

# Si el borrado falla porque llegó un objeto nuevo, se vacían los buckets y se reintenta
if aws cloudformation describe-stacks --stack-name "$STACK" >/dev/null 2>&1; then
  echo "[LIMPIAR] borrando el stack $STACK (unos minutos; ~15 si se activó CloudFront)..."
  aws cloudformation delete-stack --stack-name "$STACK"
  if ! aws cloudformation wait stack-delete-complete --stack-name "$STACK"; then
    echo "[LIMPIAR] el borrado falló; se vacían los buckets otra vez y se reintenta"
    vaciar_buckets_stack
    aws cloudformation delete-stack --stack-name "$STACK"
    aws cloudformation wait stack-delete-complete --stack-name "$STACK"
  fi
  echo "[LIMPIAR] stack borrado"
fi

# Bucket de artefactos, registros de las Lambdas y API key de Gemini
ARTEFACTOS="fogguard-artefactos-$CUENTA"
vaciar_bucket "$ARTEFACTOS"
aws s3api delete-bucket --bucket "$ARTEFACTOS" 2>/dev/null && echo "[LIMPIAR] s3://$ARTEFACTOS borrado" || true
for grupo in $(aws logs describe-log-groups --log-group-name-prefix /aws/lambda/fogguard- \
                 --query 'logGroups[].logGroupName' --output text 2>/dev/null || true); do
  [[ "$grupo" == /aws/* ]] && aws logs delete-log-group --log-group-name "$grupo" && \
    echo "[LIMPIAR] registros $grupo borrados"
done
if aws ssm delete-parameter --name /fogguard/gemini_api_key 2>/dev/null; then
  echo "[LIMPIAR] parámetro /fogguard/gemini_api_key borrado"
fi

# Archivos locales
rm -rf secretos packaged.yaml cloud/dashboard/config.js firmware/fogguard_esp32/config.h fogguard_fog_local.zip
echo "[LIMPIAR] listo: se borraron secretos/ y los archivos generados."

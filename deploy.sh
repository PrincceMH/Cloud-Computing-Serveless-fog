#!/usr/bin/env bash
# Despliegue idempotente de FogGuard; uso: ./deploy.sh correo (variables opcionales en el README)
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"
CORREO="${1:-}"
if [[ ! "$CORREO" =~ ^[^@[:space:]]+@[^@[:space:]]+\.[^@[:space:]]+$ ]]; then
  echo "uso: ./deploy.sh tu-correo@ejemplo.com" >&2
  exit 2
fi
STACK="${STACK:-fogguard}"
export AWS_REGION="${AWS_REGION:-us-east-1}"
export AWS_DEFAULT_REGION="$AWS_REGION" AWS_PAGER=""
SSH_CIDR="${SSH_CIDR:-0.0.0.0/0}"
CREAR_BUDGET="${CREAR_BUDGET:-false}"
USAR_CLOUDFRONT="${USAR_CLOUDFRONT:-false}"
XRAY="${XRAY:-auto}"
LATENCIA_SNS="${LATENCIA_SNS:-true}"
CAPA_SKLEARN="${CAPA_SKLEARN:-true}"
MONITOR_CW="${MONITOR_CW:-true}"
CREAR_EC2="${CREAR_EC2:-true}"          # false = elimina las EC2 del plan B y sus Elastic IP
PLAN_B="${PLAN_B:-0}"                   # 1 = enciende las EC2 (fog en la nube); 0 = las deja detenidas
FRECUENCIA_REENTRENO="${FRECUENCIA_REENTRENO:-rate(1 hour)}"
MIN_VENTANAS="${MIN_VENTANAS:-360}"     # 360 ventanas de 5 s = 30 min de tráfico real
ZIP_FOG_LOCAL=fogguard_fog_local.zip
GEMINI_MODELO="${GEMINI_MODELO:-gemini-3.8-flash}"
PARAM_GEMINI=/fogguard/gemini_api_key
SIN_CLAVE_GEMINI=ninguna   # Valor que la Lambda entiende como sin key: usa la plantilla
SECRETOS=secretos
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

paso() { printf '\n\033[1;34m[%s/12]\033[0m %s\n' "$1" "$2"; }
info() { printf '      %s\n' "$*"; }
aviso() { printf '\033[1;33m[AVISO]\033[0m %s\n' "$*"; }
fallo() { printf '\033[1;31m[ERROR]\033[0m %s\n' "$*" >&2; exit 1; }

[[ "$CREAR_EC2" == true || "$CREAR_EC2" == false ]] || fallo "CREAR_EC2 debe ser true o false"
[[ "$CREAR_EC2" == true || "$PLAN_B" != 1 ]] || fallo "PLAN_B=1 necesita las EC2 (no uses CREAR_EC2=false)"
for herramienta in aws python3 openssl curl; do
  command -v "$herramienta" >/dev/null 2>&1 || fallo "falta '$herramienta' (usa AWS CloudShell)"
done
CUENTA="$(aws sts get-caller-identity --query Account --output text 2>/dev/null)" \
  || fallo "no hay credenciales de AWS: inicia el Learner Lab y abre CloudShell (o copia 'AWS Details')."
info "cuenta $CUENTA, región $AWS_REGION, stack $STACK"

# Normaliza CRLF por si el zip se armó en Windows sin scripts/empaquetar.py
if grep -rlI $'\r' fog cloud scripts >/dev/null 2>&1; then
  aviso "se encontraron finales de línea CRLF; se convierten a LF"
  grep -rlI $'\r' fog cloud scripts | while IFS= read -r archivo; do sed -i 's/\r$//' "$archivo"; done
fi

estado_stack() {
  aws cloudformation describe-stacks --stack-name "$STACK" \
    --query 'Stacks[0].StackStatus' --output text 2>/dev/null || echo NO_EXISTE
}

paso 1 "API key de Google Gemini para el reporte diario (SSM $PARAM_GEMINI)"
# La key va solo a SSM y pasa por un archivo temporal, nunca por la línea de comandos
GEMINI_ESTADO="Gemini ($GEMINI_MODELO)"
guardar_clave_gemini() {
  local clave="" archivo="$TMP/gemini.txt"
  if [[ -t 0 ]]; then
    info "Pega tu API key de Gemini (Google AI Studio → Get API key) y pulsa Enter."
    info "No se mostrará en pantalla. Déjala vacía para que el reporte use solo la plantilla."
    IFS= read -r -s -p "      API key de Gemini: " clave || true
    echo
  else
    aviso "no hay una terminal interactiva: no se pide la API key (el reporte usará la plantilla)"
  fi
  clave="${clave//[[:space:]]/}"
  [[ -n "$clave" ]] || clave="$SIN_CLAVE_GEMINI"
  (umask 077 && printf '%s' "$clave" > "$archivo")
  if aws ssm put-parameter --name "$PARAM_GEMINI" --type SecureString --overwrite \
       --description "API key de Gemini para fogguard-reporte-diario ($SIN_CLAVE_GEMINI = solo plantilla)" \
       --value "file://$archivo" >/dev/null; then
    if [[ "$clave" == "$SIN_CLAVE_GEMINI" ]]; then
      GEMINI_ESTADO="plantilla (sin API key)"
      info "guardado sin key: el reporte diario usará la plantilla"
    else
      info "API key guardada como SecureString en $PARAM_GEMINI"
    fi
  else
    GEMINI_ESTADO="plantilla (no se pudo guardar la key)"
    aviso "no se pudo guardar $PARAM_GEMINI: el reporte diario usará la plantilla"
  fi
  rm -f "$archivo"
  clave=""
}
if [[ "${CAMBIAR_GEMINI:-0}" == 1 ]]; then
  guardar_clave_gemini
elif clave_actual="$(aws ssm get-parameter --name "$PARAM_GEMINI" --with-decryption \
                       --query Parameter.Value --output text 2>"$TMP/ssm.err")"; then
  if [[ "$clave_actual" == "$SIN_CLAVE_GEMINI" ]]; then
    GEMINI_ESTADO="plantilla (sin API key)"
    info "el parámetro existe sin key: el reporte usa la plantilla"
    info "(para poner una key: CAMBIAR_GEMINI=1 ./deploy.sh $CORREO)"
  else
    info "el parámetro ya existe (la key no se muestra; para cambiarla: CAMBIAR_GEMINI=1 ./deploy.sh $CORREO)"
  fi
  clave_actual=""
elif grep -q ParameterNotFound "$TMP/ssm.err"; then
  guardar_clave_gemini
else
  GEMINI_ESTADO="plantilla si la Lambda no puede leer la key"
  aviso "no se pudo leer $PARAM_GEMINI: $(head -c 300 "$TMP/ssm.err")"
fi

paso 2 "Bucket de artefactos"
ARTEFACTOS="fogguard-artefactos-$CUENTA"
if aws s3api head-bucket --bucket "$ARTEFACTOS" 2>/dev/null; then
  info "s3://$ARTEFACTOS ya existe"
else
  if [[ "$AWS_REGION" == "us-east-1" ]]; then
    aws s3api create-bucket --bucket "$ARTEFACTOS" >/dev/null
  else
    aws s3api create-bucket --bucket "$ARTEFACTOS" \
      --create-bucket-configuration "LocationConstraint=$AWS_REGION" >/dev/null
  fi
  aws s3api put-public-access-block --bucket "$ARTEFACTOS" --public-access-block-configuration \
    BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
  info "creado s3://$ARTEFACTOS"
fi

paso 3 "CloudFormation: package + deploy (la primera vez tarda ~5-10 min)"
MODO="${MODO_REGLAS_IOT:-auto}"
if [[ "$MODO" != "directo" && "$MODO" != "lambda" ]]; then
  if confianza="$(aws iam get-role --role-name LabRole \
        --query 'Role.AssumeRolePolicyDocument' --output json 2>/dev/null)"; then
    if grep -q 'iot.amazonaws.com' <<<"$confianza"; then MODO=directo; else MODO=lambda; fi
    info "LabRole $( [[ $MODO == directo ]] && echo confía || echo 'no confía') en iot.amazonaws.com → reglas IoT en modo $MODO"
  else
    MODO=directo
    aviso "no se pudo leer LabRole; reglas IoT en modo directo (si no llegan datos a S3, usa MODO_REGLAS_IOT=lambda)"
  fi
fi

# Con Block Public Access en la cuenta, PoliticaBucketWeb fallaría: se avisa antes de crear nada
if bpa="$(aws s3control get-public-access-block --account-id "$CUENTA" \
            --query 'PublicAccessBlockConfiguration.[BlockPublicPolicy,RestrictPublicBuckets]' \
            --output text 2>"$TMP/bpa.err")"; then
  if grep -qi true <<<"$bpa"; then
    fallo "la cuenta bloquea las políticas públicas de S3 (Block Public Access de la cuenta) y el
        dashboard necesita que el bucket web sea público. Para permitirlo (las ACL siguen
        bloqueadas y los demás buckets de FogGuard siguen privados por su propio bloqueo):
        aws s3control put-public-access-block --account-id $CUENTA --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=false,RestrictPublicBuckets=false
        y vuelve a ejecutar deploy.sh."
  fi
  info "Block Public Access de la cuenta: permite el bucket público del dashboard"
elif grep -q NoSuchPublicAccessBlockConfiguration "$TMP/bpa.err"; then
  info "la cuenta no tiene Block Public Access propio: el bucket web puede ser público"
else
  aviso "no se pudo leer el Block Public Access de la cuenta (si el stack falla en PoliticaBucketWeb, revísalo)"
fi

# Imprime true si alguna política de LabRole permite xray:PutTraceSegments sin un Deny explícito
labrole_permite_xray() {
  local dir="$TMP/politicas-labrole" arn version nombre
  mkdir -p "$dir"
  for arn in $(aws iam list-attached-role-policies --role-name LabRole \
                 --query 'AttachedPolicies[].PolicyArn' --output text 2>/dev/null || true); do
    [[ "$arn" == arn:* ]] || continue
    version="$(aws iam get-policy --policy-arn "$arn" --query Policy.DefaultVersionId \
                 --output text 2>/dev/null)" || continue
    aws iam get-policy-version --policy-arn "$arn" --version-id "$version" \
      --query PolicyVersion.Document --output json > "$dir/adm-${arn##*/}.json" 2>/dev/null || true
  done
  for nombre in $(aws iam list-role-policies --role-name LabRole --query PolicyNames \
                    --output text 2>/dev/null || true); do
    [[ "$nombre" == None ]] && continue
    aws iam get-role-policy --role-name LabRole --policy-name "$nombre" \
      --query PolicyDocument --output json > "$dir/inl-$nombre.json" 2>/dev/null || true
  done
  python3 - "$dir" <<'PY' || echo false
import fnmatch, json, pathlib, sys
permitido = denegado = False
for archivo in pathlib.Path(sys.argv[1]).glob("*.json"):
    try:
        doc = json.loads(archivo.read_text() or "null")
    except ValueError:
        continue
    sentencias = doc.get("Statement", []) if isinstance(doc, dict) else []
    for s in [sentencias] if isinstance(sentencias, dict) else sentencias:
        acciones = s.get("Action", [])
        acciones = [acciones] if isinstance(acciones, str) else acciones
        if any(fnmatch.fnmatchcase("xray:puttracesegments", str(a).lower()) for a in acciones):
            if s.get("Effect") == "Deny":
                denegado = True
            elif s.get("Effect") == "Allow":
                permitido = True
print("true" if permitido and not denegado else "false")
PY
}
if [[ "$XRAY" == true || "$XRAY" == false ]]; then
  info "X-Ray: $XRAY (forzado con XRAY=$XRAY)"
else
  XRAY="$(labrole_permite_xray)"
  if [[ "$XRAY" == true ]]; then
    info "X-Ray: LabRole permite xray:PutTraceSegments → trazas activadas"
  else
    info "X-Ray: no se pudo confirmar que LabRole lo permita → trazas desactivadas (XRAY=true lo fuerza)"
  fi
fi

# Borra solo un stack en ROLLBACK_COMPLETE, que ya no tiene recursos; otros fallos se revisan a mano
preparar_stack() {
  local estado
  estado="$(estado_stack)"
  case "$estado" in
    ROLLBACK_COMPLETE)
      aviso "el stack $STACK quedó en ROLLBACK_COMPLETE (falló su creación y no tiene recursos)"
      aviso "se borra solo ese stack para reintentar (no se tocan buckets, secretos ni SSM)"
      aws cloudformation delete-stack --stack-name "$STACK"
      aws cloudformation wait stack-delete-complete --stack-name "$STACK" \
        || fallo "no se pudo borrar el stack $STACK: bórralo en la consola de CloudFormation"
      ;;
    ROLLBACK_FAILED|DELETE_FAILED|UPDATE_ROLLBACK_FAILED)
      fallo "el stack $STACK está en $estado. deploy.sh solo borra stacks en ROLLBACK_COMPLETE:
        revísalo en la consola de CloudFormation (o usa scripts/limpiar.sh) y vuelve a ejecutarlo."
      ;;
    REVIEW_IN_PROGRESS)
      ;;  # Un conjunto de cambios sin ejecutar: deploy lo reemplaza
    *_IN_PROGRESS)
      fallo "el stack está en $estado: espera a que termine y vuelve a ejecutar deploy.sh"
      ;;
  esac
}

desplegar_stack() {
  aws cloudformation deploy --template-file packaged.yaml --stack-name "$STACK" \
    --s3-bucket "$ARTEFACTOS" --s3-prefix plantillas --no-fail-on-empty-changeset \
    --parameter-overrides "EmailAlertas=$CORREO" "SshCidr=$SSH_CIDR" "ModoReglasIot=$MODO" \
      "CrearBudget=$CREAR_BUDGET" "GeminiModelo=$GEMINI_MODELO" \
      "UsarCloudFront=$USAR_CLOUDFRONT" "ActivarXRay=$XRAY" "MedirLatenciaSns=$LATENCIA_SNS" \
      "UsarCapaSklearn=$CAPA_SKLEARN" "CrearMonitorCw=$MONITOR_CW" "CrearEc2=$CREAR_EC2" \
      "FrecuenciaReentreno=$FRECUENCIA_REENTRENO" "MinVentanasReales=$MIN_VENTANAS"
}

# Motivos reales de los recursos que fallaron desde $1, sin cancelaciones ni el resumen del stack
fallos_desde() {
  aws cloudformation describe-stack-events --stack-name "$STACK" --max-items 100 \
    --query "StackEvents[?contains(ResourceStatus, 'FAILED')].[Timestamp, LogicalResourceId, ResourceStatusReason]" \
    --output text 2>/dev/null | awk -F'\t' -v desde="$1" '$1 >= desde' \
    | grep -viE 'cancel+ed|resource\(s\) failed' || true
}

# Capa de Lambda con scikit-learn: mismas versiones que la laptop, wheels de Linux para Python 3.12
CAPA=cloud/capa_sklearn/construida
construir_capa() {
  local sello libre tamano
  sello="$(sha256sum cloud/capa_sklearn/requirements.txt | cut -d' ' -f1)"
  if [[ -f "$CAPA/.sello" && "$(cat "$CAPA/.sello")" == "$sello" ]]; then
    info "capa de scikit-learn ya construida (sin cambios)"
    return 0
  fi
  libre="$(df -Pm . | awk 'NR==2 {print $4}')"
  if (( libre < 400 )); then
    aviso "quedan $libre MB libres en $(pwd): la capa necesita ~400 MB"
    return 1
  fi
  rm -rf "$CAPA"
  mkdir -p "$CAPA/python"
  info "construyendo la capa de scikit-learn (1-2 min, ~190 MB sin comprimir)..."
  python3 -m pip install --quiet --no-cache-dir --disable-pip-version-check \
    --target "$CAPA/python" --platform manylinux2014_x86_64 --implementation cp \
    --python-version 3.12 --only-binary=:all: -r cloud/capa_sklearn/requirements.txt || return 1
  # Solo se quitan las pruebas de scipy y sklearn: numpy.testing importa sus propios tests
  find "$CAPA/python/scipy" "$CAPA/python/sklearn" -type d -name tests -prune -exec rm -rf {} +
  find "$CAPA/python" -type d -name __pycache__ -prune -exec rm -rf {} +
  rm -rf "$CAPA/python/bin"
  tamano="$(du -sm "$CAPA" | cut -f1)"
  if (( tamano > 245 )); then
    aviso "la capa pesa $tamano MB (> 245 MB, límite de Lambda con la función)"
    return 1
  fi
  printf '%s\n' "$sello" > "$CAPA/.sello"
  info "capa lista: $tamano MB"
}
if [[ "$CAPA_SKLEARN" == true ]] && ! construir_capa; then
  aviso "no se pudo construir la capa de scikit-learn: MLOps queda sin reentrenamiento"
  CAPA_SKLEARN=false
fi
if [[ "$CAPA_SKLEARN" != true ]]; then
  # package recorre también los recursos con Condition: la carpeta debe existir
  rm -rf "$CAPA" && mkdir -p "$CAPA/python" && echo "capa vacía" > "$CAPA/python/LEEME.txt"
fi

aws cloudformation package --template-file cloud/template.yaml --s3-bucket "$ARTEFACTOS" \
  --s3-prefix lambdas --output-template-file packaged.yaml >/dev/null
for intento in 1 2 3 4 5 6; do
  preparar_stack
  inicio="$(date -u -d '1 minute ago' +%Y-%m-%dT%H:%M:%S)"
  info "intento $intento: UsarCloudFront=$USAR_CLOUDFRONT ActivarXRay=$XRAY CrearBudget=$CREAR_BUDGET" \
    "UsarCapaSklearn=$CAPA_SKLEARN CrearMonitorCw=$MONITOR_CW CrearEc2=$CREAR_EC2"
  if desplegar_stack; then
    break
  fi
  motivos="$(fallos_desde "$inicio")"
  echo
  aviso "recursos que fallaron:"
  printf '%s\n' "${motivos:-(sin detalles: revisa los eventos en la consola de CloudFormation)}" \
    | cut -f2- | head -n 15
  quitar=""
  if [[ "$USAR_CLOUDFRONT" == true ]] && grep -qi 'cloudfront' <<<"$motivos"; then
    USAR_CLOUDFRONT=false; quitar="CloudFront"
  elif [[ "$XRAY" == true ]] && grep -qiE 'xray|x-ray|PutTraceSegments' <<<"$motivos"; then
    XRAY=false; quitar="X-Ray"
  elif [[ "$CREAR_BUDGET" == true ]] && grep -qi 'budgets' <<<"$motivos"; then
    CREAR_BUDGET=false; quitar="el Budget"
  elif [[ "$LATENCIA_SNS" == true ]] && grep -qiE 'SuscripcionLatenciaSns|sns:Subscribe' <<<"$motivos"; then
    LATENCIA_SNS=false; quitar="la suscripción SNS → SQS que mide la latencia del correo"
  elif [[ "$CAPA_SKLEARN" == true ]] && grep -qiE 'CapaSklearn|LayerVersion|PublishLayerVersion' <<<"$motivos"; then
    CAPA_SKLEARN=false; quitar="la capa de scikit-learn (MLOps queda sin reentrenamiento)"
  elif [[ "$MONITOR_CW" == true ]] && grep -qiE 'DashboardCloudWatch|AlarmaFog|PutDashboard|ReglaMetricas' <<<"$motivos"; then
    MONITOR_CW=false; quitar="el dashboard, la alarma y la regla de métricas de CloudWatch del fog"
  fi
  [[ -n "$quitar" ]] || fallo "falló el despliegue del stack (revisa los eventos en la consola de CloudFormation)"
  aviso "la cuenta no permite $quitar (es opcional): se reintenta sin él"
done

paso 4 "Salidas del stack"
OUT_FogAIp="" OUT_FogBIp="" OUT_FogAInstancia="" OUT_FogBInstancia="" OUT_SimuladorInstancia=""
OUT_ConfigBucket="" OUT_ModelsBucket="" OUT_WebBucket="" OUT_ApiUrl="" OUT_UserPoolId=""
OUT_ClientId="" OUT_CognitoDomain="" OUT_DashboardUrl="" OUT_DistributionId=""
OUT_DashboardCloudFrontUrl=""   # Solo existen con UsarCloudFront=true
OUT_MapeoSqs=""
while IFS=$'\t' read -r clave valor; do
  [[ -n "$clave" ]] && printf -v "OUT_$clave" '%s' "$valor"
done < <(aws cloudformation describe-stacks --stack-name "$STACK" \
           --query 'Stacks[0].Outputs[].[OutputKey,OutputValue]' --output text)
OBLIGATORIAS=(ConfigBucket ModelsBucket WebBucket ApiUrl UserPoolId ClientId CognitoDomain DashboardUrl)
[[ "$CREAR_EC2" == true ]] && OBLIGATORIAS+=(FogAIp FogBIp FogAInstancia FogBInstancia SimuladorInstancia)
for clave in "${OBLIGATORIAS[@]}"; do
  v="OUT_$clave"
  [[ -n "${!v:-}" ]] || fallo "falta la salida $clave del stack"
done
INSTANCIAS_EC2=()
[[ "$CREAR_EC2" == true ]] && INSTANCIAS_EC2=("$OUT_FogAInstancia" "$OUT_FogBInstancia" "$OUT_SimuladorInstancia")
info "dashboard $OUT_DashboardUrl · EC2 del plan B: $( [[ "$CREAR_EC2" == true ]] && echo "fog-a $OUT_FogAIp, fog-b $OUT_FogBIp" || echo eliminadas )"

# Si falta secretos/, por ejemplo al subir el zip a otra carpeta, se recupera el respaldo
if [[ ! -s "$SECRETOS/ca.key" ]] && \
   aws s3api head-object --bucket "$OUT_ConfigBucket" --key respaldo-secretos/ca.key >/dev/null 2>&1; then
  aviso "no hay $SECRETOS/ local: se recupera el respaldo de s3://$OUT_ConfigBucket/respaldo-secretos/"
  (umask 077 && aws s3 sync "s3://$OUT_ConfigBucket/respaldo-secretos/" "$SECRETOS/" --only-show-errors)
fi

paso 5 "Certificados TLS de Mosquitto y contraseñas MQTT (EC2 del plan B)"
if [[ "$CREAR_EC2" == true ]]; then
  bash scripts/generar_certs_mqtt.sh "$OUT_FogAIp" "$OUT_FogBIp" "$SECRETOS"
else
  info "sin EC2: no hacen falta (el ESP32 entra al fog local por la red WiFi)"
fi

paso 6 "Certificados X.509 de AWS IoT (fog-a y fog-b) y $ZIP_FOG_LOCAL para la laptop"
bash scripts/crear_things_iot.sh "$SECRETOS"
aws s3 sync "$SECRETOS/" "s3://$OUT_ConfigBucket/respaldo-secretos/" --only-show-errors
# La laptop solo recibe el certificado de fog-a y el endpoint: nada de credenciales de AWS
ENDPOINT_IOT="$(aws iot describe-endpoint --endpoint-type iot:Data-ATS --query endpointAddress --output text)"
python3 - "$SECRETOS/iot" "$ENDPOINT_IOT" "$AWS_REGION" "$ZIP_FOG_LOCAL" <<'PY'
import json
import sys
import zipfile
from pathlib import Path

iot, endpoint, region, destino = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
with zipfile.ZipFile(destino, "w", zipfile.ZIP_DEFLATED) as z:
    z.writestr("config/fog_local.json", json.dumps(
        {"nodo": "fog-a", "iot_endpoint": endpoint, "region": region}, indent=2) + "\n")
    z.write(iot / "fog-a" / "cert.pem", "config/cert.pem")
    z.write(iot / "fog-a" / "private.key", "config/private.key")
    z.write(iot / "AmazonRootCA1.pem", "config/AmazonRootCA1.pem")
PY
chmod 600 "$ZIP_FOG_LOCAL"
info "$(pwd)/$ZIP_FOG_LOCAL listo (certificado de fog-a + endpoint $ENDPOINT_IOT)"

paso 7 "EC2 del plan B: código del fog y certificados → s3://$OUT_ConfigBucket"
if [[ "$CREAR_EC2" != true ]]; then
  info "CrearEc2=false: las EC2 y sus Elastic IP se eliminaron (things y certificados de IoT se mantienen)"
else
  ETAPA="$TMP/certs"
  for nodo in fog-a fog-b; do
    d="$ETAPA/$nodo"
    mkdir -p "$d/mqtt" "$d/aws"
    cp "$SECRETOS/ca.crt" "$d/mqtt/ca.crt"
    cp "$SECRETOS/$nodo/server.crt" "$SECRETOS/$nodo/server.key" "$d/mqtt/"
    cp "$SECRETOS/iot/$nodo/cert.pem" "$SECRETOS/iot/$nodo/private.key" "$d/aws/"
    cp "$SECRETOS/iot/AmazonRootCA1.pem" "$d/aws/"
    cp "$SECRETOS/contrasenas.env" "$d/contrasenas.env"
  done
  mkdir -p "$ETAPA/simulador/mqtt"
  cp "$SECRETOS/ca.crt" "$ETAPA/simulador/mqtt/ca.crt"
  grep '^MQTT_ESTACION_PASS=' "$SECRETOS/contrasenas.env" > "$ETAPA/simulador/contrasenas.env"
  # Tercera EC2: pasarela HiveMQ; el simulador queda apagado salvo SIMULADOR=1
  {
    printf 'SIMULADOR=%q\n' "${SIMULADOR:-0}"
    for variable in HIVEMQ_HOST HIVEMQ_PORT HIVEMQ_TOPICO HIVEMQ_TOPICO_COMANDOS ENVIAR_COMANDOS ZONA_LLAMA; do
      if [[ -n "${!variable:-}" ]]; then printf '%s=%q\n' "$variable" "${!variable}"; fi
    done
  } > "$ETAPA/simulador/pasarela.env"

  aws s3 sync fog/ "s3://$OUT_ConfigBucket/fog/" --delete --only-show-errors \
    --exclude "local/*" --exclude "certs/*" --exclude "fog.env" --exclude "mosquitto/passwd" \
    --exclude "*__pycache__*" --exclude "*.pytest_cache*" --exclude "*/tests/*" \
    --exclude "docker-compose.local.yml" --exclude "mosquitto/mosquitto.local.conf"
  aws s3 sync "$ETAPA/" "s3://$OUT_ConfigBucket/certs/" --delete --only-show-errors
  HUELLA="$(aws s3api list-objects-v2 --bucket "$OUT_ConfigBucket" --prefix fog/ \
              --query 'Contents[].[Key,ETag]' --output text
            aws s3api list-objects-v2 --bucket "$OUT_ConfigBucket" --prefix certs/ \
              --query 'Contents[].[Key,ETag]' --output text)"
  HUELLA="$(sort <<<"$HUELLA" | sha256sum | cut -d' ' -f1)"
  ANTERIOR="$(aws s3 cp "s3://$OUT_ConfigBucket/listo" - 2>/dev/null || true)"
  printf '%s\n' "$HUELLA" | aws s3 cp - "s3://$OUT_ConfigBucket/listo" --only-show-errors
  EN_MARCHA="$(aws ec2 describe-instances --instance-ids "${INSTANCIAS_EC2[@]}" \
    --filters Name=instance-state-name,Values=running,pending \
    --query 'Reservations[].Instances[].InstanceId' --output text)"
  if [[ "$PLAN_B" == 1 ]]; then
    aws ec2 start-instances --instance-ids "${INSTANCIAS_EC2[@]}" >/dev/null
    if [[ -n "$EN_MARCHA" && -n "$ANTERIOR" && "$ANTERIOR" != "$HUELLA" ]]; then
      # shellcheck disable=SC2086  # Lista de IDs separada por espacios
      aws ec2 reboot-instances --instance-ids $EN_MARCHA
      info "PLAN_B=1: cambió el código; se reinician $EN_MARCHA"
    else
      info "PLAN_B=1: EC2 encendidas; arrancan los contenedores en ~3-5 min"
    fi
  elif [[ -n "$EN_MARCHA" ]]; then
    # shellcheck disable=SC2086
    aws ec2 stop-instances --instance-ids $EN_MARCHA >/dev/null
    info "plan B en reserva: se detienen $EN_MARCHA (el fog corre en la laptop)"
  else
    info "plan B en reserva: las EC2 ya están detenidas"
  fi
fi

paso 8 "Modelos iniciales en s3://$OUT_ModelsBucket"
# Reglas de los actuadores (plan B) y SVM v0 sintético; el fog local ya trae ambos
if ! aws s3api head-object --bucket "$OUT_ModelsBucket" --key models/actual.json >/dev/null 2>&1; then
  for clave in models/v0.json models/actual.json; do
    aws s3 cp fog/fog_service/modelo_inicial.json "s3://$OUT_ModelsBucket/$clave" \
      --content-type application/json --only-show-errors
  done
  info "subido modelo_inicial.json como models/v0.json y models/actual.json"
fi
if ! aws s3api head-object --bucket "$OUT_ModelsBucket" --key models/svm/v0.json >/dev/null 2>&1; then
  aws s3 cp fog/fog_service/modelo_svm_v0.json "s3://$OUT_ModelsBucket/models/svm/v0.json" \
    --content-type application/json --only-show-errors
  info "subido el SVM v0 (sintético) como models/svm/v0.json"
fi
info "el SVM nuevo llega al fog por el Device Shadow de fog-a (desired.svm con URL prefirmada)"

paso 9 "Dashboard → s3://$OUT_WebBucket (público, por HTTPS)"
# URLs de retorno válidas para Cognito; app.js usa la de la página actual si está en la lista
URLS_RETORNO="\"$OUT_DashboardUrl\""
if [[ -n "$OUT_DashboardCloudFrontUrl" ]]; then
  URLS_RETORNO+=", \"${OUT_DashboardCloudFrontUrl%index.html}\", \"$OUT_DashboardCloudFrontUrl\""
fi
cat > cloud/dashboard/config.js <<EOF
// Generado por deploy.sh; no editar a mano
window.FOGGUARD_CONFIG = {
  apiUrl: "$OUT_ApiUrl",
  cognitoDomain: "$OUT_CognitoDomain",
  clientId: "$OUT_ClientId",
  redirectUri: "$OUT_DashboardUrl",
  redirectUris: [$URLS_RETORNO],
  region: "$AWS_REGION"
};
EOF
tipo_mime() {
  case "$1" in
    *.html) echo "text/html; charset=utf-8" ;;
    *.js)   echo "application/javascript; charset=utf-8" ;;
    *.css)  echo "text/css; charset=utf-8" ;;
    *.json) echo "application/json; charset=utf-8" ;;
    *.svg)  echo "image/svg+xml" ;;
    *.png)  echo "image/png" ;;
    *.ico)  echo "image/x-icon" ;;
    *)      echo "application/octet-stream" ;;
  esac
}
# Content-Type fijo porque S3 sirve el guardado; sin caché porque no hay invalidación
WEB=()
for archivo in cloud/dashboard/*; do
  [[ -f "$archivo" && "$archivo" != *.example ]] && WEB+=("${archivo##*/}")
done
for clave in $(aws s3api list-objects-v2 --bucket "$OUT_WebBucket" --query 'Contents[].Key' \
                 --output text 2>/dev/null || true); do
  [[ "$clave" == None ]] && continue
  printf '%s\n' "${WEB[@]}" | grep -qxF "$clave" \
    || aws s3 rm "s3://$OUT_WebBucket/$clave" --only-show-errors
done
for nombre in "${WEB[@]}"; do
  aws s3 cp "cloud/dashboard/$nombre" "s3://$OUT_WebBucket/$nombre" --only-show-errors \
    --content-type "$(tipo_mime "$nombre")" --cache-control "no-cache"
  info "$nombre → $(aws s3api head-object --bucket "$OUT_WebBucket" --key "$nombre" \
                      --query ContentType --output text)"
done
# La URL pública debe responder 200 con text/html
respuesta="$(curl -s -o /dev/null -w '%{http_code} %{content_type}' "$OUT_DashboardUrl" || true)"
if [[ "$respuesta" == "200 text/html"* ]]; then
  info "el dashboard responde en $OUT_DashboardUrl ($respuesta)"
else
  aviso "el dashboard respondió '$respuesta' (se esperaba 200 text/html): si es 403, revisa el"
  aviso "Block Public Access de la cuenta (S3 → Block Public Access settings for this account)"
fi
if [[ -n "$OUT_DistributionId" ]]; then
  if aws cloudfront create-invalidation --distribution-id "$OUT_DistributionId" --paths "/*" >/dev/null; then
    info "CloudFront invalidado (tarda 1-2 min en servir la versión nueva)"
  else
    aviso "no se pudo invalidar CloudFront (la versión nueva puede tardar en verse ahí)"
  fi
fi

paso 10 "firmware/fogguard_esp32/config.h (ESP32 del plan B)"
if [[ "$CREAR_EC2" != true ]]; then
  info "sin EC2: el firmware que se usa es firmware/esp32_hivemq (BROKER_LOCAL = IP de la laptop)"
else
python3 - "$OUT_FogAIp" "$OUT_FogBIp" "$SECRETOS/contrasenas.env" "$SECRETOS/ca.crt" <<'PY'
"""Rellena config.h a partir de config.h.example. Conserva el WiFi de un config.h anterior."""
import os
import re
import sys
from pathlib import Path

ip_a, ip_b, ruta_pass, ruta_ca = sys.argv[1:5]
carpeta = Path("firmware/fogguard_esp32")
plantilla = (carpeta / "config.h.example").read_text(encoding="utf-8")
destino = carpeta / "config.h"
claves = dict(l.split("=", 1) for l in Path(ruta_pass).read_text().split() if "=" in l)
ca = Path(ruta_ca).read_text().strip()


def literal_c(texto: str) -> str:
    return '"' + texto.replace("\\", "\\\\").replace('"', '\\"') + '"'


def definir(fuente: str, nombre: str, valor: str) -> str:
    patron = re.compile(rf"^#define {nombre} .*?(\s*//.*)?$", re.M)
    if not patron.search(fuente):
        raise SystemExit(f"config.h.example no define {nombre}")
    return patron.sub(lambda m: f"#define {nombre} {valor}{m.group(1) or ''}", fuente, count=1)


def valor_definido(fuente: str, nombre: str) -> str | None:
    m = re.search(rf'^#define {nombre} (".*")', fuente, re.M)
    return m.group(1) if m else None


ejemplo = {n: valor_definido(plantilla, n) for n in ("WIFI_SSID", "WIFI_PASS")}
wifi = {}
if destino.exists():  # Conserva el WiFi que el usuario ya escribió, no los valores de ejemplo
    anterior = destino.read_text(encoding="utf-8")
    for nombre in ("WIFI_SSID", "WIFI_PASS"):
        valor = valor_definido(anterior, nombre)
        if valor and valor != ejemplo[nombre]:
            wifi[nombre] = valor
for nombre in ("WIFI_SSID", "WIFI_PASS"):
    if os.environ.get(nombre):
        wifi[nombre] = literal_c(os.environ[nombre])

texto = plantilla
for nombre, valor in wifi.items():
    texto = definir(texto, nombre, valor)
texto = definir(texto, "FOG_A_HOST", literal_c(ip_a))
texto = definir(texto, "FOG_B_HOST", literal_c(ip_b))
texto = definir(texto, "MQTT_PASS", literal_c(claves["MQTT_ESTACION_PASS"]))
texto, n = re.subn(r'R"EOF\(.*?\)EOF"', lambda _m: 'R"EOF(\n' + ca + '\n)EOF"', texto, flags=re.S)
if n != 1:
    raise SystemExit("config.h.example no tiene el bloque CA_CERT R\"EOF(...)EOF\"")
texto = texto.replace("// deploy.sh genera config.h automáticamente",
                      "// GENERADO por deploy.sh (no subir a git)")
destino.write_text(texto, encoding="utf-8", newline="\n")
pendiente = [n for n in ("WIFI_SSID", "WIFI_PASS") if n not in wifi]
print("      escrito", destino, "(falta tu WiFi: edita " + " y ".join(pendiente) + ")" if pendiente else "")
PY
fi

paso 11 "Usuario del dashboard en Cognito"
if aws cognito-idp admin-get-user --user-pool-id "$OUT_UserPoolId" --username "$CORREO" >/dev/null 2>&1; then
  info "$CORREO ya existe"
else
  aws cognito-idp admin-create-user --user-pool-id "$OUT_UserPoolId" --username "$CORREO" \
    --user-attributes Name=email,Value="$CORREO" Name=email_verified,Value=true \
    --desired-delivery-mediums EMAIL >/dev/null
  info "creado $CORREO: Cognito le envía una contraseña temporal por correo"
fi

paso 12 "Verificaciones finales y resumen"
# El mapeo SQS → procesa-lecturas puede quedar Disabled (USER_INITIATED): se reactiva
verificar_mapeo() {
  local uuid="$OUT_MapeoSqs" estado
  if [[ -z "$uuid" || "$uuid" == None ]]; then
    uuid="$(aws lambda list-event-source-mappings --function-name fogguard-procesa-lecturas \
      --query 'EventSourceMappings[0].UUID' --output text 2>/dev/null || true)"
  fi
  if [[ -z "$uuid" || "$uuid" == None ]]; then
    aviso "no se encontró el mapeo SQS → fogguard-procesa-lecturas"
    return
  fi
  for _ in $(seq 1 24); do
    estado="$(aws lambda get-event-source-mapping --uuid "$uuid" --query State --output text 2>/dev/null || echo ?)"
    case "$estado" in
      Enabled)
        info "mapeo SQS → procesa-lecturas: Enabled"
        return ;;
      Disabled)
        aviso "el mapeo SQS → procesa-lecturas estaba Disabled: se reactiva"
        aws lambda update-event-source-mapping --uuid "$uuid" --enabled >/dev/null ;;
    esac
    sleep 5
  done
  aviso "el mapeo SQS quedó en estado $estado (la API del dashboard lo reactiva si vuelve a Disabled)"
}
verificar_mapeo

# Con PLAN_B=1 los fog de EC2 deben reportar la versión de código recién subida
CODIGO="$(sed -n 's/^CODIGO = "\([^"]*\)".*/\1/p' fog/fog_service/fog.py)"
codigo_de() {
  curl -s --max-time 5 "http://$1:8080/health" 2>/dev/null \
    | python3 -c 'import json, sys; print(json.load(sys.stdin).get("codigo") or "viejo")' 2>/dev/null \
    || echo "sin respuesta"
}
if [[ "$PLAN_B" == 1 ]]; then
  info "esperando que fog-a reporte el código $CODIGO (hasta 10 min)..."
  FIN=$(( $(date +%s) + 600 ))
  until [[ "$(codigo_de "$OUT_FogAIp")" == "$CODIGO" ]] || (( $(date +%s) >= FIN )); do sleep 20; done
  info "fog-a (EC2): $(codigo_de "$OUT_FogAIp")"
fi

if [[ "$CREAR_EC2" != true ]]; then
  PLAN_B_TEXTO="eliminado (CREAR_EC2=false); things y certificados de IoT conservados"
elif [[ "$PLAN_B" == 1 ]]; then
  PLAN_B_TEXTO="ENCENDIDO: fog-a $OUT_FogAIp, fog-b $OUT_FogBIp (curl http://$OUT_FogAIp:8080/health)"
else
  PLAN_B_TEXTO="EC2 detenidas (fog-a, fog-b, pasarela); se encienden con PLAN_B=1 ./deploy.sh $CORREO"
fi
cat <<EOF

  Dashboard:   $OUT_DashboardUrl$( [[ -n "$OUT_DashboardCloudFrontUrl" ]] && printf '\n  CloudFront:  %s' "$OUT_DashboardCloudFrontUrl" )
  Fog local:   $(pwd)/$ZIP_FOG_LOCAL  (certificado de fog-a para la laptop)
  Plan B:      $PLAN_B_TEXTO
  API:         $OUT_ApiUrl
  Reglas IoT:  modo $MODO
  Reporte:     redactado por $GEMINI_ESTADO
  X-Ray:       $( [[ "$XRAY" == true ]] && echo activado || echo 'desactivado (LabRole no lo permite o no se pudo confirmar)' )
  MLOps:       $( [[ "$CAPA_SKLEARN" == true ]] && echo "SVM de tráfico, reentreno $FRECUENCIA_REENTRENO con $MIN_VENTANAS ventanas reales ($(( MIN_VENTANAS * 5 / 60 )) min)" || echo 'sin capa de scikit-learn: no hay reentreno' )
  CloudWatch:  $( [[ "$MONITOR_CW" == true ]] && echo 'dashboard FogGuard y alarma "el fog dejó de reportar"' || echo 'sin dashboard ni alarma del monitor (la cuenta no lo permitió)' )

  Próximos pasos:
   1. Confirma la suscripción SNS en tu correo ("AWS Notification - Subscription Confirmation").
   2. Descarga $ZIP_FOG_LOCAL (CloudShell → Actions → Download file, ruta
      $(pwd)/$ZIP_FOG_LOCAL) y descomprímelo dentro de la carpeta fog_local\ del
      proyecto en tu laptop: debe quedar fog_local\config\fog_local.json.
   3. En la laptop: doble clic en iniciar_fog.bat (o python fog_local/iniciar.py).
   4. Carga firmware/esp32_hivemq con BROKER_LOCAL = la IP que muestra iniciar_fog.bat.
   5. Entra al dashboard (la URL de arriba) con la contraseña temporal que te llegó por correo.
   6. Al terminar el curso: scripts/limpiar.sh

  Si cambias el código: vuelve a ejecutar ./deploy.sh $CORREO
EOF

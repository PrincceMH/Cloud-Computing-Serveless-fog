"""Comprobaciones de deploy.sh, fog/arrancar.sh y del login del dashboard."""
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from falsos import RAIZ

DEPLOY = (RAIZ / "deploy.sh").read_text(encoding="utf-8")
APP = (RAIZ / "cloud" / "dashboard" / "app.js").read_text(encoding="utf-8")


def test_solo_borra_stacks_en_rollback_complete():
    assert DEPLOY.count("delete-stack") == 1
    rama = re.search(r"(?ms)^    ROLLBACK_COMPLETE\)\n(.*?);;", DEPLOY).group(1)
    assert 'aws cloudformation delete-stack --stack-name "$STACK"' in rama
    otros = re.search(r"(?ms)^    ROLLBACK_FAILED\|DELETE_FAILED\|UPDATE_ROLLBACK_FAILED\)\n(.*?);;",
                      DEPLOY).group(1)
    assert "fallo " in otros and "delete-stack" not in otros


def test_reintenta_sin_las_funciones_opcionales():
    for variable in ("USAR_CLOUDFRONT=false", "XRAY=false", "CREAR_BUDGET=false"):
        assert variable in DEPLOY
    assert '"UsarCloudFront=$USAR_CLOUDFRONT" "ActivarXRay=$XRAY"' in DEPLOY
    assert r"grep -viE 'cancel+ed|resource\(s\) failed'" in DEPLOY


def test_content_type_explicito_al_subir_el_dashboard():
    assert '*.html) echo "text/html; charset=utf-8"' in DEPLOY
    assert '*.js)   echo "application/javascript; charset=utf-8"' in DEPLOY
    assert '--content-type "$(tipo_mime "$nombre")"' in DEPLOY
    assert "aws s3 sync cloud/dashboard" not in DEPLOY  # sync adivinaría el tipo


def test_config_js_lleva_la_url_de_s3_y_las_alternativas():
    assert 'redirectUri: "$OUT_DashboardUrl"' in DEPLOY
    assert "redirectUris: [$URLS_RETORNO]" in DEPLOY


def test_login_y_logout_usan_la_url_de_retorno_permitida():
    assert 'url.searchParams.set("redirect_uri", urlRetorno());' in APP
    assert 'url.searchParams.set("logout_uri", urlRetorno());' in APP
    assert "(C.redirectUris || []).includes(actual) ? actual : C.redirectUri" in APP


# Tercera EC2: pasarela HiveMQ con datos reales y simulador apagado

ARRANCAR = (RAIZ / "fog" / "arrancar.sh").read_text(encoding="utf-8")
PASARELA = (RAIZ / "fog" / "docker-compose.pasarela.yml").read_text(encoding="utf-8")


def test_deploy_sube_el_puente_y_apaga_el_simulador_por_defecto():
    assert '"puente/*"' not in DEPLOY
    assert "printf 'SIMULADOR=%q\\n' \"${SIMULADOR:-0}\"" in DEPLOY
    assert '"$ETAPA/simulador/pasarela.env"' in DEPLOY


def test_deploy_reintenta_sin_la_suscripcion_sns():
    assert "LATENCIA_SNS=false" in DEPLOY and '"MedirLatenciaSns=$LATENCIA_SNS"' in DEPLOY


def test_arrancar_apaga_el_simulador_antes_de_esperar_y_solo_lo_sube_con_simulador_1():
    apagar = ARRANCAR.index("label=com.docker.compose.project=fogguard-sim")
    assert apagar < ARRANCAR.index("until aws s3api head-object")
    assert 'COMPOSE=docker-compose.pasarela.yml' in ARRANCAR
    rama = ARRANCAR[ARRANCAR.index("SIMULADOR=0"):]
    assert 'if [[ "$SIMULADOR" == 1 ]]; then' in rama
    assert rama.index("SIMULADOR=0") < rama.index('. "$APP/certs/pasarela.env"')


def test_pasarela_usa_tls_con_la_ca_y_el_usuario_estacion():
    for linea in ('MQTT_PORT: "8883"', 'MQTT_TLS: "1"', "MQTT_CA: /certs/mqtt/ca.crt",
                  "MQTT_USER: estacion", "restart: unless-stopped", "name: fogguard-pasarela"):
        assert linea in PASARELA


# Passwd de Mosquitto, versión fija del broker y swap de las t3.micro

PASSWD_SH = RAIZ / "fog" / "generar_passwd.sh"

# Imita a mosquitto_passwd 2.1: con -c no sobrescribe un archivo que ya existe
PRUEBA_PASSWD = r"""
set -euo pipefail
. "$1"
REGISTRO="$3"
mosquitto_passwd() {
  local crear=0 args=() a
  for a in "$@"; do case "$a" in -b) ;; -c) crear=1 ;; *) args+=("$a") ;; esac; done
  if [[ "$crear" == 1 ]]; then
    if [[ -e "${args[0]}" ]]; then
      echo "Error: Unable to open file ${args[0]} for writing. File exists." >&2
      return 1
    fi
    : > "${args[0]}"
  fi
  echo "${args[1]}:${args[2]}" >> "${args[0]}"
}
export -f mosquitto_passwd
docker() {
  local host="" cmd="" imagen=""
  shift
  while (($#)); do
    case "$1" in
      --rm) shift ;;
      -v) host="${2%:/trabajo}"; shift 2 ;;
      sh) cmd="$3"; shift 3 ;;
      *) imagen="$1"; shift ;;
    esac
  done
  echo "imagen $imagen" >> "$REGISTRO"
  bash -c "${cmd//\/trabajo/$host}"
}
chown() { echo "chown $*" >> "$REGISTRO"; }
if mosquitto_passwd -b -c "$2/control" a b 2>/dev/null && ! mosquitto_passwd -b -c "$2/control" a b 2>/dev/null; then
  echo "control: -c falla si el archivo existe" >> "$REGISTRO"
fi
rm -f "$2/control"
generar_passwd "$2" fog-1 estacion-1
generar_passwd "$2" fog-2 estacion-2
"""


def _bash():
    candidatos = [shutil.which("bash")]
    if sys.platform == "win32":
        candidatos.insert(0, r"C:\Program Files\Git\bin\bash.exe")
    for ruta in candidatos:
        if ruta and Path(ruta).exists() and "system32" not in ruta.lower():
            prueba = subprocess.run([ruta, "-c", "echo ok"], capture_output=True, text=True)
            if prueba.stdout.strip() == "ok":
                return ruta
    return None


def test_passwd_se_regenera_dos_veces_seguidas(tmp_path):
    bash = _bash()
    if bash is None:
        pytest.skip("no hay bash")
    destino, registro, prueba = tmp_path / "mosquitto", tmp_path / "registro.txt", tmp_path / "prueba.sh"
    destino.mkdir()
    prueba.write_bytes(PRUEBA_PASSWD.encode())
    r = subprocess.run([bash, prueba.as_posix(), PASSWD_SH.as_posix(), destino.as_posix(),
                        registro.as_posix()], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    log = registro.read_text(encoding="utf-8")
    assert "control: -c falla si el archivo existe" in log
    assert (destino / "passwd").read_text(encoding="utf-8").split() == ["fog:fog-2", "estacion:estacion-2"]
    assert [p.name for p in destino.iterdir()] == ["passwd"]
    assert log.count("imagen eclipse-mosquitto:2.1.4-alpine") == 2
    assert log.count("chown 1883:1883 ") == 2


def test_mosquitto_con_version_fija_en_todos_lados():
    usos = {}
    for ruta in ("fog/generar_passwd.sh", "fog/docker-compose.yml", "fog/docker-compose.local.yml",
                 "scripts/probar_local.sh"):
        usos[ruta] = re.findall(r"eclipse-mosquitto:([\w.-]+)", (RAIZ / ruta).read_text(encoding="utf-8"))
    assert all(v == ["2.1.4-alpine"] for v in usos.values()), usos
    assert "eclipse-mosquitto" not in ARRANCAR
    assert ARRANCAR.index('. "$APP/generar_passwd.sh"') < ARRANCAR.index("generar_passwd \"$APP/mosquitto\"")


def test_arrancar_crea_swap_persistente_antes_de_construir():
    assert "asegurar_swap ||" in ARRANCAR
    assert ARRANCAR.index("asegurar_swap ||") < ARRANCAR.index("until aws s3api head-object")
    assert ARRANCAR.index("asegurar_swap ||") < ARRANCAR.index("docker compose -f \"$COMPOSE\" build")
    for linea in ("archivo=/swapfile", "count=2048", "mkswap", "none swap defaults 0 0\" >> /etc/fstab"):
        assert linea in ARRANCAR

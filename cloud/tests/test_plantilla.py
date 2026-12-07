"""Coherencia entre cloud/template.yaml y el código de las Lambdas, sin AWS ni PyYAML."""
import ast
import re
import sys

import pytest

from falsos import LAMBDAS, RAIZ, cargar

TEXTO = (RAIZ / "cloud" / "template.yaml").read_text(encoding="utf-8")

LAMBDAS_FIJAS = {
    "fogguard-procesa-lecturas": "procesa_lecturas",
    "fogguard-api": "api",
    "fogguard-reporte-diario": "reporte_diario",
    "fogguard-decision-nube": "decision_nube",
    "fogguard-mlops-entrenar": "mlops_entrenar",
    "fogguard-mlops-evaluar": "mlops_evaluar",
    "fogguard-mlops-desplegar": "mlops_desplegar",
    "fogguard-mlops-avisar": "mlops_avisar",
}
LAMBDA_RESPALDO = {"fogguard-ingesta-iot": "ingesta_iot"}  # Solo con ModoReglasIot=lambda


def recursos() -> dict[str, str]:
    """{id lógico: bloque de texto} de la sección Resources."""
    seccion = TEXTO.split("\nResources:\n", 1)[1].split("\nOutputs:\n", 1)[0]
    bloques = {}
    for bloque in re.split(r"(?m)^  (?=[A-Za-z0-9]+:\s*$)", seccion):
        m = re.match(r"([A-Za-z0-9]+):\s*\n", bloque)
        if m:
            bloques[m.group(1)] = bloque
    return bloques


def funciones() -> dict[str, dict]:
    """{id lógico: {nombre, carpeta, condicion}} de cada AWS::Lambda::Function."""
    salida = {}
    for logico, bloque in recursos().items():
        if "Type: AWS::Lambda::Function\n" not in bloque:
            continue
        salida[logico] = {
            "nombre": re.search(r"FunctionName: (\S+)", bloque).group(1),
            "carpeta": re.search(r"Code: lambdas/(\w+)/", bloque).group(1),
            "condicion": (re.search(r"(?m)^    Condition: (\w+)", bloque) or [None, None])[1],
        }
    return salida


def test_exactamente_las_8_lambdas_mas_la_de_respaldo():
    por_nombre = {f["nombre"]: f for f in funciones().values()}
    assert set(por_nombre) == set(LAMBDAS_FIJAS) | set(LAMBDA_RESPALDO)
    for nombre, carpeta in LAMBDAS_FIJAS.items():
        assert por_nombre[nombre]["carpeta"] == carpeta
        assert por_nombre[nombre]["condicion"] is None, f"{nombre} no debe ser condicional"
    assert por_nombre["fogguard-ingesta-iot"]["condicion"] == "ReglasConLambda"


def test_carpetas_de_lambdas_coinciden_con_la_plantilla():
    en_disco = {p.name for p in LAMBDAS.iterdir() if (p / "app.py").is_file()}
    assert en_disco == set(LAMBDAS_FIJAS.values()) | set(LAMBDA_RESPALDO.values())


def test_cada_task_de_la_maquina_llama_a_una_accion_de_su_lambda():
    bloque = recursos()["MaquinaMlops"]
    sustituciones = dict(re.findall(r"(?m)^        (\w+): !GetAtt (\w+)\.Arn", bloque))
    tasks = re.findall(r'FunctionName: "\$\{(\w+)\}", Payload: \{accion: (\w+)', bloque)
    # Entrenar, Evaluar, Desplegar y los 2 avisos
    assert len(tasks) == 5
    por_logico = funciones()
    usadas: dict[str, set] = {}
    for sustitucion, accion in tasks:
        carpeta = por_logico[sustituciones[sustitucion]]["carpeta"]
        assert accion in cargar(carpeta).ACCIONES, f"{carpeta} no atiende la acción {accion}"
        usadas.setdefault(carpeta, set()).add(accion)
    # Las 4 Lambdas de MLOps se usan y ninguna acción queda sin estado que la llame
    assert set(usadas) == {"mlops_entrenar", "mlops_evaluar", "mlops_desplegar", "mlops_avisar"}
    for carpeta, acciones in usadas.items():
        assert acciones == set(cargar(carpeta).ACCIONES), carpeta


def test_estados_de_la_maquina():
    bloque = recursos()["MaquinaMlops"]
    for estado in ("Entrenar", "HayDatos", "SinDatos", "Evaluar", "EsMejor", "Desplegar",
                   "AvisarOk", "AvisarDescartado"):
        assert re.search(rf"(?m)^          {estado}:$", bloque), estado
    # Sin datos suficientes la ejecución termina bien y espera a la próxima
    assert "{Variable: $.entrenado, BooleanEquals: true, Next: Evaluar}" in bloque
    assert "Type: Succeed" in bloque
    assert "Canary" not in bloque and "Revertir" not in bloque


def test_reentreno_configurable_cada_hora_por_defecto():
    assert "Default: rate(1 hour)" in bloque_de(seccion("Parameters"), "FrecuenciaReentreno")
    assert "ScheduleExpression: !Ref FrecuenciaReentreno" in recursos()["ReglaMlopsSemanal"]
    assert "MIN_VENTANAS: !Ref MinVentanasReales" in recursos()["MlopsEntrenar"]


def test_ec2_del_plan_b_condicionales_y_things_fijos():
    r = recursos()
    for logico in ("PlantillaLanzamiento", "EipFogA", "EipFogB", "InterfazFogA", "InterfazFogB",
                   "AsociacionEipFogA", "AsociacionEipFogB", "FogA", "FogB", "Simulador"):
        assert "    Condition: CrearEc2Cond\n" in r[logico], logico
    for logico in ("ThingFogA", "ThingFogB", "PoliticaIotFog"):
        assert "Condition:" not in r[logico], logico
    assert 'Default: "true"' in bloque_de(seccion("Parameters"), "CrearEc2")


def test_reglas_iot_del_fog_local():
    r = recursos()
    assert "SELECT *, timestamp() AS t_iot_recibe FROM 'fogguard/+/decision/solicitud'" in r["ReglaDecision"]
    assert "FunctionArn: !GetAtt DecisionNube.Arn" in r["ReglaDecision"]
    assert "rule/fogguard_decision" in r["PermisoIotDecision"]
    assert "Key: 'trafico/dt=" in r["ReglaTrafico"]
    metricas = r["ReglaMetricas"]
    assert metricas.count("CloudwatchMetric:") == 10  # Límite de 10 acciones por regla
    for m in ("Heartbeat", "LatenciaEsp32Ms", "LatenciaNubeMs", "TraficoAnomalo"):
        assert f'MetricName: {m}, ' in metricas and f'MetricValue: "${{{m}}}"' in metricas
    assert "MetricName: Heartbeat" in r["AlarmaFogSinReportar"]
    assert "AlarmaFogBSinReportar" not in r


def _modulos_importados(archivo) -> set[str]:
    arbol = ast.parse(archivo.read_text(encoding="utf-8"))
    nombres = set()
    for nodo in ast.walk(arbol):
        if isinstance(nodo, ast.Import):
            nombres |= {a.name.split(".")[0] for a in nodo.names}
        elif isinstance(nodo, ast.ImportFrom) and nodo.level == 0 and nodo.module:
            nombres.add(nodo.module.split(".")[0])
    return nombres


@pytest.mark.parametrize("carpeta", sorted({*LAMBDAS_FIJAS.values(), *LAMBDA_RESPALDO.values()}))
def test_cada_lambda_trae_los_modulos_que_importa(carpeta):
    # boto3 viene en el runtime; scikit-learn, numpy y joblib, en la capa fogguard-sklearn
    externos_permitidos = {"boto3", "botocore", "__future__", "sklearn", "numpy", "joblib"}
    for archivo in (LAMBDAS / carpeta).glob("*.py"):
        for modulo in _modulos_importados(archivo):
            if modulo in sys.stdlib_module_names or modulo in externos_permitidos:
                continue
            assert (LAMBDAS / carpeta / f"{modulo}.py").is_file(), \
                f"{carpeta}/{archivo.name} importa {modulo}, que no está en la carpeta"


def test_reporte_usa_gemini_con_la_key_en_ssm():
    bloque = recursos()["ReporteDiario"]
    assert "GEMINI_PARAM: /fogguard/gemini_api_key" in bloque
    assert "GEMINI_MODELO: !Ref GeminiModelo" in bloque
    assert not re.search(r"(?i)bedrock", TEXTO)
    for archivo in LAMBDAS.rglob("*.py"):
        codigo = archivo.read_text(encoding="utf-8")
        assert not re.search(r"bedrock-runtime|BEDROCK_|\.converse\(", codigo), archivo


EXCLUIR = {".git", "local", "secretos", "__pycache__", "node_modules", "venv", ".venv"}
PATRON_KEY_GOOGLE = re.compile(r"AIza[0-9A-Za-z_\-]{35}")


def test_no_hay_api_keys_de_google_en_el_repo():
    for archivo in RAIZ.rglob("*"):
        if not archivo.is_file() or EXCLUIR & set(archivo.relative_to(RAIZ).parts):
            continue
        try:
            texto = archivo.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        assert not PATRON_KEY_GOOGLE.search(texto), f"posible API key de Google en {archivo}"


# Dashboard en S3; CloudFront, X-Ray y Budget opcionales porque Learner Lab niega OAC
URL_S3 = "https://${BucketWeb}.s3.${AWS::Region}.amazonaws.com"


def seccion(nombre: str) -> str:
    return TEXTO.split(f"\n{nombre}:\n", 1)[1].split("\nResources:\n", 1)[0] \
        if nombre != "Outputs" else TEXTO.split("\nOutputs:\n", 1)[1]


def bloque_de(seccion_texto: str, nombre: str) -> str:
    m = re.search(rf"(?ms)^  {nombre}:\n(.*?)(?=^  \w|\Z)", seccion_texto)
    assert m, nombre
    return m.group(1)


def test_solo_el_bucket_web_es_publico():
    buckets = {k: v for k, v in recursos().items() if "Type: AWS::S3::Bucket\n" in v}
    assert set(buckets) == {"BucketDatos", "BucketModelos", "BucketConfig", "BucketWeb"}
    for nombre, bloque in buckets.items():
        if nombre == "BucketWeb":
            assert ("{BlockPublicAcls: true, BlockPublicPolicy: false, IgnorePublicAcls: true, "
                    "RestrictPublicBuckets: false}") in bloque
        else:
            assert ("{BlockPublicAcls: true, BlockPublicPolicy: true, IgnorePublicAcls: true, "
                    "RestrictPublicBuckets: true}") in bloque, nombre


def test_politica_publica_solo_lectura_y_solo_del_bucket_web():
    politica = recursos()["PoliticaBucketWeb"]
    assert "Bucket: !Ref BucketWeb" in politica
    acciones = re.findall(r"Action: (\S+)", politica)
    assert acciones == ["s3:GetObject", "s3:GetObject"]  # Allow público + Deny sin HTTPS
    assert re.findall(r"Resource: (.+)", politica) == ["!Sub arn:aws:s3:::${BucketWeb}/*"] * 2
    assert "aws:SecureTransport" in politica
    # Ningún otro recurso tiene un principal público
    for nombre, bloque in recursos().items():
        if nombre != "PoliticaBucketWeb":
            assert 'Principal: "*"' not in bloque, nombre


def test_sin_oac_y_cloudfront_opcional():
    assert "AWS::CloudFront::OriginAccessControl" not in TEXTO
    assert "OriginAccessControlId" not in TEXTO
    assert "Condition: UsarCloudFrontCond" in recursos()["Distribucion"]
    parametro = bloque_de(seccion("Parameters"), "UsarCloudFront")
    assert 'Default: "false"' in parametro
    for salida in ("DistributionId", "DashboardCloudFrontUrl"):
        assert "Condition: UsarCloudFrontCond" in bloque_de(seccion("Outputs"), salida)


def test_dashboard_url_es_el_endpoint_https_de_s3_con_index():
    url = f"{URL_S3}/index.html"
    assert f"Value: !Sub {url}" in bloque_de(seccion("Outputs"), "DashboardUrl")
    cliente = recursos()["ClienteCognito"]
    callbacks = cliente.split("CallbackURLs:", 1)[1].split("LogoutURLs:", 1)[0]
    logout = cliente.split("LogoutURLs:", 1)[1].split("ExplicitAuthFlows:", 1)[0]
    assert callbacks.count(f"!Sub {url}") == 2 and logout.count(f"!Sub {url}") == 2  # Ambas ramas del !If
    assert f'!Sub "{URL_S3}"' in recursos()["Api"]  # CORS: el origen, sin ruta
    assert f"{URL_S3}/index.html" in recursos()["GrupoUsuarios"]  # Correo de invitación


def test_xray_y_budget_opcionales():
    assert 'Default: "false"' in bloque_de(seccion("Parameters"), "ActivarXRay")
    assert 'Default: "false"' in bloque_de(seccion("Parameters"), "CrearBudget")
    assert "Mode: Active}" not in TEXTO
    assert TEXTO.count("TracingConfig: {Mode: !If [XRayCond, Active, PassThrough]}") == 9
    assert "TracingConfiguration: {Enabled: !If [XRayCond, true, false]}" in TEXTO
    assert "Condition: CrearBudgetCond" in recursos()["Presupuesto"]


# Pasarela HiveMQ, latencia de SNS y métricas de CloudWatch

def test_actualizar_no_reemplaza_la_tercera_ec2():
    r = recursos()
    # La descripción del SG y la etiqueta fogguard-nodo no cambian: cambiarlas reemplazaría la EC2
    assert "GroupDescription: FogGuard simulador - solo trafico de salida" in r["SgIot"]
    assert "{Key: fogguard-nodo, Value: simulador}" in r["Simulador"]
    assert "PrivateIpAddress: 10.0.1.20" in r["Simulador"]
    assert "{Key: Name, Value: fogguard-pasarela}" in r["Simulador"]


def test_ssh_a_la_pasarela_como_regla_aparte():
    bloque = recursos()["SgIotSsh"]
    assert "Type: AWS::EC2::SecurityGroupIngress" in bloque
    assert "GroupId: !Ref SgIot" in bloque and "CidrIp: !Ref SshCidr" in bloque
    assert "FromPort: 22" in bloque


def test_suscripcion_sns_a_la_cola_es_opcional_y_filtrada():
    r = recursos()
    bloque = r["SuscripcionLatenciaSns"]
    assert "Condition: MedirLatenciaSnsCond" in bloque and "Protocol: sqs" in bloque
    assert "FilterPolicy: {nivel: [critica]}" in bloque
    politica = r["PoliticaColaLecturas"]
    assert "Principal: {Service: sns.amazonaws.com}" in politica
    assert "aws:SourceArn: !Ref TemaAlertas" in politica


def test_ruta_metricas_con_jwt_y_variables_de_la_api():
    r = recursos()
    assert "RouteKey: GET /metricas" in r["RutaMetricas"]
    assert "AuthorizationType: JWT" in r["RutaMetricas"]
    api = r["FuncionApi"]
    for variable in ("API_ID:", "FUNCIONES:", "COLAS:", "INSTANCIAS:", "REGLAS_IOT:"):
        assert variable in api
    for nombre in LAMBDAS_FIJAS:
        assert nombre in api
    for regla in ("fogguard_resumenes", "fogguard_eventos", "fogguard_alertas_criticas"):
        assert f"RuleName: {regla}" in TEXTO and regla in api

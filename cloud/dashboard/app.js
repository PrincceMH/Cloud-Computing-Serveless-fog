// Dashboard de FogGuard: estado del fundo, sectores, fog vs. nube, SVM de la red, alertas y lecturas
"use strict";

(() => {
  const C = window.FOGGUARD_CONFIG;
  const CLAVE_TOKEN = "fogguard_id_token";
  const CLAVE_ESTADO = "fogguard_oauth_state";
  const ZONAS = ["valle", "altura"];   // Orden fijo: el color sigue a la zona
  const NODO = "fog-a";                // El fog local usa el certificado de fog-a
  const REFRESCO_MS = 5000;
  const REFRESCO_DEMO_MS = 3000;
  const FRESCO_S = 120;                // Sin noticias en 2 min, el fog o el sector se dan por caídos
  const VENTANA_ALERTA_S = 60;
  const SIN_DATOS = "sin datos";
  const ZONA_HORARIA = "America/Lima";
  const SIMULADAS = /^(sim-|atacante-|prueba-|pasarela-)/;
  const $ = (id) => document.getElementById(id);

  let token = null;
  let desfaseMs = 0;
  let graficos = {};
  let demo = null;
  let siguienteDemo = null;
  let nubeConsultada = 0;

  // Utilidades
  function aviso(texto) {
    const caja = $("aviso");
    caja.textContent = texto || "";
    caja.classList.toggle("visible", Boolean(texto));
  }

  function el(etiqueta, props = {}, hijos = []) {
    const nodo = document.createElement(etiqueta);
    for (const [k, v] of Object.entries(props)) {
      if (k === "texto") nodo.textContent = v;
      else if (k === "clase") nodo.className = v;
      else nodo.setAttribute(k, v);
    }
    for (const h of hijos) nodo.append(h);
    return nodo;
  }

  const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
  const ahora = () => Date.now() + desfaseMs;
  const msDe = (iso) => (iso ? new Date(iso).getTime() : NaN);
  const edadS = (iso) => (ahora() - msDe(iso)) / 1000;
  const hay = (v) => v !== null && v !== undefined && v !== "" && Number.isFinite(Number(v));
  const fmt = (v, dec = 1) => (hay(v) ? Number(v).toFixed(dec) : SIN_DATOS);
  const pct = (v) => (hay(v) ? `${Math.round(Number(v) * 100)} %` : SIN_DATOS);

  function fmtMs(v) {
    if (!hay(v)) return SIN_DATOS;
    const n = Number(v);
    if (n >= 1000) return `${(n / 1000).toFixed(1)} s`;
    return `${n < 10 ? n.toFixed(1) : Math.round(n)} ms`;
  }

  const hora = (ms) => new Date(ms).toLocaleTimeString("es-PE", { hour: "2-digit", minute: "2-digit", timeZone: ZONA_HORARIA });
  const horaLarga = (iso) => (iso ? new Date(iso).toLocaleTimeString("es-PE", { timeZone: ZONA_HORARIA }) : SIN_DATOS);
  const fechaHora = (iso) => (Number.isFinite(msDe(iso)) ? new Date(iso).toLocaleString("es-PE", {
    day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit", timeZone: ZONA_HORARIA }) : SIN_DATOS);

  function haceCuanto(iso) {
    const s = Math.max(0, Math.round(edadS(iso)));
    if (!Number.isFinite(s)) return SIN_DATOS;
    if (s < 60) return `hace ${s} s`;
    if (s < 3600) return `hace ${Math.round(s / 60)} min`;
    return `hace ${Math.round(s / 3600)} h`;
  }

  const NIVELES = { critica: "‼ Crítica", advertencia: "! Advertencia", ok: "✓ Normal", "sin-datos": "? Sin datos", "en-curso": "◌ En curso" };
  function insignia(nivel, texto) {
    const clase = NIVELES[nivel] ? nivel : "sin-datos";
    return el("span", { clase: `nivel ${clase}`, texto: texto || NIVELES[clase] });
  }

  function cifra(valor, unidad, rotulo) {
    const vacio = valor === SIN_DATOS;
    return el("div", { clase: "cifra" }, [
      el("div", {}, [el("span", { clase: vacio ? "valor sin-datos-txt" : "valor", texto: valor }),
        el("span", { clase: "unidad", texto: vacio ? "" : unidad })]),
      el("div", { clase: "rotulo", texto: rotulo }),
    ]);
  }

  function lista(filas) {
    const dl = el("dl", { clase: "detalles" });
    for (const [dt, dd] of filas) {
      dl.append(el("dt", { texto: dt }), el("dd", { clase: dd === SIN_DATOS ? "sin-datos-txt" : "", texto: dd }));
    }
    return dl;
  }

  function tabla(cabeceras, filas) {
    return el("table", {}, [
      el("thead", {}, [el("tr", {}, cabeceras.map((c) => el("th", { texto: c })))]),
      el("tbody", {}, filas.map((f) => el("tr", {}, f.map((v, i) => el("td", { clase: i ? "num" : "", texto: String(v ?? SIN_DATOS) }))))),
    ]);
  }

  const TIPOS = {
    fuego: "Fuego", temp_critica: "Temperatura crítica", calor_rapido: "Calor rápido", helada: "Helada",
    anomalia_temp: "Temperatura anómala", anomalia_hum: "Humedad anómala", trafico_anomalo: "Tráfico de red anómalo",
  };

  // Sesión con el Hosted UI de Cognito (response_type=token)
  function decodificarJwt(jwt) {
    const parte = jwt.split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
    const binario = atob(parte.padEnd(Math.ceil(parte.length / 4) * 4, "="));
    return JSON.parse(new TextDecoder().decode(Uint8Array.from(binario, (c) => c.charCodeAt(0))));
  }

  function datosToken(jwt) {
    try {
      const datos = decodificarJwt(jwt);
      return datos.exp * 1000 > Date.now() + 30000 ? datos : null;
    } catch {
      return null;
    }
  }

  function urlRetorno() {
    const actual = location.origin + location.pathname;
    return (C.redirectUris || []).includes(actual) ? actual : C.redirectUri;
  }

  function iniciarSesion() {
    const estado = crypto.getRandomValues(new Uint32Array(4)).join("-");
    sessionStorage.setItem(CLAVE_ESTADO, estado);
    const url = new URL(`${C.cognitoDomain}/oauth2/authorize`);
    url.searchParams.set("response_type", "token");
    url.searchParams.set("client_id", C.clientId);
    url.searchParams.set("redirect_uri", urlRetorno());
    url.searchParams.set("scope", "openid email");
    url.searchParams.set("state", estado);
    location.assign(url.toString());
  }

  function cerrarSesion() {
    sessionStorage.removeItem(CLAVE_TOKEN);
    sessionStorage.removeItem(CLAVE_ESTADO);
    const url = new URL(`${C.cognitoDomain}/logout`);
    url.searchParams.set("client_id", C.clientId);
    url.searchParams.set("logout_uri", urlRetorno());
    location.assign(url.toString());
  }

  function botonEntrar(texto) {
    aviso(texto);
    const boton = el("button", { type: "button", texto: "Iniciar sesión" });
    boton.addEventListener("click", iniciarSesion);
    $("aviso").append(" ", boton);
  }

  function obtenerToken() {
    if (location.hash.length > 1) {
      const h = new URLSearchParams(location.hash.slice(1));
      history.replaceState(null, "", location.pathname + location.search);
      const esperado = sessionStorage.getItem(CLAVE_ESTADO);
      sessionStorage.removeItem(CLAVE_ESTADO);
      if (h.get("error")) {
        botonEntrar(`Cognito devolvió un error: ${h.get("error_description") || h.get("error")}.`);
        return null;
      }
      if (h.get("id_token")) {
        if (!esperado || h.get("state") !== esperado) {
          botonEntrar("La respuesta de inicio de sesión no coincide con esta pestaña.");
          return null;
        }
        sessionStorage.setItem(CLAVE_TOKEN, h.get("id_token"));
      }
    }
    const guardado = sessionStorage.getItem(CLAVE_TOKEN);
    if (guardado && datosToken(guardado)) return guardado;
    sessionStorage.removeItem(CLAVE_TOKEN);
    iniciarSesion();
    return null;
  }

  async function api(ruta, opciones = {}) {
    if (!datosToken(token)) {
      sessionStorage.removeItem(CLAVE_TOKEN);
      iniciarSesion();
      throw new Error("La sesión expiró");
    }
    const pedido = { headers: { Authorization: `Bearer ${token}` } };
    if (opciones.method) {
      pedido.method = opciones.method;
      pedido.headers["Content-Type"] = "application/json";
      pedido.body = JSON.stringify(opciones.body || {});
    }
    const r = await fetch(`${C.apiUrl.replace(/\/$/, "")}${ruta}`, pedido);
    if (r.status === 401) {
      sessionStorage.removeItem(CLAVE_TOKEN);
      iniciarSesion();
      throw new Error("La sesión expiró");
    }
    const cuerpo = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(cuerpo.error || `HTTP ${r.status}`);
    return cuerpo;
  }

  // Bloque 1: estado del fundo
  function fogLocal(estado) {
    const nodos = estado.nodos || [];
    return nodos.find((n) => n.nodo === NODO) || nodos.sort((a, b) => msDe(b.ts) - msDe(a.ts))[0] || null;
  }

  function esp32De(fog) {
    if (!fog) return null;
    const ids = [...(fog.metricas?.atiende || []), ...Object.keys(fog.estaciones_estado || {})];
    const id = ids.find((e) => !SIMULADAS.test(String(e)));
    if (!id) return null;
    const info = fog.estaciones_estado?.[id] || {};
    const edad = hay(info.hace_s) ? Number(info.hace_s) + edadS(fog.ts) : edadS(fog.ts);
    return { id, enLinea: edad <= FRESCO_S && info.estado !== "offline", edad };
  }

  function tarjetaEstado(titulo, nivel, textoNivel, filas) {
    return el("article", { clase: "tarjeta" }, [
      el("div", { clase: "cabecera" }, [el("h3", { texto: titulo }), insignia(nivel, textoNivel)]), lista(filas)]);
  }

  function alarmaFog(estado) {
    return (estado.alarmas?.alarmas || []).find((a) => a.nombre === "fogguard-fog-sin-reportar") || null;
  }

  function pintarEstado(estado) {
    const fog = fogLocal(estado);
    const fogVivo = fog && edadS(fog.ts) <= FRESCO_S;
    const esp = esp32De(fog);
    const alarma = alarmaFog(estado);
    $("estadoFundo").replaceChildren(
      tarjetaEstado("Fog local (laptop)", fog ? (fogVivo ? "ok" : "critica") : "sin-datos",
        fog ? (fogVivo ? "✓ Reportando" : "✗ Sin reportar") : null, [
          ["Último reporte", fog ? `${fechaHora(fog.ts)} (${haceCuanto(fog.ts)})` : SIN_DATOS],
          ["Conexión con AWS", fog ? (fog.aws_conectado ? "IoT Core conectado" : "sin conexión (guarda en el buffer)") : SIN_DATOS],
          ["Versión", fog?.codigo || SIN_DATOS],
        ]),
      tarjetaEstado("Nube (AWS)", alarma ? (alarma.estado === "ALARM" ? "critica" : "ok") : "ok",
        alarma?.estado === "ALARM" ? "✗ El fog dejó de reportar" : "✓ Respondiendo", [
          ["API y DynamoDB", "respondiendo"],
          ["Alarma de CloudWatch", alarma ? `${alarma.estado} desde ${fechaHora(alarma.desde)}` : SIN_DATOS],
          ["Ingesta SQS → Lambda", estado.mapeo_sqs?.estado || SIN_DATOS],
        ]),
      tarjetaEstado("ESP32", esp ? (esp.enLinea ? "ok" : "critica") : "sin-datos",
        esp ? (esp.enLinea ? "✓ En línea" : "✗ Sin datos recientes") : null, [
          ["Estación", esp?.id || SIN_DATOS],
          ["Último dato", esp ? haceCuanto(new Date(ahora() - esp.edad * 1000).toISOString()) : SIN_DATOS],
          ["Ruta", esp ? "WiFi → broker del fog local (puerto 1883)" : SIN_DATOS],
        ]),
    );
  }

  // Bloque 2: sectores con sus actuadores
  const ACTUADORES = [
    { clave: "normal", nombre: "Normal", icono: "●", color: "ok" },
    { clave: "rociadores", nombre: "Rociadores", icono: "☂", color: "critica" },
    { clave: "ventilacion", nombre: "Ventilación", icono: "✣", color: "advertencia" },
    { clave: "deshumidificador", nombre: "Deshumid.", icono: "◍", color: "advertencia" },
  ];

  function nivelSector(zona, u, eventos) {
    if (!u || edadS(u.ts) > FRESCO_S) return "sin-datos";
    if (Number(u.llama_max) === 1) return "critica";
    const recientes = eventos.filter((e) => e.zona === zona && edadS(e.ts) <= VENTANA_ALERTA_S);
    if (recientes.some((e) => e.nivel === "critica")) return "critica";
    if (recientes.some((e) => e.nivel === "advertencia")) return "advertencia";
    return "ok";
  }

  function pintarSectores(estado, eventos) {
    const porZona = Object.fromEntries((estado.zonas || []).map((z) => [z.zona, z]));
    $("sectores").replaceChildren(...ZONAS.map((zona) => {
      const u = porZona[zona];
      const fresco = u && edadS(u.ts) <= FRESCO_S;
      const act = fresco ? u.actuadores : null;
      const estados = act ? { ...act, normal: ["rociadores", "ventilacion", "deshumidificador"].every((k) => Number(act[k]) === 0) ? 1 : 0 } : null;
      return el("article", { clase: "tarjeta", "aria-label": `Sector ${zona}` }, [
        el("div", { clase: "cabecera" }, [
          el("span", { clase: "muestra", style: `background:${css(`--serie-${zona}`)}` }),
          el("h3", { texto: zona === "valle" ? "Valle" : "Altura" }), insignia(nivelSector(zona, u, eventos))]),
        el("div", { clase: "cifras" }, [
          cifra(fresco ? fmt(u.temp_avg) : SIN_DATOS, "°C", "temperatura"),
          cifra(fresco ? fmt(u.hum_avg, 0) : SIN_DATOS, "%", "humedad"),
          cifra(fresco ? (Number(u.llama_max) === 1 ? "sí" : "no") : SIN_DATOS, "", "llama"),
        ]),
        el("div", { clase: "actuadores" }, ACTUADORES.map((a) => {
          const encendido = estados && Number(estados[a.clave]) === 1;
          return el("div", { clase: `actuador${encendido ? ` on ${a.color}` : ""}`, title: `${a.nombre}: ${estados ? (encendido ? "encendido" : "apagado") : SIN_DATOS}` }, [
            el("span", { clase: "icono", texto: a.icono }), el("span", { texto: a.nombre }),
            el("span", { texto: estados ? (encendido ? "encendido" : "apagado") : SIN_DATOS })]);
        })),
        el("p", { clase: "sub", texto: u ? `Último resumen ${haceCuanto(u.ts)}` : "Todavía no llegan datos de este sector." }),
      ]);
    }));
  }

  // Bloque 3: fog local vs. nube
  function opcionesBase(unidad) {
    const tinta = css("--tinta-2");
    return {
      responsive: true, maintainAspectRatio: false, animation: false,
      interaction: { mode: "index", intersect: false },
      plugins: { legend: { labels: { color: css("--tinta"), boxWidth: 12 } },
        tooltip: { callbacks: { label: (c) => `${c.dataset.label}: ${Number(c.parsed.y ?? c.parsed.x).toFixed(1)} ${unidad}` } } },
      scales: {
        x: { ticks: { color: tinta }, grid: { color: css("--rejilla") } },
        y: { ticks: { color: tinta }, grid: { color: css("--rejilla") } },
      },
    };
  }

  function pintarLatencia(fog) {
    const c = fog?.comparacion || {};
    const local = hay(c.fog_ms) ? Number(c.fog_ms) : null;
    const nube = hay(c.nube_total_ms) ? Number(c.nube_total_ms) : null;
    let frase = "sin datos: el ESP32 todavía no reporta su latencia o la nube no respondió";
    if (local !== null && nube !== null) {
      frase = `El fog local responde en ${fmtMs(local)}; por la nube tardaría ${fmtMs(nube)} (${(nube / Math.max(local, 0.1)).toFixed(0)} veces más).`;
    } else if (local !== null) frase = `El fog local responde en ${fmtMs(local)}; la nube todavía no tiene muestras.`;
    $("fraseLatencia").textContent = frase;
    const datos = [local, nube];
    if (!graficos.latencia) {
      const opciones = opcionesBase("ms");
      opciones.indexAxis = "y";
      opciones.plugins.legend.display = false;
      opciones.scales.x.beginAtZero = true;
      opciones.scales.x.title = { display: true, text: "ms (ida y vuelta ESP32 → decisión → ESP32)", color: css("--tinta-2") };
      graficos.latencia = new Chart($("graficoLatencia"), {
        type: "bar", options: opciones,
        data: { labels: ["Fog local", "Nube (AWS)"], datasets: [{ label: "Tiempo de respuesta", data: datos,
          backgroundColor: [css("--estado-ok"), css("--tinta-2")], borderRadius: 4, barThickness: 22 }] },
      });
    } else {
      graficos.latencia.data.datasets[0].data = datos;
      graficos.latencia.update();
    }
    const saltos = c.ultima_nube?.saltos || [];
    const filas = [];
    if (local !== null) filas.push(["ESP32 → fog local → ESP32 (medido por el ESP32)", local]);
    if (hay(c.fog_decision_ms)) filas.push(["Decisión dentro del fog", c.fog_decision_ms]);
    for (const s of saltos) filas.push([s.salto, s.ms]);
    if (hay(c.ultima_nube?.ida_vuelta_ms)) filas.push(["Total fog → nube → fog", c.ultima_nube.ida_vuelta_ms]);
    $("saltos").replaceChildren(...(filas.length ? filas.map(([n, v]) =>
      el("li", {}, [el("span", { texto: n }), el("span", { clase: "ms", texto: fmtMs(v) })]))
      : [el("li", { clase: "vacio", texto: SIN_DATOS })]));
  }

  // Bloque 4: SVM de tráfico y el botón
  function ultimoModelo() {
    return (demo?.modelos || []).find((m) => m.sk !== "espera") || null;
  }

  function pintarSvm(fog) {
    const t = fog?.trafico;
    const m = fog?.modelo_svm || {};
    const met = m.metricas || {};
    const espera = (demo?.modelos || []).find((x) => x.sk === "espera");
    const reentreno = ultimoModelo();
    const vivo = t && edadS(fog.ts) <= FRESCO_S;
    $("svmEstado").replaceChildren(
      el("div", { clase: "cabecera" }, [el("h3", { texto: "Estado de la red" }),
        vivo ? insignia(t.anomalo ? "critica" : "ok", t.anomalo ? "‼ Tráfico anómalo" : "✓ Tráfico normal") : insignia("sin-datos")]),
      lista([
        ["Puntaje de anomalía", vivo && hay(t.puntaje) ? `${fmt(t.puntaje, 2)} (alerta desde 0,50)` : SIN_DATOS],
        ["Ventanas anómalas (último min)", vivo ? String(t.anomalas_min ?? 0) : SIN_DATOS],
        ["Modelo en el fog", m.version || SIN_DATOS],
        ["Entrenado", m.entrenado ? fechaHora(m.entrenado) : SIN_DATOS],
        ["Con qué datos", m.origen || SIN_DATOS],
        ["Precisión · Recall · F1", met.precision !== undefined ? `${pct(met.precision)} · ${pct(met.recall)} · ${pct(met.f1)}` : SIN_DATOS],
        ["Último reentreno", reentreno ? `${reentreno.sk}: ${reentreno.estado || SIN_DATOS}${reentreno.motivo ? ` (${reentreno.motivo})` : ""}` : SIN_DATOS],
        ["Datos para reentrenar", espera?.motivo || SIN_DATOS],
      ]),
    );
  }

  function ultimaSimulacion() {
    return (demo?.acciones || []).filter((a) => a.accion === "trafico").sort((a, b) => String(b.id).localeCompare(String(a.id)))[0] || null;
  }

  function pintarResultado() {
    const s = ultimaSimulacion();
    const boton = $("botonTrafico");
    const bloqueo = demo?.bloqueos?.trafico || 0;
    const enCurso = s && ["enviada", "en_curso"].includes(s.estado) && edadS(s.ts) < 120;
    boton.disabled = Boolean(enCurso) || bloqueo > 0;
    boton.textContent = enCurso ? "Simulando… (~45 s)" : (bloqueo > 0 ? `Espera ${bloqueo} s` : "Simular tráfico anómalo");
    if (!s) {
      $("resultadoTrafico").replaceChildren(el("p", { clase: "sub", texto: "Todavía no se ha simulado tráfico anómalo." }));
      return;
    }
    const r = s.resultado || {};
    const caja = el("div", { clase: `resultado${s.estado === "ok" ? (r.detectado ? " si" : " no") : ""}` });
    if (enCurso) caja.append(el("p", {}, [insignia("en-curso"), " ", s.detalle || "orden enviada al fog local"]));
    else if (s.estado === "error") caja.append(el("p", {}, [insignia("critica", "✗ Error"), " ", s.detalle || SIN_DATOS]));
    else if (s.estado === "enviada") caja.append(el("p", { texto: "El fog local no respondió (¿laptop apagada o sin internet?)." }));
    else {
      caja.append(el("p", { clase: "frase", texto: s.detalle || SIN_DATOS }));
      caja.append(lista([
        ["Precisión", `${pct(r.precision)} de las alarmas eran tráfico anómalo de verdad`],
        ["Recall", `${pct(r.recall)} de las ventanas anómalas fueron detectadas`],
        ["Matriz", hay(r.vp) ? `${r.vp} VP · ${r.fn} FN · ${r.fp} FP · ${r.vn} VN` : SIN_DATOS],
        ["Tráfico generado", hay(r.mensajes) ? `${r.mensajes} mensajes, ${r.conexiones} conexiones en ${r.duracion_s} s` : SIN_DATOS],
      ]));
    }
    caja.append(el("p", { clase: "sub", texto: `Simulación ${s.id} · ${fechaHora(s.ts)}` }));
    $("resultadoTrafico").replaceChildren(caja);
  }

  async function simularTrafico() {
    const boton = $("botonTrafico");
    boton.disabled = true;
    try {
      const item = await api("/demo/trafico", { method: "POST", body: {} });
      demo = demo || { acciones: [] };
      demo.acciones = [{ ...item, id: item.sk }, ...(demo.acciones || [])];
      pintarResultado();
      programarDemo(REFRESCO_DEMO_MS);
    } catch (e) {
      aviso(`No se pudo simular: ${e.message}`);
      boton.disabled = false;
    }
  }

  // Bloque 5: últimas alertas
  function pintarAlertas(eventos) {
    const ultimas = eventos.slice(0, 5);
    $("alertas").replaceChildren(...(ultimas.length ? ultimas.map((e) => el("li", {}, [
      el("span", { clase: "hora", texto: horaLarga(e.ts) }), insignia(e.nivel === "critica" ? "critica" : "advertencia",
        e.nivel === "critica" ? "‼ Crítica" : "! Aviso"),
      el("span", { texto: `${TIPOS[e.tipo] || e.tipo} en ${e.zona === "red" ? "la red" : e.zona}: ${e.mensaje || ""}${e.simulacion ? " (simulado)" : ""}` }),
    ])) : [el("li", { clase: "vacio", texto: "Sin alertas recientes." })]));
  }

  // Bloque 6: temperatura y humedad (un gráfico por magnitud, un solo eje)
  function grafico(id, unidad) {
    const opciones = opcionesBase(unidad);
    opciones.scales.x.type = "linear";
    opciones.scales.x.ticks.callback = (v) => hora(v);
    opciones.scales.x.ticks.maxTicksLimit = 6;
    return new Chart($(id), { type: "line", options: opciones, data: { datasets: ZONAS.map((z) => ({
      label: z === "valle" ? "Valle" : "Altura", data: [], borderColor: css(`--serie-${z}`), backgroundColor: css(`--serie-${z}`),
      borderWidth: 2, pointRadius: 0, pointHoverRadius: 4, tension: 0.2, spanGaps: false })) } });
  }

  function pintarLecturas(porZona) {
    graficos.temp = graficos.temp || grafico("graficoTemp", "°C");
    graficos.hum = graficos.hum || grafico("graficoHum", "%");
    ZONAS.forEach((z, i) => {
      const filas = porZona[z] || [];
      graficos.temp.data.datasets[i].data = filas.filter((f) => hay(f.temp_avg)).map((f) => ({ x: msDe(f.ts), y: Number(f.temp_avg) }));
      graficos.hum.data.datasets[i].data = filas.filter((f) => hay(f.hum_avg)).map((f) => ({ x: msDe(f.ts), y: Number(f.hum_avg) }));
    });
    graficos.temp.update();
    graficos.hum.update();
  }

  // Detalles técnicos
  function pintarTecnico(estado, fog) {
    const m = fog?.metricas || {};
    $("tecFog").replaceChildren(fog ? lista([
      ["Nodo", fog.nodo], ["Lecturas por resumen", String(m.lecturas ?? SIN_DATOS)],
      ["Alerta local (prom.)", fmtMs(m.lat_alerta_ms_avg)], ["Proceso de una lectura", fmtMs(m.lat_proceso_ms_avg)],
      ["CPU · RAM", hay(m.cpu_pct) ? `${fmt(m.cpu_pct, 0)} % · ${fmt(m.ram_pct, 0)} %` : SIN_DATOS],
      ["Cola del buffer offline", String(m.cola ?? SIN_DATOS)],
      ["Respuestas de la nube sin llegar", String(fog.comparacion?.sin_respuesta ?? SIN_DATOS)],
      ["Métricas a CloudWatch", fog.cloudwatch || SIN_DATOS],
    ]) : el("p", { clase: "vacio", texto: SIN_DATOS }));
    const al = estado.alarmas || {};
    $("tecAlarmas").replaceChildren(al.disponible ? tabla(["Alarma", "Estado"], (al.alarmas || []).map((a) => [a.nombre, a.estado]))
      : el("p", { clase: "vacio", texto: al.motivo || SIN_DATOS }));
    const modelos = demo?.modelos || [];
    $("tecModelos").replaceChildren(modelos.length ? tabla(["Versión", "Estado", "F1", "Falsas alarmas", "Minutos de datos"],
      modelos.map((x) => [x.sk, x.estado || (x.mejor === false ? "descartado" : SIN_DATOS), x.metricas ? pct(x.metricas.f1) : SIN_DATOS,
        x.metricas ? x.metricas.fp : SIN_DATOS, x.minutos_datos ?? SIN_DATOS]))
      : el("p", { clase: "vacio", texto: "Todavía no hay reentrenamientos registrados." }));
  }

  async function consultarNube() {
    if (Date.now() - nubeConsultada < 60000) return;
    nubeConsultada = Date.now();
    try {
      const d = await api("/metricas");
      if (!d.disponible) {
        $("tecNube").replaceChildren(el("p", { clase: "vacio", texto: d.motivo || SIN_DATOS }));
        return;
      }
      const filas = [];
      for (const [f, v] of Object.entries(d.lambdas || {})) filas.push([f, v.invocaciones?.valor ?? 0, v.errores?.valor ?? 0, fmtMs(v.duracion_ms?.valor)]);
      const fogCw = d.fog?.local || {};
      $("tecNube").replaceChildren(
        tabla(["Lambda", "Invocaciones", "Errores", "Duración media"], filas),
        el("h4", { texto: "Fog local en CloudWatch (vía IoT Core)" }),
        tabla(["Métrica", "Valor de la hora"], Object.entries(fogCw).map(([k, v]) => [k, v.valor ?? SIN_DATOS])),
      );
    } catch (e) {
      $("tecNube").replaceChildren(el("p", { clase: "vacio", texto: `No se pudo consultar: ${e.message}` }));
    }
  }

  // Ciclo de refresco
  async function refrescar() {
    try {
      const [estado, ev, ...zonas] = await Promise.all([
        api("/estado"), api("/eventos?limite=20"), ...ZONAS.map((z) => api(`/zonas/${z}/ultimas?limite=60`))]);
      if (estado.ahora) desfaseMs = msDe(estado.ahora) - Date.now();
      const eventos = ev.eventos || [];
      const fog = fogLocal(estado);
      pintarEstado(estado);
      pintarSectores(estado, eventos);
      pintarLatencia(fog);
      pintarSvm(fog);
      pintarAlertas(eventos);
      pintarLecturas(Object.fromEntries(ZONAS.map((z, i) => [z, zonas[i].lecturas || []])));
      if ($("tecnico").open) pintarTecnico(estado, fog);
      $("actualizado").textContent = `Actualizado ${new Date().toLocaleTimeString("es-PE", { timeZone: ZONA_HORARIA })}`;
      aviso("");
    } catch (e) {
      aviso(`No se pudo actualizar: ${e.message}`);
    }
  }

  function programarDemo(ms) {
    clearTimeout(siguienteDemo);
    siguienteDemo = setTimeout(refrescarDemo, ms);
  }

  async function refrescarDemo() {
    try {
      demo = await api("/demo");
      pintarResultado();
    } catch (e) {
      aviso(`No se pudo leer el estado de la simulación: ${e.message}`);
    }
    const s = ultimaSimulacion();
    programarDemo(s && ["enviada", "en_curso"].includes(s.estado) && edadS(s.ts) < 120 ? REFRESCO_DEMO_MS : 15000);
  }

  function iniciar() {
    if (!C || !C.apiUrl) {
      aviso("Falta config.js (lo genera deploy.sh).");
      return;
    }
    token = obtenerToken();
    if (!token) return;
    const datos = datosToken(token);
    $("usuario").textContent = datos?.email || "";
    $("salir").addEventListener("click", cerrarSesion);
    $("botonTrafico").addEventListener("click", simularTrafico);
    $("tecnico").addEventListener("toggle", () => { if ($("tecnico").open) { consultarNube(); refrescar(); } });
    if (window.Chart) Chart.defaults.font.family = getComputedStyle(document.body).fontFamily;
    refrescar();
    refrescarDemo();
    setInterval(refrescar, REFRESCO_MS);
  }

  iniciar();
})();

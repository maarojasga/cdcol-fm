// Página del cubo: mapa con los bloques calculados, visor por mes y capa, y chat con los datos.
// Habla con la API de `cdcol web` (src/cdcol_fm/chat/servidor.py): en local, en el mismo origen y
// sin sesión; desplegada, en la URL de config.js y con el token de Cognito (ADR 0006). Con
// `publico` en config.js se mira y se pregunta sin sesión; solo pedir cálculos la exige.
"use strict";

const CONFIG = window.CDCOL || {};
const PUBLICO = Boolean(CONFIG.publico);
const ZONA_INICIAL = CONFIG.zonaInicial || "macarena"; // la serie completa; si no está, la primera
const estado = {
  zonas: [], zona: null, seleccion: new Set(), conversacion: null, capas: [],
  area: null, // polígono GeoJSON en lon/lat dibujado por la persona
  dibujo: null, // { modo: "rect" | "pol", puntos: [[lon, lat], ...] } mientras se dibuja
  meses: [], // los calculados de la zona
  cerrada: 0, // cuándo se cerró el último dibujo (ms)
};
const $ = (id) => document.getElementById(id);

// --- Sesión (Cognito, flujo de código con PKCE) --------------------------------------------

const sesion = {
  get token() { return sessionStorage.getItem("cdcol-token"); },
  get vence() { return Number(sessionStorage.getItem("cdcol-vence") || 0); },
  guardar(t) {
    sessionStorage.setItem("cdcol-token", t.access_token);
    sessionStorage.setItem("cdcol-vence", String(Date.now() + (t.expires_in - 60) * 1000));
    if (t.refresh_token) sessionStorage.setItem("cdcol-refresco", t.refresh_token);
  },
  borrar() { ["cdcol-token", "cdcol-vence", "cdcol-refresco"].forEach((k) => sessionStorage.removeItem(k)); },
};
const volverA = () => location.origin + location.pathname;

function base64url(bytes) {
  return btoa(String.fromCharCode(...new Uint8Array(bytes))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

async function pedirToken(parametros) {
  const r = await fetch(`${CONFIG.cognito.dominio}/oauth2/token`, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ client_id: CONFIG.cognito.cliente, ...parametros }),
  });
  if (!r.ok) throw new Error("no se pudo iniciar sesión");
  sesion.guardar(await r.json());
}

async function entrar() {
  const verificador = base64url(crypto.getRandomValues(new Uint8Array(32)));
  const reto = base64url(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verificador)));
  sessionStorage.setItem("cdcol-verificador", verificador);
  const q = new URLSearchParams({
    response_type: "code", client_id: CONFIG.cognito.cliente, redirect_uri: volverA(),
    scope: "openid email aws.cognito.signin.user.admin",
    code_challenge_method: "S256", code_challenge: reto,
  });
  location.assign(`${CONFIG.cognito.dominio}/oauth2/authorize?${q}`);
}

// Termina el inicio de sesión si se vuelve de Cognito y renueva el token vencido. Devuelve si
// hay un token vigente, sin mandar a nadie a iniciar sesión.
async function recuperarSesion() {
  const codigo = new URLSearchParams(location.search).get("code");
  if (codigo) {
    history.replaceState(null, "", volverA());
    await pedirToken({
      grant_type: "authorization_code", code: codigo, redirect_uri: volverA(),
      code_verifier: sessionStorage.getItem("cdcol-verificador") || "",
    });
  }
  if (sesion.token && Date.now() < sesion.vence) return true;
  const refresco = sessionStorage.getItem("cdcol-refresco");
  if (refresco) {
    try {
      await pedirToken({ grant_type: "refresh_token", refresh_token: refresco });
      return true;
    } catch { /* sin sesión */ }
  }
  sesion.borrar();
  return false;
}

// Devuelve si hay sesión; si hace falta y no la hay, redirige a iniciarla (y entonces no vuelve).
async function asegurarSesion(exigida) {
  if (!CONFIG.cognito) return true;
  if (await recuperarSesion()) return true;
  if (PUBLICO && !exigida) return true; // visitante
  await entrar();
  return false;
}

const conSesion = () => Boolean(CONFIG.cognito && sesion.token);

async function api(ruta, opciones = {}, exigeSesion = false) {
  if (!(await asegurarSesion(exigeSesion))) return new Promise(() => {}); // se fue a iniciar sesión
  const cabeceras = { ...(opciones.headers || {}) };
  const conToken = conSesion();
  if (conToken) cabeceras.Authorization = `Bearer ${sesion.token}`;
  const r = await fetch(`${CONFIG.api || ""}${ruta}`, { ...opciones, headers: cabeceras });
  if (r.status === 401 && CONFIG.cognito) {
    sesion.borrar();
    // sesión vencida: se reintenta una vez como visitante. Si el pedido ya iba sin token, el
    // servidor no deja entrar visitantes (p. ej. aún no tiene CDCOL_PUBLICO): se inicia sesión
    if (PUBLICO && !exigeSesion && conToken) return api(ruta, opciones);
    await entrar();
    return new Promise(() => {});
  }
  return r;
}

function mostrarSesion() {
  if (!CONFIG.cognito) return;
  $("sesion").hidden = false;
  $("entrar").hidden = conSesion();
  $("salir").hidden = !conSesion();
}

function salir() {
  sesion.borrar();
  const q = new URLSearchParams({ client_id: CONFIG.cognito.cliente, logout_uri: volverA() });
  location.assign(`${CONFIG.cognito.dominio}/logout?${q}`);
}

const mapa = new maplibregl.Map({
  container: "mapa",
  center: [-73.8, 3.0],
  zoom: 6,
  style: {
    version: 8,
    sources: {
      osm: {
        type: "raster", tileSize: 256, maxzoom: 19,
        tiles: ["https://tile.openstreetmap.org/{z}/{x}/{y}.png"],
        attribution: "© colaboradores de OpenStreetMap",
      },
    },
    layers: [{ id: "osm", type: "raster", source: "osm" }],
  },
});
mapa.addControl(new maplibregl.NavigationControl(), "top-right");

// --- Bloques -------------------------------------------------------------------------------

function geojsonBloques(zona) {
  return {
    type: "FeatureCollection",
    features: zona.bloques.map((b) => ({
      type: "Feature",
      id: b.id,
      properties: { id: b.id, meses: b.meses.length },
      geometry: { type: "Polygon", coordinates: [[...b.esquinas, b.esquinas[0]]] },
    })),
  };
}

function pintarBloques(encuadrar = true) {
  const zona = estado.zona;
  const datos = geojsonBloques(zona);
  if (mapa.getSource("bloques")) {
    mapa.getSource("bloques").setData(datos);
  } else {
    mapa.addSource("bloques", { type: "geojson", data: datos, promoteId: "id" });
    mapa.addLayer({
      id: "bloques-relleno", type: "fill", source: "bloques",
      paint: {
        "fill-color": "#1f6f5c",
        "fill-opacity": ["case", ["boolean", ["feature-state", "elegido"], false], 0.25, 0.02],
      },
    });
    mapa.addLayer({
      id: "bloques-borde", type: "line", source: "bloques",
      paint: { "line-color": "#1f6f5c", "line-width": 1.5 },
    });
    mapa.on("click", "bloques-relleno", (e) => {
      // el clic que cierra un dibujo también llega aquí: se ignora
      if (!estado.dibujo && Date.now() - estado.cerrada > 400) alternarBloque(e.features[0].properties.id);
    });
    // el área va encima de los bloques: relleno, borde punteado y vértices mientras se dibuja
    mapa.addSource("area", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
    mapa.addLayer({
      id: "area-relleno", type: "fill", source: "area", filter: ["==", "$type", "Polygon"],
      paint: { "fill-color": "#c2410c", "fill-opacity": 0.08 },
    });
    mapa.addLayer({
      id: "area-borde", type: "line", source: "area", filter: ["!=", "$type", "Point"],
      paint: { "line-color": "#c2410c", "line-width": 2, "line-dasharray": [2, 1] },
    });
    mapa.addLayer({
      id: "area-vertices", type: "circle", source: "area", filter: ["==", "$type", "Point"],
      paint: { "circle-radius": 4, "circle-color": "#c2410c" },
    });
    mapa.on("mouseenter", "bloques-relleno", () => (mapa.getCanvas().style.cursor = "pointer"));
    mapa.on("mouseleave", "bloques-relleno", () => (mapa.getCanvas().style.cursor = ""));
  }
  if (!encuadrar) return;
  if (!zona.bloques.length) {
    mapa.fitBounds([[-79.1, -4.3], [-66.8, 13.5]], { padding: 20 }); // Colombia
    return;
  }
  const limites = new maplibregl.LngLatBounds();
  zona.bloques.forEach((b) => b.esquinas.forEach((c) => limites.extend(c)));
  mapa.fitBounds(limites, { padding: 60, maxZoom: 12 });
}

function limpiarBloques() {
  for (const b of estado.seleccion) mapa.setFeatureState({ source: "bloques", id: b }, { elegido: false });
  estado.seleccion.clear();
}

function alternarBloque(id) {
  if (estado.area) borrarArea(false);
  const elegido = !estado.seleccion.has(id);
  elegido ? estado.seleccion.add(id) : estado.seleccion.delete(id);
  mapa.setFeatureState({ source: "bloques", id }, { elegido });
  const n = estado.seleccion.size;
  $("seleccion").textContent = n
    ? `${n} bloque${n > 1 ? "s" : ""} elegido${n > 1 ? "s" : ""}: las preguntas se limitan a ${n > 1 ? "ellos" : "él"}.`
    : "Sin selección: las preguntas usan toda la zona.";
  if ($("capa").value) verCapa();
}

// --- Área dibujada -------------------------------------------------------------------------

function pintarArea(anillo, puntos = []) {
  const features = [];
  if (anillo && anillo.length >= 4) {
    features.push({ type: "Feature", geometry: { type: "Polygon", coordinates: [anillo] } });
  } else if (anillo && anillo.length >= 2) {
    features.push({ type: "Feature", geometry: { type: "LineString", coordinates: anillo } });
  }
  puntos.forEach((p) => features.push({ type: "Feature", geometry: { type: "Point", coordinates: p } }));
  mapa.getSource("area")?.setData({ type: "FeatureCollection", features });
}

function rectangulo(a, b) {
  const [x1, y1] = a, [x2, y2] = b;
  return [[x1, y1], [x2, y1], [x2, y2], [x1, y2], [x1, y1]];
}

function empezarDibujo(modo) {
  cancelarDibujo();
  estado.dibujo = { modo, puntos: [] };
  mapa.getCanvas().style.cursor = "crosshair";
  mapa.doubleClickZoom.disable();
  if (modo === "rect") mapa.dragPan.disable();
  $(modo === "rect" ? "dibujar-rect" : "dibujar-pol").setAttribute("aria-pressed", "true");
  $("seleccion").textContent = modo === "rect"
    ? "Arrastra sobre el mapa para dibujar el rectángulo (Esc cancela)."
    : "Haz clic en cada vértice; doble clic o clic en el primero cierra el polígono (Esc cancela).";
}

function cancelarDibujo() {
  if (!estado.dibujo) return;
  estado.dibujo = null;
  mapa.getCanvas().style.cursor = "";
  mapa.dragPan.enable();
  mapa.doubleClickZoom.enable();
  ["dibujar-rect", "dibujar-pol"].forEach((id) => $(id).setAttribute("aria-pressed", "false"));
  pintarArea(estado.area?.coordinates[0]);
  if (!estado.area) $("seleccion").textContent = "Dibuja un área o haz clic en los bloques para elegir dónde preguntar.";
}

async function cerrarArea(anillo) {
  estado.cerrada = Date.now();
  cancelarDibujo();
  const area = { type: "Polygon", coordinates: [anillo] };
  const datos = await resumirArea(area);
  if (!datos) {
    pintarArea(estado.area?.coordinates[0]);
    return;
  }
  limpiarBloques();
  estado.area = area;
  pintarArea(anillo);
  $("borrar-area").disabled = false;
  mostrarResumen(datos);
  if ($("capa").value) verCapa();
}

// Qué hay en el área y, en la zona nacional, el plan de lo que falta en el periodo
async function resumirArea(area) {
  const r = await api("/api/area", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ zona: estado.zona.zona, area, meses: periodo() }),
  });
  const datos = await r.json();
  if (!r.ok) {
    $("seleccion").textContent = `No se pudo usar esa área: ${datos.error}.`;
    $("plan").hidden = true;
    return null;
  }
  return datos;
}

function formatoKm2(km2) {
  const opciones = km2 < 1 ? { maximumSignificantDigits: 2 } : { maximumFractionDigits: 1 };
  return km2.toLocaleString("es-CO", opciones);
}

function mostrarResumen(datos) {
  const km2 = formatoKm2(datos.km2);
  if (datos.km2 < 0.01) {
    $("seleccion").textContent = `El área quedó muy pequeña (${km2} km², menos de una cuadra). Para un rectángulo, mantén el botón presionado y arrastra; para un polígono, separa más los vértices.`;
    $("plan").hidden = true;
    return;
  }
  const n = datos.bloques_calculados.length;
  $("seleccion").textContent = n
    ? `Área de ${km2} km²; ${n} bloque${n > 1 ? "s" : ""} con datos. Las preguntas y el visor usan solo los píxeles de adentro.`
    : `Área de ${km2} km²; todavía no hay datos calculados aquí.`;
  const plan = datos.plan;
  $("plan").hidden = !plan && !datos.plan_error;
  if (!plan) {
    $("plan-texto").textContent = datos.plan_error ? `No se puede pedir el cálculo: ${datos.plan_error}.` : "";
    $("calcular").hidden = true;
    return;
  }
  const partes = [`${plan.bloques.length} bloque${plan.bloques.length > 1 ? "s" : ""} × ${plan.meses.length} mes${plan.meses.length > 1 ? "es" : ""}:`,
    `${plan.calculados} listos`];
  if (plan.en_proceso) partes.push(`${plan.en_proceso} en proceso`);
  partes.push(`${plan.faltan} faltan`);
  let texto = partes.join(", ").replace(":,", ":") + ".";
  if (plan.faltan) {
    const e = plan.estimacion;
    texto += ` Calcularlos tarda unas ${e.horas_reloj.toLocaleString("es-CO")} h y cuesta unos ${e.usd.toLocaleString("es-CO")} USD.`;
  }
  $("plan-texto").textContent = texto;
  $("calcular").hidden = !(plan.faltan && datos.puede_calcular);
  $("calcular").disabled = false;
  // pedir cálculos gasta en AWS: los visitantes entran primero (y al volver dibujan otra vez)
  $("calcular").textContent = PUBLICO && !conSesion() ? "Entra para calcular lo que falta" : "Calcular lo que falta";
  if (plan.faltan && !datos.puede_calcular) $("plan-texto").textContent += " (Los cálculos se piden desde la página publicada en AWS.)";
}

async function refrescarPlan() {
  if (!estado.area) return;
  const datos = await resumirArea(estado.area);
  if (datos) mostrarResumen(datos);
}

async function calcular() {
  if (!estado.area) return;
  $("calcular").disabled = true;
  const r = await api("/api/pedidos", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ zona: estado.zona.zona, area: estado.area, meses: periodo() }),
  }, true);
  const datos = await r.json();
  if (!r.ok) {
    $("calcular").disabled = false;
    $("plan-texto").textContent = `No se pudo pedir: ${datos.error}.`;
    return;
  }
  $("plan-texto").textContent = `Pedido enviado: ${datos.trabajos.length} trabajo${datos.trabajos.length > 1 ? "s" : ""}. Sigue su estado en "Mis pedidos"; cuando termine, los bloques aparecen en el mapa.`;
  $("calcular").hidden = true;
  cargarPedidos();
}

function borrarArea(refrescar = true) {
  estado.area = null;
  pintarArea(null);
  $("borrar-area").disabled = true;
  $("plan").hidden = true;
  $("seleccion").textContent = "Sin selección: las preguntas usan toda la zona.";
  if (refrescar && $("capa").value) verCapa();
}

// --- Mis pedidos ---------------------------------------------------------------------------

let reloj = null;
const ETIQUETA = { "en proceso": "en proceso", listo: "listo", "con fallas": "con fallas", "nada que calcular": "sin trabajos" };

async function cargarPedidos() {
  if (PUBLICO && !conSesion()) return; // los pedidos son de cada usuario
  const r = await api("/api/pedidos");
  if (!r.ok) return;
  const pedidos = await r.json();
  $("panel-pedidos").hidden = !pedidos.length;
  const antes = estado.pedidosListos || new Set();
  const listos = new Set(pedidos.filter((p) => p.estado === "listo").map((p) => p.id));
  $("lista-pedidos").replaceChildren(...pedidos.map((p) => {
    const li = document.createElement("li");
    const meses = p.meses.length > 1 ? `${p.meses[0]} a ${p.meses[p.meses.length - 1]}` : p.meses[0];
    const clase = p.estado === "listo" ? "estado-listo" : p.estado === "con fallas" ? "estado-fallas" : "";
    li.innerHTML = `${escapar(p.creado.slice(0, 16).replace("T", " "))} · ${p.bloques.length} bloque(s), ${escapar(meses)} · <span class="${clase}">${escapar(ETIQUETA[p.estado] || p.estado || "enviado")}</span>`;
    return li;
  }));
  // un pedido que acaba de terminar trae bloques nuevos: se recarga la lista de zonas
  if ([...listos].some((id) => !antes.has(id)) && estado.pedidosListos) await recargarZonas();
  estado.pedidosListos = listos;
  clearTimeout(reloj);
  if (pedidos.some((p) => p.estado === "en proceso")) reloj = setTimeout(cargarPedidos, 60_000);
}

async function recargarZonas() {
  const r = await api("/api/zonas");
  if (!r.ok) return;
  estado.zonas = await r.json();
  const actual = estado.zona?.zona;
  estado.zona = estado.zonas.find((z) => z.zona === actual) || estado.zonas[0];
  pintarBloques(false);
  refrescarPlan();
}

const cerca = (a, b) => {
  const pa = mapa.project(a), pb = mapa.project(b);
  return Math.hypot(pa.x - pb.x, pa.y - pb.y) < 10;
};

mapa.on("mousedown", (e) => {
  const d = estado.dibujo;
  if (d?.modo === "rect") d.puntos = [e.lngLat.toArray()];
});
mapa.on("mousemove", (e) => {
  const d = estado.dibujo;
  if (!d || !d.puntos.length) return;
  const aqui = e.lngLat.toArray();
  if (d.modo === "rect") pintarArea(rectangulo(d.puntos[0], aqui));
  else pintarArea([...d.puntos, aqui], d.puntos);
});
mapa.on("mouseup", (e) => {
  const d = estado.dibujo;
  if (d?.modo !== "rect" || !d.puntos.length) return;
  const inicio = d.puntos[0], fin = e.lngLat.toArray();
  if (cerca(inicio, fin)) { d.puntos = []; return; } // un clic, no un arrastre
  cerrarArea(rectangulo(inicio, fin));
});
mapa.on("click", (e) => {
  const d = estado.dibujo;
  if (d?.modo !== "pol") return;
  const p = e.lngLat.toArray();
  if (d.puntos.length >= 3 && cerca(p, d.puntos[0])) return cerrarArea([...d.puntos, d.puntos[0]]);
  if (!d.puntos.length || !cerca(p, d.puntos[d.puntos.length - 1])) d.puntos.push(p);
  pintarArea(d.puntos, d.puntos);
});
mapa.on("dblclick", (e) => {
  const d = estado.dibujo;
  if (d?.modo !== "pol" || d.puntos.length < 3) return;
  e.preventDefault();
  cerrarArea([...d.puntos, d.puntos[0]]);
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") cancelarDibujo();
});

// --- Zona, periodo, mes y capa -------------------------------------------------------------

function elegirZona(id) {
  estado.zona = estado.zonas.find((z) => z.zona === id);
  cancelarDibujo();
  limpiarBloques();
  estado.area = null;
  pintarArea(null);
  $("borrar-area").disabled = true;
  $("plan").hidden = true;
  const calculados = [...new Set(estado.zona.bloques.flatMap((b) => b.meses))].sort();
  // en la zona nacional se puede elegir cualquier mes, esté calculado o no
  estado.meses = estado.zona.meses_posibles || calculados;
  const opciones = () => estado.meses.map((m) => new Option(m, m));
  $("desde").replaceChildren(...opciones());
  $("hasta").replaceChildren(...opciones());
  const rango = calculados.length ? calculados : estado.meses.slice(-12);
  $("desde").value = rango[0];
  $("hasta").value = rango[rango.length - 1];
  ajustarPeriodo();
  $("seleccion").textContent = "Dibuja un área o haz clic en los bloques para elegir dónde preguntar.";
  // una zona solo óptica (ard_s2_mensual) no tiene capas de radar
  for (const o of $("capa").options) {
    if (o.value === "vv" || o.value === "vh") o.disabled = estado.zona.radar === false;
  }
  if ($("capa").selectedOptions[0]?.disabled) $("capa").value = "";
  $("explicar").disabled = !$("capa").value;
  pintarBloques();
  quitarCapas();
}

// El visor solo recorre los meses del periodo
function ajustarPeriodo(cambio) {
  if ($("desde").value > $("hasta").value) {
    if (cambio === "hasta") $("desde").value = $("hasta").value;
    else $("hasta").value = $("desde").value;
  }
  const actual = $("mes").value;
  const enPeriodo = estado.meses.filter((m) => m >= $("desde").value && m <= $("hasta").value);
  $("mes").replaceChildren(...enPeriodo.map((m) => new Option(m, m)));
  $("mes").value = enPeriodo.includes(actual) ? actual : enPeriodo[0];
  marcarFlechas();
}

function marcarFlechas() {
  const i = $("mes").selectedIndex, n = $("mes").options.length;
  $("mes-ant").disabled = i <= 0;
  $("mes-sig").disabled = i >= n - 1;
}

function moverMes(paso) {
  const i = $("mes").selectedIndex + paso;
  if (i < 0 || i >= $("mes").options.length) return;
  $("mes").selectedIndex = i;
  marcarFlechas();
  if ($("capa").value) verCapa();
}

function periodo() {
  return { desde: $("desde").value, hasta: $("hasta").value };
}

function quitarCapas() {
  for (const id of estado.capas) {
    if (mapa.getLayer(id)) mapa.removeLayer(id);
    if (mapa.getSource(id)) mapa.removeSource(id);
  }
  estado.capas = [];
  $("leyenda").hidden = true;
}

function mostrarFiguraMapa(figura) {
  quitarCapas();
  figura.piezas.forEach((p, i) => {
    const id = `capa-${i}`;
    mapa.addSource(id, { type: "image", url: p.url || `/api/imagen/${p.imagen}`, coordinates: p.esquinas });
    mapa.addLayer({ id, type: "raster", source: id, paint: { "raster-opacity": 0.9 } }, "bloques-relleno");
    estado.capas.push(id);
  });
  const detalle = figura.resolucion_m
    ? ` · ${figura.resolucion_m} m por píxel${figura.resolucion_m > 10 ? " (elige 4 bloques o menos, o dibuja un área chica, para ver 10 m)" : ""}`
    : "";
  $("leyenda").textContent = `${figura.mes} · ${figura.leyenda}${detalle}`;
  $("leyenda").hidden = false;
  if ([...$("mes").options].some((o) => o.value === figura.mes)) $("mes").value = figura.mes;
  marcarFlechas();
  $("capa").value = [...$("capa").options].some((o) => o.value === figura.capa) ? figura.capa : "";
  $("explicar").disabled = !$("capa").value;
}

async function verCapa() {
  const capa = $("capa").value;
  if (!capa) return quitarCapas();
  const r = await api("/api/mapa", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      zona: estado.zona.zona, capa, mes: $("mes").value,
      bloques: [...estado.seleccion], area: estado.area,
    }),
  });
  const datos = await r.json();
  if (!r.ok) return agregarError(datos.error);
  mostrarFiguraMapa(datos);
}

// --- Chat ----------------------------------------------------------------------------------

function escapar(texto) {
  const d = document.createElement("div");
  d.textContent = texto;
  return d.innerHTML;
}

// Markdown mínimo: párrafos, viñetas y negritas. Se escapa antes de dar formato.
function formatear(texto) {
  const negrita = (s) => escapar(s).replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
  return texto.split(/\n{2,}/).map((bloque) => {
    const lineas = bloque.split("\n");
    if (lineas.every((l) => /^\s*[-•*]\s+/.test(l))) {
      return `<ul>${lineas.map((l) => `<li>${negrita(l.replace(/^\s*[-•*]\s+/, ""))}</li>`).join("")}</ul>`;
    }
    return `<p>${lineas.map(negrita).join("<br>")}</p>`;
  }).join("");
}

function grafico(figura) {
  const puntos = figura.puntos.filter((p) => p.p50 !== null && p.p50 !== undefined);
  if (puntos.length < 2) return null;
  const W = 400, H = 150, m = { i: 40, d: 10, s: 10, b: 28 };
  const valores = puntos.flatMap((p) => [p.p10, p.p50, p.p90]).filter((v) => v !== null && v !== undefined);
  let min = Math.min(...valores), max = Math.max(...valores);
  if (min === max) { min -= 1; max += 1; }
  const x = (i) => m.i + (i * (W - m.i - m.d)) / (puntos.length - 1);
  const y = (v) => H - m.b - ((v - min) * (H - m.s - m.b)) / (max - min);
  const conBanda = puntos.every((p) => p.p10 !== undefined && p.p10 !== null);
  const banda = conBanda
    ? `<path d="M${puntos.map((p, i) => `${x(i)},${y(p.p90)}`).join("L")}L${puntos.map((p, i) => `${x(i)},${y(p.p10)}`).reverse().join("L")}Z" fill="var(--acento)" opacity="0.15"/>`
    : "";
  const linea = `<path d="M${puntos.map((p, i) => `${x(i)},${y(p.p50)}`).join("L")}" fill="none" stroke="var(--acento)" stroke-width="2"/>`;
  const marcas = puntos.map((p, i) => `<circle cx="${x(i)}" cy="${y(p.p50)}" r="3" fill="var(--acento)"><title>${p.mes}: ${p.p50}</title></circle>`).join("");
  const paso = Math.ceil(puntos.length / 6);
  const ejeX = puntos.map((p, i) => (i % paso ? "" : `<text x="${x(i)}" y="${H - 8}" font-size="10" text-anchor="middle" fill="currentColor">${p.mes}</text>`)).join("");
  const ejeY = [min, max].map((v) => `<text x="${m.i - 4}" y="${y(v) + 3}" font-size="10" text-anchor="end" fill="currentColor">${Number(v.toPrecision(3))}</text>`).join("");
  const div = document.createElement("div");
  div.className = "grafico";
  div.innerHTML = `<div class="titulo">${escapar(figura.variable)}${figura.unidad ? ` (${escapar(figura.unidad)})` : ""} por mes${conBanda ? " · línea: mediana; banda: p10–p90" : ""}</div>
    <svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Serie de ${escapar(figura.variable)}">${banda}${linea}${marcas}${ejeX}${ejeY}</svg>`;
  return div;
}

function agregar(clase, html) {
  const div = document.createElement("div");
  div.className = `msg ${clase}`;
  if (html !== undefined) div.innerHTML = html;
  $("mensajes").append(div);
  $("mensajes").scrollTop = $("mensajes").scrollHeight;
  return div;
}

function agregarError(texto) {
  agregar("error", escapar(`No se pudo: ${texto}`));
}

function agregarRespuesta(r) {
  const div = agregar("asistente", formatear(r.texto || "(sin texto)"));
  for (const f of r.figuras) {
    if (f.tipo === "serie") {
      const g = grafico(f);
      if (g) div.append(g);
    } else if (f.tipo === "mapa") {
      mostrarFiguraMapa(f);
      const nota = document.createElement("p");
      nota.className = "nota";
      nota.textContent = `En el mapa: ${f.capa}, ${f.mes}.`;
      div.append(nota);
    }
  }
  if (r.pasos.length) {
    const det = document.createElement("details");
    det.innerHTML = `<summary>Datos usados (${r.pasos.length} consulta${r.pasos.length > 1 ? "s" : ""})</summary>`;
    const pre = document.createElement("pre");
    pre.textContent = r.pasos.map((p) => `${p.error ? "✗ " : ""}${p.herramienta} ${JSON.stringify(p.entrada)}\n${JSON.stringify(p.salida, null, 1)}`).join("\n\n");
    det.append(pre);
    div.append(det);
  }
}

// Lo que muestra el visor: la capa y el mes en pantalla (o null si no hay capa)
function visor() {
  return $("capa").value ? { capa: $("capa").value, mes: $("mes").value } : null;
}

// Explicación de la imagen en pantalla: solo con el mes que se ve
function explicarImagen() {
  const v = visor();
  if (!v) return;
  const nombre = $("capa").selectedOptions[0].textContent;
  preguntar(`¿Qué estoy viendo? ${nombre}, ${v.mes}.`, { soloMes: true });
}

async function preguntar(texto, opciones = {}) {
  document.querySelector(".bienvenida")?.remove();
  agregar("usuario", escapar(texto));
  const espera = agregar("esperando", "Consultando los datos…");
  $("enviar").disabled = true;
  try {
    const r = await api("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        conversacion: estado.conversacion,
        zona: estado.zona?.zona,
        bloques: [...estado.seleccion],
        area: estado.area,
        meses: opciones.soloMes ? { desde: $("mes").value, hasta: $("mes").value } : periodo(),
        visor: visor(),
        pregunta: texto,
      }),
    });
    const datos = await r.json();
    espera.remove();
    if (!r.ok) return agregarError(datos.error);
    estado.conversacion = datos.conversacion;
    agregarRespuesta(datos);
  } catch (e) {
    espera.remove();
    agregarError(e.message);
  } finally {
    $("enviar").disabled = false;
    $("pregunta").focus();
  }
}

// --- Arranque ------------------------------------------------------------------------------

$("formulario").addEventListener("submit", (e) => {
  e.preventDefault();
  const texto = $("pregunta").value.trim();
  if (!texto || $("enviar").disabled) return;
  $("pregunta").value = "";
  preguntar(texto);
});
$("pregunta").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    $("formulario").requestSubmit();
  }
});
$("sugerencias").addEventListener("click", (e) => {
  if (e.target.tagName === "BUTTON") preguntar(e.target.textContent);
});
$("zona").addEventListener("change", (e) => elegirZona(e.target.value));
$("mes").addEventListener("change", () => {
  marcarFlechas();
  if ($("capa").value) verCapa();
});
$("mes-ant").addEventListener("click", () => moverMes(-1));
$("mes-sig").addEventListener("click", () => moverMes(1));
$("desde").addEventListener("change", () => { ajustarPeriodo("desde"); refrescarPlan(); if ($("capa").value) verCapa(); });
$("hasta").addEventListener("change", () => { ajustarPeriodo("hasta"); refrescarPlan(); if ($("capa").value) verCapa(); });
$("calcular").addEventListener("click", calcular);
$("dibujar-rect").addEventListener("click", () => empezarDibujo("rect"));
$("dibujar-pol").addEventListener("click", () => empezarDibujo("pol"));
$("borrar-area").addEventListener("click", () => borrarArea());
$("capa").addEventListener("change", async () => {
  $("explicar").disabled = !$("capa").value;
  await verCapa();
  // al elegir una capa, el chat explica qué es y qué muestra ese mes
  if ($("capa").value && !$("enviar").disabled) explicarImagen();
});
$("explicar").addEventListener("click", explicarImagen);

mapa.on("load", async () => {
  if (CONFIG.cognito) {
    $("salir").addEventListener("click", salir);
    $("entrar").addEventListener("click", entrar);
  }
  const r = await api("/api/zonas");
  mostrarSesion();
  if (!r.ok) return agregarError((await r.json()).error);
  estado.zonas = await r.json();
  if (!estado.zonas.length) return agregarError("no hay zonas con datos");
  const nombre = (z) => (z.por_pedido ? `${z.zona} (todo el país)` : z.zona);
  $("zona").replaceChildren(...estado.zonas.map((z) => new Option(nombre(z), z.zona)));
  const inicial = estado.zonas.find((z) => z.zona === ZONA_INICIAL) || estado.zonas[0];
  $("zona").value = inicial.zona;
  elegirZona(inicial.zona);
  cargarPedidos();
});

"""Servidor de la página (``cdcol web``): la API del chat y del visor, y en local también ``web/``.

En local escucha en 127.0.0.1, sin inicio de sesión, y guarda todo en memoria. En AWS el mismo
servidor corre en Lambda con el adaptador web (ADR 0006): valida el token de Cognito
(``CDCOL_AUTH=cognito``), guarda el estado en S3 (``CDCOL_ESTADO``) y limita las preguntas por
persona y día (``CDCOL_CUOTA_DIARIA``). Con ``CDCOL_PUBLICO=1`` se puede mirar y preguntar sin
sesión, con un tope de preguntas por día para todos los visitantes juntos
(``CDCOL_CUOTA_PUBLICA``); pedir cálculos (que gastan en Batch) sigue exigiendo sesión.
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from cdcol_fm.chat.agente import Seleccion, responder
from cdcol_fm.chat.area import Area, AreaInvalida
from cdcol_fm.chat.datos import Almacen
from cdcol_fm.chat.estado import EstadoLocal, EstadoS3
from cdcol_fm.chat.pedidos import (
    CUOTA_DIARIA,
    MES_MINIMO,
    ZONA_NACIONAL,
    Calculadora,
    meses_entre,
    planear,
    resumen_estado,
    ultimo_mes_completo,
)
from cdcol_fm.chat.herramientas import (
    CARPETA_IMAGENES,
    ErrorHerramienta,
    bloques_del_area,
    esquinas,
    mapa,
)
from cdcol_fm.config import RAIZ_CONFIG

CARPETA_WEB = RAIZ_CONFIG.parent / "web"
USUARIO_LOCAL = "local"
USUARIO_PUBLICO = "publico"  # todos los visitantes sin sesión: comparten conversaciones y cuota
_MES = re.compile(r"^\d{4}-\d{2}$")


class NoAutorizado(Exception):
    pass


class Cognito:
    """Valida el token de acceso con GetUser: Cognito revisa firma, vencimiento y revocación."""

    def __init__(self, cliente: Any = None) -> None:
        if cliente is None:
            import boto3  # type: ignore[import-untyped]

            cliente = boto3.client("cognito-idp")
        self.cliente = cliente
        self._cache: dict[str, tuple[str, float]] = {}

    def usuario(self, cabecera: str | None) -> str:
        if not cabecera or not cabecera.startswith("Bearer "):
            raise NoAutorizado("falta el token de acceso")
        token = cabecera.removeprefix("Bearer ").strip()
        guardado = self._cache.get(token)
        if guardado and guardado[1] > time.monotonic():
            return guardado[0]
        try:
            r = self.cliente.get_user(AccessToken=token)
        except Exception as e:  # token vencido, revocado o ajeno
            raise NoAutorizado("sesión vencida o inválida; vuelve a entrar") from e
        atributos = {a["Name"]: a["Value"] for a in r.get("UserAttributes", [])}
        usuario = atributos.get("email", r["Username"])
        # 5 min: el mapa pide muchas imágenes y cada GetUser es una llamada a Cognito
        self._cache[token] = (usuario, time.monotonic() + 300)
        return usuario


def zonas(almacen: Almacen) -> list[dict[str, Any]]:
    """Zonas con datos y, por bloque, sus meses y su contorno (para dibujarlos en el mapa).

    La zona nacional va siempre primero, aunque esté vacía: es donde se piden cálculos nuevos.
    """
    salida = [
        {"zona": z, "por_pedido": z == ZONA_NACIONAL, "radar": almacen.tiene_radar(z), "bloques": [
            {"id": b, "meses": almacen.meses(z, b), "esquinas": esquinas(b, z)}
            for b in almacen.bloques(z)
        ]}
        for z in almacen.zonas()
    ]
    if not any(z["zona"] == ZONA_NACIONAL for z in salida):
        salida.append({"zona": ZONA_NACIONAL, "por_pedido": True, "bloques": []})
    salida.sort(key=lambda z: z["zona"] != ZONA_NACIONAL)
    for z in salida:
        if z["por_pedido"]:
            z["meses_posibles"] = meses_entre(MES_MINIMO, ultimo_mes_completo())
    return salida


def _dentro(base: Path, relativa: str) -> Path | None:
    ruta = (base / relativa).resolve()
    return ruta if ruta.is_file() and ruta.is_relative_to(base.resolve()) else None


def _seleccion(pedido: dict[str, Any]) -> Seleccion:
    """La selección de la página: zona, bloques o área dibujada, y periodo (AAAA-MM)."""
    periodo = pedido.get("meses") or {}
    desde, hasta = periodo.get("desde") or None, periodo.get("hasta") or None
    for m in (desde, hasta):
        if m is not None and not _MES.match(str(m)):
            raise ValueError(f"mes inválido: {m} (se espera AAAA-MM)")
    if desde and hasta and desde > hasta:
        raise ValueError("el periodo termina antes de empezar")
    visor = pedido.get("visor") or None
    if visor is not None:
        capa, mes_visor = str(visor.get("capa", "")), str(visor.get("mes", ""))
        if not capa or not _MES.match(mes_visor):
            raise ValueError("visor inválido: se espera capa y mes AAAA-MM")
        visor = (capa, mes_visor)
    return Seleccion(
        visor=visor,
        zona=pedido.get("zona") or None,
        bloques=pedido.get("bloques") or None,
        area=Area.desde_geojson(pedido.get("area")),
        desde=desde,
        hasta=hasta,
    )


def _resumen_area(
    almacen: Almacen, sel: Seleccion, calculadora: Calculadora | None
) -> dict[str, Any]:
    """Qué hay calculado en el área y, en la zona nacional con periodo, el plan de lo que falta."""
    if not sel.zona or sel.area is None:
        raise ValueError("faltan la zona y el área")
    tocados = bloques_del_area(almacen, sel.zona, sel.area)
    salida: dict[str, Any] = {
        "bloques_calculados": sorted(tocados),
        "km2": round(sel.area.km2(_crs(sel.zona)), 4),
        "puede_calcular": calculadora is not None and sel.zona == ZONA_NACIONAL,
        "plan": None,
    }
    if sel.zona == ZONA_NACIONAL and sel.desde and sel.hasta:
        activos = calculadora.activos() if calculadora else set()
        try:
            salida["plan"] = planear(almacen, sel.area, sel.desde, sel.hasta, activos).a_dict()
        except ErrorHerramienta as e:  # el área sirve para mirar aunque no se pueda pedir
            salida["plan_error"] = str(e)
    elif sel.zona != ZONA_NACIONAL and not tocados:
        raise ErrorHerramienta(f"el área dibujada no toca bloques calculados de {sel.zona}")
    return salida


def _crs(zona: str) -> str:
    from cdcol_fm.chat.herramientas import _pais

    return str(_pais(zona).grilla.crs)


def _publicar(figura: dict[str, Any], estado: Any) -> dict[str, Any]:
    if figura.get("tipo") == "mapa":
        for pieza in figura["piezas"]:
            pieza["url"] = estado.url_imagen(pieza["imagen"])
    return figura


def crear_servidor(
    almacen: Almacen,
    puerto: int = 8000,
    cliente: Any = None,
    estado: Any = None,
    autenticacion: Any = None,
    cuota_diaria: int | None = None,
    calculadora: Calculadora | None = None,
    publico: bool = False,
    cuota_publica: int | None = None,
) -> ThreadingHTTPServer:
    """``autenticacion=None`` deja entrar a todos (solo para 127.0.0.1). Sin ``calculadora`` no
    se pueden pedir cálculos (en local no hay Batch). Con ``publico`` y ``autenticacion``, quien
    llega sin token mira y pregunta como visitante; pedir cálculos exige sesión."""
    estado = estado or EstadoLocal()

    def _nuevo_pedido(usuario: str, sel: Seleccion) -> tuple[int, dict[str, Any]]:
        if calculadora is None:
            return 501, {"error": "aquí no se pueden pedir cálculos (solo en la página de AWS)"}
        if sel.zona != ZONA_NACIONAL or sel.area is None or not (sel.desde and sel.hasta):
            return 400, {"error": "un pedido necesita un área y un periodo en la zona nacional"}
        plan = planear(almacen, sel.area, sel.desde, sel.hasta, calculadora.activos())
        if not plan.n_faltan:
            return 400, {"error": "no falta nada: todo está calculado o en proceso"}
        if estado.sumar("calculo", usuario, 0) + plan.n_faltan > CUOTA_DIARIA:
            return 429, {"error": f"el pedido pasaría el máximo de {CUOTA_DIARIA} bloques × "
                                  "meses por día; pide un área o un periodo más chico"}
        estado.sumar("calculo", usuario, plan.n_faltan)
        pedido = calculadora.enviar(plan, usuario)
        estado.guardar_pedido(pedido)
        return 200, resumen_estado(pedido, {})

    def _pedidos(usuario: str) -> list[dict[str, Any]]:
        propios = estado.pedidos(usuario)
        if not calculadora or not propios:
            return propios
        ids = [t["trabajo"] for p in propios for t in p["trabajos"]]
        estados = calculadora.estados(ids)
        return [resumen_estado(p, estados) for p in propios]

    class Manejador(BaseHTTPRequestHandler):
        def _enviar(self, codigo: int, cuerpo: bytes, tipo: str) -> None:
            self.send_response(codigo)
            self.send_header("Content-Type", tipo)
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

        def _json(self, datos: Any, codigo: int = 200) -> None:
            self._enviar(codigo, json.dumps(datos, ensure_ascii=False).encode(), "application/json")

        def _archivo(self, ruta: Path | None) -> None:
            if ruta is None:
                self._json({"error": "no existe"}, 404)
                return
            tipo = mimetypes.guess_type(ruta.name)[0] or "application/octet-stream"
            self._enviar(200, ruta.read_bytes(), tipo)

        def _usuario(self, obligatorio: bool = False) -> str:
            if autenticacion is None:
                return USUARIO_LOCAL
            cabecera = self.headers.get("Authorization")
            if publico and not cabecera and not obligatorio:
                return USUARIO_PUBLICO
            return str(autenticacion.usuario(cabecera))

        def do_GET(self) -> None:  # noqa: N802 (nombre que exige http.server)
            url = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            try:
                if not url.path.startswith("/api/"):
                    relativa = url.path.lstrip("/") or "index.html"
                    self._archivo(_dentro(CARPETA_WEB, relativa))
                    return
                if url.path.startswith("/api/imagen/"):  # en local; en S3 van firmadas
                    self._archivo(_dentro(CARPETA_IMAGENES, url.path.removeprefix("/api/imagen/")))
                    return
                usuario = self._usuario()
                if url.path == "/api/zonas":
                    self._json(zonas(almacen))
                elif url.path == "/api/pedidos":
                    self._json([] if usuario == USUARIO_PUBLICO else _pedidos(usuario))
                elif url.path == "/api/mapa":
                    bloques = [b for b in q.get("bloques", "").split(",") if b] or None
                    _, figura = mapa(almacen, q["zona"], q["capa"], q["mes"], bloques)
                    self._json(_publicar(figura or {}, estado))
                else:
                    self._json({"error": "no existe"}, 404)
            except NoAutorizado as e:
                self._json({"error": str(e)}, 401)
            except (ErrorHerramienta, KeyError) as e:
                self._json({"error": str(e)}, 400)

        def do_POST(self) -> None:  # noqa: N802
            ruta = urlparse(self.path).path
            if ruta not in ("/api/chat", "/api/mapa", "/api/area", "/api/pedidos"):
                self._json({"error": "no existe"}, 404)
                return
            try:
                usuario = self._usuario(obligatorio=ruta == "/api/pedidos")
                largo = int(self.headers.get("Content-Length", 0))
                if largo > 200_000:
                    raise ValueError("pedido demasiado grande")
                pedido = json.loads(self.rfile.read(largo) or b"{}")
                sel = _seleccion(pedido)
                if ruta == "/api/area":
                    self._json(_resumen_area(almacen, sel, calculadora))
                    return
                if ruta == "/api/pedidos":
                    codigo, respuesta = _nuevo_pedido(usuario, sel)
                    self._json(respuesta, codigo)
                    return
                if ruta == "/api/mapa":
                    _, figura = mapa(almacen, sel.zona or "", pedido["capa"], pedido["mes"],
                                     None if sel.area else sel.bloques, sel.area)
                    self._json(_publicar(figura or {}, estado))
                    return
            except NoAutorizado as e:
                self._json({"error": str(e)}, 401)
                return
            except (ErrorHerramienta, AreaInvalida, KeyError, ValueError) as e:
                self._json({"error": str(e)}, 400)
                return
            self._chat(usuario, pedido, sel)

        def _chat(self, usuario: str, pedido: dict[str, Any], sel: Seleccion) -> None:
            pregunta = (pedido.get("pregunta") or "").strip()
            if not pregunta:
                self._json({"error": "falta la pregunta"}, 400)
                return
            if len(pregunta) > 2000:
                self._json({"error": "la pregunta es muy larga (máximo 2000 caracteres)"}, 400)
                return
            visitante = usuario == USUARIO_PUBLICO
            # un visitante sin tope propio queda con el de una persona, nunca sin límite
            tope = (cuota_publica or cuota_diaria) if visitante else cuota_diaria
            if tope and estado.contar_pregunta(usuario) > tope:
                aviso = (f"la página llegó a las {tope} preguntas de hoy para visitantes; vuelve "
                         "mañana o entra con tu usuario" if visitante
                         else f"llegaste al máximo de {tope} preguntas por día")
                self._json({"error": aviso}, 429)
                return
            id_conv = pedido.get("conversacion") or uuid.uuid4().hex
            if not id_conv.isalnum():
                self._json({"error": "conversación inválida"}, 400)
                return
            conv = estado.conversacion(usuario, id_conv)
            try:
                r = responder(conv, pregunta, almacen, sel, cliente)
            except Exception as e:  # el error de la API (llave, cuota, red) se muestra en la página
                self._json({"error": f"{type(e).__name__}: {e}"}, 502)
                return
            estado.guardar(usuario, id_conv, conv)
            figuras = [_publicar(f, estado) for f in r.figuras]
            self._json({"conversacion": id_conv, "texto": r.texto, "pasos": r.pasos,
                        "figuras": figuras, "uso": r.uso})

        def log_message(self, formato: str, *args: Any) -> None:
            pass  # sin una línea por cada imagen del mapa

    return ThreadingHTTPServer(("127.0.0.1", puerto), Manejador)


def servidor_de_entorno(almacen: Almacen, puerto: int) -> ThreadingHTTPServer:
    """Configuración por variables de entorno (la que usa Lambda); sin ellas, la local."""
    uri_estado = os.environ.get("CDCOL_ESTADO")
    estado = EstadoS3(uri_estado) if uri_estado else EstadoLocal()
    autenticacion = Cognito() if os.environ.get("CDCOL_AUTH") == "cognito" else None
    cuota = int(os.environ["CDCOL_CUOTA_DIARIA"]) if os.environ.get("CDCOL_CUOTA_DIARIA") else None
    publico = os.environ.get("CDCOL_PUBLICO") == "1"
    # los visitantes nunca quedan sin tope: cada pregunta gasta la llave de Anthropic
    cuota_publica = int(os.environ.get("CDCOL_CUOTA_PUBLICA") or 100)
    return crear_servidor(almacen, puerto, estado=estado, autenticacion=autenticacion,
                          cuota_diaria=cuota, calculadora=Calculadora.de_entorno(),
                          publico=publico, cuota_publica=cuota_publica)

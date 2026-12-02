"""Herramientas que el modelo llama para responder: leen el ARD y devuelven números, no píxeles.

Cada herramienta devuelve lo que ve el modelo y, si aplica, una figura para la página (serie o
imágenes sobre el mapa). Una entrada inválida levanta ``ErrorHerramienta``, que vuelve al modelo
como error para que corrija la llamada.
"""

from __future__ import annotations

import tempfile
import warnings
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np

from cdcol_fm.chat.area import Area
from cdcol_fm.chat.datos import BANDAS_RADAR, VARIABLES, Almacen, resumir, valores

MAX_MESES = 24
MAX_BLOQUES = 150
HILOS_LECTURA = 16  # bloques leídos a la vez desde S3
LADO_IMAGEN = 512  # px por bloque en las imágenes del mapa (el COG tiene 1024)


def lado_lectura(n_bloques: int) -> int | None:
    """Resolución de lectura para las cifras: completa (10 m) hasta 16 bloques; con más, las
    vistas reducidas del COG (256 px = 40 m), para que una zona como Lima (68 bloques) responda
    en segundos. Medianas y porcentajes casi no cambian; se dice en la salida."""
    return None if n_bloques <= 16 else 256


def lado_imagen(n_bloques: int) -> int:
    """px por bloque en el mapa. Con pocos bloques (un clic o un área chica), la resolución
    completa: 1024 px = 10 m, el detalle nativo de Sentinel-2. Con muchos, imágenes más chicas
    para que la página cargue: 20, 40 u 80 m."""
    if n_bloques <= 4:
        return 1024
    return LADO_IMAGEN if n_bloques <= 16 else 256 if n_bloques <= 64 else 128


CARPETA_IMAGENES = Path(tempfile.gettempdir()) / "cdcol-chat"

# composiciones de color, además de las variables (que se pintan con una rampa)
COMPOSICIONES = {
    "color": (("B04", "B03", "B02"), (0.0, 1500.0), "Color natural (rojo, verde, azul)"),
    "falso": (("B08", "B04", "B03"), (0.0, 4000.0), "Falso color: la vegetación sana se ve roja"),
}


class ErrorHerramienta(ValueError):
    """Entrada que el modelo puede corregir (zona, mes o variable que no existe, etc.)."""


Resultado = tuple[dict[str, Any], dict[str, Any] | None]  # (para el modelo, figura)


def _pais(zona: str) -> Any:
    from cdcol_fm.config import cargar_pais, cargar_zona

    try:
        return cargar_pais(cargar_zona(zona).pais)
    except FileNotFoundError:
        return cargar_pais("colombia")


def bloques_grilla(zona: str, area: Area) -> list[str]:
    """Bloques de la grilla nacional que el área toca, estén calculados o no."""
    g = _pais(zona).grilla
    return area.bloques_grilla(g.crs, g.resolucion_m * g.tesela_px)


def bloques_del_area(almacen: Almacen, zona: str, area: Area) -> dict[str, int]:
    """Bloques calculados que el área toca → cuántos píxeles de cada uno caen adentro."""
    tocados = {}
    candidatos = set(bloques_grilla(zona, area))
    for b in [b for b in almacen.bloques(zona) if b in candidatos]:
        meses = almacen.meses(zona, b)
        if meses:
            n = int(area.mascara(almacen.ruta(zona, b, meses[0], "n_validas_s2")).sum())
            if n:
                tocados[b] = n
    return tocados


def _seleccion(
    almacen: Almacen,
    zona: str,
    meses: list[str] | None,
    bloques: list[str] | None,
    area: Area | None = None,
) -> dict[str, list[str]]:
    """mes → bloques de la selección que lo tienen calculado."""
    disponibles = almacen.bloques(zona)
    if not disponibles:
        raise ErrorHerramienta(f"la zona '{zona}' no tiene datos; zonas: {almacen.zonas()}")
    if area is not None:
        disponibles = sorted(bloques_del_area(almacen, zona, area))
        if not disponibles:
            raise ErrorHerramienta(f"el área dibujada no toca bloques calculados de {zona}")
    bloques = bloques or disponibles
    faltan = sorted(set(bloques) - set(disponibles))
    if faltan:
        donde = "dentro del área dibujada" if area is not None else f"en {zona}"
        raise ErrorHerramienta(f"bloques sin datos {donde}: {faltan}")
    if len(bloques) > MAX_BLOQUES:
        raise ErrorHerramienta(f"{len(bloques)} bloques; el máximo por consulta es {MAX_BLOQUES}")
    por_mes: dict[str, list[str]] = {}
    for b in bloques:
        for m in almacen.meses(zona, b):
            por_mes.setdefault(m, []).append(b)
    if meses:
        sin = sorted(set(meses) - set(por_mes))
        if sin:
            raise ErrorHerramienta(
                f"meses sin datos para esos bloques: {sin}; hay {sorted(por_mes)}"
            )
        por_mes = {m: por_mes[m] for m in meses}
    if len(por_mes) > MAX_MESES:
        raise ErrorHerramienta(f"{len(por_mes)} meses; el máximo por consulta es {MAX_MESES}")
    return dict(sorted(por_mes.items()))


def _variable(nombre: str, almacen: Almacen | None = None, zona: str | None = None) -> None:
    if nombre not in VARIABLES:
        raise ErrorHerramienta(f"variable '{nombre}' no existe; hay {sorted(VARIABLES)}")
    usa_radar = bool(set(VARIABLES[nombre].bandas) & set(BANDAS_RADAR))
    if almacen is not None and zona and usa_radar and not almacen.tiene_radar(zona):
        raise ErrorHerramienta(f"la zona '{zona}' es solo óptica (sin radar): '{nombre}' no "
                               "está disponible")


def _juntar(
    almacen: Almacen, zona: str, bloques: list[str], mes: str, variable: str,
    area: Area | None = None,
) -> np.ndarray:
    """Los píxeles de esos bloques (solo los del área, si hay) en un solo vector."""
    lado = lado_lectura(len(bloques))

    def uno(b: str) -> np.ndarray:
        x = valores(almacen, zona, b, mes, variable, lado).ravel()
        if area is not None:
            x = x[area.mascara(almacen.ruta(zona, b, mes, "n_validas_s2"), lado).ravel()]
        return x

    # leer es esperar a la red (S3): los bloques se leen a la vez, en el mismo orden
    with ThreadPoolExecutor(max_workers=HILOS_LECTURA) as pool:
        return np.concatenate(list(pool.map(uno, bloques)))


def resumen_zona(almacen: Almacen, zona: str) -> Resultado:
    bloques = almacen.bloques(zona)
    if not bloques:
        raise ErrorHerramienta(f"la zona '{zona}' no tiene datos; zonas: {almacen.zonas()}")
    meses = {b: almacen.meses(zona, b) for b in bloques}
    todos = sorted({m for ms in meses.values() for m in ms})
    return {
        "zona": zona,
        "bloques": len(bloques),
        "lado_bloque_km": 10.24,
        "meses_calculados": todos,
        "radar": almacen.tiene_radar(zona),  # False: producto solo óptico (ard_s2_mensual)
        "bloques_por_mes": {m: sum(m in ms for ms in meses.values()) for m in todos},
        "variables": {v.nombre: f"{v.descripcion} [{v.unidad}]" for v in VARIABLES.values()},
    }, None


def estadistica(
    almacen: Almacen,
    zona: str,
    variable: str,
    meses: list[str] | None = None,
    bloques: list[str] | None = None,
    area: Area | None = None,
) -> Resultado:
    _variable(variable, almacen, zona)
    v = VARIABLES[variable]
    por_mes = []
    for mes, bs in _seleccion(almacen, zona, meses, bloques, area).items():
        resumen = resumir(_juntar(almacen, zona, bs, mes, variable, area))
        por_mes.append({"mes": mes, "bloques": len(bs), **resumen,
                        "resolucion_m": _resolucion(len(bs))})
    salida = {"variable": variable, "descripcion": v.descripcion, "unidad": v.unidad,
              "por_mes": por_mes}
    figura = None
    if len(por_mes) >= 2:
        figura = {"tipo": "serie", "variable": variable, "unidad": v.unidad,
                  "puntos": [{k: p[k] for k in ("mes", "p10", "p50", "p90")} for p in por_mes]}
    return salida, figura


def calidad(
    almacen: Almacen,
    zona: str,
    meses: list[str] | None = None,
    bloques: list[str] | None = None,
    area: Area | None = None,
) -> Resultado:
    filas = []
    for mes, bs in _seleccion(almacen, zona, meses, bloques, area).items():
        n = _juntar(almacen, zona, bs, mes, "n_validas_s2", area)
        nube = _juntar(almacen, zona, bs, mes, "prob_nube", area)
        dias = _juntar(almacen, zona, bs, mes, "dias_desde_clara", area)
        radar = almacen.tiene_radar(zona)
        vv = _juntar(almacen, zona, bs, mes, "vv", area) if radar else None
        filas.append({
            "mes": mes,
            "bloques": len(bs),
            "sin_vista_optica_limpia_pct": round(100 * float(np.mean(~(n > 0))), 1),
            "observaciones_limpias_p50": resumir(n)["p50"],
            "nube_media_pct": resumir(nube)["media"],
            "dias_desde_clara_p50": resumir(dias)["p50"],
            "radar_con_dato_pct": round(100 * float(np.mean(np.isfinite(vv))), 1)
            if vv is not None else None,  # None: zona solo óptica
            "resolucion_m": _resolucion(len(bs)),
        })
    figura = None
    if len(filas) >= 2:
        figura = {"tipo": "serie", "variable": "sin vista óptica limpia", "unidad": "%",
                  "puntos": [{"mes": f["mes"], "p50": f["sin_vista_optica_limpia_pct"]}
                             for f in filas]}
    return {"por_mes": filas, "nota": "Sin vista limpia: el píxel no tuvo ninguna observación "
            "óptica sin nube en el mes; ahí el óptico es relleno o no hay dato. El radar ve a "
            "través de las nubes."}, figura


def _resolucion(n_bloques: int) -> int:
    lado = lado_lectura(n_bloques)
    return 10 if lado is None else 10 * 1024 // lado


def _pct(condicion: np.ndarray) -> float:
    return round(100 * float(np.mean(condicion)), 1)


def comparar(
    almacen: Almacen,
    zona: str,
    variable: str,
    mes_a: str,
    mes_b: str,
    bloques: list[str] | None = None,
    area: Area | None = None,
) -> Resultado:
    _variable(variable, almacen, zona)
    sel = _seleccion(almacen, zona, [mes_a, mes_b], bloques, area)
    comunes = sorted(set(sel[mes_a]) & set(sel[mes_b]))
    if not comunes:
        raise ErrorHerramienta(f"ningún bloque tiene a la vez {mes_a} y {mes_b}")
    a = _juntar(almacen, zona, comunes, mes_a, variable, area)
    b = _juntar(almacen, zona, comunes, mes_b, variable, area)
    dif = b - a
    ambos = np.isfinite(dif)
    bajo, alto = VARIABLES[variable].rango
    umbral = 0.1 * (alto - bajo)
    cambios = dif[ambos]
    return {
        "variable": variable,
        "unidad": VARIABLES[variable].unidad,
        "bloques": len(comunes),
        mes_a: resumir(a),
        mes_b: resumir(b),
        "diferencia_b_menos_a": resumir(dif),
        "pixeles_con_ambos_pct": round(100 * float(ambos.mean()), 1),
        "umbral_cambio_notable": umbral,
        "subio_notable_pct": _pct(cambios > umbral) if cambios.size else None,
        "bajo_notable_pct": _pct(cambios < -umbral) if cambios.size else None,
    }, None


@lru_cache(maxsize=8)
def _transformador(crs: str) -> Any:
    from pyproj import Transformer

    return Transformer.from_crs(crs, "EPSG:4326", always_xy=True)


def esquinas(id_bloque: str, zona: str) -> list[list[float]]:
    """[lon, lat] de las esquinas: noroeste, noreste, sureste, suroeste (orden de MapLibre)."""
    from cdcol_fm.ard.bloques import bloque as cargar_bloque

    pais = _pais(zona)
    oeste, sur, este, norte = cargar_bloque(id_bloque, pais).limites
    t = _transformador(pais.grilla.crs)
    return [[round(c, 6) for c in t.transform(x, y)]
            for x, y in ((oeste, norte), (este, norte), (este, sur), (oeste, sur))]


def _imagen(
    almacen: Almacen, zona: str, bloque: str, mes: str, capa: str, area: Area | None = None,
    lado: int = LADO_IMAGEN,
) -> Path:
    from cdcol_fm.ard.vista import _a_bytes, _png, _rampa

    sufijo = f"_{area.huella}" if area is not None else ""
    ruta = CARPETA_IMAGENES / zona / f"{bloque}_{mes}_{capa}_{lado}{sufijo}.png"
    if ruta.exists():
        return ruta
    if capa in COMPOSICIONES:
        bandas, rango, _ = COMPOSICIONES[capa]
        leidas = [valores(almacen, zona, bloque, mes, b.lower(), lado) * 10_000
                  for b in bandas]
        img = np.stack([_a_bytes(x, rango) for x in leidas])
    else:
        img = _rampa(valores(almacen, zona, bloque, mes, capa, lado), VARIABLES[capa].rango)
    with warnings.catch_warnings():
        # un PNG para el navegador no lleva georreferencia: la ubican las esquinas
        warnings.filterwarnings("ignore", message="Dataset has no geotransform")
        if area is None:
            _png(img, ruta)
        else:  # transparente fuera del área
            dentro = area.mascara(almacen.ruta(zona, bloque, mes, "n_validas_s2"), lado)
            _png_rgba(np.concatenate([img, (dentro * 255).astype("uint8")[None]]), ruta)
    return ruta


def _png_rgba(img: np.ndarray, ruta: Path) -> None:
    import rasterio  # type: ignore[import-untyped]

    ruta.parent.mkdir(parents=True, exist_ok=True)
    with rasterio.open(
        ruta, "w", driver="PNG", width=img.shape[2], height=img.shape[1], count=4, dtype="uint8"
    ) as destino:
        destino.write(img)


def mapa(
    almacen: Almacen,
    zona: str,
    capa: str,
    mes: str,
    bloques: list[str] | None = None,
    area: Area | None = None,
) -> Resultado:
    if capa not in COMPOSICIONES:
        _variable(capa, almacen, zona)
    bs = _seleccion(almacen, zona, [mes], bloques, area)[mes]
    lado = lado_imagen(len(bs))
    piezas = []
    with ThreadPoolExecutor(max_workers=HILOS_LECTURA) as pool:
        rutas = list(pool.map(lambda b: _imagen(almacen, zona, b, mes, capa, area, lado), bs))
    for b, ruta in zip(bs, rutas, strict=True):
        piezas.append({"bloque": b, "imagen": f"{zona}/{ruta.name}", "esquinas": esquinas(b, zona)})
    if capa in COMPOSICIONES:
        leyenda = COMPOSICIONES[capa][2]
    else:
        v = VARIABLES[capa]
        unidad = f" {v.unidad}" if v.unidad else ""
        leyenda = f"{v.descripcion}: morado = {v.rango[0]:g}, amarillo = {v.rango[1]:g}{unidad}"
    return (
        {"capa": capa, "mes": mes, "bloques_pintados": len(piezas), "leyenda": leyenda,
         "nota": "La imagen ya se muestra sobre el mapa de la página."},
        {"tipo": "mapa", "capa": capa, "mes": mes, "leyenda": leyenda, "piezas": piezas,
         "resolucion_m": 10 * 1024 // lado},
    )


_SELECCION = {
    "zona": {"type": "string", "description": "Id de la zona, p. ej. 'macarena'"},
    "bloques": {"type": "array", "items": {"type": "string"},
                "description": "Ids de bloque (x<col>_y<fila>). Omitir = toda la selección del "
                               "mapa (bloques o área dibujada) o, si no hay, toda la zona"},
}
_MESES = {"type": "array", "items": {"type": "string", "pattern": r"^\d{4}-\d{2}$"},
          "description": "Meses AAAA-MM. Omitir = el periodo elegido en la página o, si "
                         "no hay, todos los calculados"}
_VARIABLE = {"type": "string", "enum": sorted(VARIABLES)}

HERRAMIENTAS: dict[str, tuple[Callable[..., Resultado], dict[str, Any]]] = {
    "resumen_zona": (resumen_zona, {
        "description": "Qué hay calculado en una zona: bloques, meses y variables disponibles. "
                       "Úsala primero si no sabes qué meses existen.",
        "input_schema": {"type": "object", "properties": {"zona": _SELECCION["zona"]},
                         "required": ["zona"], "additionalProperties": False},
    }),
    "estadistica": (estadistica, {
        "description": "Media, p10, p50, p90 y % de píxeles con dato de una variable, mes por "
                       "mes, sobre los bloques pedidos. Sirve para niveles y series de tiempo.",
        "input_schema": {"type": "object", "properties": {
            **_SELECCION, "variable": _VARIABLE, "meses": _MESES},
            "required": ["zona", "variable"], "additionalProperties": False},
    }),
    "calidad": (calidad, {
        "description": "Confiabilidad de los datos por mes: % sin vista óptica limpia, "
                       "observaciones limpias, nube, días desde la última vista clara y cobertura "
                       "de radar. Úsala antes de concluir algo con variables ópticas.",
        "input_schema": {"type": "object", "properties": {**_SELECCION, "meses": _MESES},
                         "required": ["zona"], "additionalProperties": False},
    }),
    "comparar": (comparar, {
        "description": "Cambio de una variable entre dos meses en los mismos píxeles: resumen "
                       "de cada mes, de la diferencia (b − a) y % de píxeles con cambio notable.",
        "input_schema": {"type": "object", "properties": {
            **_SELECCION, "variable": _VARIABLE,
            "mes_a": {"type": "string", "pattern": r"^\d{4}-\d{2}$"},
            "mes_b": {"type": "string", "pattern": r"^\d{4}-\d{2}$"}},
            "required": ["zona", "variable", "mes_a", "mes_b"], "additionalProperties": False},
    }),
    "mapa": (mapa, {
        "description": "Pinta una capa de un mes sobre el mapa de la página. 'color' y 'falso' "
                       "son composiciones RGB; las variables se pintan con una rampa de colores.",
        "input_schema": {"type": "object", "properties": {
            **_SELECCION, "capa": {"type": "string", "enum": sorted([*COMPOSICIONES, *VARIABLES])},
            "mes": {"type": "string", "pattern": r"^\d{4}-\d{2}$"}},
            "required": ["zona", "capa", "mes"], "additionalProperties": False},
    }),
}


def descripcion_capa(capa: str) -> str:
    """Qué es una capa del visor y cómo leer sus colores (para el chat y la leyenda)."""
    if capa in COMPOSICIONES:
        return COMPOSICIONES[capa][2]
    if capa in VARIABLES:
        v = VARIABLES[capa]
        unidad = f" {v.unidad}" if v.unidad else ""
        return f"{v.descripcion}; morado = {v.rango[0]:g}, amarillo = {v.rango[1]:g}{unidad}"
    return capa


def definiciones() -> list[dict[str, Any]]:
    """Las herramientas en el formato de la API, en orden fijo (para la caché del prompt)."""
    return [{"name": nombre, **d} for nombre, (_, d) in HERRAMIENTAS.items()]


def ejecutar(
    almacen: Almacen, nombre: str, entrada: dict[str, Any], area: Area | None = None
) -> Resultado:
    """``area`` no la manda el modelo: viene del mapa y recorta todas las herramientas."""
    if nombre not in HERRAMIENTAS:
        raise ErrorHerramienta(f"herramienta desconocida: {nombre}")
    funcion, definicion = HERRAMIENTAS[nombre]
    permitidas = definicion["input_schema"]["properties"]
    extra = sorted(set(entrada) - set(permitidas))
    if extra:
        raise ErrorHerramienta(f"parámetros desconocidos: {extra}")
    faltan = [p for p in definicion["input_schema"]["required"] if p not in entrada]
    if faltan:
        raise ErrorHerramienta(f"faltan parámetros: {faltan}")
    if area is not None and nombre != "resumen_zona":
        return funcion(almacen, **entrada, area=area)
    return funcion(almacen, **entrada)

"""De la config de una zona al producto ``ard_s1s2_mensual`` escrito en disco, con su manifiesto."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cdcol_fm.ard.bloques import bloque as cargar_bloque
from cdcol_fm.ard.bloques import con_historia, recortar_a_bloques, recortar_zona
from cdcol_fm.ard.compuesto import HISTORIA_MESES, compuesto_mensual
from cdcol_fm.ard.escritura import (
    BANDAS_RADAR,
    PRODUCTO,
    PRODUCTO_S2,
    carpeta_producto,
    escribir_mes,
)
from cdcol_fm.ciclo.manifiesto import ItemFuente, Manifiesto, Producto
from cdcol_fm.config import RAIZ_CONFIG, cargar_pais, cargar_zona
from cdcol_fm.fuentes.s1 import fuente_grd
from cdcol_fm.fuentes.stac import S1_RTC, S2_L2A, buscar
from cdcol_fm.ingesta.carga import cargar_s1, cargar_s2
from cdcol_fm.linaje.hashes import sha256_archivo, sha256_bytes
from cdcol_fm.nube import cronometro

if TYPE_CHECKING:
    from cdcol_fm.ard.rtc import EscenaRTC

RAIZ_REPO = RAIZ_CONFIG.parent


class SinEscenasS2(RuntimeError):
    """El área no tiene ninguna escena Sentinel-2 en el periodo (p. ej. un bloque en el mar)."""


def _commit() -> str:
    # en la imagen Docker no hay .git: el commit llega fijado al construirla (cdcol-aws.sh imagen)
    if fijado := os.environ.get("CDCOL_COMMIT"):
        return fijado
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=RAIZ_REPO, capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "desconocido"


def _dias(serie: Any) -> set[Any]:
    return {t.date() for t in serie.indexes["time"]}


def _mes(item: Any) -> str:
    return str(item.datetime.strftime("%Y-%m"))


def _indice_mes(clave: str) -> int:
    anio, mes = (int(p) for p in clave.split("-"))
    return anio * 12 + mes - 1


def _linaje_mes(
    clave: str, items_s2: list[Any], items_s1: list[Any], dem_por_s1: dict[str, list[Any]]
) -> list[str]:
    """IDs que influyen en el mes ``clave``: S2 del mes y de su historia (dias_desde_clara),
    S1 del mes y las teselas del DEM con que se corrigió ese S1."""
    fin = _indice_mes(clave)
    ids = {it.id for it in items_s2 if 0 <= fin - _indice_mes(_mes(it)) <= HISTORIA_MESES}
    for it in items_s1:
        if _mes(it) == clave:
            ids.add(it.id)
            ids.update(t.id for t in dem_por_s1.get(it.id, []))
    return sorted(ids)


def _dem_unico(dem_por_s1: dict[str, list[Any]]) -> list[Any]:
    teselas = {t.id: t for lista in dem_por_s1.values() for t in lista}
    return [teselas[k] for k in sorted(teselas)]


def construir_ard(
    id_zona: str,
    destino: Path,
    avisar: Callable[[str], None] = print,
    fuente_s1: str = "pc",
    id_bloque: str | None = None,
    desde: str | None = None,
    hasta: str | None = None,
    escenas_s1: list[EscenaRTC] | None = None,
) -> Manifiesto:
    """``fuente_s1``: ``pc`` (RTC de Planetary Computer), ``cdse`` (GRD + RTC propio) o
    ``ninguna`` (solo Sentinel-2: producto ``ard_s2_mensual``, sin capas de radar).

    Con ``id_bloque`` se calcula solo ese bloque de la grilla nacional; con ``desde`` y
    ``hasta`` (``AAAA-MM``), solo esos meses. Así una zona grande se parte en trabajos chicos.
    """
    zona_completa = cargar_zona(id_zona)
    pais = cargar_pais(zona_completa.pais)
    bloque_ = cargar_bloque(id_bloque, pais) if id_bloque else None
    geobox = bloque_.geobox() if bloque_ else None
    zona = recortar_zona(zona_completa, bloque_, desde, hasta)

    # S2 desde HISTORIA_MESES antes: dias_desde_clara del primer mes mira los anteriores
    items_s2 = buscar(S2_L2A, con_historia(zona, HISTORIA_MESES))
    avisar(f"S2: {len(items_s2)} escenas (con {HISTORIA_MESES} meses de historia)")
    if not items_s2:
        raise SinEscenasS2(f"no hay escenas S2 para {id_zona}")
    s2 = cargar_s2(items_s2, zona, pais, geobox)
    dem_por_s1: dict[str, list[Any]] = {}
    if fuente_s1 == "cdse":
        from cdcol_fm.ard.rtc import rtc_escenas, s1_en_grilla
        from cdcol_fm.fuentes.cdse import es_iw

        trabajo = destino / id_zona / f"_trabajo_{id_bloque or 'zona'}"
        if escenas_s1 is None:
            items_s1 = [it for it in buscar(fuente_grd(), zona) if es_iw(it)]
            avisar(f"S1 ({fuente_grd().nombre} GRD): {len(items_s1)} escenas")
            escenas = rtc_escenas(items_s1, zona, pais, trabajo, avisar, geobox)
        else:
            # ya corregidas para toda la zona (construir_ard_mes): solo se lee la ventana
            escenas = escenas_s1
        s1 = s1_en_grilla(escenas, s2.odc.geobox) if escenas else None
        if s1 is not None:
            usadas = [e for e in escenas if e.item.datetime.date() in _dias(s1)]
            items_s1 = [e.item for e in usadas]
            dem_por_s1 = {e.item.id: list(e.dem) for e in usadas}
            # misma grilla que S2 por construcción; esto solo absorbe redondeos de coordenadas
            tol = pais.grilla.resolucion_m / 2
            s1 = s1.reindex(x=s2["x"], y=s2["y"], method="nearest", tolerance=tol)
        else:
            items_s1 = []
        if escenas_s1 is None:
            shutil.rmtree(trabajo, ignore_errors=True)
    elif fuente_s1 == "ninguna":
        items_s1, s1 = [], None
    elif fuente_s1 == "pc":
        items_s1 = buscar(S1_RTC, zona)
        avisar(f"S1 (PC RTC): {len(items_s1)} escenas")
        s1 = cargar_s1(items_s1, zona, pais, geobox) if items_s1 else None
    else:
        raise ValueError(f"fuente_s1 desconocida: {fuente_s1}")
    # los meses de historia solo alimentan dias_desde_clara; no se escriben
    ard = compuesto_mensual(s2, s1).sel(time=slice(f"{zona.fecha_inicio[:7]}-01", None)).compute()
    producto = PRODUCTO_S2 if fuente_s1 == "ninguna" else PRODUCTO
    if fuente_s1 == "ninguna":
        ard = ard.drop_vars(list(BANDAS_RADAR))  # vacías: no se escriben

    commit = _commit()
    productos = []
    for i in range(ard.sizes["time"]):
        mes = ard.isel(time=i)
        clave = str(mes["time"].values)[:7]
        ids = _linaje_mes(clave, items_s2, items_s1, dem_por_s1)
        item = escribir_mes(mes, destino, id_zona, ids, commit, id_bloque, producto)
        ruta_item = carpeta_producto(destino, id_zona, id_bloque, producto) / clave / "item.json"
        productos.append(
            Producto(nombre=item["id"], version="v0", sha256=sha256_archivo(ruta_item))
        )
        avisar(f"{clave}: escrito")

    lock = RAIZ_REPO / "uv.lock"
    return Manifiesto(
        zona=id_zona,
        sha256_config=sha256_bytes((RAIZ_CONFIG / "zonas" / f"{id_zona}.yaml").read_bytes()),
        commit_repo=commit,
        sha256_lockfile=sha256_archivo(lock) if lock.exists() else "",
        items_fuente=[
            ItemFuente(coleccion=it.collection_id, id=it.id, href=it.get_self_href() or "")
            for it in items_s2 + items_s1 + _dem_unico(dem_por_s1)
        ],
        productos=productos,
    )


def construir_ard_mes(
    id_zona: str,
    destino: Path,
    mes: str,
    ids_bloques: list[str] | None = None,
    avisar: Callable[[str], None] = print,
    radar: bool = True,
) -> dict[str, Manifiesto]:
    """Un mes de toda la zona (o de algunos bloques), con S1 GRD corregido por relieve.

    Cada escena S1 se baja y se corrige una sola vez para toda la zona; luego cada bloque
    lee su ventana. Así una escena no se descarga una vez por bloque. Con ``radar=False`` no
    se toca S1 y sale el producto ``ard_s2_mensual``.
    """
    from cdcol_fm.ard.bloques import bloques_de_zona
    from cdcol_fm.ard.rtc import rtc_escenas
    from cdcol_fm.fuentes.cdse import es_iw

    zona_completa = cargar_zona(id_zona)
    pais = cargar_pais(zona_completa.pais)
    zona = recortar_zona(zona_completa, None, mes, mes)
    if zona_completa.por_pedido:
        # zona nacional: solo los bloques pedidos, y las escenas S1 solo de su entorno
        if not ids_bloques:
            raise ValueError(f"{id_zona} solo se calcula por pedido: indica --bloques")
        zona = recortar_a_bloques(zona, [cargar_bloque(b, pais) for b in ids_bloques])
    ids = ids_bloques or [b.id for b in bloques_de_zona(zona_completa, pais)]
    for b in ids:  # un id mal escrito falla aquí, no después de una hora de radar
        cargar_bloque(b, pais)

    trabajo = destino / id_zona / f"_trabajo_{mes}"
    if radar:
        items_s1 = [it for it in buscar(fuente_grd(), zona) if es_iw(it)]
        origen = fuente_grd().nombre
        avisar(f"{mes}: {len(items_s1)} escenas S1 ({origen} GRD) para {len(ids)} bloques")
        escenas = rtc_escenas(items_s1, zona, pais, trabajo, avisar)
    else:
        avisar(f"{mes}: solo Sentinel-2 (sin radar) para {len(ids)} bloques")
        escenas = []
    manifiestos = {}
    try:
        for id_bloque in ids:
            avisar(f"bloque {id_bloque}")
            try:
                with cronometro("bloques"):  # S2, compuesto y escritura (el S1 ya está corregido)
                    manifiestos[id_bloque] = construir_ard(
                        id_zona,
                        destino,
                        avisar,
                        "cdse" if radar else "ninguna",
                        id_bloque=id_bloque,
                        desde=mes,
                        hasta=mes,
                        escenas_s1=escenas,
                    )
            except SinEscenasS2 as e:
                # un bloque sin escenas S2 (mar, borde del país) no tumba el mes de los demás
                avisar(f"bloque {id_bloque}: {e}; se omite")
    finally:
        shutil.rmtree(trabajo, ignore_errors=True)
    return manifiestos

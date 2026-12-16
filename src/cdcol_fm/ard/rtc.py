"""Corrección de relieve (RTC) de Sentinel-1 GRD con sarsen, directamente en la grilla del país.

sarsen escribe su salida en la grilla del DEM, así que el DEM se prepara ya recortado a la
zona y en la grilla nacional: la salida cae alineada con S2 sin remuestrear otra vez.
"""

from __future__ import annotations

import re
import shutil
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import xarray as xr

from cdcol_fm.config import Pais, Zona
from cdcol_fm.fuentes.stac import DEM_GLO30, buscar
from cdcol_fm.ingesta.carga import grilla_destino
from cdcol_fm.nube import cronometro

# Aplanamiento gamma: el estándar para RTC (Small 2011); "nearest" es mucho más rápido.
RADIOMETRIA = "gamma_bilinear"
TROZO = 1024  # chunks por defecto de sarsen.terrain_correction
VENTANA = 2048  # lado (px) de cada corrida de sarsen; acota la memoria
# Hilos de dask dentro de sarsen. Con 4 (los núcleos del runner) los picos pasan de 15 GB.
HILOS_SARSEN = 2
# órbita (absoluta o relativa) de inicio y de fin en el manifest.safe
_ORBITA = re.compile(
    r'(?P<inicio><safe:(?P<tag>orbitNumber|relativeOrbitNumber) type="start">(?P<num>\d+)'
    r'</safe:(?P=tag)>\s*<safe:(?P=tag) type="stop">)(?P<fin>\d+)'
)


def preparar_dem(zona: Zona, pais: Pais, ruta: Path, geobox: Any = None) -> tuple[Path, list[Any]]:
    """Copernicus GLO-30 remuestreado a la grilla nacional y recortado a la zona.

    Devuelve la ruta y las teselas usadas, que van al linaje del producto (ADR 0001).
    """
    import odc.stac
    import rioxarray  # noqa: F401

    if geobox is not None:
        # buscar las teselas del DEM que cubren la grilla pedida, que puede salirse de la zona
        b = geobox.geographic_extent.boundingbox
        zona = zona.model_copy(update={"bbox": (b.left, b.bottom, b.right, b.top)})
    items = buscar(DEM_GLO30, zona)
    if not items:
        raise RuntimeError(f"No hay teselas GLO-30 para la zona {zona.id}")
    dem = odc.stac.load(
        items,
        bands=["data"],
        **grilla_destino(zona, pais, geobox),
        resampling="bilinear",
    )["data"].isel(time=0, drop=True)
    ruta.parent.mkdir(parents=True, exist_ok=True)
    dem.astype("float32").rio.to_raster(ruta)
    return ruta, items


def unificar_orbita(safe: Path) -> list[str]:
    """Deja la órbita de fin igual a la de inicio en el manifiesto; devuelve lo que cambió.

    Una escena que cruza el nodo ascendente (el ecuador, en pasos ascendentes) empieza en una
    órbita y termina en la siguiente. xarray-sentinel 0.9.6 y 0.9.7 rechazan ese manifiesto, y
    con eso caía el mes entero (S1C y S1D sobre la Macarena, mayo de 2025 en adelante). Es solo
    metadato: sarsen ubica la escena con los vectores de órbita de las anotaciones.
    """
    manifiesto = safe / "manifest.safe"
    texto = manifiesto.read_text(encoding="utf-8")
    cambios = [
        f"{m['tag']} {m['num']}-{m['fin']}" for m in _ORBITA.finditer(texto) if m["num"] != m["fin"]
    ]
    if cambios:
        manifiesto.write_text(_ORBITA.sub(r"\g<inicio>\g<num>", texto), encoding="utf-8")
    return cambios


def rtc_escena(safe: Path, polarizacion: str, dem: Path, salida: Path) -> xr.DataArray:
    """gamma0 aplanado por relieve (lineal) de una polarización, en la grilla del DEM."""
    import sarsen

    producto = sarsen.Sentinel1SarProduct(str(safe), measurement_group=f"IW/{polarizacion.upper()}")
    return sarsen.terrain_correction(
        producto,
        dem_urlpath=str(dem),
        output_urlpath=str(salida),
        correct_radiometry=RADIOMETRIA,
        interp_method="linear",
    )


def leer_alineado(ruta: Path, geobox: Any) -> Any:
    """La salida de sarsen como matriz con la fila 0 al norte, igual que ``geobox``.

    sarsen escribe en la grilla del DEM pero con la fila 0 al sur (paso vertical positivo).
    Hasta el 14-dic-2026 se pegaba tal cual y cada ventana quedaba volteada de norte a sur: los
    niveles cuadraban, la ubicación no (ver el README del E01, "ARD usado"). Se voltea si hace
    falta y se comprueba que la esquina y el tamaño sean los de la ventana: si no, falla.
    """
    import rasterio  # type: ignore[import-untyped]

    with rasterio.open(ruta) as f:
        datos = f.read(1)
        t = f.transform
        if t.b != 0 or t.d != 0:
            raise ValueError(f"{ruta}: la salida de sarsen viene rotada ({t})")
        norte = t.f + t.e * f.height if t.e > 0 else t.f
        if t.e > 0:
            datos = datos[::-1]
    g = geobox.affine
    tol = abs(g.a) / 2
    if datos.shape != tuple(geobox.shape) or abs(t.c - g.c) > tol or abs(norte - g.f) > tol:
        raise ValueError(
            f"{ruta}: la salida de sarsen no calza con la ventana: forma {datos.shape} contra "
            f"{tuple(geobox.shape)}, esquina noroeste ({t.c}, {norte}) contra ({g.c}, {g.f})"
        )
    return datos


def _rtc_ventana(safe: Path, polarizacion: str, dem: Path, salida: Path) -> None:
    """Una ventana de RTC con pocos hilos. Corre en un proceso aparte (ver ``correr_aparte``)."""
    import dask

    with dask.config.set(scheduler="threads", num_workers=HILOS_SARSEN):
        rtc_escena(safe, polarizacion, dem, salida)


def correr_aparte(pool: ProcessPoolExecutor, fn: Callable[..., None], *args: Any) -> None:
    """Corre ``fn`` en un proceso nuevo del ``pool`` y espera; los errores suben al llamador.

    sarsen deja ~10 GB retenidos entre ventanas (medido en agosto-diciembre de 2024, runner de
    16 GB): en un proceso aparte, la memoria vuelve al sistema al terminar cada ventana.
    """
    pool.submit(fn, *args).result()


def pool_aparte() -> ProcessPoolExecutor:
    """Un proceso a la vez, nuevo para cada tarea (``spawn``: no hereda la memoria del padre)."""
    import multiprocessing

    contexto = multiprocessing.get_context("spawn")
    return ProcessPoolExecutor(max_workers=1, mp_context=contexto, max_tasks_per_child=1)


@dataclass(frozen=True)
class EscenaRTC:
    """Una escena S1 ya corregida: gamma0 lineal por polarización, en la grilla nacional."""

    item: Any
    rutas: dict[str, Path]
    dem: tuple[Any, ...] = ()  # teselas GLO-30 usadas en la corrección


def geobox_zona(zona: Zona, pais: Pais) -> Any:
    """GeoBox de la zona con bordes en múltiplos de la resolución (alineado con los bloques)."""
    from odc.geo.geobox import GeoBox
    from odc.geo.geom import box

    huella = box(*zona.bbox, "EPSG:4326").to_crs(pais.grilla.crs)
    return GeoBox.from_bbox(
        huella.boundingbox, pais.grilla.crs, resolution=pais.grilla.resolucion_m
    )


def _recorte(item: Any, geobox: Any, pais: Pais) -> tuple[Any, Any] | None:
    """La parte de ``geobox`` que la escena cubre (y la huella de la escena), o None."""
    from odc.geo.geobox import GeoBox
    from odc.geo.geom import Geometry

    huella = Geometry(item.geometry, "EPSG:4326").to_crs(pais.grilla.crs)
    comun = huella.intersection(geobox.extent)
    if comun.is_empty:
        return None
    recorte = GeoBox.from_bbox(
        comun.boundingbox, pais.grilla.crs, resolution=pais.grilla.resolucion_m
    )
    # sarsen trabaja en trozos de 1024 px con un borde de 128: un último trozo más angosto que
    # el borde rompe dask. Se completa a múltiplos de 1024 (lo que sobra sale sin dato).
    alto, ancho = (-(-n // TROZO) * TROZO for n in recorte.shape)
    return GeoBox((alto, ancho), recorte.affine, recorte.crs), comun


def _ventanas(recorte: Any, huella: Any) -> list[tuple[int, int, Any]]:
    """Ventanas de ``VENTANA`` px del recorte que tocan la huella: (fila, columna, geobox)."""
    alto, ancho = recorte.shape
    salida = []
    for f in range(0, alto, VENTANA):
        for c in range(0, ancho, VENTANA):
            # GeoBox no recorta al pasarse del borde: se limita a mano
            sub = recorte[f : min(f + VENTANA, alto), c : min(c + VENTANA, ancho)]
            if sub.extent.intersects(huella):
                salida.append((f, c, sub))
    return salida


def rtc_escenas(
    items: list[Any],
    zona: Zona,
    pais: Pais,
    trabajo: Path,
    avisar: Any = print,
    geobox: Any = None,
) -> list[EscenaRTC]:
    """Baja y corrige cada escena una sola vez, recortada a la zona (o al ``geobox`` dado).

    La corrección corre por ventanas (la zona entera de una vez no cabe en la memoria del
    runner) y cada ventana se escribe en un solo raster por escena y polarización. Los
    bloques luego leen su parte de ese raster, sin volver a descargar nada.
    """
    import rasterio  # type: ignore[import-untyped]
    from rasterio.windows import Window  # type: ignore[import-untyped]

    from cdcol_fm.fuentes.cdse import es_iw
    from cdcol_fm.fuentes.s1 import descargar_safe

    geobox = geobox if geobox is not None else geobox_zona(zona, pais)
    salida = []
    with pool_aparte() as pool:
        for item in sorted((it for it in items if es_iw(it)), key=lambda it: it.datetime):
            r = _recorte(item, geobox, pais)
            if r is None:
                continue
            recorte, huella = r
            ventanas = _ventanas(recorte, huella)
            alto, ancho = recorte.shape
            # antes de corregir: si el proceso muere (p. ej. sin memoria), el log dice en qué escena
            avisar(f"RTC inicio {item.id} {ancho}x{alto} px en {len(ventanas)} ventanas")
            with cronometro("s1_descarga"):
                safe = descargar_safe(item, trabajo / "safe")
            cambios = unificar_orbita(safe)
            if cambios:
                avisar(f"RTC {item.id} cruza el nodo ({', '.join(cambios)}): queda la de inicio")
            rutas = {}
            teselas_dem: dict[str, Any] = {}
            for pol in ("VV", "VH"):
                ruta = trabajo / "rtc" / f"{item.id}_{pol}.tif"
                ruta.parent.mkdir(parents=True, exist_ok=True)
                alto, ancho = recorte.shape
                perfil = {
                    "driver": "GTiff",
                    "width": ancho,
                    "height": alto,
                    "count": 1,
                    "dtype": "float32",
                    "nodata": float("nan"),
                    "crs": str(recorte.crs),
                    "transform": recorte.affine,
                    "tiled": True,
                    "compress": "deflate",
                    "BIGTIFF": "IF_SAFER",
                }
                with rasterio.open(ruta, "w", **perfil) as destino, cronometro("s1_correccion"):
                    for f, c, sub in ventanas:
                        dem, usadas = preparar_dem(zona, pais, trabajo / "dem.tif", sub)
                        teselas_dem.update((t.id, t) for t in usadas)
                        parcial = trabajo / "parcial.tif"
                        correr_aparte(pool, _rtc_ventana, safe, pol, dem, parcial)
                        datos = leer_alineado(parcial, sub)
                        h, w = datos.shape
                        destino.write(datos, 1, window=Window(c, f, w, h))
                rutas[pol] = ruta
            # el SAFE pesa ~1-2 GB: se borra apenas queda el gamma0 recortado
            shutil.rmtree(safe, ignore_errors=True)
            dem_escena = tuple(teselas_dem[k] for k in sorted(teselas_dem))
            salida.append(EscenaRTC(item, rutas, dem_escena))
            libre_gb = shutil.disk_usage(trabajo).free / 1e9
            alto, ancho = recorte.shape
            avisar(
                f"RTC {item.id} {ancho}x{alto} px en {len(ventanas)} ventanas "
                f"(disco libre {libre_gb:.0f} GB)"
            )
    return salida


def s1_en_grilla(escenas: list[EscenaRTC], geobox: Any) -> xr.Dataset | None:
    """Serie S1 (VV, VH) leída de las escenas corregidas en la ventana de ``geobox``."""
    import rioxarray
    from odc.geo.xr import xr_coords

    coords = xr_coords(geobox)
    tol = abs(geobox.resolution.x) / 2
    capas = []
    for escena in escenas:
        pols = {}
        for pol, ruta in escena.rutas.items():
            leida = rioxarray.open_rasterio(ruta, masked=True)
            assert isinstance(leida, xr.DataArray)
            leida = leida.squeeze("band", drop=True).drop_vars("spatial_ref", errors="ignore")
            pols[pol] = leida.reindex(
                x=coords["x"].values, y=coords["y"].values, method="nearest", tolerance=tol
            )
        capa = xr.Dataset(pols)
        if not bool(capa["VV"].notnull().any()):
            continue  # la escena no toca esta ventana
        capas.append(capa.expand_dims(time=[escena.item.datetime.replace(tzinfo=None)]))
    if not capas:
        return None
    serie = xr.concat(capas, dim="time").load()
    # varias escenas del mismo paso (cortes contiguos de la franja) → una sola fecha
    serie = serie.assign_coords(time=serie["time"].dt.floor("D"))
    return serie.groupby("time").mean(skipna=True)


def cargar_s1_cdse(
    items: list[Any],
    zona: Zona,
    pais: Pais,
    trabajo: Path,
    avisar: Any = print,
    geobox: Any = None,
) -> xr.Dataset | None:
    """Serie S1 (VV, VH, lineal) corregida por relieve, en la grilla nacional."""
    geobox = geobox if geobox is not None else geobox_zona(zona, pais)
    return s1_en_grilla(rtc_escenas(items, zona, pais, trabajo, avisar, geobox), geobox)

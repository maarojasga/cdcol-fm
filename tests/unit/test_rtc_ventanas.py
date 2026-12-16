from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import xarray as xr
from affine import Affine
from odc.geo.geobox import GeoBox

from cdcol_fm.ard.rtc import EscenaRTC, geobox_zona, s1_en_grilla
from cdcol_fm.config import cargar_pais, cargar_zona

CRS = "EPSG:9377"


def _raster(ruta: Path, gb: GeoBox, valor: float) -> Path:
    import rioxarray  # noqa: F401
    from odc.geo.xr import xr_coords

    c = xr_coords(gb)
    da = xr.DataArray(
        np.full(gb.shape, valor, dtype="float32"),
        dims=("y", "x"),
        coords={"y": c["y"], "x": c["x"]},
    ).rio.write_crs(CRS)
    da.rio.to_raster(ruta)
    return ruta


def _escena(tmp: Path, nombre: str, gb: GeoBox, valor: float, hora: int) -> EscenaRTC:
    item = SimpleNamespace(id=nombre, datetime=datetime(2024, 1, 8, hora, tzinfo=UTC))
    rutas = {p: _raster(tmp / f"{nombre}_{p}.tif", gb, valor) for p in ("VV", "VH")}
    return EscenaRTC(item, rutas)


def test_ventana_de_bloque_y_union_del_mismo_dia(tmp_path: Path) -> None:
    # dos cortes contiguos del mismo paso: norte (valor 1) y sur (valor 3), 4x4 px cada uno
    norte = GeoBox((4, 4), Affine(10, 0, 1000, 0, -10, 1080), CRS)
    sur = GeoBox((4, 4), Affine(10, 0, 1000, 0, -10, 1040), CRS)
    escenas = [_escena(tmp_path, "a", norte, 1.0, 10), _escena(tmp_path, "b", sur, 3.0, 11)]
    # ventana de 4x4 que cruza el borde entre los dos cortes
    ventana = GeoBox((4, 4), Affine(10, 0, 1000, 0, -10, 1060), CRS)
    s1 = s1_en_grilla(escenas, ventana)
    assert s1 is not None
    assert s1.sizes["time"] == 1  # mismo día → una sola fecha
    vv = s1["VV"].isel(time=0).values
    np.testing.assert_allclose(vv[:2], 1.0)
    np.testing.assert_allclose(vv[2:], 3.0)


def test_escena_fuera_de_la_ventana(tmp_path: Path) -> None:
    lejos = GeoBox((4, 4), Affine(10, 0, 9000, 0, -10, 9000), CRS)
    ventana = GeoBox((4, 4), Affine(10, 0, 1000, 0, -10, 1040), CRS)
    assert s1_en_grilla([_escena(tmp_path, "c", lejos, 1.0, 10)], ventana) is None


def test_geobox_zona_alineado_a_la_resolucion() -> None:
    pais = cargar_pais("colombia")
    gb = geobox_zona(cargar_zona("prueba"), pais)
    x0, y1 = gb.affine.c, gb.affine.f
    assert x0 % 10 == pytest.approx(0) and y1 % 10 == pytest.approx(0)


def test_recorte_en_multiplos_de_trozo() -> None:
    from cdcol_fm.ard.rtc import TROZO, _recorte

    pais = cargar_pais("colombia")
    gb = geobox_zona(cargar_zona("macarena"), pais)
    # una escena que cubre toda la zona
    b = gb.geographic_extent.boundingbox
    anillo = [[b.left, b.bottom], [b.right, b.bottom], [b.right, b.top], [b.left, b.top]]
    item = SimpleNamespace(geometry={"type": "Polygon", "coordinates": [anillo + [anillo[0]]]})
    r = _recorte(item, gb, pais)
    assert r is not None
    recorte, _ = r
    assert all(n % TROZO == 0 for n in recorte.shape)
    assert recorte.affine.c == pytest.approx(gb.affine.c, abs=10)


def test_ventanas_cubren_el_recorte() -> None:
    from odc.geo.geom import box

    from cdcol_fm.ard.rtc import VENTANA, _ventanas

    recorte = GeoBox((3 * 1024, 5 * 1024), Affine(10, 0, 0, 0, -10, 100000), CRS)
    ventanas = _ventanas(recorte, recorte.extent)
    assert len(ventanas) == 2 * 3  # 3072/2048 → 2 filas, 5120/2048 → 3 columnas
    assert sum(sub.shape[0] * sub.shape[1] for _, _, sub in ventanas) == 3 * 5 * 1024**2
    assert all(n % 1024 == 0 for _, _, sub in ventanas for n in sub.shape)
    assert ventanas[1][:2] == (0, VENTANA)
    # una huella que solo toca la esquina superior izquierda
    esquina = box(0, 100000 - 5000, 5000, 100000, CRS)
    assert [(f, c) for f, c, _ in _ventanas(recorte, esquina)] == [(0, 0)]


def test_correr_aparte_usa_un_proceso_nuevo_por_tarea(tmp_path: Path) -> None:
    import shutil

    from cdcol_fm.ard.rtc import correr_aparte, pool_aparte

    origen = tmp_path / "a.txt"
    origen.write_text("hola")
    pool = pool_aparte()
    try:
        correr_aparte(pool, shutil.copyfile, origen, tmp_path / "b.txt")
        correr_aparte(pool, shutil.copyfile, origen, tmp_path / "c.txt")
        with pytest.raises(FileNotFoundError):
            correr_aparte(pool, shutil.copyfile, tmp_path / "no-existe", tmp_path / "d.txt")
    finally:
        pool.shutdown()
    assert (tmp_path / "b.txt").read_text() == (tmp_path / "c.txt").read_text() == "hola"


def test_la_salida_de_sarsen_se_pega_con_el_norte_arriba(tmp_path: Path) -> None:
    """sarsen escribe con la fila 0 al sur: hay que voltearla antes de pegarla (14-dic-2026)."""
    import rasterio

    from cdcol_fm.ard.rtc import leer_alineado

    oeste, norte, n = 4904960.0, 1873920.0, 8
    ventana = GeoBox((n, n), Affine(10, 0, oeste, 0, -10, norte), CRS)
    filas_norte_a_sur = np.arange(n, dtype="float32")[:, None].repeat(n, 1)  # fila 0 = norte

    def escribir(ruta: Path, datos: np.ndarray, transform: Affine) -> None:
        with rasterio.open(ruta, "w", driver="GTiff", width=n, height=n, count=1,
                           dtype="float32", crs=CRS, transform=transform) as d:
            d.write(datos, 1)

    # como sarsen: fila 0 al sur, paso vertical positivo, mismo terreno
    escribir(tmp_path / "sur.tif", filas_norte_a_sur[::-1],
             Affine(10, 0, oeste, 0, 10, norte - 10 * n))
    np.testing.assert_array_equal(leer_alineado(tmp_path / "sur.tif", ventana), filas_norte_a_sur)
    # ya con el norte arriba: se deja igual
    escribir(tmp_path / "norte.tif", filas_norte_a_sur, Affine(10, 0, oeste, 0, -10, norte))
    np.testing.assert_array_equal(leer_alineado(tmp_path / "norte.tif", ventana), filas_norte_a_sur)
    # corrida un píxel: no calza con la ventana, falla en vez de pegar mal
    escribir(tmp_path / "corrida.tif", filas_norte_a_sur, Affine(10, 0, oeste + 10, 0, -10, norte))
    with pytest.raises(ValueError, match="no calza"):
        leer_alineado(tmp_path / "corrida.tif", ventana)


# fragmento del manifest.safe de S1C_IW_GRDH_1SDV_20250601T231216_20250601T231241_002595_005626
_MANIFIESTO = """<xfdu:XFDU><metadataSection><safe:orbitReference>
            <safe:orbitNumber type="start">{a}</safe:orbitNumber>
            <safe:orbitNumber type="stop">{b}</safe:orbitNumber>
            <safe:relativeOrbitNumber type="start">{r}</safe:relativeOrbitNumber>
            <safe:relativeOrbitNumber type="stop">{s}</safe:relativeOrbitNumber>
</safe:orbitReference></metadataSection></xfdu:XFDU>"""


def test_unificar_orbita_de_escena_que_cruza_el_nodo(tmp_path: Path) -> None:
    from cdcol_fm.ard.rtc import unificar_orbita

    safe = tmp_path / "cruza.SAFE"
    safe.mkdir()
    (safe / "manifest.safe").write_text(_MANIFIESTO.format(a=2595, b=2596, r=149, s=150))
    assert unificar_orbita(safe) == ["orbitNumber 2595-2596", "relativeOrbitNumber 149-150"]
    assert (safe / "manifest.safe").read_text() == _MANIFIESTO.format(a=2595, b=2595, r=149, s=149)
    assert unificar_orbita(safe) == []  # ya unificada: no cambia nada

    normal = tmp_path / "normal.SAFE"
    normal.mkdir()
    texto = _MANIFIESTO.format(a=52101, b=52101, r=4, s=4)
    (normal / "manifest.safe").write_text(texto)
    assert unificar_orbita(normal) == [] and (normal / "manifest.safe").read_text() == texto

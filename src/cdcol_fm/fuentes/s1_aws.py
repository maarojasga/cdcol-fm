"""Sentinel-1 GRD desde el bucket público de AWS (``s3://sentinel-s1-l1c``, eu-central-1).

Es el mismo producto que Copernicus, pero el bucket renombra los archivos
(``measurement/iw-vv.tiff`` en vez de ``measurement/s1a-iw-grd-vv-…-001.tiff``). sarsen abre el
SAFE por los nombres de su ``manifest.safe``, así que se baja el manifiesto, se deduce de él qué
archivo del bucket es cada uno y se guarda con su nombre original: el resultado es un SAFE normal.

El bucket es "requester pays": paga quien lee (centavos por escena) con sus credenciales de AWS. A
cambio no hay límite de descargas simultáneas, como en CDSE.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from cdcol_fm.fuentes.cdse import necesario

BUCKET = "sentinel-s1-l1c"
REGION = "eu-central-1"
_PREFIJO = re.compile(
    rf"s3://{BUCKET}/(?P<prefijo>GRD/.+?)/(?:manifest\.safe|measurement/|annotation/)"
)
# s1a-iw-grd-vv-20240103t104355-…-001.tiff → iw-vv.tiff (también dentro de calibration-… y noise-…)
_NOMBRE_ORIGINAL = re.compile(
    r"s1[a-d]-(?P<modo>iw|ew|sm)-grd-(?P<pol>vv|vh|hh|hv)-[0-9a-z-]+\.(?P<ext>tiff|xml)$"
)


def es_aws(item: Any) -> bool:
    return any(a.href.startswith(f"s3://{BUCKET}/") for a in item.assets.values())


def prefijo_producto(item: Any) -> str:
    """Carpeta del producto dentro del bucket, p. ej. ``GRD/2024/1/3/IW/DV/S1A_…_37A6``."""
    for asset in item.assets.values():
        coincidencia = _PREFIJO.match(asset.href)
        if coincidencia:
            return coincidencia.group("prefijo")
    raise ValueError(f"el ítem {item.id} no tiene archivos en s3://{BUCKET}")


def nombre_en_bucket(relativa: str) -> str:
    """Ruta dentro del producto en el bucket para una ruta del manifiesto (nombre original)."""
    carpeta, _, archivo = relativa.rpartition("/")
    nuevo = _NOMBRE_ORIGINAL.sub(lambda m: f"{m['modo']}-{m['pol']}.{m['ext']}", archivo)
    return f"{carpeta}/{nuevo}" if carpeta else nuevo


def archivos_del_manifiesto(manifiesto: bytes) -> list[str]:
    """Rutas relativas (nombres originales) que lista el ``manifest.safe``."""
    raiz = ET.fromstring(manifiesto)
    rutas = []
    for nodo in raiz.iter():
        if nodo.tag.endswith("fileLocation"):
            href = nodo.attrib.get("href", "")
            rutas.append(href.removeprefix("./"))
    return rutas


def descargar_safe(item: Any, destino: Path, cliente: Any = None) -> Path:
    """Baja del bucket lo que la corrección de relieve necesita y lo arma como un SAFE local."""
    if cliente is None:
        import boto3  # type: ignore[import-untyped]

        cliente = boto3.client("s3", region_name=REGION)
    prefijo = prefijo_producto(item)
    nombre = item.properties.get("s1:product_identifier") or prefijo.rsplit("/", 1)[-1]
    local = destino / f"{nombre}.SAFE"
    local.mkdir(parents=True, exist_ok=True)

    manifiesto = cliente.get_object(
        Bucket=BUCKET, Key=f"{prefijo}/manifest.safe", RequestPayer="requester"
    )["Body"].read()
    (local / "manifest.safe").write_bytes(manifiesto)
    for relativa in archivos_del_manifiesto(manifiesto):
        if relativa == "manifest.safe" or not necesario(relativa):
            continue
        ruta = local / relativa
        if ruta.exists() and ruta.stat().st_size > 0:
            continue
        ruta.parent.mkdir(parents=True, exist_ok=True)
        cliente.download_file(
            BUCKET, f"{prefijo}/{nombre_en_bucket(relativa)}", str(ruta),
            ExtraArgs={"RequestPayer": "requester"},
        )
    return local

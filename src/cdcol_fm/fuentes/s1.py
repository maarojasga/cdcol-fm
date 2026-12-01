"""De dónde sale el Sentinel-1 GRD: Copernicus Data Space (``cdse``) o el bucket de AWS (``aws``).

Es el mismo producto de ESA. Se elige con ``CDCOL_S1_ORIGEN`` (por defecto ``cdse``; en AWS Batch,
``aws``: no hay límite de descargas simultáneas y el traslado se queda en la red de AWS). El
linaje guarda el href de cada escena, así que queda dicho de cuál de los dos salió.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from cdcol_fm.fuentes.stac import S1_GRD_CDSE, S1_GRD_ES, Fuente

ORIGENES = {"cdse": S1_GRD_CDSE, "aws": S1_GRD_ES}


def origen() -> str:
    valor = os.environ.get("CDCOL_S1_ORIGEN", "cdse")
    if valor not in ORIGENES:
        raise ValueError(f"CDCOL_S1_ORIGEN={valor}: se espera {' o '.join(ORIGENES)}")
    return valor


def fuente_grd() -> Fuente:
    return ORIGENES[origen()]


def descargar_safe(item: Any, destino: Path) -> Path:
    """Baja el SAFE (solo lo que la corrección de relieve necesita) del origen del ítem."""
    from cdcol_fm.fuentes import cdse, s1_aws

    if s1_aws.es_aws(item):
        return s1_aws.descargar_safe(item, destino)
    return cdse.descargar_safe(item, destino)

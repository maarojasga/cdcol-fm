"""Un área dibujada en el mapa: qué píxeles de cada bloque caen adentro.

La página manda un polígono GeoJSON en lon/lat. Para cada bloque se proyecta al CRS del COG y se
rasteriza sobre su grilla: un píxel entra si su centro cae dentro. Las cifras del chat se calculan
solo con esos píxeles.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

import numpy as np

MAX_VERTICES = 500


class AreaInvalida(ValueError):
    pass


@lru_cache(maxsize=4)
def _hacia(crs: str) -> Any:
    from pyproj import Transformer

    return Transformer.from_crs("EPSG:4326", crs, always_xy=True)


@lru_cache(maxsize=256)
def georef(ruta: str) -> tuple[str, tuple[float, ...], tuple[int, int]]:
    """CRS, transformación afín (6 números) y forma de un COG."""
    import rasterio  # type: ignore[import-untyped]

    with rasterio.open(ruta) as f:
        return f.crs.to_string(), tuple(f.transform)[:6], (f.height, f.width)


@dataclass(frozen=True)
class Area:
    anillo: tuple[tuple[float, float], ...]  # lon/lat, cerrado
    _mascaras: dict[tuple[str, int | None], np.ndarray] = field(
        default_factory=dict, compare=False, repr=False
    )

    @classmethod
    def desde_geojson(cls, geometria: Any) -> Area | None:
        """``None`` si no hay área; ``AreaInvalida`` si la geometría no sirve."""
        if not geometria:
            return None
        if not isinstance(geometria, dict) or geometria.get("type") != "Polygon":
            raise AreaInvalida("el área debe ser un polígono GeoJSON")
        try:
            anillo = [(float(lon), float(lat)) for lon, lat in geometria["coordinates"][0]]
        except (KeyError, IndexError, TypeError, ValueError) as e:
            raise AreaInvalida("coordenadas del área inválidas") from e
        if anillo and anillo[0] != anillo[-1]:
            anillo.append(anillo[0])
        if len(anillo) < 4:
            raise AreaInvalida("el área necesita al menos tres vértices")
        if len(anillo) > MAX_VERTICES:
            raise AreaInvalida(f"el área tiene más de {MAX_VERTICES} vértices")
        if not all(-180 <= lon <= 180 and -90 <= lat <= 90 for lon, lat in anillo):
            raise AreaInvalida("el área tiene coordenadas fuera de rango")
        return cls(tuple(anillo))

    @property
    def huella(self) -> str:
        """Identificador corto y estable (para nombrar imágenes recortadas)."""
        texto = json.dumps([[round(c, 6) for c in p] for p in self.anillo])
        return hashlib.sha1(texto.encode()).hexdigest()[:10]

    def geojson(self) -> dict[str, Any]:
        return {"type": "Polygon", "coordinates": [[list(p) for p in self.anillo]]}

    def km2(self, crs: str) -> float:
        """Superficie del polígono proyectado (fórmula del cordón)."""
        xs, ys = _hacia(crs).transform(*zip(*self.anillo, strict=True))
        doble = sum(x0 * y1 - x1 * y0 for x0, y0, x1, y1 in zip(xs, ys, xs[1:], ys[1:]))
        return abs(doble) / 2 / 1e6

    def bloques_grilla(self, crs: str, lado_m: float, maximo: int = 400) -> list[str]:
        """Ids ``x{col}_y{fila}`` de los bloques de la grilla nacional que el área toca.

        Rasteriza el polígono sobre la grilla de bloques (una celda = un bloque) marcando toda
        celda que toque. ``AreaInvalida`` si el rectángulo envolvente pasa de ``maximo`` bloques.
        """
        import math

        from affine import Affine
        from rasterio.features import geometry_mask  # type: ignore[import-untyped]

        xs, ys = _hacia(crs).transform(*zip(*self.anillo, strict=True))
        col0, col1 = math.floor(min(xs) / lado_m), math.floor(max(xs) / lado_m)
        fila0, fila1 = math.floor(min(ys) / lado_m), math.floor(max(ys) / lado_m)
        ancho, alto = col1 - col0 + 1, fila1 - fila0 + 1
        if ancho * alto > maximo:
            raise AreaInvalida(f"el área es demasiado grande ({ancho} × {alto} bloques de "
                               f"{lado_m / 1000:g} km); dibuja una más pequeña")
        transform = Affine(lado_m, 0, col0 * lado_m, 0, -lado_m, (fila1 + 1) * lado_m)
        poligono = {"type": "Polygon", "coordinates": [list(zip(xs, ys, strict=True))]}
        toca = geometry_mask([poligono], out_shape=(alto, ancho), transform=transform,
                             invert=True, all_touched=True)
        return [f"x{col0 + j}_y{fila1 - i}" for i, j in zip(*np.nonzero(toca), strict=True)]

    def mascara(self, ruta: str, lado: int | None = None) -> np.ndarray:
        """True en los píxeles del COG (reducido a ``lado``×``lado`` si se pide) dentro del área."""
        clave = (ruta, lado)
        if clave not in self._mascaras:
            from affine import Affine
            from rasterio.features import geometry_mask  # type: ignore[import-untyped]

            crs, t, (alto, ancho) = georef(ruta)
            transform = Affine(*t)
            if lado:
                transform = transform * Affine.scale(ancho / lado, alto / lado)
                alto = ancho = lado
            xs, ys = _hacia(crs).transform(*zip(*self.anillo, strict=True))
            poligono = {"type": "Polygon", "coordinates": [list(zip(xs, ys, strict=True))]}
            self._mascaras[clave] = geometry_mask(
                [poligono], out_shape=(alto, ancho), transform=transform, invert=True
            )
        return self._mascaras[clave]

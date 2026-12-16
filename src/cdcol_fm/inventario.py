"""Inventario de lo calculado en una zona, mes a mes, para la página de avances.

Lee solo lo que la corrida ya deja en ``<raiz>/<zona>/``: la lista de archivos del ARD (bloques
listos y tamaño), ``mediciones/<mes>.json`` (tiempo, memoria) y ``manifiesto_*_<mes>.json`` (las
escenas fuente). No abre ningún raster. ``raiz`` es una carpeta local o ``s3://bucket/zonas``.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cdcol_fm.ard.escritura import PRODUCTO

_ARCHIVO_ARD = re.compile(
    r"^(?P<producto>[^/]+)/(?P<bloque>x\d+_y\d+)/(?P<mes>\d{4}-\d{2})/(?P<nombre>[^/]+)$"
)
_MEDICION = re.compile(r"^mediciones/(?P<mes>\d{4}-\d{2})\.json$")
_MANIFIESTO = re.compile(r"^manifiesto_x\d+_y\d+_(?P<mes>\d{4}-\d{2})\.json$")
# S1A_IW_GRDH_1SDV_20250305T103514_… y S2A_T18NXJ_20240901T151719_L2A: satélite y fecha
_S1 = re.compile(r"^(S1[A-D])_\w+?_\w+?_\w+?_(\d{8})T")
_S2 = re.compile(r"^(S2[A-D])_T\w+?_(\d{8})T")
HILOS = 32  # lecturas simultáneas de S3
# el inventario va como JSON dentro de la página de avances, entre estos marcadores
_MARCA = re.compile(
    r'(<script type="application/json" id="datos-inventario">)(.*?)(</script>)', re.S
)


def _listar(raiz: str, zona: str) -> list[tuple[str, int]]:
    """(ruta relativa a ``<raiz>/<zona>``, bytes) de todos los archivos de la zona."""
    if not raiz.startswith("s3://"):
        base = Path(raiz, zona)
        return [(p.relative_to(base).as_posix(), p.stat().st_size)
                for p in base.rglob("*") if p.is_file()]
    import boto3  # type: ignore[import-untyped]

    from cdcol_fm.nube import partir_uri

    bucket, prefijo = partir_uri(raiz)
    completo = f"{prefijo}/{zona}/" if prefijo else f"{zona}/"
    salida = []
    for pagina in boto3.client("s3").get_paginator("list_objects_v2").paginate(
        Bucket=bucket, Prefix=completo
    ):
        salida += [(o["Key"][len(completo):], o["Size"]) for o in pagina.get("Contents", [])]
    return salida


def _leer_json(raiz: str, zona: str, relativas: list[str]) -> dict[str, Any]:
    """Los JSON de ``relativas`` (bajo ``<raiz>/<zona>``), leídos en paralelo.

    Cada bloque-mes tiene su manifiesto: en la Macarena son ~5000 archivos y uno tras otro
    tardaban más de 10 minutos.
    """
    if not raiz.startswith("s3://"):
        return {r: json.loads(Path(raiz, zona, r).read_text(encoding="utf-8")) for r in relativas}
    from concurrent.futures import ThreadPoolExecutor

    import boto3

    from cdcol_fm.nube import partir_uri

    bucket, prefijo = partir_uri(raiz)
    cliente = boto3.client("s3")  # los clientes de boto3 se pueden usar desde varios hilos

    def leer(relativa: str) -> Any:
        clave = f"{prefijo}/{zona}/{relativa}" if prefijo else f"{zona}/{relativa}"
        return json.loads(cliente.get_object(Bucket=bucket, Key=clave)["Body"].read())

    with ThreadPoolExecutor(max_workers=HILOS) as pool:
        return dict(zip(relativas, pool.map(leer, relativas), strict=True))


def _meses(desde: str, hasta: str) -> list[str]:
    a, m = map(int, desde.split("-"))
    salida = []
    while f"{a:04d}-{m:02d}" <= hasta:
        salida.append(f"{a:04d}-{m:02d}")
        a, m = (a + 1, 1) if m == 12 else (a, m + 1)
    return salida


def escenas_del_mes(items: list[dict[str, Any]], mes: str) -> dict[str, Any]:
    """Escenas S1 y S2 adquiridas en el mes, por satélite.

    El manifiesto también lista S2 de los meses anteriores (la ventana de 6 meses de "días desde
    la última vista clara"): esas no cuentan como escenas del mes.
    """
    prefijo = mes.replace("-", "")
    s1: dict[str, set[str]] = defaultdict(set)
    s2: dict[str, set[str]] = defaultdict(set)
    for item in items:
        ident = str(item.get("id", ""))
        for patron, destino in ((_S1, s1), (_S2, s2)):
            m = patron.match(ident)
            if m and m.group(2).startswith(prefijo):
                destino[m.group(1)].add(ident)
    return {
        "s1": sum(len(v) for v in s1.values()),
        "s1_por_satelite": {k: len(v) for k, v in sorted(s1.items())},
        "s2": sum(len(v) for v in s2.values()),
        "s2_por_satelite": {k: len(v) for k, v in sorted(s2.items())},
    }


def inventario(raiz: str, zona: str, desde: str | None, hasta: str,
               n_bloques: int | None = None, producto: str = PRODUCTO) -> dict[str, Any]:
    """Bloques listos, tamaño, escenas, tiempo y memoria por mes de ``desde`` a ``hasta``.

    Sin ``desde``, empieza en el primer mes con algún bloque calculado.
    """
    bloques_mes: dict[str, set[str]] = defaultdict(set)
    bytes_mes: dict[str, int] = defaultdict(int)
    todos: set[str] = set()
    mediciones: list[str] = []
    manifiestos: dict[str, list[str]] = defaultdict(list)
    for relativa, tam in _listar(raiz, zona):
        if m := _ARCHIVO_ARD.match(relativa):
            if m["producto"] != producto:
                continue
            todos.add(m["bloque"])
            bytes_mes[m["mes"]] += tam
            if m["nombre"] == "item.json":  # se escribe al final: el bloque-mes está completo
                bloques_mes[m["mes"]].add(m["bloque"])
        elif m := _MEDICION.match(relativa):
            mediciones.append(m["mes"])
        elif m := _MANIFIESTO.match(relativa):
            manifiestos[m["mes"]].append(relativa)

    total_bloques = n_bloques or len(todos)
    if desde is None:
        desde = min(bloques_mes, default=hasta)
    periodo = _meses(desde, hasta)
    leidos = _leer_json(raiz, zona, [f"mediciones/{m}.json" for m in periodo if m in mediciones]
                        + [r for m in periodo for r in manifiestos[m]])
    meses = []
    for mes in periodo:
        fila: dict[str, Any] = {"mes": mes, "bloques": len(bloques_mes[mes]),
                                "gb": round(bytes_mes[mes] / 1e9, 2)}
        if mes in mediciones:
            med = leidos[f"mediciones/{mes}.json"]
            etapas = med.get("etapas_s", {})
            # la última corrida del mes: puede ser de solo los bloques que faltaban
            medidos = med.get("bloques")
            fila |= {"horas": round(med["segundos"] / 3600, 2),
                     "horas_radar": round(etapas.get("s1_correccion", 0) / 3600, 2),
                     "memoria_gb": round(med.get("memoria_max_mb", 0) / 1000, 1),
                     "bloques_medidos": total_bloques if medidos == "todos" else len(medidos or [])}
        items = [i for r in manifiestos[mes] for i in leidos[r]["items_fuente"]]
        fila |= escenas_del_mes(items, mes)
        meses.append(fila)

    completos = [f for f in meses if f["bloques"] == total_bloques]
    s1_sat: dict[str, int] = defaultdict(int)
    for f in meses:
        for sat, n in f["s1_por_satelite"].items():
            s1_sat[sat] += n
    return {
        "zona": zona,
        "producto": producto,
        "generado": datetime.now(UTC).strftime("%Y-%m-%dT%H:%MZ"),
        "bloques_zona": total_bloques,
        "meses": meses,
        "totales": {
            "meses": len(meses),
            "meses_completos": len(completos),
            "bloques_mes": sum(f["bloques"] for f in meses),
            "bloques_mes_esperados": total_bloques * len(meses),
            "gb": round(sum(f["gb"] for f in meses), 1),
            "horas": round(sum(f.get("horas", 0) for f in meses), 1),
            "horas_radar": round(sum(f.get("horas_radar", 0) for f in meses), 1),
            "s1": sum(f["s1"] for f in meses),
            "s1_por_satelite": dict(sorted(s1_sat.items())),
            "s2": sum(f["s2"] for f in meses),
        },
    }


def incrustar(pagina: Path, datos: dict[str, Any]) -> None:
    """Reemplaza el JSON del inventario dentro de la página (entre sus marcadores)."""
    texto = pagina.read_text(encoding="utf-8")
    if not _MARCA.search(texto):
        raise ValueError(f"{pagina} no tiene el bloque <script id=\"datos-inventario\">")
    # "</" escapado: el JSON no puede cerrar el <script> que lo contiene
    cuerpo = json.dumps(datos, ensure_ascii=False, indent=1).replace("</", "<\\/")
    pagina.write_text(_MARCA.sub(lambda m: m[1] + "\n" + cuerpo + "\n" + m[3], texto, count=1),
                      encoding="utf-8")

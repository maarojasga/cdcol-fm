"""Pedidos de cálculo desde la página (ADR 0006): de un área y un periodo, lo que falta va a Batch.

Un pedido se planea (qué bloques × meses ya están, cuáles están en proceso y cuáles faltan), se
estima (tiempo y costo) y, si la persona lo confirma, se envía: un trabajo de AWS Batch por mes con
los bloques que faltan, con el mismo `cdcol ard-mes` del ADR 0005 sobre la zona nacional.
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from cdcol_fm.chat.area import Area
from cdcol_fm.chat.datos import Almacen
from cdcol_fm.chat.herramientas import ErrorHerramienta, bloques_grilla

ZONA_NACIONAL = "colombia"
MES_MINIMO = "2019-01"  # Sentinel-2 L2A cubre Colombia de forma pareja desde fines de 2018
MAX_BLOQUES = int(os.environ.get("CDCOL_MAX_BLOQUES", "25"))
MAX_MESES = int(os.environ.get("CDCOL_MAX_MESES", "12"))
# bloques × meses que una persona puede pedir por día (el tope duro es MaxVcpus de la cola)
CUOTA_DIARIA = int(os.environ.get("CDCOL_CUOTA_CALCULO", "200"))
# estimación gruesa, de la medición del 18-nov-2026 (1 bloque, 55 min) y de Actions (15 bloques,
# 1-2,5 h): la corrección de radar es por escena, cada bloque agrega poco
HORAS_BASE, HORAS_POR_BLOQUE = 0.9, 0.08
USD_POR_HORA = 0.09  # Fargate Spot, 4 vCPU y 16 GB en us-west-2, con disco extra
# trabajos que corren a la vez: MaxVcpus de la cola (48) / 4 vCPU por trabajo
PARALELOS = int(os.environ.get("CDCOL_PARALELOS", "12"))
ACTIVOS = ("SUBMITTED", "PENDING", "RUNNABLE", "STARTING", "RUNNING")


def meses_entre(desde: str, hasta: str) -> list[str]:
    a0, m0 = (int(p) for p in desde.split("-"))
    a1, m1 = (int(p) for p in hasta.split("-"))
    return [f"{t // 12:04d}-{t % 12 + 1:02d}" for t in range(a0 * 12 + m0 - 1, a1 * 12 + m1)]


def ultimo_mes_completo(hoy: datetime | None = None) -> str:
    hoy = hoy or datetime.now(UTC)
    t = hoy.year * 12 + hoy.month - 2
    return f"{t // 12:04d}-{t % 12 + 1:02d}"


@dataclass
class Plan:
    zona: str
    bloques: list[str]
    meses: list[str]
    hechos: dict[str, list[str]] = field(default_factory=dict)  # mes → bloques ya calculados
    en_proceso: dict[str, list[str]] = field(default_factory=dict)
    faltan: dict[str, list[str]] = field(default_factory=dict)

    @property
    def n_faltan(self) -> int:
        return sum(len(b) for b in self.faltan.values())

    def estimacion(self) -> dict[str, float]:
        horas = [HORAS_BASE + HORAS_POR_BLOQUE * len(b) for b in self.faltan.values() if b]
        return {
            "horas_reloj": round(max(horas, default=0) * -(-len(horas) // PARALELOS), 1),
            "usd": round(sum(horas) * USD_POR_HORA, 2),
        }

    def a_dict(self) -> dict[str, Any]:
        total = len(self.bloques) * len(self.meses)
        hechos = sum(len(b) for b in self.hechos.values())
        proceso = sum(len(b) for b in self.en_proceso.values())
        return {
            "zona": self.zona, "bloques": self.bloques, "meses": self.meses,
            "total": total, "calculados": hechos, "en_proceso": proceso, "faltan": self.n_faltan,
            "faltan_por_mes": {m: b for m, b in self.faltan.items() if b},
            "estimacion": self.estimacion(),
        }


def planear(
    almacen: Almacen,
    area: Area,
    desde: str,
    hasta: str,
    activos: set[tuple[str, str]] | None = None,
    zona: str = ZONA_NACIONAL,
) -> Plan:
    """Qué bloques × meses del área y el periodo hay, cuáles se calculan y cuáles faltan."""
    if desde < MES_MINIMO:
        raise ErrorHerramienta(f"el periodo empieza antes de {MES_MINIMO}")
    if hasta > ultimo_mes_completo():
        raise ErrorHerramienta(f"el periodo pasa del último mes completo ({ultimo_mes_completo()})")
    meses = meses_entre(desde, hasta)
    if not meses:
        raise ErrorHerramienta("el periodo está vacío")
    if len(meses) > MAX_MESES:
        raise ErrorHerramienta(f"{len(meses)} meses; el máximo por pedido es {MAX_MESES}")
    bloques = sorted(bloques_grilla(zona, area))
    if len(bloques) > MAX_BLOQUES:
        raise ErrorHerramienta(f"el área toca {len(bloques)} bloques; el máximo por pedido es "
                               f"{MAX_BLOQUES} (unos {MAX_BLOQUES * 105} km²)")
    calculados = set(almacen.bloques(zona))
    meses_de = {b: set(almacen.meses(zona, b)) if b in calculados else set() for b in bloques}
    activos = activos or set()
    plan = Plan(zona, bloques, meses)
    for m in meses:
        plan.hechos[m] = [b for b in bloques if m in meses_de[b]]
        plan.en_proceso[m] = [b for b in bloques if m not in meses_de[b] and (m, b) in activos]
        plan.faltan[m] = [b for b in bloques
                          if m not in meses_de[b] and (m, b) not in activos]
    return plan


class Calculadora:
    """Lanza y sigue los trabajos de Batch de los pedidos."""

    def __init__(self, cola: str, definicion: str, destino: str, cliente: Any = None) -> None:
        if cliente is None:
            import boto3  # type: ignore[import-untyped]

            cliente = boto3.client("batch")
        self.batch = cliente
        self.cola, self.definicion, self.destino = cola, definicion, destino

    @classmethod
    def de_entorno(cls) -> Calculadora | None:
        cola, definicion = os.environ.get("CDCOL_COLA"), os.environ.get("CDCOL_DEFINICION")
        destino = os.environ.get("CDCOL_DATOS", "")
        if not (cola and definicion and destino.startswith("s3://")):
            return None
        return cls(cola, definicion, destino)

    def activos(self) -> set[tuple[str, str]]:
        """(mes, bloque) de los trabajos que aún no terminan, para no lanzarlos dos veces."""
        ids = []
        for estado in ACTIVOS:
            paginas = self.batch.get_paginator("list_jobs").paginate(
                jobQueue=self.cola, jobStatus=estado
            )
            ids += [j["jobId"] for p in paginas for j in p["jobSummaryList"]]
        pares = set()
        for i in range(0, len(ids), 100):
            for t in self.batch.describe_jobs(jobs=ids[i : i + 100])["jobs"]:
                p = t.get("parameters", {})
                pares |= {(p.get("mes", ""), b) for b in p.get("bloques", "").split(",") if b}
        return pares

    def enviar(self, plan: Plan, usuario: str) -> dict[str, Any]:
        id_pedido = uuid.uuid4().hex[:12]
        trabajos = []
        for mes, bloques in plan.faltan.items():
            if not bloques:
                continue
            r = self.batch.submit_job(
                jobName=f"pedido-{id_pedido}-{mes}",
                jobQueue=self.cola,
                jobDefinition=self.definicion,
                parameters={"zona": plan.zona, "mes": mes, "bloques": ",".join(bloques)},
            )
            trabajos.append({"mes": mes, "bloques": bloques, "trabajo": r["jobId"]})
        return {
            "id": id_pedido, "usuario": usuario, "zona": plan.zona,
            "creado": datetime.now(UTC).isoformat(timespec="seconds"),
            "bloques": plan.bloques, "meses": plan.meses, "trabajos": trabajos,
            "estimacion": plan.estimacion(),
        }

    def estados(self, ids: list[str]) -> dict[str, dict[str, Any]]:
        salida = {}
        for i in range(0, len(ids), 100):
            for t in self.batch.describe_jobs(jobs=ids[i : i + 100])["jobs"]:
                salida[t["jobId"]] = {"estado": t["status"], "razon": t.get("statusReason", "")}
        return salida


def resumen_estado(pedido: dict[str, Any], estados: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """El pedido con el estado de cada trabajo y uno general (en proceso, listo, con fallas)."""
    trabajos = []
    for t in pedido["trabajos"]:
        e = estados.get(t["trabajo"], {"estado": "DESCONOCIDO", "razon": ""})
        trabajos.append({**t, **e})
    valores = {t["estado"] for t in trabajos}
    if not trabajos:
        general = "nada que calcular"
    elif valores & set(ACTIVOS):
        general = "en proceso"
    elif valores == {"SUCCEEDED"}:
        general = "listo"
    else:
        general = "con fallas"
    return {**pedido, "trabajos": trabajos, "estado": general}

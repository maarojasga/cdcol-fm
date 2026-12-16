import json
from pathlib import Path

import pytest

from cdcol_fm.inventario import escenas_del_mes, incrustar, inventario


def _zona(raiz: Path) -> None:
    """Dos bloques: enero completo (medido entero), febrero con uno solo (medido aparte)."""
    z = raiz / "macarena"
    for bloque, meses in (("x1_y1", ["2025-01", "2025-02"]), ("x2_y1", ["2025-01"])):
        for mes in meses:
            carpeta = z / "ard_s1s2_mensual" / bloque / mes
            carpeta.mkdir(parents=True)
            (carpeta / "B04.tif").write_bytes(b"0" * 1000)
            (carpeta / "item.json").write_text("{}")
    # un bloque-mes a medio escribir (sin item.json) no cuenta como listo
    (z / "ard_s1s2_mensual" / "x2_y1" / "2025-02").mkdir()
    (z / "ard_s1s2_mensual" / "x2_y1" / "2025-02" / "B04.tif").write_bytes(b"0" * 500)
    (z / "mediciones").mkdir()
    (z / "mediciones" / "2025-01.json").write_text(json.dumps(
        {"bloques": "todos", "segundos": 7200, "memoria_max_mb": 3000,
         "etapas_s": {"s1_correccion": 3600}}))
    (z / "mediciones" / "2025-02.json").write_text(json.dumps(
        {"bloques": ["x1_y1"], "segundos": 1800, "memoria_max_mb": 2000, "etapas_s": {}}))
    items = [{"id": "S1A_IW_GRDH_1SDV_20250105T103514_20250105T103539_057468_07126A"},
             {"id": "S1C_IW_GRDH_1SDV_20250110T104209_20250110T104234_001640_002A42"},
             {"id": "S2B_T18NXJ_20250103T152654_L2A"},
             {"id": "S2A_T18NXJ_20241003T151721_L2A"}]  # de la ventana de 6 meses: no cuenta
    for bloque in ("x1_y1", "x2_y1"):  # cada bloque repite las escenas que comparten
        (z / f"manifiesto_{bloque}_2025-01.json").write_text(json.dumps({"items_fuente": items}))


def test_inventario_por_mes_y_totales(tmp_path: Path) -> None:
    _zona(tmp_path)
    d = inventario(str(tmp_path), "macarena", None, "2025-03")
    enero, febrero, marzo = d["meses"]
    assert d["bloques_zona"] == 2 and [f["mes"] for f in d["meses"]] == ["2025-01", "2025-02",
                                                                         "2025-03"]
    assert enero["bloques"] == 2 and enero["horas"] == 2.0 and enero["horas_radar"] == 1.0
    assert enero["bloques_medidos"] == 2 and enero["memoria_gb"] == 3.0
    assert enero["s1"] == 2 and enero["s1_por_satelite"] == {"S1A": 1, "S1C": 1}
    assert enero["s2"] == 1  # sin repetir y sin la escena de octubre
    assert febrero["bloques"] == 1 and febrero["bloques_medidos"] == 1 and febrero["s1"] == 0
    assert marzo["bloques"] == 0 and "horas" not in marzo
    t = d["totales"]
    assert (t["meses"], t["meses_completos"], t["bloques_mes"], t["bloques_mes_esperados"]) == (
        3, 1, 3, 6)
    assert t["s1_por_satelite"] == {"S1A": 1, "S1C": 1}


def test_escenas_del_mes_ignora_otros_meses() -> None:
    items = [{"id": "S1A_IW_GRDH_1SDV_20250131T235959_20250201T000024_057468_07126A"},
             {"id": "S1D_IW_GRDH_1SDV_20250201T103514_20250201T103539_000100_00010A"}]
    assert escenas_del_mes(items, "2025-02")["s1_por_satelite"] == {"S1D": 1}


def test_incrustar_reemplaza_solo_el_bloque_de_datos(tmp_path: Path) -> None:
    pagina = tmp_path / "avances.html"
    pagina.write_text('<p>antes</p><script type="application/json" id="datos-inventario">{}'
                      "</script><script>var x = 1;</script>", encoding="utf-8")
    incrustar(pagina, {"nota": "</script><b>"})
    texto = pagina.read_text(encoding="utf-8")
    assert texto.startswith("<p>antes</p>") and texto.endswith("<script>var x = 1;</script>")
    assert texto.count("</script>") == 2  # el JSON no cierra el <script> antes de tiempo
    datos = texto.split('id="datos-inventario">')[1].split("</script>")[0]
    assert json.loads(datos) == {"nota": "</script><b>"}
    sin_marca = tmp_path / "otra.html"
    sin_marca.write_text("<p></p>", encoding="utf-8")
    with pytest.raises(ValueError, match="datos-inventario"):
        incrustar(sin_marca, {})

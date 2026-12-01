"""Sentinel-1 GRD desde el bucket de AWS: rearmar el SAFE con los nombres del manifiesto."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cdcol_fm.fuentes import s1_aws

PRODUCTO = "S1A_IW_GRDH_1SDV_20240103T104355_20240103T104420_051941_0646A2_37A6"
PREFIJO = f"GRD/2024/1/3/IW/DV/{PRODUCTO}"
LARGO = "20240103t104355-20240103t104420-051941-0646a2"
MANIFIESTO = f"""<?xml version="1.0"?>
<xfdu:XFDU xmlns:xfdu="urn:ccsds:schema:xfdu:1">
 <dataObjectSection>
  <dataObject><byteStream><fileLocation href="./measurement/s1a-iw-grd-vv-{LARGO}-001.tiff"/>
  </byteStream></dataObject>
  <dataObject><byteStream><fileLocation href="./measurement/s1a-iw-grd-vh-{LARGO}-002.tiff"/>
  </byteStream></dataObject>
  <dataObject><byteStream><fileLocation href="./annotation/s1a-iw-grd-vv-{LARGO}-001.xml"/>
  </byteStream></dataObject>
  <dataObject><byteStream>
   <fileLocation href="./annotation/calibration/calibration-s1a-iw-grd-vv-{LARGO}-001.xml"/>
  </byteStream></dataObject>
  <dataObject><byteStream>
   <fileLocation href="./annotation/rfi/rfi-s1a-iw-grd-vv-{LARGO}-001.xml"/>
  </byteStream></dataObject>
  <dataObject><byteStream><fileLocation href="./preview/quick-look.png"/></byteStream></dataObject>
 </dataObjectSection>
</xfdu:XFDU>""".encode()


def test_nombre_en_el_bucket() -> None:
    assert s1_aws.nombre_en_bucket(f"measurement/s1a-iw-grd-vv-{LARGO}-001.tiff") == (
        "measurement/iw-vv.tiff"
    )
    assert s1_aws.nombre_en_bucket(f"annotation/s1b-iw-grd-vh-{LARGO}-002.xml") == (
        "annotation/iw-vh.xml"
    )
    assert s1_aws.nombre_en_bucket(
        f"annotation/calibration/calibration-s1a-iw-grd-vv-{LARGO}-001.xml"
    ) == "annotation/calibration/calibration-iw-vv.xml"
    assert s1_aws.nombre_en_bucket("manifest.safe") == "manifest.safe"


def test_prefijo_del_producto_y_origen() -> None:
    item = SimpleNamespace(id=PRODUCTO, assets={
        "vv": SimpleNamespace(href=f"s3://sentinel-s1-l1c/{PREFIJO}/measurement/iw-vv.tiff"),
    })
    assert s1_aws.es_aws(item)
    assert s1_aws.prefijo_producto(item) == PREFIJO
    otro = SimpleNamespace(id="x", assets={"a": SimpleNamespace(href="s3://eodata/x.SAFE/a")})
    assert not s1_aws.es_aws(otro)
    with pytest.raises(ValueError):
        s1_aws.prefijo_producto(otro)


def test_descarga_arma_un_safe_con_los_nombres_originales(tmp_path: Path) -> None:
    class S3Falso:
        def __init__(self) -> None:
            self.pedidos: list[tuple[str, dict[str, Any]]] = []

        def get_object(  # noqa: N803 (nombres de boto3)
            self, Bucket: str, Key: str, RequestPayer: str
        ) -> dict[str, Any]:
            assert (Bucket, Key, RequestPayer) == (s1_aws.BUCKET, f"{PREFIJO}/manifest.safe",
                                                   "requester")
            return {"Body": SimpleNamespace(read=lambda: MANIFIESTO)}

        def download_file(  # noqa: N803 (nombres de boto3)
            self, bucket: str, clave: str, ruta: str, ExtraArgs: dict[str, Any]
        ) -> None:
            self.pedidos.append((clave, ExtraArgs))
            Path(ruta).write_text(clave)

    item = SimpleNamespace(
        id=PRODUCTO, properties={"s1:product_identifier": PRODUCTO},
        assets={"vv": SimpleNamespace(
            href=f"s3://sentinel-s1-l1c/{PREFIJO}/measurement/iw-vv.tiff")},
    )
    s3 = S3Falso()
    safe = s1_aws.descargar_safe(item, tmp_path, s3)
    assert safe.name == f"{PRODUCTO}.SAFE"
    bajados = sorted(c.removeprefix(PREFIJO + "/") for c, _ in s3.pedidos)
    # sin rfi ni vista previa: solo lo que necesita la corrección de relieve
    assert bajados == ["annotation/calibration/calibration-iw-vv.xml", "annotation/iw-vv.xml",
                       "measurement/iw-vh.tiff", "measurement/iw-vv.tiff"]
    assert all(e == {"RequestPayer": "requester"} for _, e in s3.pedidos)
    # cada archivo quedó con el nombre que espera el manifiesto
    assert (safe / "manifest.safe").read_bytes() == MANIFIESTO
    tiff = safe / f"measurement/s1a-iw-grd-vv-{LARGO}-001.tiff"
    assert tiff.read_text().endswith("iw-vv.tiff")
    # una segunda descarga no vuelve a bajar lo que ya está
    s1_aws.descargar_safe(item, tmp_path, s3)
    assert len(s3.pedidos) == 4


def test_origen_del_radar(monkeypatch: pytest.MonkeyPatch) -> None:
    from cdcol_fm.fuentes import s1

    monkeypatch.delenv("CDCOL_S1_ORIGEN", raising=False)
    assert s1.origen() == "cdse" and s1.fuente_grd().url.startswith("https://stac.dataspace")
    monkeypatch.setenv("CDCOL_S1_ORIGEN", "aws")
    assert s1.fuente_grd().url.startswith("https://earth-search")
    monkeypatch.setenv("CDCOL_S1_ORIGEN", "otro")
    with pytest.raises(ValueError):
        s1.origen()

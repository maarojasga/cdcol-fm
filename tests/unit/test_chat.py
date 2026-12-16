"""El chat con los datos: herramientas sobre un ARD sintético y el bucle con un cliente falso."""

import json
import threading
import urllib.request
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pytest
import xarray as xr

from cdcol_fm.chat import herramientas
from cdcol_fm.chat.agente import Conversacion, Seleccion, responder
from cdcol_fm.chat.datos import Almacen
from cdcol_fm.chat.herramientas import ErrorHerramienta, ejecutar

BLOQUES = ["x479_y182", "x480_y182"]
MESES = ["2024-01", "2024-02"]
LADO = 16


def _escribir(tmp_path: Any) -> Almacen:
    """Dos bloques × dos meses con valores conocidos.

    NDVI 0,5 (B08 3000, B04 1000) salvo una columna sin dato óptico; VV −10 dB en enero y −7 en
    febrero; n_validas_s2 = 0 en la mitad norte en febrero (sin vista limpia).
    """
    import rioxarray  # noqa: F401

    from cdcol_fm.ard.bandas import BANDAS_ARD
    from cdcol_fm.ard.escritura import escribir_mes

    for b in BLOQUES:
        # la esquina noroeste del bloque en la grilla nacional (bloques de 10 240 m)
        col, fila = (int(p) for p in b[1:].split("_y"))
        x = col * 10240.0 + 10.0 * (np.arange(LADO) + 0.5)
        y = (fila + 1) * 10240.0 - 10.0 * (np.arange(LADO) + 0.5)
        for mes in MESES:
            ds = xr.Dataset(coords={"time": pd.Timestamp(f"{mes}-01"), "y": y, "x": x})
            for banda in BANDAS_ARD:
                ds[banda] = (("y", "x"), np.full((LADO, LADO), 2000.0, dtype="float32"))
            ds["B08"][:] = 3000.0
            ds["B04"][:] = 1000.0
            ds["B04"][:, 0] = np.nan  # se escribe como 0 = sin dato
            ds["VV"][:] = -10.0 if mes == "2024-01" else -7.0
            n = np.full((LADO, LADO), 4, dtype="uint8")
            if mes == "2024-02":
                n[: LADO // 2] = 0
            ds["n_validas_s2"] = (("y", "x"), n)
            ds["dias_desde_clara"] = ds["dias_desde_clara"].astype("uint16")
            ds["prob_nube"] = (("y", "x"), np.full((LADO, LADO), 30, dtype="uint8"))
            ds["n_adq_s1"] = ds["n_adq_s1"].astype("uint8")
            escribir_mes(ds.rio.write_crs("EPSG:9377"), tmp_path, "macarena", [], "abc", b)
    return Almacen(tmp_path)


@pytest.fixture
def almacen(tmp_path: Any, monkeypatch: Any) -> Almacen:
    monkeypatch.setattr(herramientas, "CARPETA_IMAGENES", tmp_path / "imagenes")
    return _escribir(tmp_path / "datos")


def test_lista_lo_calculado(almacen: Almacen) -> None:
    assert almacen.zonas() == ["macarena"]
    assert almacen.bloques("macarena") == BLOQUES
    assert almacen.meses("macarena", BLOQUES[0]) == MESES
    resumen, figura = ejecutar(almacen, "resumen_zona", {"zona": "macarena"})
    assert resumen["meses_calculados"] == MESES and resumen["bloques"] == 2 and figura is None


def test_estadistica_con_valores_conocidos(almacen: Almacen) -> None:
    salida, figura = ejecutar(almacen, "estadistica", {"zona": "macarena", "variable": "ndvi"})
    enero = salida["por_mes"][0]
    assert enero["mes"] == "2024-01" and enero["bloques"] == 2
    assert enero["p50"] == pytest.approx(0.5)
    assert enero["con_dato_pct"] == pytest.approx(100 * (LADO - 1) / LADO, abs=0.1)
    assert figura["tipo"] == "serie" and [p["mes"] for p in figura["puntos"]] == MESES


def test_calidad_y_comparar(almacen: Almacen) -> None:
    salida, _ = ejecutar(almacen, "calidad", {"zona": "macarena", "bloques": [BLOQUES[0]]})
    pct = [f["sin_vista_optica_limpia_pct"] for f in salida["por_mes"]]
    assert pct == [0.0, 50.0]
    c, _ = ejecutar(almacen, "comparar", {"zona": "macarena", "variable": "vv",
                                          "mes_a": "2024-01", "mes_b": "2024-02"})
    assert c["diferencia_b_menos_a"]["p50"] == pytest.approx(3.0)
    assert c["subio_notable_pct"] == 100.0 and c["bajo_notable_pct"] == 0.0


def test_mapa_escribe_imagenes_ubicadas(almacen: Almacen) -> None:
    salida, figura = ejecutar(almacen, "mapa", {"zona": "macarena", "capa": "color",
                                                "mes": "2024-01"})
    assert salida["bloques_pintados"] == 2
    for pieza in figura["piezas"]:
        assert (herramientas.CARPETA_IMAGENES / pieza["imagen"]).exists()
        lon, lat = np.array(pieza["esquinas"]).mean(axis=0)
        assert -80 < lon < -66 and -5 < lat < 13  # el bloque cae en Colombia


@pytest.mark.parametrize(
    "nombre,entrada,mensaje",
    [
        ("estadistica", {"zona": "macarena", "variable": "temperatura"}, "no existe"),
        ("estadistica", {"zona": "macarena", "variable": "ndvi", "meses": ["2023-05"]},
         "sin datos"),
        ("estadistica", {"zona": "otra", "variable": "ndvi"}, "no tiene datos"),
        ("calidad", {"zona": "macarena", "radio": 3}, "desconocidos"),
        ("mapa", {"zona": "macarena", "capa": "color"}, "faltan"),
        ("borrar", {}, "desconocida"),
    ],
)
def test_entradas_invalidas_vuelven_como_error(
    almacen: Almacen, nombre: str, entrada: dict[str, Any], mensaje: str
) -> None:
    with pytest.raises(ErrorHerramienta, match=mensaje):
        ejecutar(almacen, nombre, entrada)


class Bloque(SimpleNamespace):
    """Bloque de contenido como los del SDK: se serializa con model_dump."""

    def model_dump(self, **_: Any) -> dict[str, Any]:
        return dict(vars(self))


class ClienteFalso:
    """Responde con un guion: primero pide una herramienta, luego contesta con texto."""

    def __init__(self, guion: list[SimpleNamespace]) -> None:
        self.guion = guion
        self.llamadas: list[dict[str, Any]] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._crear))

    def _crear(self, **kwargs: Any) -> SimpleNamespace:
        # copia de los mensajes: la lista sigue creciendo después de la llamada
        self.llamadas.append({**kwargs, "messages": list(kwargs["messages"])})
        return self.guion.pop(0)


def _respuesta(stop: str, *bloques: SimpleNamespace) -> SimpleNamespace:
    uso = SimpleNamespace(input_tokens=10, output_tokens=5, cache_read_input_tokens=0)
    return SimpleNamespace(stop_reason=stop, content=list(bloques), usage=uso)


def _cliente_ndvi() -> ClienteFalso:
    return ClienteFalso([
        _respuesta("tool_use", Bloque(type="tool_use", id="t1", name="estadistica",
                                               input={"variable": "ndvi"})),
        _respuesta("end_turn", Bloque(type="text", text="El NDVI mediano es 0,5.")),
    ])


def test_el_bucle_ejecuta_herramientas_y_completa_la_seleccion(almacen: Almacen) -> None:
    cliente = _cliente_ndvi()
    conv = Conversacion()
    r = responder(conv, "¿Cómo está la vegetación?", almacen,
                  Seleccion("macarena", [BLOQUES[0]]), cliente)
    assert r.texto == "El NDVI mediano es 0,5."
    # la zona y los bloques que el modelo omitió salen de la selección del mapa
    assert r.pasos[0]["entrada"] == {"variable": "ndvi", "zona": "macarena",
                                     "bloques": [BLOQUES[0]]}
    assert r.pasos[0]["salida"]["por_mes"][0]["bloques"] == 1
    assert [f["tipo"] for f in r.figuras] == ["serie"]
    assert [m["role"] for m in conv.mensajes] == ["user", "assistant", "user", "assistant"]
    resultado = conv.mensajes[2]["content"][0]
    assert resultado["tool_use_id"] == "t1" and "is_error" not in resultado
    primera = cliente.llamadas[0]
    assert primera["model"] == "claude-opus-5-5"
    assert primera["extra_body"]["fallbacks"] == "default"
    assert "macarena" in primera["messages"][0]["content"]


def test_un_error_de_herramienta_vuelve_al_modelo(almacen: Almacen) -> None:
    cliente = ClienteFalso([
        _respuesta("tool_use", Bloque(type="tool_use", id="t1", name="estadistica",
                                               input={"variable": "lluvia"})),
        _respuesta("end_turn", Bloque(type="text", text="No hay lluvia en el cubo.")),
    ])
    conv = Conversacion()
    r = responder(conv, "¿Cuánto llovió?", almacen, Seleccion("macarena"), cliente)
    assert r.pasos[0]["error"] is True
    assert conv.mensajes[2]["content"][0]["is_error"] is True


def test_rechazo_del_modelo(almacen: Almacen) -> None:
    cliente = ClienteFalso([_respuesta("refusal")])
    r = responder(Conversacion(), "...", almacen, Seleccion("macarena"), cliente)
    assert "No puedo responder" in r.texto


def test_servidor_local(almacen: Almacen) -> None:
    from cdcol_fm.chat.servidor import crear_servidor

    servidor = crear_servidor(almacen, 0, _cliente_ndvi())
    hilo = threading.Thread(target=servidor.serve_forever, daemon=True)
    hilo.start()
    base = f"http://127.0.0.1:{servidor.server_address[1]}"
    try:
        zonas = json.load(urllib.request.urlopen(f"{base}/api/zonas"))
        # la zona nacional va primero aunque esté vacía: ahí se piden cálculos nuevos
        assert [z["zona"] for z in zonas] == ["colombia", "macarena"]
        assert zonas[0]["por_pedido"] and zonas[0]["bloques"] == []
        assert zonas[0]["meses_posibles"][0] == "2019-01"
        assert len(zonas[1]["bloques"]) == 2
        pedido = urllib.request.Request(
            f"{base}/api/chat", method="POST", headers={"Content-Type": "application/json"},
            data=json.dumps({"zona": "macarena", "pregunta": "¿Vegetación?"}).encode(),
        )
        r = json.load(urllib.request.urlopen(pedido))
        assert r["texto"] == "El NDVI mediano es 0,5." and r["conversacion"]
        figura = json.load(urllib.request.urlopen(
            f"{base}/api/mapa?zona=macarena&capa=ndvi&mes=2024-01"))
        imagen = urllib.request.urlopen(f"{base}/api/imagen/{figura['piezas'][0]['imagen']}")
        assert imagen.headers["Content-Type"] == "image/png"
        assert urllib.request.urlopen(f"{base}/").headers["Content-Type"].startswith("text/html")
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(f"{base}/api/imagen/..%2F..%2Fsecreto.txt")
        assert e.value.code == 404
    finally:
        servidor.shutdown()
        servidor.server_close()


class S3Falso:
    """Lo mínimo de boto3 S3 que usa EstadoS3, en memoria."""

    class _NoSuchKey(Exception):
        pass

    def __init__(self) -> None:
        self.objetos: dict[tuple[str, str], bytes] = {}
        self.exceptions = SimpleNamespace(NoSuchKey=self._NoSuchKey)

    def get_object(self, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803
        if (Bucket, Key) not in self.objetos:
            raise self._NoSuchKey(Key)
        cuerpo = self.objetos[(Bucket, Key)]
        return {"Body": SimpleNamespace(read=lambda: cuerpo)}

    def put_object(self, Bucket: str, Key: str, Body: bytes, **_: Any) -> None:  # noqa: N803
        self.objetos[(Bucket, Key)] = Body

    def head_object(self, Bucket: str, Key: str) -> None:  # noqa: N803
        if (Bucket, Key) not in self.objetos:
            raise KeyError(Key)

    def upload_file(self, ruta: str, bucket: str, clave: str, **_: Any) -> None:
        with open(ruta, "rb") as f:
            self.objetos[(bucket, clave)] = f.read()

    def generate_presigned_url(  # noqa: N803 (nombre del parámetro de boto3)
        self, _op: str, Params: dict[str, str], **_: Any
    ) -> str:
        return f"https://firmada/{Params['Key']}"


class CognitoFalso:
    def __init__(self) -> None:
        self.llamadas = 0

    def get_user(self, AccessToken: str) -> dict[str, Any]:  # noqa: N803
        self.llamadas += 1
        if AccessToken != "bueno":
            raise ValueError("token inválido")
        return {"Username": "abc", "UserAttributes": [{"Name": "email", "Value": "a@b.co"}]}


def test_estado_s3_guarda_la_conversacion_y_publica_imagenes(almacen: Almacen) -> None:
    from cdcol_fm.chat.estado import EstadoS3

    s3 = S3Falso()
    estado = EstadoS3("s3://cubo", s3)
    conv = estado.conversacion("a@b.co", "c1")
    responder(conv, "¿Vegetación?", almacen, Seleccion("macarena"), _cliente_ndvi())
    estado.guardar("a@b.co", "c1", conv)
    # al volver a leerla (otra instancia de Lambda) los bloques son dicts reenviables
    leida = estado.conversacion("a@b.co", "c1")
    assert [m["role"] for m in leida.mensajes] == ["user", "assistant", "user", "assistant"]
    assert leida.mensajes[1]["content"][0] == {"type": "tool_use", "id": "t1",
                                               "name": "estadistica", "input": {"variable": "ndvi"}}
    assert estado.conversacion("otra@persona.co", "c1").mensajes == []
    assert [estado.contar_pregunta("a@b.co") for _ in range(3)] == [1, 2, 3]
    _, figura = ejecutar(almacen, "mapa", {"zona": "macarena", "capa": "ndvi", "mes": "2024-01"})
    url = estado.url_imagen(figura["piezas"][0]["imagen"])
    assert url == "https://firmada/imagenes/macarena/x479_y182_2024-01_ndvi_1024.png"
    assert ("cubo", "imagenes/macarena/x479_y182_2024-01_ndvi_1024.png") in s3.objetos


def test_servidor_exige_sesion_y_respeta_la_cuota(almacen: Almacen) -> None:
    from cdcol_fm.chat.servidor import Cognito, crear_servidor

    cognito = CognitoFalso()
    guion = [*_cliente_ndvi().guion, *_cliente_ndvi().guion]
    servidor = crear_servidor(almacen, 0, ClienteFalso(guion),
                              autenticacion=Cognito(cognito), cuota_diaria=2)
    threading.Thread(target=servidor.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{servidor.server_address[1]}"

    def pedir(ruta: str, token: str | None, datos: dict[str, Any] | None = None) -> int:
        cabeceras = {"Content-Type": "application/json"}
        if token:
            cabeceras["Authorization"] = f"Bearer {token}"
        cuerpo = json.dumps(datos).encode() if datos is not None else None
        pedido = urllib.request.Request(f"{base}{ruta}", data=cuerpo, headers=cabeceras,
                                        method="POST" if cuerpo else "GET")
        try:
            return int(urllib.request.urlopen(pedido).status)
        except urllib.error.HTTPError as e:
            return int(e.code)

    try:
        assert pedir("/api/zonas", None) == 401
        assert pedir("/api/zonas", "malo") == 401
        assert pedir("/api/zonas", "bueno") == 200
        assert pedir("/api/zonas", "bueno") == 200
        assert cognito.llamadas == 2  # el token bueno se valida una vez y queda en caché
        pregunta = {"zona": "macarena", "pregunta": "¿Vegetación?"}
        assert pedir("/api/chat", None, pregunta) == 401
        assert [pedir("/api/chat", "bueno", pregunta) for _ in range(3)] == [200, 200, 429]
        assert pedir("/api/chat", "bueno", {**pregunta, "conversacion": "../otra"}) in (400, 429)
    finally:
        servidor.shutdown()
        servidor.server_close()


def test_servidor_publico_deja_mirar_y_preguntar_pero_no_pedir(almacen: Almacen) -> None:
    from cdcol_fm.chat.servidor import Cognito, crear_servidor

    guion = [*_cliente_ndvi().guion, *_cliente_ndvi().guion]
    servidor = crear_servidor(almacen, 0, ClienteFalso(guion),
                              autenticacion=Cognito(CognitoFalso()), cuota_diaria=5,
                              publico=True, cuota_publica=1)
    threading.Thread(target=servidor.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{servidor.server_address[1]}"

    def pedir(ruta: str, token: str | None, datos: dict[str, Any] | None = None) -> int:
        cabeceras = {"Content-Type": "application/json"}
        if token:
            cabeceras["Authorization"] = f"Bearer {token}"
        cuerpo = json.dumps(datos).encode() if datos is not None else None
        pedido = urllib.request.Request(f"{base}{ruta}", data=cuerpo, headers=cabeceras,
                                        method="POST" if cuerpo else "GET")
        try:
            return int(urllib.request.urlopen(pedido).status)
        except urllib.error.HTTPError as e:
            return int(e.code)

    try:
        assert pedir("/api/zonas", None) == 200
        assert pedir("/api/pedidos", None) == 200  # un visitante no tiene pedidos: lista vacía
        assert pedir("/api/zonas", "malo") == 401  # un token inválido no pasa por visitante
        area = {"type": "Polygon", "coordinates": [[[-74, 3], [-73.9, 3], [-73.9, 3.1], [-74, 3]]]}
        meses = {"desde": "2024-01", "hasta": "2024-01"}
        pedido = {"zona": "colombia", "area": area, "meses": meses}
        assert pedir("/api/pedidos", None, pedido) == 401  # pedir cálculos exige sesión
        pregunta = {"zona": "macarena", "pregunta": "¿Vegetación?"}
        # el tope de visitantes es de todos juntos; con sesión cuenta el de la persona
        assert [pedir("/api/chat", None, pregunta) for _ in range(2)] == [200, 429]
        assert pedir("/api/chat", "bueno", pregunta) == 200
    finally:
        servidor.shutdown()
        servidor.server_close()


def _area_en_pixeles(filas: slice, cols: slice) -> dict[str, Any]:
    """Polígono (lon/lat) que cubre esos píxeles del primer bloque sintético (centros adentro)."""
    from pyproj import Transformer

    a_lonlat = Transformer.from_crs("EPSG:9377", "EPSG:4326", always_xy=True)
    oeste, norte = 479 * 10240.0, 183 * 10240.0  # esquina noroeste de BLOQUES[0]
    x0, x1 = oeste + 10.0 * cols.start + 1, oeste + 10.0 * cols.stop - 1
    y1, y0 = norte - 10.0 * filas.start - 1, norte - 10.0 * filas.stop + 1
    esquinas = [(x0, y1), (x1, y1), (x1, y0), (x0, y0), (x0, y1)]
    anillo = [list(a_lonlat.transform(x, y)) for x, y in esquinas]
    return {"type": "Polygon", "coordinates": [anillo]}


def test_area_dibujada_recorta_las_cifras(almacen: Almacen) -> None:
    from cdcol_fm.chat.area import Area

    # 4 × 4 píxeles del primer bloque, lejos de la columna sin dato óptico
    area = Area.desde_geojson(_area_en_pixeles(slice(2, 6), slice(4, 8)))
    assert area is not None
    assert herramientas.bloques_del_area(almacen, "macarena", area) == {BLOQUES[0]: 16}
    salida, _ = ejecutar(almacen, "estadistica", {"zona": "macarena", "variable": "ndvi",
                                                  "meses": ["2024-01"]}, area)
    enero = salida["por_mes"][0]
    assert enero["pixeles"] == 16 and enero["bloques"] == 1 and enero["con_dato_pct"] == 100.0
    # en febrero la mitad norte (filas 0-7) no tuvo vista limpia: el área cae toda ahí
    cal, _ = ejecutar(almacen, "calidad", {"zona": "macarena", "meses": ["2024-02"]}, area)
    assert cal["por_mes"][0]["sin_vista_optica_limpia_pct"] == 100.0
    # la imagen recortada es RGBA y transparente fuera del área
    _, figura = ejecutar(almacen, "mapa", {"zona": "macarena", "capa": "color",
                                           "mes": "2024-01"}, area)
    assert [p["bloque"] for p in figura["piezas"]] == [BLOQUES[0]]
    import rasterio

    with rasterio.open(herramientas.CARPETA_IMAGENES / figura["piezas"][0]["imagen"]) as f:
        assert f.count == 4
        alfa = f.read(4)
    assert 0 < (alfa > 0).sum() < alfa.size


def test_area_fuera_o_invalida(almacen: Almacen) -> None:
    from cdcol_fm.chat.area import Area, AreaInvalida

    lejos = Area.desde_geojson({"type": "Polygon",
                                "coordinates": [[[-70, 5], [-69.9, 5], [-69.9, 5.1], [-70, 5]]]})
    with pytest.raises(ErrorHerramienta, match="no toca"):
        ejecutar(almacen, "calidad", {"zona": "macarena"}, lejos)
    for mala in ({"type": "Point", "coordinates": [0, 0]},
                 {"type": "Polygon", "coordinates": [[[0, 0], [1, 1]]]},
                 {"type": "Polygon", "coordinates": [[[0, 0], [200, 0], [0, 1], [0, 0]]]}):
        with pytest.raises(AreaInvalida):
            Area.desde_geojson(mala)
    assert Area.desde_geojson(None) is None


def test_el_periodo_y_el_area_completan_las_herramientas(almacen: Almacen) -> None:
    from cdcol_fm.chat.area import Area

    area = Area.desde_geojson(_area_en_pixeles(slice(2, 6), slice(4, 8)))
    cliente = _cliente_ndvi()
    conv = Conversacion()
    sel = Seleccion("macarena", area=area, desde="2024-02", hasta="2024-02")
    r = responder(conv, "¿Cómo está la vegetación?", almacen, sel, cliente)
    assert r.pasos[0]["entrada"]["meses"] == ["2024-02"]
    assert "bloques" not in r.pasos[0]["entrada"]  # con área no se fijan bloques
    assert r.pasos[0]["salida"]["por_mes"][0]["pixeles"] == 16
    contexto = conv.mensajes[0]["content"]
    assert "área dibujada de 0.00 km²" in contexto and "periodo 2024-02 a 2024-02" in contexto


def test_servidor_area_y_mapa_por_post(almacen: Almacen) -> None:
    from cdcol_fm.chat.servidor import crear_servidor

    servidor = crear_servidor(almacen, 0)
    hilo = threading.Thread(target=servidor.serve_forever, daemon=True)
    hilo.start()
    base = f"http://127.0.0.1:{servidor.server_address[1]}"

    def post(ruta: str, cuerpo: dict[str, Any]) -> tuple[int, Any]:
        pedido = urllib.request.Request(f"{base}{ruta}", method="POST",
                                        headers={"Content-Type": "application/json"},
                                        data=json.dumps(cuerpo).encode())
        try:
            with urllib.request.urlopen(pedido) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    try:
        area = _area_en_pixeles(slice(2, 6), slice(4, 8))
        codigo, datos = post("/api/area", {"zona": "macarena", "area": area})
        assert codigo == 200 and datos["bloques_calculados"] == [BLOQUES[0]]
        assert 0 <= datos["km2"] < 0.01  # 4 × 4 píxeles de 10 m, redondeado a 2 decimales
        assert not datos["puede_calcular"] and datos["plan"] is None
        codigo, figura = post("/api/mapa", {"zona": "macarena", "capa": "ndvi", "mes": "2024-01",
                                            "area": area})
        assert codigo == 200 and len(figura["piezas"]) == 1
        assert post("/api/area", {"zona": "macarena", "area": {"type": "Point"}})[0] == 400
        assert post("/api/mapa", {"zona": "macarena", "capa": "ndvi", "mes": "2024-1"})[0] == 400
        assert post("/api/chat", {"zona": "macarena", "pregunta": "x",
                                  "meses": {"desde": "2024-05", "hasta": "2024-01"}})[0] == 400
    finally:
        servidor.shutdown()


def test_plan_de_pedido_separa_lo_hecho_lo_que_corre_y_lo_que_falta(tmp_path: Any) -> None:
    from cdcol_fm.chat.area import Area
    from cdcol_fm.chat.pedidos import meses_entre, planear

    # zona nacional con los dos bloques sintéticos ya calculados en enero y febrero
    almacen = _escribir_en(tmp_path, "colombia")
    # un área que toca los dos bloques calculados y el de al lado (x481_y182), sin calcular
    area = Area.desde_geojson(_rectangulo_bloques(479, 481, 182))
    assert area is not None
    plan = planear(almacen, area, "2024-01", "2024-03", activos={("2024-03", "x481_y182")})
    assert plan.bloques == ["x479_y182", "x480_y182", "x481_y182"]
    assert plan.hechos["2024-01"] == ["x479_y182", "x480_y182"]
    assert plan.faltan == {"2024-01": ["x481_y182"], "2024-02": ["x481_y182"],
                           "2024-03": ["x479_y182", "x480_y182"]}
    assert plan.en_proceso["2024-03"] == ["x481_y182"]
    d = plan.a_dict()
    assert (d["total"], d["calculados"], d["en_proceso"], d["faltan"]) == (9, 4, 1, 4)
    assert d["estimacion"]["usd"] > 0
    assert meses_entre("2023-11", "2024-02") == ["2023-11", "2023-12", "2024-01", "2024-02"]
    with pytest.raises(ErrorHerramienta, match="máximo"):
        planear(almacen, area, "2023-01", "2024-03")
    with pytest.raises(ErrorHerramienta, match="antes de"):
        planear(almacen, area, "2015-01", "2015-02")


def test_pedido_lanza_un_trabajo_por_mes_con_lo_que_falta(tmp_path: Any) -> None:
    from cdcol_fm.chat.area import Area
    from cdcol_fm.chat.pedidos import Calculadora, planear, resumen_estado

    class BatchFalso:
        def __init__(self) -> None:
            self.enviados: list[dict[str, Any]] = []

        def submit_job(self, **kw: Any) -> dict[str, str]:
            self.enviados.append(kw)
            return {"jobId": f"j{len(self.enviados)}"}

        def describe_jobs(self, jobs: list[str]) -> dict[str, Any]:
            return {"jobs": [{"jobId": j, "status": "SUCCEEDED" if j == "j1" else "RUNNING"}
                             for j in jobs]}

    almacen = _escribir_en(tmp_path, "colombia")
    area = Area.desde_geojson(_rectangulo_bloques(479, 481, 182))
    assert area is not None
    plan = planear(almacen, area, "2024-01", "2024-02")
    batch = BatchFalso()
    calc = Calculadora("cola", "def", "s3://b/zonas", batch)
    pedido = calc.enviar(plan, "ale@x.co")
    assert [t["mes"] for t in pedido["trabajos"]] == ["2024-01", "2024-02"]
    assert batch.enviados[0]["parameters"] == {"zona": "colombia", "mes": "2024-01",
                                               "bloques": "x481_y182"}
    estado = resumen_estado(pedido, calc.estados(["j1", "j2"]))
    assert estado["estado"] == "en proceso"
    assert resumen_estado(pedido, {"j1": {"estado": "SUCCEEDED"},
                                   "j2": {"estado": "SUCCEEDED"}})["estado"] == "listo"


def test_zona_nacional_recorta_la_busqueda_a_los_bloques() -> None:
    from cdcol_fm.ard.bloques import bloque, recortar_a_bloques
    from cdcol_fm.config import cargar_pais, cargar_zona

    zona = cargar_zona("colombia")
    assert zona.por_pedido
    pais = cargar_pais("colombia")
    recortada = recortar_a_bloques(zona, [bloque("x479_y182", pais), bloque("x480_y182", pais)])
    oeste, sur, este, norte = recortada.bbox
    assert este - oeste < 0.25 and norte - sur < 0.15  # dos bloques, no el país


def _escribir_en(tmp_path: Any, zona: str) -> Almacen:
    """Los datos sintéticos de `_escribir`, pero bajo otra zona."""
    base = _escribir(tmp_path / "datos")
    import shutil

    shutil.move(str(tmp_path / "datos" / "macarena"), str(tmp_path / "datos" / zona))
    return Almacen(base.raiz)


def _rectangulo_bloques(col0: int, col1: int, fila: int) -> dict[str, Any]:
    """Rectángulo lon/lat que cubre el interior de los bloques col0..col1 de una fila."""
    from pyproj import Transformer

    t = Transformer.from_crs("EPSG:9377", "EPSG:4326", always_xy=True)
    x0, x1 = col0 * 10240.0 + 100, (col1 + 1) * 10240.0 - 100
    y0, y1 = fila * 10240.0 + 100, (fila + 1) * 10240.0 - 100
    anillo = [list(t.transform(x, y)) for x, y in [(x0, y0), (x1, y0), (x1, y1), (x0, y1),
                                                   (x0, y0)]]
    return {"type": "Polygon", "coordinates": [anillo]}


def test_zona_solo_optica(tmp_path: Any) -> None:
    """Una zona con ard_s2_mensual (sin radar): se lee igual, y el radar se niega con claridad."""
    import shutil

    from cdcol_fm.chat.datos import BANDAS_RADAR

    _escribir(tmp_path / "datos")
    origen = tmp_path / "datos" / "macarena" / "ard_s1s2_mensual"
    destino = tmp_path / "datos" / "lima" / "ard_s2_mensual"
    shutil.copytree(origen, destino)
    for tif in destino.rglob("*.tif"):
        if tif.stem in BANDAS_RADAR:
            tif.unlink()
    almacen = Almacen(tmp_path / "datos")
    assert almacen.producto("lima") == "ard_s2_mensual" and not almacen.tiene_radar("lima")
    assert almacen.tiene_radar("macarena")
    assert sorted(almacen.zonas()) == ["lima", "macarena"]
    resumen, _ = ejecutar(almacen, "resumen_zona", {"zona": "lima"})
    assert resumen["radar"] is False and resumen["meses_calculados"] == MESES
    ndvi, _ = ejecutar(almacen, "estadistica", {"zona": "lima", "variable": "ndvi"})
    assert ndvi["por_mes"][0]["p50"] == pytest.approx(0.5)
    cal, _ = ejecutar(almacen, "calidad", {"zona": "lima"})
    assert cal["por_mes"][0]["radar_con_dato_pct"] is None
    with pytest.raises(ErrorHerramienta, match="solo óptica"):
        ejecutar(almacen, "estadistica", {"zona": "lima", "variable": "vv"})
    with pytest.raises(ErrorHerramienta, match="solo óptica"):
        ejecutar(almacen, "mapa", {"zona": "lima", "capa": "vh", "mes": "2024-01"})


def test_con_los_dos_productos_gana_el_de_mas_meses(tmp_path: Any) -> None:
    import shutil

    _escribir(tmp_path / "datos")
    zona = tmp_path / "datos" / "macarena"
    # el óptico tiene los dos meses; el completo, solo enero
    shutil.copytree(zona / "ard_s1s2_mensual", zona / "ard_s2_mensual")
    for b in BLOQUES:
        shutil.rmtree(zona / "ard_s1s2_mensual" / b / "2024-02")
    assert Almacen(tmp_path / "datos").producto("macarena") == "ard_s2_mensual"
    # con los mismos meses en los dos, gana el completo
    shutil.rmtree(zona / "ard_s2_mensual")
    shutil.copytree(zona / "ard_s1s2_mensual", zona / "ard_s2_mensual")
    assert Almacen(tmp_path / "datos").producto("macarena") == "ard_s1s2_mensual"


def test_zonas_grandes_se_leen_a_menor_resolucion() -> None:
    from cdcol_fm.chat.herramientas import MAX_BLOQUES, lado_imagen, lado_lectura

    assert MAX_BLOQUES >= 68  # Lima completa cabe en una consulta
    assert lado_lectura(15) is None and lado_lectura(68) == 256
    assert lado_imagen(2) == 1024 and lado_imagen(10) == 512  # pocos bloques: 10 m
    assert lado_imagen(40) == 256 and lado_imagen(68) == 128


def test_la_imagen_en_pantalla_llega_al_chat_con_solo_ese_mes(almacen: Almacen) -> None:
    cliente = _cliente_ndvi()
    conv = Conversacion()
    sel = Seleccion("macarena", desde="2024-02", hasta="2024-02", visor=("ndvi", "2024-02"))
    r = responder(conv, "¿Qué estoy viendo?", almacen, sel, cliente)
    contexto = conv.mensajes[0]["content"]
    assert "en pantalla la capa 'ndvi'" in contexto and "del mes 2024-02" in contexto
    assert "Índice de vegetación" in contexto  # qué es la capa
    assert r.pasos[0]["entrada"]["meses"] == ["2024-02"]  # solo el mes en pantalla


def test_visor_invalido_se_rechaza() -> None:
    from cdcol_fm.chat.servidor import _seleccion

    assert _seleccion({"zona": "macarena", "visor": {"capa": "ndvi", "mes": "2024-02"}}).visor == (
        "ndvi", "2024-02")
    with pytest.raises(ValueError):
        _seleccion({"zona": "macarena", "visor": {"capa": "ndvi", "mes": "febrero"}})

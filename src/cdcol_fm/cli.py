"""Comando ``cdcol``."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from cdcol_fm import __version__
from cdcol_fm.config import cargar_pais, listar_zonas

app = typer.Typer(
    help="cdcol-fm: cubo de datos con modelos fundacionales.",
    no_args_is_help=True,
    pretty_exceptions_enable=False,
)


@app.command()
def version() -> None:
    """Versión del paquete."""
    typer.echo(__version__)


@app.command()
def zonas() -> None:
    """Lista las zonas configuradas y su estado."""
    for z in listar_zonas():
        typer.echo(f"{z.id:<16} {z.estado.value:<10} {z.pais:<10} {z.descripcion}")


@app.command("validar-config")
def validar_config() -> None:
    """Valida todos los archivos de config/ (también corre en la CI)."""
    zs = listar_zonas()
    for id_pais in sorted({z.pais for z in zs}):
        cargar_pais(id_pais)
    typer.echo(f"OK: {len(zs)} zonas válidas")


def _pendiente(fase: int) -> None:
    typer.echo(f"Todavía no implementado (fase {fase} del plan).", err=True)
    raise typer.Exit(code=2)


@app.command()
def ard(
    zona: str,
    salida: Annotated[Path, typer.Option(help="Carpeta raíz de los productos")] = Path("data"),
    s1: Annotated[
        str,
        typer.Option(help="pc: RTC de Planetary Computer; cdse: GRD de Copernicus + RTC"),
    ] = "pc",
    bloque: Annotated[
        str | None, typer.Option(help="Solo este bloque (x<col>_y<fila>); ver `cdcol bloques`")
    ] = None,
    desde: Annotated[str | None, typer.Option(help="Primer mes, AAAA-MM")] = None,
    hasta: Annotated[str | None, typer.Option(help="Último mes, AAAA-MM")] = None,
) -> None:
    """Calcula el producto ard_s1s2_mensual con sus capas de incertidumbre."""
    from cdcol_fm.ard.pipeline import construir_ard

    manifiesto = construir_ard(
        zona, salida, avisar=typer.echo, fuente_s1=s1, id_bloque=bloque, desde=desde, hasta=hasta
    )
    partes = [p for p in (bloque, desde, hasta) if p]
    ruta = salida / zona / ("manifiesto" + "".join(f"_{p}" for p in partes) + ".json")
    manifiesto.guardar(ruta)
    typer.echo(f"Manifiesto: {ruta}")


@app.command("ard-mes")
def ard_mes(
    zona: str,
    mes: Annotated[str, typer.Argument(help="AAAA-MM")],
    salida: Annotated[Path, typer.Option(help="Carpeta raíz de los productos")] = Path("data"),
    bloques: Annotated[
        str | None, typer.Option(help="Bloques separados por coma, o 'todos' (por defecto)")
    ] = None,
    subir: Annotated[
        str | None,
        typer.Option(help="Al terminar, sube <salida>/<zona> a esta URI s3:// (ADR 0005)"),
    ] = None,
    radar: Annotated[
        str, typer.Option(help="'con' (ard_s1s2_mensual) o 'sin' (solo óptico: ard_s2_mensual)")
    ] = "con",
) -> None:
    """Un mes de la zona por bloques, corrigiendo cada escena S1 una sola vez."""
    from cdcol_fm.ard.pipeline import construir_ard_mes
    from cdcol_fm.nube import Medicion, partir_uri, subir_carpeta

    if subir:
        partir_uri(subir)  # una URI mal escrita falla antes de 2 h de cálculo, no después
    # "todos" existe porque AWS Batch no acepta parámetros vacíos
    ids = [b.strip() for b in bloques.split(",") if b.strip()] if bloques else None
    if ids == ["todos"]:
        ids = None
    if radar not in ("con", "sin"):
        raise typer.BadParameter(f"--radar {radar}: se espera 'con' o 'sin'")
    con_radar = radar == "con"
    # sin radar, un mes se reparte en varios trabajos: cada uno nombra sus archivos aparte
    sufijo = "" if con_radar else "_s2" + (f"_{ids[0]}" if ids else "")
    medicion = Medicion(salida)
    hechos = construir_ard_mes(zona, salida, mes, ids, typer.echo, radar=con_radar)
    for id_bloque, manifiesto in hechos.items():
        fin = "" if con_radar else "_s2"
        manifiesto.guardar(salida / zona / f"manifiesto_{id_bloque}_{mes}{fin}.json")
    datos = medicion.guardar(
        salida / zona / "mediciones" / f"{mes}{sufijo}.json",
        zona=zona, mes=mes, bloques=ids or "todos", radar=radar,
    )
    typer.echo(f"{mes}: listo {datos}")
    if subir:
        n = subir_carpeta(salida / zona, f"{subir.rstrip('/')}/{zona}")
        typer.echo(f"{mes}: {n} archivos subidos a {subir}")


@app.command()
def bloques(
    zona: str,
    json_: Annotated[
        bool, typer.Option("--json", help="Lista JSON (para una matriz de CI)")
    ] = False,
) -> None:
    """Bloques de la grilla nacional que cubren la zona."""
    import json

    from cdcol_fm.ard.bloques import bloques_de_zona
    from cdcol_fm.config import cargar_zona

    z = cargar_zona(zona)
    lista = bloques_de_zona(z, cargar_pais(z.pais))
    if json_:
        typer.echo(json.dumps([b.id for b in lista]))
        return
    lado_km = lista[0].lado_m / 1000 if lista else 0
    typer.echo(f"{zona}: {len(lista)} bloques de {lado_km:g} km")
    for b in lista:
        typer.echo(b.id)


@app.command()
def escenas(zona: str) -> None:
    """Cuenta las escenas S2 y S1 de la zona por mes y fecha (para revisar cobertura)."""
    from collections import Counter

    from cdcol_fm.config import cargar_zona
    from cdcol_fm.fuentes.stac import S1_GRD_CDSE, S1_GRD_ES, S1_GRD_PC, S1_RTC, S2_L2A, buscar

    z = cargar_zona(zona)
    for fuente in (S2_L2A, S1_RTC, S1_GRD_PC, S1_GRD_ES, S1_GRD_CDSE):
        items = buscar(fuente, z)
        por_mes = Counter(it.datetime.strftime("%Y-%m") for it in items)
        fechas = sorted({it.datetime.strftime("%m-%d") for it in items})
        conteo = dict(sorted(por_mes.items()))
        typer.echo(f"{fuente.nombre} {fuente.coleccion}: {conteo} fechas={fechas}")


@app.command()
def resumen(
    zona: str,
    salida: Annotated[Path, typer.Option(help="Carpeta raíz de los productos")] = Path("data"),
    bloque: Annotated[str | None, typer.Option(help="Bloque, si se calculó por bloques")] = None,
) -> None:
    """Tabla por mes de las capas de incertidumbre de una zona ya calculada."""
    from cdcol_fm.ard.resumen import resumen_markdown

    typer.echo(resumen_markdown(salida, zona, bloque))


@app.command()
def vista(
    zona: str,
    salida: Annotated[Path, typer.Option(help="Carpeta raíz de los productos")] = Path("data"),
    abrir: Annotated[bool, typer.Option(help="Abrir la página en el navegador")] = True,
) -> None:
    """Página HTML local para ver el ARD de una zona, mes por mes y capa por capa."""
    import webbrowser

    from cdcol_fm.ard.vista import generar_vista

    ruta = generar_vista(salida, zona)
    typer.echo(f"Vista: {ruta}")
    if abrir:
        webbrowser.open(ruta.resolve().as_uri())


@app.command()
def web(
    datos: Annotated[
        str,
        typer.Option(
            envvar="CDCOL_DATOS", help="Raíz de las zonas: carpeta local o s3://<bucket>/zonas"
        ),
    ] = "data",
    puerto: Annotated[int, typer.Option(help="Puerto local")] = 8000,
    abrir: Annotated[bool, typer.Option(help="Abrir la página en el navegador")] = True,
) -> None:
    """Página local con el mapa, el visor y el chat sobre los datos (ADR 0006).

    El chat usa la API de Anthropic: necesita ANTHROPIC_API_KEY en el entorno o en el .env del
    repositorio (en Lambda, el nombre del parámetro de SSM en ANTHROPIC_API_KEY_SSM). El resto de
    la configuración de AWS va por variables de entorno (ver chat/servidor.py).
    """
    import os
    import webbrowser

    from cdcol_fm.chat.datos import Almacen
    from cdcol_fm.chat.servidor import servidor_de_entorno
    from cdcol_fm.config import cargar_env

    cargar_env()
    if parametro := os.environ.get("ANTHROPIC_API_KEY_SSM"):
        import boto3  # type: ignore[import-untyped]

        r = boto3.client("ssm").get_parameter(Name=parametro, WithDecryption=True)
        os.environ["ANTHROPIC_API_KEY"] = r["Parameter"]["Value"]
    if not os.environ.get("ANTHROPIC_API_KEY"):
        typer.echo(
            "Aviso: falta ANTHROPIC_API_KEY (en .env o en el entorno); el mapa y el visor "
            "funcionan, pero el chat no responderá.",
            err=True,
        )
    almacen = Almacen(datos)
    zonas_con_datos = almacen.zonas()
    if not zonas_con_datos:
        typer.echo(f"Aviso: todavía no hay zonas con ARD en {datos}", err=True)
    servidor = servidor_de_entorno(almacen, puerto)
    url = f"http://127.0.0.1:{puerto}"
    lista = ", ".join(zonas_con_datos) or "sin zonas"
    typer.echo(f"{url}  ({lista} en {datos}); Ctrl+C para salir")
    if abrir:
        webbrowser.open(url)
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        servidor.server_close()


@app.command()
def experimento(
    id_exp: Annotated[str, typer.Argument(help="Id del experimento, p. ej. e01")],
    salida: Annotated[Path, typer.Option(help="Carpeta raíz de los productos")] = Path("data"),
    solo_validar: Annotated[
        bool, typer.Option("--solo-validar", help="Solo revisa el config (pre-registro)")
    ] = False,
) -> None:
    """Corre un experimento pre-registrado de experimentos/ y escribe su veredicto."""
    from cdcol_fm.bench.experimento import cargar_experimento

    exp = cargar_experimento(id_exp)
    if solo_validar:
        typer.echo(f"OK: {exp.id} ({len(exp.brazos)} brazos, {len(exp.bloques)} bloques)")
        return

    from cdcol_fm.bench.correr import cargar_datos, evaluar, guardar, veredicto

    # rutas relativas del config (la referencia) desde donde se corre: en Docker, /datos
    datos = cargar_datos(exp, salida, Path.cwd())
    sin_datos = [b.id for b in exp.brazos if b.id not in datos.rasgos]
    if sin_datos:
        typer.echo(f"Sin datos, no corren: {', '.join(sin_datos)}", err=True)
    filas, preds = evaluar(exp, datos)
    texto, _ = veredicto(exp, preds)
    carpeta = salida / "experimentos" / exp.id
    guardar(exp, filas, texto, datos, carpeta)
    typer.echo(texto)
    typer.echo(f"Resultados: {carpeta}")


@app.command("elegir-bloques")
def elegir_bloques(
    id_exp: Annotated[str, typer.Argument(help="Id del experimento, p. ej. e01")],
    franjas: Annotated[int, typer.Option(help="Franjas sur-norte")] = 5,
    por_franja: Annotated[int, typer.Option(help="Bloques por franja")] = 3,
    escribir: Annotated[
        bool, typer.Option("--escribir", help="Guarda la lista en el config.yaml del experimento")
    ] = False,
) -> None:
    """Elige los bloques de un experimento con la regla fija de bench/seleccion.py."""
    import csv
    import re

    from cdcol_fm.bench.experimento import cargar_experimento, carpeta_experimento
    from cdcol_fm.bench.seleccion import candidatos_worldcover, elegir
    from cdcol_fm.config import cargar_zona

    exp = cargar_experimento(id_exp)
    zona = cargar_zona(exp.zona)
    candidatos = candidatos_worldcover(zona, cargar_pais(zona.pais))
    elegidos = elegir(candidatos, franjas, por_franja)
    ids = {c.id for c in elegidos}
    carpeta = carpeta_experimento(id_exp)
    with (carpeta / "bloques.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["bloque", "columna", "fila", "dentro", "bosque", "elegible", "elegido"])
        for c in sorted(candidatos, key=lambda c: (c.fila, c.columna)):
            fila = [c.id, c.columna, c.fila, f"{c.dentro:.3f}", f"{c.bosque:.3f}"]
            w.writerow([*fila, int(c.elegible), int(c.id in ids)])
    n_eleg = sum(c.elegible for c in candidatos)
    typer.echo(f"{len(candidatos)} bloques, {n_eleg} elegibles, {len(elegidos)} elegidos:")
    for c in elegidos:
        typer.echo(f"  {c.id}  fila {c.fila}  bosque {c.bosque:.0%}")
    lista = "bloques: [" + ", ".join(sorted(ids)) + "]"
    if escribir:
        ruta = carpeta / "config.yaml"
        texto = ruta.read_text(encoding="utf-8")
        nuevo, n = re.subn(r"^bloques: \[.*\]$", lista, texto, flags=re.M)
        if n != 1:
            raise typer.BadParameter(f"no encontré una línea 'bloques: [...]' en {ruta}")
        ruta.write_text(nuevo, encoding="utf-8")
        typer.echo(f"Guardado en {ruta} y {carpeta / 'bloques.csv'}")
    else:
        typer.echo(lista)


@app.command()
def estratos(
    id_exp: Annotated[str, typer.Argument(help="Id del experimento, p. ej. e01")],
    salida: Annotated[Path, typer.Option(help="Carpeta raíz de los productos")] = Path("data"),
    escribir: Annotated[
        bool, typer.Option("--escribir", help="Guarda los cortes en el config.yaml del experimento")
    ] = False,
) -> None:
    """Cortes de los estratos de nubosidad sobre todos los píxeles de los bloques.

    Solo lee el ARD (n_validas_s2): se fijan antes de cargar la referencia o correr un brazo.
    """
    import re

    from cdcol_fm.bench.correr import calcular_cortes
    from cdcol_fm.bench.experimento import cargar_experimento, carpeta_experimento

    exp = cargar_experimento(id_exp)
    r = calcular_cortes(exp, salida)
    cortes = [round(float(c), 6) for c in r.cortes]
    con_valor = r.pixeles - r.sin_dato
    typer.echo(
        f"{len(exp.bloques)} bloques, {r.pixeles} píxeles; {con_valor} con valor y "
        f"{r.sin_dato} sin dato ({r.sin_dato / r.pixeles:.2%}) fuera de los estratos"
    )
    typer.echo(f"cortes de {exp.estratos.variable} ({', '.join(exp.estratos.nombres)}): {cortes}")
    linea = f"  cortes: {cortes}"
    if not escribir:
        typer.echo(linea.strip())
        return
    if exp.estratos.cortes is not None:
        raise typer.BadParameter(
            f"{id_exp} ya tiene cortes {exp.estratos.cortes}; cambiarlos es un cambio al "
            "pre-registro: se edita a mano y se anota en el README"
        )
    ruta = carpeta_experimento(id_exp) / "config.yaml"
    texto = ruta.read_text(encoding="utf-8")
    nuevo, n = re.subn(r"^  cortes: .*$", linea, texto, flags=re.M)
    if n != 1:
        raise typer.BadParameter(f"no encontré una línea '  cortes: ...' en {ruta}")
    ruta.write_text(nuevo, encoding="utf-8")
    typer.echo(f"Guardado en {ruta}")


@app.command()
def inventario(
    zona: str,
    raiz: Annotated[
        str, typer.Option(help="Carpeta o s3://bucket/zonas con los productos")
    ] = "data",
    desde: Annotated[
        str | None, typer.Option(help="Primer mes AAAA-MM; por defecto, el primero con datos")
    ] = None,
    hasta: Annotated[
        str | None, typer.Option(help="Último mes AAAA-MM; por defecto, el último completo")
    ] = None,
    pagina: Annotated[
        Path | None, typer.Option(help="Página de avances donde dejarlo (si no, lo imprime)")
    ] = None,
) -> None:
    """Bloques, escenas, tiempo y tamaño por mes de una zona calculada (para los avances)."""
    import json

    from cdcol_fm.chat.pedidos import ultimo_mes_completo
    from cdcol_fm.config import cargar_zona
    from cdcol_fm.inventario import incrustar
    from cdcol_fm.inventario import inventario as calcular

    z = cargar_zona(zona)
    fin = hasta or min(z.fecha_fin[:7], ultimo_mes_completo())
    datos = calcular(raiz, zona, desde, fin)
    if pagina is None:
        typer.echo(json.dumps(datos, ensure_ascii=False, indent=1))
        return
    incrustar(pagina, datos)
    t = datos["totales"]
    typer.echo(f"{pagina}: {t['meses_completos']}/{t['meses']} meses completos, "
               f"{t['bloques_mes']}/{t['bloques_mes_esperados']} bloques-mes, {t['gb']} GB")


@app.command()
def embeber(zona: str, receta: str) -> None:
    """Calcula el producto de embeddings de una receta sobre una zona."""
    _pendiente(2)


@app.command("verificar-linaje")
def verificar_linaje(item: str) -> None:
    """Recalcula una tesela del ítem y compara su hash."""
    _pendiente(2)


@app.command()
def archivar(zona: str) -> None:
    """Escribe el manifiesto y borra los productos de la zona (no se deshace)."""
    _pendiente(1)


@app.command()
def reconstruir(zona: str) -> None:
    """Rehace una zona archivada desde su config y su manifiesto."""
    _pendiente(1)

# E01. ¿Cuánto se degrada un modelo fundacional global en el trópico colombiano?

**Estado:** pre-registro. El brazo local corre; el brazo fundacional espera `cdcol embeber`
(fase 2). La fecha del commit que agrega este archivo es la fecha del pre-registro.

## Afirmación de la tesis que alimenta

Un modelo fundacional entrenado sobre todo con datos del norte global, usado tal cual (congelado),
rinde peor en condiciones tropicales colombianas que un modelo local entrenado con las mismas
etiquetas, y **la brecha crece con la nubosidad**. Si es cierto, adaptar al trópico (recetas r1+)
tiene sentido; si no, el resultado negativo también se publica: "para esta tarea, úsese el modelo
global".

## Hipótesis

- **H1 (degradación).** En el estrato *nublado*, la exactitud balanceada de la sonda lineal sobre
  Galileo congelado es menor que la del bosque aleatorio local sobre el ARD.
- **H2 (la nube la explica).** La brecha es más negativa en el estrato *nublado* que en el
  *despejado*.
- **H2c (causal, nube simulada).** Si a los mismos píxeles despejados se les quitan meses ópticos,
  la brecha se vuelve más negativa a medida que se quitan más. H2 compara zonas distintas (la
  nublada es además más montañosa); H2c deja fijo el píxel y cambia solo la nube.

## Diseño

| | |
|---|---|
| Zona y año | La Macarena, 2024, bloques fijados en `config.yaml` |
| Tarea | Bosque / no bosque, por píxel de 10 m |
| Referencia | MapBiomas Colombia reclasificado (ver "Limitaciones") |
| Píxeles elegibles | Ventana de 7 × 7 px con una sola clase en la referencia (lejos de bordes del mapa de 30 m) |
| Estratos | Terciles de observaciones S2 válidas en el año (`n_validas_s2` sumada) sobre **todos** los píxeles de los 15 bloques con valor, tengan o no referencia: nublado, intermedio, despejado. Cortes fijos (ver "Estratos") |
| Brazo local (`local-rf`) | Bosque aleatorio sobre mediana, p10 y p90 anuales de las 10 bandas S2 y VV/VH |
| Brazo fundacional (`galileo-r0-sonda`) | Regresión logística sobre embeddings de Galileo-tiny sin adaptar (receta `r0-base`) |
| Línea base externa (`alphaearth-sonda`) | Regresión logística sobre los embeddings anuales 2024 de AlphaEarth (Earth Engine, 64 dim, 10 m). No usa nuestro ARD: se reporta, no decide |
| Nube simulada (nivel 1) | En la prueba del estrato despejado se vacían 3, 6 y 9 meses ópticos al azar; se recalculan los rasgos de `local-rf` y `galileo-r0-sonda` con los mismos meses vaciados. Entrenamiento con datos completos; S1 intacto |
| Validación | 5 pliegues **por bloque**: entrenamiento y prueba nunca comparten bloque |
| Etiquetas | 10, 50, 100 y 500 por clase, del bloque de entrenamiento; 5 semillas |
| Prueba | Hasta 2000 píxeles por clase y estrato en los bloques de prueba |
| Métrica | Exactitud balanceada, por estrato |
| Incertidumbre | IC 95 % por bootstrap pareado (los dos brazos se evalúan en los mismos píxeles) que remuestrea **bloques**, no píxeles: los píxeles vecinos no son independientes |

Las capas de incertidumbre del cubo **no** entran como rasgos del brazo local: se usan para
estratificar. Si entraran, la comparación mezclaría dos cosas (cubo con incertidumbre vs. modelo
fundacional) y no se podría decir cuál explica la brecha. Eso es el experimento 2.

## Elección de bloques

Regla fija (`src/cdcol_fm/bench/seleccion.py`), aplicada por `cdcol elegir-bloques e01`:

1. Solo bloques enteros dentro de la zona (65 de los 105 de La Macarena).
2. Solo bloques mixtos: entre 15 % y 85 % de bosque según ESA WorldCover 2021. Cada bloque aporta
   las dos clases y bordes reales.
3. Los elegibles se ordenan de sur a norte, se parten en 5 franjas iguales y de cada una se toman
   3 al azar con semilla 0: 15 bloques que recorren serranía, piedemonte y llanura.

WorldCover se usa solo para elegir: es independiente de la referencia (MapBiomas) y no mira
resultados. La tabla completa queda en `bloques.csv`.

## Estratos

Los cortes se calculan sobre todos los píxeles de los 15 bloques que tienen valor de
`n_validas_anual`, aunque no tengan referencia o no sean homogéneos: no dependen de MapBiomas.
Un mes con `n_validas_s2 = 255` (ninguna escena cubrió el píxel) cuenta como 0 observaciones; un
píxel con 255 los 12 meses no tiene valor y queda fuera de los estratos y de la prueba.

Los cortes se fijan después de calcular el ARD y antes de cargar la referencia o correr
cualquier brazo, con `cdcol estratos e01 --escribir`, y quedan en `config.yaml`. Si el ARD
cambia y ya no da los mismos cortes, `cdcol experimento` falla.

| | |
|---|---|
| Cortes (`n_validas_anual`) | **29 y 40**: nublado < 29 ≤ intermedio < 40 ≤ despejado (observaciones S2 limpias en 2024) |
| Píxeles de los 15 bloques | 15 728 640 |
| Sin valor (fuera) | 0 (0,00 %) |
| Fijados | 14-dic-2026, con `cdcol estratos e01 --escribir` sobre el ARD del commit `67f0fae`, antes de cargar la referencia |

**Prueba suficiente.** Antes de entrenar, `cdcol experimento` comprueba que cada pliegue tenga
2000 candidatos de prueba por clase en cada estrato. Si no alcanzan (p. ej. poco no-bosque en el
estrato nublado), falla con la lista de pliegue × estrato × clase y sus conteos, en vez de
muestrear menos sin avisar. Lo que se haga entonces se decide y se anota aquí antes de ver
resultados.

## Criterio de decisión (fijado antes de ver datos)

`brecha = exactitud(fundacional) − exactitud(local)`, con 100 etiquetas por clase, promediada
entre pliegues y semillas, δ = 0,02.

| Resultado en el estrato nublado | Conclusión |
|---|---|
| IC 95 % de la brecha entero por debajo de 0 | H1 apoyada: el modelo global se degrada |
| IC 95 % entero por encima de −δ | H1 refutada: el modelo global no pierde más de 2 puntos. Resultado negativo publicable |
| Otro | No concluyente: más bloques o más prueba, no cambiar el criterio |

H2: IC 95 % de `brecha(nublado) − brecha(despejado)` entero por debajo de 0.

H2c: IC 95 % de `brecha(k = 9) − brecha(k = 0)` entero por debajo de 0, con k = meses vaciados y
k = 0 el estrato despejado sin tocar. Los k = 3 y 6 se reportan para ver la forma de la curva.

AlphaEarth no entra en ningún criterio. Se reporta su brecha frente a `local-rf` por estrato, con
el mismo IC, para responder si la degradación es de Galileo o de los modelos globales en general.

## Correr

```bash
uv sync --extra cubo --extra bench
# 1. ARD de los 12 meses de los bloques del config
uv run cdcol ard-mes macarena 2024-01 --bloques x480_y182,...   # y así cada mes
# 2. los cortes de los estratos, solo con el ARD (antes de tener la referencia)
uv run cdcol estratos e01 --escribir
# 3. la referencia en la ruta del config (ver abajo)
# 4. el experimento: corre los brazos que tengan datos y escribe resultados/
uv run cdcol experimento e01
```

Salida en `data/experimentos/e01/`: `resultados.csv` (una fila por brazo × pliegue × semilla ×
presupuesto × estrato) y `veredicto.md`.

### ARD usado

Los 12 meses de 2024 de los 15 bloques, calculados en AWS Batch (ADR 0005) el 19-nov-2026, ya sin
el desfase de +1000 de S2. Copia que no expira en `s3://<bucket>/permanente/macarena/`.

> **El radar (VV, VH) de esa versión está mal ubicado y hay que recalcularlo** (14-dic-2026).
> sarsen escribe su salida con la fila 0 al sur; el pipeline la pegaba como si fuera al norte y
> cada ventana de 2048 px quedaba volteada de norte a sur. Se detectó comparando con OPERA RTC-S1
> (NASA) y con el NDVI del mismo mes: en 5 bloques, la correlación del VH a 90 m con el NDVI era
> −0,04 a 0,10 (OPERA: 0,61 a 0,82). Con el arreglo (`ard/rtc.py: leer_alineado`, que además
> falla si la salida no calza con la ventana), una escena sobre x479_y182 da 0,62 con el NDVI y
> 0,79 con OPERA. La parte óptica no cambia (no pasa por sarsen): los cortes de los estratos,
> que solo usan `n_validas_s2`, siguen valiendo.

- **Commit:** `67f0fae9355c5063277c7ed81c71457e34b7bb82`. Los ítems dicen `67f0fae…-modificado`
  porque al construir la imagen había un cambio sin commit en `infra/aws/cdcol-aws.sh` (quitar el
  paginador de AWS CLI). Ese archivo no entra en la imagen del cálculo, así que el código que
  produjo el ARD es exactamente `67f0fae`. Desde entonces el script solo marca cambios en lo que
  copia cada imagen.
- **Imagen:** etiqueta `67f0fae` en el repositorio ECR `cdcol-fm`, digest
  `sha256:f436a327ca3dac980616bd1367dff3da544d5726b8cf15972b5d10be6fb1a0d0`. ECR solo guarda las 3
  últimas imágenes: si se borra, se reconstruye desde el commit y el digest permite compararla.
- Junio y julio se relanzaron porque Fargate Spot interrumpió dos veces su primer trabajo; el
  resultado no depende del intento.

## Pendiente antes de correrlo de verdad

1. ✅ **Fijar los bloques.** `cdcol elegir-bloques e01 --escribir` (necesita red) y commit de
   `config.yaml` y `bloques.csv`.
2. ✅ (14-dic-2026) **Fijar los cortes de los estratos.** `cdcol estratos e01 --escribir` con el ARD de los 15
   bloques, antes de bajar la referencia; anotar cortes y píxeles sin valor en "Estratos".
3. **Referencia.** Bajar MapBiomas Colombia colección 3 (1985-2024), año 2024, recortarla a la
   zona y confirmar la reclasificación de `config.yaml` contra su leyenda. Ojo con el código 4: en
   la leyenda panamazónica es formación sabanera y no debería contar como bosque.
4. **Puntos independientes.** MapBiomas es a su vez un modelo (Landsat, 30 m): sirve para
   entrenar y comparar brazos, pero no como verdad absoluta. Para la tesis hace falta una
   muestra fotointerpretada propia (p. ej. 300 puntos estratificados) y reportar ambas.
5. **Brazo fundacional.** Depende de `cdcol embeber` (ADR 0004 aceptado).
6. **AlphaEarth.** Exportar de Earth Engine los embeddings 2024 de los 15 bloques en la grilla
   nacional, y que `correr.py` los lea como rasgos `alphaearth-2024`.
7. **Nube simulada.** Implementar el vaciado de meses en `bench/` (y en `embeber` para Galileo).
8. ✅ (19-nov-2026, ver "ARD usado") **ARD con el desfase corregido.** Todo ARD anterior a la corrección del desfase de +1000 de S2
   se recalcula; el E01 solo corre sobre ARD nuevo.

## Limitaciones conocidas

- La referencia a 30 m favorece rasgos que se parecen a Landsat; se mitiga con la ventana
  homogénea y con los puntos independientes.
- Distinto radar (riesgo 1 del ADR 0004): Galileo se preentrenó con sigma0 sin aplanar el
  relieve; el cubo le da gamma0 corregido por relieve (RTC). Para `r0-base` se usa gamma0 tal
  cual y la diferencia cuenta como parte de la degradación, sobre todo en la serranía.
- Un año y una zona: el resultado vale para bosque/no bosque en La Macarena, no para el trópico
  en general. E02 y E03 lo extienden (cultivos, otra zona).

## Cambios al pre-registro

Todos antes de cargar la referencia o tener embeddings: ningún resultado de los brazos existía.
Cada entrada dice qué datos sí existían a esa fecha.

- **17-nov-2026.** Se agrega AlphaEarth como línea base externa (no decide). Razón: sin ella, un
  resultado negativo de Galileo se puede atribuir a "un modelo pequeño" y no a los modelos
  globales. TESSERA queda fuera: haría el mismo papel y exige correr el modelo.
- **17-nov-2026.** Se agrega la nube simulada nivel 1 y la hipótesis H2c. Razón: H2 sola es una
  asociación (los estratos difieren también en relieve); H2c la vuelve causal a bajo costo. El
  nivel 2 (máscaras reales) queda para el E02.
- **17-nov-2026.** Galileo-tiny solo, sin Presto. Razón: Presto cambia la pregunta (qué
  arquitectura resiste la nube) y duplica `embeber`; va en otro experimento.
- **17-nov-2026.** El ARD se recalcula sin el desfase de +1000 de S2 (riesgo 2 del ADR 0004).
- **17-nov-2026.** Los terciles de nubosidad se calculan sobre todos los píxeles de los 15
  bloques con valor de `n_validas_anual`, no sobre "toda la zona" (como decía el config) ni sobre
  los candidatos muestreados (como hacía el código, que hacía depender los cortes de la
  referencia). Los cortes se fijan después de calcular el ARD y antes de cargar la referencia o
  correr cualquier brazo: a esa fecha el ARD de 2024 de los 15 bloques ya existía y se había
  visto su nubosidad por bloque y mes, pero no existían la referencia ni ningún resultado de los
  brazos. Se agrega además la comprobación de prueba suficiente por pliegue, estrato y clase.
- **14-dic-2026.** Se recalcula el radar del ARD por un error del pipeline (ver "ARD usado"): las
  ventanas de sarsen se pegaban volteadas de norte a sur. No es un cambio de diseño sino la
  corrección de un error, hecha antes de cargar la referencia o correr cualquier brazo; ningún
  resultado del E01 existía. El brazo `local-rf` y Galileo usarán el radar corregido.

"""El XY-MD01, tras una noche en 100 %, a veces manda humedad 0 con error 0 y temperatura válida.

Ese 0 no es una bajada: se sigue mostrando 100 % hasta que llegue una humedad mayor que 0 y menor que 100.
Solo Aire 1 y Aire 2. La caja, el suelo y el CSV crudo no se tocan. No reescribe filas.
"""


def _saturado(h):
    return h is not None and float(h) >= 100


def _cero_falso(h, temp, err):
    return h is not None and float(h) == 0 and err == 0 and temp is not None


def corregir_canal(muestras, sosteniendo=False):
    """muestras en orden de tiempo: (ts, humedad, temperatura, error).

    Devuelve (serie, sosteniendo). La serie omite los errores de sensor (siguen en nulo).
    Un 0 solo se vuelve 100 si el canal venía de 100 %.
    """
    salida = []
    for ts, h, temp, err in muestras:
        if err != 0 or h is None:
            continue
        if _saturado(h):
            sosteniendo = True
            salida.append((int(ts), 100.0))
        elif _cero_falso(h, temp, err):
            if sosteniendo:
                salida.append((int(ts), 100.0))
            else:
                salida.append((int(ts), 0.0))
        else:
            sosteniendo = False
            salida.append((int(ts), float(h)))
    return salida, sosteniendo


def aplicar_canal(previas, ventana):
    """Corrige la ventana usando el estado que dejan las lecturas anteriores."""
    _, sosteniendo = corregir_canal(previas, False)
    serie, _ = corregir_canal(ventana, sosteniendo)
    return serie


def promedio_aire(serie_a, serie_b):
    """Promedio de los dos canales ya corregidos, en cada instante que tenga alguno."""
    por_ts = {}
    for ts, h in serie_a:
        por_ts.setdefault(ts, []).append(h)
    for ts, h in serie_b:
        por_ts.setdefault(ts, []).append(h)
    return [(ts, sum(vs) / len(vs)) for ts, vs in sorted(por_ts.items())]

"""El 0 % que el XY-MD01 manda después de un 100 % no se muestra ni se usa."""
import time

from conftest import cx, login, procesar

from test_api import API, csv, csv_caja, ingesta
from estacion.humedad_aire import aplicar_canal, corregir_canal


def _canal(valores):
    """(humedad, temperatura válida, error). La temperatura solo importa en el 0 falso."""
    return [(i, h, 15.4 if h is not None else None, 0 if h is not None else 1) for i, h in enumerate(valores)]


def test_mantiene_100_hasta_que_baja_y_un_0_suelto_no():
    serie, _ = corregir_canal(_canal([100, 0, 0, 98]))
    assert [h for _, h in serie] == [100.0, 100.0, 100.0, 98.0]
    suelto, _ = corregir_canal(_canal([80, 0]))
    assert [h for _, h in suelto] == [80.0, 0.0]
    # El error de sensor no se vuelve 0 ni 100.
    err = [(0, None, None, 2), (1, 0, 15.4, 0)]
    salida, _ = corregir_canal(err)
    assert salida == [(1, 0.0)]
    # 100, error, 0: el error queda fuera y el 0 siguiente sigue sostenido.
    mixto, _ = corregir_canal([(0, 100, 15.0, 0), (1, None, None, 3), (2, 0, 15.4, 0)])
    assert mixto == [(0, 100.0), (2, 100.0)]
    # La ventana que empieza ya en los ceros usa lo que había antes.
    prev = _canal([100])
    vent = [(10, 0, 15.4, 0), (11, 0, 15.4, 0), (12, 98, 16.0, 0)]
    assert [h for _, h in aplicar_canal(prev, vent)] == [100.0, 100.0, 98.0]


def test_historial_ultimo_y_resumen_sostienen_100_sin_tocar_el_csv(cliente):
    t = int(time.time())
    for seq, h1 in ((1, 1000), (2, 0), (3, 0)):
        ingesta(cliente, [{"csv": csv(seq, t - (6 - seq) * 180, t1=154, h1=h1, t2=154, h2=h1)}])
    login(cliente)
    u = cliente.get(f"{API}/ultimo").json()
    assert u["aire"]["a1"]["h"] == 100
    assert u["aire"]["a2"]["h"] == 100
    assert u["aire"]["h"] == 100
    ingesta(cliente, [{"csv": csv(4, t - 60, t1=160, h1=980, t2=160, h2=980)}])
    u = cliente.get(f"{API}/ultimo").json()
    assert u["aire"]["a1"]["h"] == 98
    assert u["aire"]["h"] == 98
    crudo = cx(cliente).todos("SELECT seq, h1, csv FROM estacion_lecturas ORDER BY seq")
    assert [f["h1"] for f in crudo] == [100.0, 0.0, 0.0, 98.0]
    assert crudo[1]["csv"].split(",")[4] == "0"
    assert crudo[2]["csv"].split(",")[4] == "0"
    h = cliente.get(f"{API}/historial?var=h1&rango=24h").json()
    assert h["puntos"] and all(p["min"] >= 98 and p["max"] <= 100 and p["prom"] != 0 for p in h["puntos"])
    aire = cliente.get(f"{API}/historial?var=h_aire&rango=24h").json()
    assert all(p["min"] >= 98 for p in aire["puntos"])
    dia = cliente.get(f"{API}/resumen-dia").json()["vars"]["h_aire"]
    assert dia["min"] >= 98 and dia["max"] == 100
    # La caja no se sostiene: 100 % y luego 0 % siguen siendo 0.
    ingesta(cliente, [
        {"csv": csv_caja(5, t - 40, hint=1000)},
        {"csv": csv_caja(6, t - 20, hint=0)},
    ])
    caja = cliente.get(f"{API}/historial?var=h_caja&rango=24h").json()
    assert any(p["min"] == 0 for p in caja["puntos"])


def test_cero_que_no_viene_de_100_sigue_en_cero_y_el_error_es_nulo(cliente):
    t = int(time.time())
    ingesta(cliente, [
        {"csv": csv(1, t - 300, h1=800, h2=800, t1=200, t2=200)},
        {"csv": csv(2, t - 120, h1=0, h2=0, t1=200, t2=200)},
    ])
    login(cliente)
    u = cliente.get(f"{API}/ultimo").json()
    assert u["aire"]["a1"]["h"] == 0
    assert u["aire"]["h"] == 0
    h = cliente.get(f"{API}/historial?var=h1&rango=24h").json()
    assert any(p["min"] == 0 for p in h["puntos"])
    procesar(cliente, t)
    assert any(a["clave"] == "rango:h_aire" and "bajo" in a["mensaje"]
               for a in cliente.get(f"{API}/alertas?estado=activa&limite=50").json()["alertas"])
    ingesta(cliente, [{"csv": csv(3, t - 30, eA1=2, t1=0, h1=0, eA2=0, t2=200, h2=600)}])
    u = cliente.get(f"{API}/ultimo").json()
    assert u["aire"]["a1"]["ok"] is False and u["aire"]["a1"]["h"] is None
    assert u["aire"]["a2"]["h"] == 60

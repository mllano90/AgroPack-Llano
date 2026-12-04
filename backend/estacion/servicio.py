"""Lógica de negocio: ingesta idempotente, alertas, comandos remotos y consultas."""
import json
import os
import re
import time

from . import config as cfgmod
from .ajustes import ajustes
from .condensacion import condensacion_pct, punto_rocio
from .humedad_aire import aplicar_canal, promedio_aire
from .paquete import PaqueteInvalido, decodificar, parsear, texto_error

RE_NODO = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
SALTO_MAX_SEQ = 1000
VENTANA_SUELO_S = 50
VENTANA_NPK_S = 150
VENTANA_DUP_SIN_HORA_S = 60

ESTADOS_CMD = ["pendiente", "entregado_receptora", "enviado_emisora", "activo",
               "completado", "expirado", "fallido", "cancelado"]
TERMINALES = {"completado", "expirado", "fallido", "cancelado"}
REPORTABLES = {"enviado_emisora", "activo", "completado", "expirado", "fallido"}
ORDEN = {e: i for i, e in enumerate(ESTADOS_CMD)}
EXPIRA_SIN_ACTIVO_S = 3600
EXPIRA_WIFI_S = 1800          # el sobre WiFi no vive más de 30 min
EXPIRA_ENLACE_SIN_ACTIVO_S = 1800   # pendiente/entregado/enviado sin 'activo'
EXPIRA_ENLACE_ACTIVO_S = 3600       # 'activo' sin fin
REENTREGA_S = 300
TEXTO_CMD = {
    "pendiente": "pendiente (esperando a la receptora)",
    "entregado_receptora": "entregado a la receptora",
    "enviado_emisora": "enviado a la emisora por LoRa",
    "activo": "ACTIVO: emisora con AP + OTA listo",
    "completado": "completado", "expirado": "expirado", "fallido": "fallido", "cancelado": "cancelado",
}
TEXTO_CMD_ENLACE = {
    "pendiente": "esperando que la receptora tome el comando",
    "entregado_receptora": "esperando que la receptora tome el comando",
    "enviado_emisora": "esperando que la receptora tome el comando",
    "activo": "en curso",
    "completado": "terminado",
    "expirado": "expirado",
    "fallido": "falló o regresó al canal seguro",
    "cancelado": "cancelado",
}


def ahora() -> int:
    return int(time.time())


# ============================================================ alertas
def alerta_abrir(cx, nodo, clave, tipo, mensaje, valor, ts):
    a = cx.uno("SELECT id FROM estacion_alertas WHERE nodo = ? AND clave = ? AND estado = 'activa'", (nodo, clave))
    if a:
        cx.ejecutar("UPDATE estacion_alertas SET ultima = ?, conteo = conteo + 1, valor = ?, mensaje = ? WHERE id = ?",
                    (ts, valor, mensaje, a["id"]))
        return a["id"]
    cx.ejecutar("INSERT INTO estacion_alertas (nodo, clave, tipo, mensaje, valor, estado, inicio, ultima) "
                "VALUES (?, ?, ?, ?, ?, 'activa', ?, ?)", (nodo, clave, tipo, mensaje, valor, ts, ts))
    return cx.uno("SELECT MAX(id) AS id FROM estacion_alertas WHERE nodo = ? AND clave = ?", (nodo, clave))["id"]


def alerta_resolver(cx, nodo, clave, ts):
    cx.ejecutar("UPDATE estacion_alertas SET estado = 'resuelta', fin = ? WHERE nodo = ? AND clave = ? AND estado = 'activa'",
                (ts, nodo, clave))


def alerta_evento(cx, nodo, clave, tipo, mensaje, ts, estado="activa", valor=None):
    cx.ejecutar("INSERT INTO estacion_alertas (nodo, clave, tipo, mensaje, valor, estado, inicio, ultima, fin) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (nodo, clave, tipo, mensaje, valor, estado, ts, ts, ts if estado == "resuelta" else None))
    return cx.uno("SELECT MAX(id) AS id FROM estacion_alertas WHERE nodo = ? AND clave = ?", (nodo, clave))["id"]


def _prom(a, b):
    v = [x for x in (a, b) if x is not None]
    return sum(v) / len(v) if v else None


def valores_para_rango(r):
    """Valor por variable para comparar con umbrales (None = no evaluar en este registro)."""
    v = {"pir": r["pir"], "t_aire": _prom(r["t1"], r["t2"]), "h_aire": _prom(r["h1"], r["h2"])}
    if r["suelo_nuevo"]:
        v.update(t_suelo=r["t_suelo"], h_suelo=r["h_suelo"])
    if r["npk_nuevo"]:
        v.update(ph=r["ph"], ec=r["ec"], n=r["n"], p=r["p"], k=r["k"])
    return v


def evaluar_registro(cx, cfg, nodo, r, ev, t_servidor):
    """Evalúa alertas para un registro nuevo en orden cronológico. ev = fila nodo_eval o None."""
    ts = r["ts"]
    lim = cfg["sin_datos_min"] * 60
    if ev:
        hueco = ts - ev["ultimo_ts"]
        activa = cx.uno("SELECT id FROM estacion_alertas WHERE nodo = ? AND clave = 'sin_datos' AND estado = 'activa'", (nodo,))
        if activa:
            if t_servidor - ts <= lim:          # los datos vuelven a estar al día
                alerta_resolver(cx, nodo, "sin_datos", ts)
        elif hueco > lim:                        # hueco histórico (llegó por reenvío de la cola)
            cx.ejecutar("INSERT INTO estacion_alertas (nodo, clave, tipo, mensaje, valor, estado, inicio, ultima, fin) "
                        "VALUES (?, 'sin_datos', 'sin_datos', ?, ?, 'resuelta', ?, ?, ?)",
                        (nodo, f"Sin datos durante {hueco // 60} min", hueco / 60, ev["ultimo_ts"], ts, ts))
        d = (r["seq"] - ev["ultimo_seq"]) & 0xFFFF
        if d != 0 and (d > SALTO_MAX_SEQ or (r["seq"] == 0 and ev["ultimo_seq"] != 65535)):
            cx.ejecutar("UPDATE estacion_lecturas SET reinicio = 1 WHERE uid = ?", (r["uid"],))
            alerta_evento(cx, nodo, "reinicio", "reinicio",
                          f"Reinicio de la emisora detectado (seq {ev['ultimo_seq']} → {r['seq']})", ts)
    _alertas_sensores(cx, nodo, r, ts)
    if r["tipo"] == "C":
        if r["npk_fallo"]:
            alerta_abrir(cx, nodo, "err:NPK", "error_sensor",
                         f"Muestreo NPK fallido ({r['n_npk']}/6 lecturas válidas)", r["n_npk"], ts)
        else:
            alerta_resolver(cx, nodo, "err:NPK", ts)
    for var, val in valores_para_rango(_con_humedad_sostenida(cx, nodo, r)).items():
        u = cfg["umbrales"].get(var)
        if val is None or not u:
            continue
        nombre, unidad = cfgmod.VARIABLES[var][0], cfgmod.VARIABLES[var][1]
        lo, hi = u.get("min"), u.get("max")
        if u.get("activo", True) and ((lo is not None and val < lo) or (hi is not None and val > hi)):
            lado = "bajo" if lo is not None and val < lo else "alto"
            lo_txt = f"{lo:g}" if lo is not None else "—"
            hi_txt = f"{hi:g}" if hi is not None else "—"
            alerta_abrir(cx, nodo, f"rango:{var}", "fuera_rango",
                         f"{nombre} {lado}: {val:g} {unidad} (rango {lo_txt}–{hi_txt})", val, ts)
        else:
            alerta_resolver(cx, nodo, f"rango:{var}", ts)


ERR_BUS = 0xE2
MSG_BUS = ("Ningún sensor del bus RS485 respondió: revisar alimentación 5 V del buck, GND común, A/B y TX/RX")
MSG_EMISORA = ("La receptora está en línea pero no recibe datos de la emisora "
               "(revisar emisora, antena o versión)")
MSG_WIFI = "La receptora no se ha conectado a internet (revisar WiFi de la oficina)"
_SENSORES = (("err:A1", "e_a1", "Aire 1"), ("err:A2", "e_a2", "Aire 2"),
             ("err:Pir", "e_pir", "Piranómetro"), ("err:Suelo", "e_suelo", "Sensor de suelo T/H"))


def _bus_mudo(r):
    """True solo si Aire1, Aire2, piranómetro, suelo y la caja (si el paquete la trae) van en timeout 0xE2."""
    codigos = [r["e_a1"], r["e_a2"], r["e_pir"], r["e_suelo"]]
    if r.get("e_int") is not None:
        codigos.append(r["e_int"])
    return all(c == ERR_BUS for c in codigos)


def _alertas_sensores(cx, nodo, r, ts):
    if _bus_mudo(r):
        alerta_abrir(cx, nodo, "err:bus", "error_sensor", MSG_BUS, ERR_BUS, ts)
        for clave, _campo, _nombre in _SENSORES:
            alerta_resolver(cx, nodo, clave, ts)
        return
    alerta_resolver(cx, nodo, "err:bus", ts)
    for clave, campo, nombre in _SENSORES:
        cod = r[campo]
        if cod != 0:
            alerta_abrir(cx, nodo, clave, "error_sensor", f"{nombre}: {texto_error(cod)}", cod, ts)
        else:
            alerta_resolver(cx, nodo, clave, ts)


def mensaje_sin_datos(cx, nodo, t, mins, lim_s):
    """Texto de la alerta en curso. La emisora manda cada ~2 min; el umbral es sin_datos_min (10 por defecto).

    Se distingue con el último latido guardado (estacion_estado_receptora.ts). rssi_wifi, recibidos y
    err_formato vienen en ese mismo latido y no tienen hora propia: un contador quieto no dice si el
    silencio es de ahora. No existe ts de recepción en el servidor; si no hay fila, o el reloj del
    latido va más de 2 min al futuro, el mensaje queda genérico y no se afirma que falle el WiFi.
    """
    est = cx.uno("SELECT ts FROM estacion_estado_receptora WHERE nodo = ? ORDER BY ts DESC, id DESC LIMIT 1", (nodo,))
    if not est or est["ts"] is None or est["ts"] > t + 120:
        return f"Sin datos desde hace {mins} min"
    if t - est["ts"] <= lim_s:
        return MSG_EMISORA
    return MSG_WIFI


def revisar_sin_datos(cx, t=None):
    """Tarea periódica: alerta 'sin datos' en tiempo real + expiración de comandos."""
    t = t or ahora()
    cfg = cfgmod.leer(cx)
    lim = cfg["sin_datos_min"] * 60
    for ev in cx.todos("SELECT nodo, ultimo_ts FROM estacion_nodo_eval"):
        mins = (t - ev["ultimo_ts"]) // 60
        if t - ev["ultimo_ts"] > lim:
            alerta_abrir(cx, ev["nodo"], "sin_datos", "sin_datos",
                         mensaje_sin_datos(cx, ev["nodo"], t, mins, lim), mins, ev["ultimo_ts"])
            cx.ejecutar("UPDATE estacion_alertas SET ultima = ? WHERE nodo = ? AND clave = 'sin_datos' AND estado = 'activa'",
                        (t, ev["nodo"]))
    expirar_comandos(cx, t)


# ============================================================ ingesta
def _entero(x, nombre, lo, hi, requerido=False):
    if x is None:
        if requerido:
            raise PaqueteInvalido(f"falta {nombre}")
        return None
    if isinstance(x, bool) or not isinstance(x, (int, float)) or int(x) != x:
        raise PaqueteInvalido(f"{nombre} debe ser entero")
    if not lo <= x <= hi:
        raise PaqueteInvalido(f"{nombre} fuera de rango")
    return int(x)


def validar_registro(reg, nodo, t_servidor):
    if not isinstance(reg, dict):
        raise PaqueteInvalido("el registro debe ser un objeto")
    p = parsear(reg.get("csv"))
    rssi = _entero(reg.get("rssi"), "rssi", -200, 50)
    snr = reg.get("snr")
    if snr is not None and (isinstance(snr, bool) or not isinstance(snr, (int, float)) or not -50 <= snr <= 50):
        raise PaqueteInvalido("snr inválido")
    rx = _entero(reg.get("rx", 0), "rx", 0, 4102444800) or 0
    if rx and rx < 1704067200:
        raise PaqueteInvalido("rx (epoch de recepción) anterior a 2024")
    rid = reg.get("id")
    if rid is not None and (not isinstance(rid, (str, int)) or len(str(rid)) > 64 or str(rid) == ""):
        raise PaqueteInvalido("id inválido")
    ts = p["epoch"] or rx or t_servidor
    if rid is not None:
        uid = f"{nodo}:id:{rid}"
    elif p["epoch"]:
        uid = f"{nodo}:{p['seq']}:{p['epoch']}"
    elif rx:
        uid = f"{nodo}:{p['seq']}:rx{rx}"
    else:   # ni la emisora ni la receptora tienen hora: el texto exacto + rssi/snr identifica el reenvío
        import hashlib
        uid = f"{nodo}:{p['seq']}:h" + hashlib.sha1(f"{reg.get('csv')}|{rssi}|{snr}".encode()).hexdigest()[:16]
    d = decodificar(p, ts)
    fila = {"uid": uid, "nodo": nodo, "tipo": p["tipo"], "seq": p["seq"], "ts": ts, "ts_emisora": p["epoch"],
            "ts_rx": rx or None, "ts_servidor": t_servidor, "rssi": rssi, "snr": float(snr) if snr is not None else None,
            "e_a1": p["e_a1"], "t1": d["t1"], "h1": d["h1"], "e_a2": p["e_a2"], "t2": d["t2"], "h2": d["h2"],
            "e_int": d["e_int"], "t_int": d["t_int"], "h_int": d["h_int"],
            "caja_condensacion_pct": condensacion_pct(d["t_int"], d["h_int"]),
            "e_pir": p["e_pir"], "pir": d["pir"], "e_suelo": p["e_suelo"], "h_suelo": d["h_suelo"],
            "t_suelo": d["t_suelo"], "ts_suelo": d["ts_suelo"], "suelo_nuevo": 0,
            "ec": d["ec"], "ph": d["ph"], "n": d["n"], "p": d["p"], "k": d["k"], "n_npk": p["n_npk"],
            "edad_npk": p["edad_npk"], "ts_npk": d["ts_npk"], "npk_nuevo": 0, "fase": p["fase"],
            "min_fase": p["min_fase"], "tot_fase": p["tot_fase"], "csv": reg["csv"].rstrip("\r\n")}
    fila["_npk_fallo"] = d["npk_fallo"]
    return fila


COLS = ["uid", "nodo", "tipo", "seq", "ts", "ts_emisora", "ts_rx", "ts_servidor", "rssi", "snr", "e_a1", "t1", "h1",
        "e_a2", "t2", "h2", "e_int", "t_int", "h_int", "caja_condensacion_pct", "e_pir", "pir", "e_suelo", "h_suelo", "t_suelo", "ts_suelo",
        "suelo_nuevo", "ec", "ph", "n", "p", "k", "n_npk", "edad_npk", "ts_npk", "npk_nuevo", "fase", "min_fase",
        "tot_fase", "csv"]
SQL_INSERT = (f"INSERT INTO estacion_lecturas ({', '.join(COLS)}) VALUES ({', '.join('?' * len(COLS))}) "
              "ON CONFLICT (uid) DO NOTHING")


def ingestar(cx, cuerpo, t_servidor=None):
    """Devuelve (http_status, respuesta)."""
    t_servidor = t_servidor or ahora()
    if not isinstance(cuerpo, dict):
        return 400, {"ok": False, "error": "el cuerpo debe ser un objeto JSON"}
    nodo = cuerpo.get("nodo")
    if not isinstance(nodo, str) or not RE_NODO.match(nodo):
        return 400, {"ok": False, "error": "nodo inválido (1-32 caracteres A-Z a-z 0-9 _ -)"}
    regs = cuerpo.get("registros")
    if not isinstance(regs, list):
        return 400, {"ok": False, "error": "registros debe ser una lista"}
    if len(regs) > ajustes.max_lote:
        return 413, {"ok": False, "error": f"máximo {ajustes.max_lote} registros por lote"}
    validos, rechazados = [], []
    for i, reg in enumerate(regs):
        try:
            validos.append((i, validar_registro(reg, nodo, t_servidor)))
        except (PaqueteInvalido, ValueError, TypeError) as e:
            rechazados.append({"i": i, "error": str(e)})
    aceptados, duplicados, ultimo_id = 0, 0, None
    limite_viejo = t_servidor - ajustes.retencion_dias * 86400
    for i, f in validos:
        f.pop("_npk_fallo")
        if f["ts"] < limite_viejo:
            rechazados.append({"i": i, "error": f"más viejo que la retención ({ajustes.retencion_dias} días)"})
            continue
        if f["ts_emisora"] == 0 and cx.uno(       # duplicado LoRa sin hora: misma trama recibida segundos antes
                "SELECT 1 AS x FROM estacion_lecturas WHERE nodo = ? AND seq = ? AND ts_emisora = 0 AND csv = ? "
                "AND ts BETWEEN ? AND ?",
                (nodo, f["seq"], f["csv"], f["ts"] - VENTANA_DUP_SIN_HORA_S, f["ts"] + VENTANA_DUP_SIN_HORA_S)):
            duplicados += 1
            continue
        if cx.ejecutar(SQL_INSERT, tuple(f[c] for c in COLS)) == 1:
            aceptados += 1
        else:
            duplicados += 1
        ultimo_id = f["uid"]
    rechazados.sort(key=lambda x: x["i"])
    resp = {"ok": bool(validos) or not regs, "aceptados": aceptados, "duplicados": duplicados,
            "ultimo_id": ultimo_id, "rechazados": rechazados}
    resp.update(comandos_para_entrega(cx, nodo, t_servidor))
    if regs and not validos:
        resp["error"] = "ningún registro válido"
        return 400, resp
    return 200, resp


CAMPOS_ESTADO = {"recibidos": 0, "perdidos": 0, "duplicados": 0, "reinicios_emisora": 0, "err_crc": 0,
                 "err_formato": 0, "radio_reinit": 0, "heap": 0, "heap_min": 0, "cola_pendiente": 0, "uptime_s": 0}
MAX_ENLACE_BYTES = 4096
_ESTADOS_PRUEBA = ("inactiva", "esperando_ack", "en_curso", "terminada")
_MOTIVOS_FALLBACK = ("sin_confirmacion_anterior", "sin_paquetes_fabrica")


def _tam_json(obj, nombre):
    if len(json.dumps(obj, separators=(",", ":")).encode()) > MAX_ENLACE_BYTES:
        raise PaqueteInvalido(f"{nombre} pasa de 4 KB")


def _entero_estricto(v, nombre, lo, hi):
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise PaqueteInvalido(f"{nombre} inválido")
    return v


def _numero(v, nombre):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise PaqueteInvalido(f"{nombre} inválido")
    return v


def validar_canal_lora(v):
    if v is None:
        return None
    if not isinstance(v, dict):
        raise PaqueteInvalido("canal_lora debe ser un objeto")
    _tam_json(v, "canal_lora")
    activo = _entero_estricto(v.get("activo"), "canal_lora.activo", 0, 10)
    if not isinstance(v.get("fabrica"), bool) or v["fabrica"] != (activo == 0):
        raise PaqueteInvalido("canal_lora.fabrica inválido")
    _numero(v.get("mhz"), "canal_lora.mhz")
    _entero_estricto(v.get("sf"), "canal_lora.sf", 5, 12)
    _numero(v.get("bw_khz"), "canal_lora.bw_khz")
    if not isinstance(v.get("confirmado"), bool):
        raise PaqueteInvalido("canal_lora.confirmado inválido")
    _entero_estricto(v.get("anterior"), "canal_lora.anterior", 0, 10)
    _entero_estricto(v.get("sin_paquetes_s"), "canal_lora.sin_paquetes_s", 0, 10 ** 9)
    fb = v.get("fallback", None)
    if fb is not None:
        if not isinstance(fb, dict) or fb.get("motivo") not in _MOTIVOS_FALLBACK:
            raise PaqueteInvalido("canal_lora.fallback inválido")
        _entero_estricto(fb.get("desde"), "fallback.desde", 0, 10)
        _entero_estricto(fb.get("hacia"), "fallback.hacia", 0, 10)
        _entero_estricto(fb.get("hace_s"), "fallback.hace_s", 0, 10 ** 9)
    return v


def validar_prueba_enlace(v):
    if v is None:
        return None
    if not isinstance(v, dict):
        raise PaqueteInvalido("prueba_enlace debe ser un objeto")
    _tam_json(v, "prueba_enlace")
    if v.get("estado") not in _ESTADOS_PRUEBA:
        raise PaqueteInvalido("prueba_enlace.estado inválido")
    _entero_estricto(v.get("comando_id"), "prueba_enlace.comando_id", 0, 2 ** 31)
    _entero_estricto(v.get("combinacion"), "prueba_enlace.combinacion", 0, 10)
    _entero_estricto(v.get("total"), "prueba_enlace.total", 1, 10)
    tabla = v.get("tabla")
    if not isinstance(tabla, list) or len(tabla) > 10:
        raise PaqueteInvalido("prueba_enlace.tabla inválida")
    for fila in tabla:
        if not isinstance(fila, dict):
            raise PaqueteInvalido("fila de tabla inválida")
        _entero_estricto(fila.get("n"), "tabla.n", 1, 10)
    rec = v.get("recomendada", None)
    if rec is not None:
        _entero_estricto(rec, "prueba_enlace.recomendada", 1, 10)
    return v


def _guardar_enlace(cx, nodo, ts, canal, prueba):
    if canal is None and prueba is None:
        return
    prev = cx.uno("SELECT canal_lora, prueba_enlace FROM estacion_enlace_nodo WHERE nodo = ?", (nodo,))
    cj = json.dumps(canal) if canal is not None else (prev["canal_lora"] if prev else None)
    pj = json.dumps(prueba) if prueba is not None else (prev["prueba_enlace"] if prev else None)
    if prev:
        cx.ejecutar("UPDATE estacion_enlace_nodo SET ts = ?, canal_lora = ?, prueba_enlace = ? WHERE nodo = ?",
                    (ts, cj, pj, nodo))
    else:
        cx.ejecutar("INSERT INTO estacion_enlace_nodo (nodo, ts, canal_lora, prueba_enlace) VALUES (?, ?, ?, ?)",
                    (nodo, ts, cj, pj))


def registrar_estado(cx, cuerpo, t_servidor=None):
    t_servidor = t_servidor or ahora()
    if not isinstance(cuerpo, dict):
        return 400, {"ok": False, "error": "el cuerpo debe ser un objeto JSON"}
    nodo = cuerpo.get("nodo")
    if not isinstance(nodo, str) or not RE_NODO.match(nodo):
        return 400, {"ok": False, "error": "nodo inválido"}
    vals = {}
    try:
        for k in CAMPOS_ESTADO:
            vals[k] = _entero(cuerpo.get(k), k, 0, 2 ** 53)
        fw = cuerpo.get("firmware")
        if fw is not None and (not isinstance(fw, str) or len(fw) > 40):
            raise PaqueteInvalido("firmware inválido")
        bat = cuerpo.get("bateria_v")
        if bat is not None and (isinstance(bat, bool) or not isinstance(bat, (int, float)) or not 0 <= bat <= 30):
            raise PaqueteInvalido("bateria_v inválido")
        rw = _entero(cuerpo.get("rssi_wifi"), "rssi_wifi", -150, 10)
        ts = _entero(cuerpo.get("ts", 0), "ts", 0, 4102444800) or t_servidor
        wifi = None
        canal = prueba = None
        if "wifi_ssid" in cuerpo:
            ssid = cuerpo.get("wifi_ssid")
            if not isinstance(ssid, str) or len(ssid.encode()) > 32 or "\x00" in ssid:
                raise PaqueteInvalido("wifi_ssid inválido")
            fuente = cuerpo.get("wifi_fuente")
            if fuente is not None and fuente not in ("nvs", "fabrica", "prueba"):
                raise PaqueteInvalido("wifi_fuente inválida")
            con = cuerpo.get("wifi_con_clave")
            if con is not None and not isinstance(con, bool):
                raise PaqueteInvalido("wifi_con_clave inválido")
            wifi = {"ssid": ssid, "fuente": fuente, "clave": "configurada" if con else "vacía",
                    "firmware": fw, "ts": t_servidor}
        canal = validar_canal_lora(cuerpo["canal_lora"]) if "canal_lora" in cuerpo else None
        prueba = validar_prueba_enlace(cuerpo["prueba_enlace"]) if "prueba_enlace" in cuerpo else None
    except PaqueteInvalido as e:
        return 400, {"ok": False, "error": str(e)}
    cx.ejecutar("INSERT INTO estacion_estado_receptora (nodo, ts, recibidos, perdidos, duplicados, reinicios_emisora, err_crc, "
                "err_formato, radio_reinit, heap, heap_min, cola_pendiente, firmware, uptime_s, bateria_v, rssi_wifi) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (nodo, ts, vals["recibidos"], vals["perdidos"], vals["duplicados"], vals["reinicios_emisora"],
                 vals["err_crc"], vals["err_formato"], vals["radio_reinit"], vals["heap"], vals["heap_min"],
                 vals["cola_pendiente"], fw, vals["uptime_s"], bat, rw))
    if wifi is not None:
        bruto = json.dumps(wifi)
        if cx.ejecutar("UPDATE estacion_config SET valor = ? WHERE clave = ?", (bruto, f"wifi:{nodo}")) == 0:
            cx.ejecutar("INSERT INTO estacion_config (clave, valor) VALUES (?, ?)", (f"wifi:{nodo}", bruto))
    _guardar_enlace(cx, nodo, ts, canal, prueba)
    if bat is not None:   # placeholder batería (futuro)
        cfg = cfgmod.leer(cx)
        if bat < cfg["bateria_min_v"]:
            alerta_abrir(cx, nodo, "bateria", "bateria", f"Batería baja: {bat:.2f} V", bat, t_servidor)
        else:
            alerta_resolver(cx, nodo, "bateria", t_servidor)
    resp = {"ok": True}
    resp.update(comandos_para_entrega(cx, nodo, t_servidor))
    return 200, resp


# ============================================================ comandos remotos
def _parametros_publicos(c):
    """La interfaz nunca ve el sobre cifrado ni una contraseña."""
    par = json.loads(c["parametros"])
    par.pop("sobre", None)
    return par


def _cmd_publico(c):
    par = _parametros_publicos(c)
    if c["tipo"] == "wifi" and c["estado"] == "completado":
        texto = "completado: la receptora ya usa la red nueva"
    elif c["tipo"] == "enlace":
        texto = TEXTO_CMD_ENLACE.get(c["estado"], c["estado"])
    else:
        texto = TEXTO_CMD.get(c["estado"], c["estado"])
    if c["tipo"] == "enlace":
        expira_base = EXPIRA_ENLACE_SIN_ACTIVO_S
    elif c["tipo"] == "wifi":
        expira_base = EXPIRA_WIFI_S
    else:
        expira_base = EXPIRA_SIN_ACTIVO_S
    return {"id": c["id"], "nodo": c["nodo"], "tipo": c["tipo"], "parametros": par, "estado": c["estado"],
            "estado_texto": texto, "creado": c["creado"],
            "actualizado": c["actualizado"], "detalle": c["detalle"], "usuario": c["usuario"],
            "expira": c["creado"] + expira_base if ORDEN[c["estado"]] < ORDEN["activo"] else None}


def _cmd_alerta(cx, c, t):
    par = _parametros_publicos(c)
    if c["tipo"] == "wifi":
        msg = f"Comando #{c['id']} WiFi «{par.get('ssid') or '?'}»: {TEXTO_CMD[c['estado']]}"
    elif c["tipo"] == "enlace":
        msg = f"Comando #{c['id']} enlace {par.get('accion')} n={par.get('n')}: {TEXTO_CMD_ENLACE[c['estado']]}"
    else:
        msg = f"Comando #{c['id']} modo programación ({par.get('duracion_min')} min): {TEXTO_CMD[c['estado']]}"
    if c.get("detalle"):
        msg += f" — {c['detalle']}"
    if c["estado"] in TERMINALES:
        cx.ejecutar("UPDATE estacion_alertas SET mensaje = ?, ultima = ?, estado = 'resuelta', fin = ? WHERE id = ?",
                    (msg, t, t, c["alerta_id"]))
    else:
        cx.ejecutar("UPDATE estacion_alertas SET mensaje = ?, ultima = ? WHERE id = ?", (msg, t, c["alerta_id"]))


def _cmd_cambiar(cx, c, estado, detalle, t):
    par = json.loads(c["parametros"])
    if c["tipo"] in ("wifi", "enlace") and estado in ("activo", "completado", "fallido", "expirado", "cancelado"):
        par.pop("sobre", None)
        parametros = json.dumps(par)
        cx.ejecutar("UPDATE estacion_comandos SET estado = ?, detalle = ?, actualizado = ?, parametros = ? WHERE id = ?",
                    (estado, detalle, t, parametros, c["id"]))
        c = dict(c, estado=estado, detalle=detalle, actualizado=t, parametros=parametros)
    else:
        cx.ejecutar("UPDATE estacion_comandos SET estado = ?, detalle = ?, actualizado = ? WHERE id = ?",
                    (estado, detalle, t, c["id"]))
        c = dict(c, estado=estado, detalle=detalle, actualizado=t)
    _cmd_alerta(cx, c, t)
    return c


def crear_comando(cx, nodo, tipo, parametros, usuario, t=None):
    t = t or ahora()
    if tipo != "ota":
        raise ValueError("tipo de comando no soportado (solo 'ota')")
    dur = parametros.get("duracion_min", 15)
    if isinstance(dur, bool) or not isinstance(dur, int) or not 5 <= dur <= 30:
        raise ValueError("duracion_min debe ser entero entre 5 y 30")
    if not isinstance(nodo, str) or not RE_NODO.match(nodo):
        raise ValueError("nodo inválido")
    expirar_comandos(cx, t)
    abiertos = cx.todos("SELECT id FROM estacion_comandos WHERE nodo = ? AND tipo = 'ota' AND estado NOT IN "
                        "('completado','expirado','fallido','cancelado')", (nodo,))
    if abiertos:
        raise LookupError(f"ya hay un comando en curso (#{abiertos[0]['id']})")
    if _enlaces_abiertos(cx, nodo, ("prueba", "usar")):
        raise LookupError("hay una prueba u orden de canal en curso")
    par = json.dumps({"duracion_min": dur})
    cx.ejecutar("INSERT INTO estacion_comandos (nodo, tipo, parametros, estado, creado, actualizado, usuario) "
                "VALUES (?, ?, ?, 'pendiente', ?, ?, ?)", (nodo, tipo, par, t, t, usuario))
    c = cx.uno("SELECT * FROM estacion_comandos WHERE id = (SELECT MAX(id) FROM estacion_comandos WHERE nodo = ?)", (nodo,))
    aid = alerta_evento(cx, nodo, f"cmd:{c['id']}", "comando", "…", t)
    cx.ejecutar("UPDATE estacion_comandos SET alerta_id = ? WHERE id = ?", (aid, c["id"]))
    c["alerta_id"] = aid
    _cmd_alerta(cx, c, t)
    return _cmd_publico(c)


def crear_comando_wifi(cx, nodo, ssid, clave, url, usuario, conservar=False, red_abierta=False, t=None):
    """Comando wifi cifrado con ESTACION_INGEST_TOKEN. La clave en claro no se guarda."""
    from . import wifi_cmd
    t = t or ahora()
    if not ajustes.ingest_token:
        raise LookupError("falta ESTACION_INGEST_TOKEN: no se puede cifrar la contraseña")
    if not isinstance(nodo, str) or not RE_NODO.match(nodo):
        raise ValueError("nodo inválido")
    ssid, clave, url = wifi_cmd.validar(ssid, clave, url, conservar, red_abierta)
    expirar_comandos(cx, t)
    abiertos = cx.todos("SELECT id FROM estacion_comandos WHERE nodo = ? AND tipo = 'wifi' AND estado NOT IN "
                        "('completado','expirado','fallido','cancelado')", (nodo,))
    if abiertos:
        raise LookupError(f"ya hay un cambio de WiFi en curso (#{abiertos[0]['id']})")
    marca = "conservar" if conservar else ("vacía" if not clave else "nueva")
    pub = {"ssid": ssid, "url": url, "clave": marca}
    cx.ejecutar("INSERT INTO estacion_comandos (nodo, tipo, parametros, estado, creado, actualizado, usuario) "
                "VALUES (?, 'wifi', ?, 'pendiente', ?, ?, ?)", (nodo, json.dumps(pub), t, t, usuario))
    c = cx.uno("SELECT * FROM estacion_comandos WHERE id = (SELECT MAX(id) FROM estacion_comandos WHERE nodo = ?)", (nodo,))
    pub["sobre"] = wifi_cmd.cifrar(ajustes.ingest_token, c["id"], ssid, clave if not conservar else "", url, conservar)
    cx.ejecutar("UPDATE estacion_comandos SET parametros = ? WHERE id = ?", (json.dumps(pub), c["id"]))
    c["parametros"] = json.dumps(pub)
    aid = alerta_evento(cx, nodo, f"cmd:{c['id']}", "comando", "…", t)
    cx.ejecutar("UPDATE estacion_comandos SET alerta_id = ? WHERE id = ?", (aid, c["id"]))
    c["alerta_id"] = aid
    _cmd_alerta(cx, c, t)
    return _cmd_publico(c)


_TERMINALES_CMD = ("completado", "expirado", "fallido", "cancelado")


def _enlaces_abiertos(cx, nodo, acciones):
    filas = cx.todos("SELECT * FROM estacion_comandos WHERE nodo = ? AND tipo = 'enlace' AND estado NOT IN "
                     "('completado','expirado','fallido','cancelado')", (nodo,))
    return [c for c in filas if json.loads(c["parametros"]).get("accion") in acciones]


def crear_comando_enlace(cx, nodo, accion, n, usuario, t=None):
    """Orden de canal cifrada con ESTACION_INGEST_TOKEN. El sobre se arma con el id ya asignado."""
    from . import enlace_cmd
    t = t or ahora()
    if not ajustes.ingest_token:
        raise LookupError("falta ESTACION_INGEST_TOKEN: no se puede firmar la orden")
    if not isinstance(nodo, str) or not RE_NODO.match(nodo):
        raise ValueError("nodo inválido")
    accion, n = enlace_cmd.validar(accion, 0 if n is None else n)
    expirar_comandos(cx, t)
    if accion in ("prueba", "usar"):
        ota = cx.todos("SELECT id FROM estacion_comandos WHERE nodo = ? AND tipo = 'ota' AND estado NOT IN "
                       "('completado','expirado','fallido','cancelado')", (nodo,))
        if ota:
            raise LookupError(f"hay un modo programación en curso (#{ota[0]['id']})")
        previos = _enlaces_abiertos(cx, nodo, ("prueba", "usar"))
        if previos:
            raise LookupError(f"ya hay una prueba u orden de canal en curso (#{previos[0]['id']})")
    else:
        previos = _enlaces_abiertos(cx, nodo, ("cancelar", "fabrica"))
        if previos:
            raise LookupError(f"ya hay una orden de canal en curso (#{previos[0]['id']})")
    pub = {"accion": accion, "n": n}
    cx.ejecutar("INSERT INTO estacion_comandos (nodo, tipo, parametros, estado, creado, actualizado, usuario) "
                "VALUES (?, 'enlace', ?, 'pendiente', ?, ?, ?)", (nodo, json.dumps(pub), t, t, usuario))
    c = cx.uno("SELECT * FROM estacion_comandos WHERE id = (SELECT MAX(id) FROM estacion_comandos WHERE nodo = ?)", (nodo,))
    pub["sobre"] = enlace_cmd.cifrar(ajustes.ingest_token, c["id"], accion, n)
    cx.ejecutar("UPDATE estacion_comandos SET parametros = ? WHERE id = ?", (json.dumps(pub), c["id"]))
    c["parametros"] = json.dumps(pub)
    aid = alerta_evento(cx, nodo, f"cmd:{c['id']}", "comando", "…", t)
    cx.ejecutar("UPDATE estacion_comandos SET alerta_id = ? WHERE id = ?", (aid, c["id"]))
    c["alerta_id"] = aid
    _cmd_alerta(cx, c, t)
    return _cmd_publico(c)


def comandos_para_entrega(cx, nodo, t):
    """Lista 'comandos' para la respuesta de ingesta/estado. Marca entregado_receptora.
    Se reentrega un comando entregado_receptora si pasan REENTREGA_S sin avance (respuesta perdida)."""
    expirar_comandos(cx, t)
    filas = cx.todos("SELECT * FROM estacion_comandos WHERE nodo = ? AND (estado = 'pendiente' OR "
                     "(estado = 'entregado_receptora' AND actualizado <= ?)) ORDER BY id", (nodo, t - REENTREGA_S))
    out = []
    for c in filas:
        par = json.loads(c["parametros"])
        if c["tipo"] in ("wifi", "enlace"):
            sobre = par.get("sobre") or {}
            if c["tipo"] == "enlace" and not (sobre.get("nonce") and sobre.get("datos") and sobre.get("mac")):
                _cmd_cambiar(cx, c, "fallido", "sobre ausente", t)
                continue
            out.append({"id": c["id"], "tipo": c["tipo"], "nonce": sobre.get("nonce"),
                        "datos": sobre.get("datos"), "mac": sobre.get("mac")})
        else:
            out.append({"id": c["id"], "tipo": c["tipo"], "duracion_min": par.get("duracion_min")})
        _cmd_cambiar(cx, c, "entregado_receptora", c["detalle"], t)
    cancel = cx.todos("SELECT id FROM estacion_comandos WHERE nodo = ? AND estado = 'cancelado' AND actualizado >= ? "
                      "AND detalle LIKE 'cancelado tras entrega%'", (nodo, t - EXPIRA_SIN_ACTIVO_S))
    return {"comandos": out, "cancelados": [c["id"] for c in cancel]}


def reportar_comando(cx, cid, cuerpo, t=None):
    t = t or ahora()
    if not isinstance(cuerpo, dict) or cuerpo.get("estado") not in REPORTABLES:
        return 400, {"ok": False, "error": "estado debe ser uno de: " + ", ".join(sorted(REPORTABLES))}
    detalle = cuerpo.get("detalle")
    if detalle is not None and not isinstance(detalle, str):
        return 400, {"ok": False, "error": "detalle debe ser texto"}
    detalle = (detalle or "")[:300] or None
    expirar_comandos(cx, t)
    c = cx.uno("SELECT * FROM estacion_comandos WHERE id = ?", (cid,))
    if not c:
        return 404, {"ok": False, "error": "comando no existe"}
    nuevo = cuerpo["estado"]
    if c["estado"] in TERMINALES:
        return 409, {"ok": False, "error": f"el comando ya está {c['estado']}", "estado": c["estado"]}
    if ORDEN[nuevo] < ORDEN[c["estado"]] or (nuevo == c["estado"] and nuevo != "activo"):
        return 409, {"ok": False, "error": f"transición inválida {c['estado']} -> {nuevo}", "estado": c["estado"]}
    if c["tipo"] == "wifi":
        if nuevo == "enviado_emisora":
            return 409, {"ok": False, "error": "el comando wifi no se envía a la emisora", "estado": c["estado"]}
        if c["estado"] == "pendiente" or (nuevo == "completado" and c["estado"] not in ("entregado_receptora", "activo")):
            if not (c["estado"] == "entregado_receptora" and nuevo in ("activo", "fallido", "completado")) \
                    and not (c["estado"] == "activo" and nuevo in ("completado", "fallido")):
                return 409, {"ok": False, "error": f"transición inválida {c['estado']} -> {nuevo}", "estado": c["estado"]}
    elif nuevo == "completado" and c["estado"] != "activo":
        return 409, {"ok": False, "error": "completado requiere estado activo previo", "estado": c["estado"]}
    c = _cmd_cambiar(cx, c, nuevo, detalle, t)
    return 200, {"ok": True, "id": cid, "estado": nuevo}


def cancelar_comando(cx, cid, t=None):
    t = t or ahora()
    expirar_comandos(cx, t)
    c = cx.uno("SELECT * FROM estacion_comandos WHERE id = ?", (cid,))
    if not c:
        return 404, {"ok": False, "error": "comando no existe"}
    if c["estado"] not in ("pendiente", "entregado_receptora"):
        return 409, {"ok": False, "error": f"no se puede cancelar: estado {c['estado']}"}
    det = "cancelado por el usuario" if c["estado"] == "pendiente" else "cancelado tras entrega a la receptora"
    c = _cmd_cambiar(cx, c, "cancelado", det, t)
    return 200, {"ok": True, "comando": _cmd_publico(c)}


def expirar_comandos(cx, t):
    for c in cx.todos("SELECT * FROM estacion_comandos WHERE tipo NOT IN ('wifi', 'enlace') AND estado IN "
                      "('pendiente','entregado_receptora','enviado_emisora') AND creado <= ?", (t - EXPIRA_SIN_ACTIVO_S,)):
        _cmd_cambiar(cx, c, "expirado", "sin confirmación 'activo' en 60 min", t)
    for c in cx.todos("SELECT * FROM estacion_comandos WHERE tipo = 'wifi' AND estado IN "
                      "('pendiente','entregado_receptora') AND creado <= ?", (t - EXPIRA_WIFI_S,)):
        _cmd_cambiar(cx, c, "expirado", "el cambio de WiFi no se confirmó en 30 min", t)
    for c in cx.todos("SELECT * FROM estacion_comandos WHERE tipo = 'enlace' AND estado IN "
                      "('pendiente','entregado_receptora','enviado_emisora') AND creado <= ?",
                      (t - EXPIRA_ENLACE_SIN_ACTIVO_S,)):
        _cmd_cambiar(cx, c, "expirado", "sin confirmación 'activo' en 30 min", t)
    for c in cx.todos("SELECT * FROM estacion_comandos WHERE estado = 'activo' AND tipo = 'enlace' "
                      "AND actualizado <= ?", (t - EXPIRA_ENLACE_ACTIVO_S,)):
        _cmd_cambiar(cx, c, "expirado", "sin aviso de fin en 60 min", t)
    for c in cx.todos("SELECT * FROM estacion_comandos WHERE estado = 'activo' AND tipo <> 'enlace'"):
        dur = json.loads(c["parametros"]).get("duracion_min", 15)
        if t - c["actualizado"] > (dur + 30) * 60:
            _cmd_cambiar(cx, c, "expirado", "sin aviso de fin tras la ventana OTA", t)


def listar_comandos(cx, nodo, limite=20, tipo=None):
    if tipo:
        filas = cx.todos("SELECT * FROM estacion_comandos WHERE nodo = ? AND tipo = ? ORDER BY id DESC LIMIT ?",
                         (nodo, tipo, limite))
    else:
        filas = cx.todos("SELECT * FROM estacion_comandos WHERE nodo = ? ORDER BY id DESC LIMIT ?", (nodo, limite))
    return [_cmd_publico(c) for c in filas]


def estado_wifi(cx, nodo):
    fila = cx.uno("SELECT valor FROM estacion_config WHERE clave = ?", (f"wifi:{nodo}",))
    receptora = json.loads(fila["valor"]) if fila else None
    return {"nodo": nodo, "token_configurado": bool(ajustes.ingest_token),
            "comandos": [c for c in listar_comandos(cx, nodo, 8) if c["tipo"] == "wifi"],
            "receptora": receptora}


def estado_enlace(cx, nodo):
    fila = cx.uno("SELECT canal_lora, prueba_enlace FROM estacion_enlace_nodo WHERE nodo = ?", (nodo,))
    fw = cx.uno("SELECT firmware FROM estacion_estado_receptora WHERE nodo = ? AND firmware IS NOT NULL "
                "ORDER BY id DESC LIMIT 1", (nodo,))
    return {"nodo": nodo, "firmware": fw["firmware"] if fw else None,
            "token_configurado": bool(ajustes.ingest_token),
            "canal_lora": json.loads(fila["canal_lora"]) if fila and fila["canal_lora"] else None,
            "prueba_enlace": json.loads(fila["prueba_enlace"]) if fila and fila["prueba_enlace"] else None,
            "comandos": [c for c in listar_comandos(cx, nodo, 8) if c["tipo"] == "enlace"]}


# ============================================================ consultas UI
def nodo_actual(cx):
    r = cx.uno("SELECT nodo FROM estacion_nodo_eval ORDER BY ultimo_ts DESC LIMIT 1") or \
        cx.uno("SELECT nodo FROM estacion_lecturas ORDER BY id DESC LIMIT 1")
    return r["nodo"] if r else "nodo1"


def ultimo(cx, nodo, t=None):
    t = t or ahora()
    cfg = cfgmod.leer(cx)
    r = cx.uno("SELECT * FROM estacion_lecturas WHERE nodo = ? ORDER BY ts DESC, id DESC LIMIT 1", (nodo,))
    n_alertas = cx.uno("SELECT COUNT(*) AS n FROM estacion_alertas WHERE nodo = ? AND estado = 'activa'", (nodo,))["n"]
    est = cx.uno("SELECT * FROM estacion_estado_receptora WHERE nodo = ? ORDER BY ts DESC, id DESC LIMIT 1", (nodo,))
    if est:
        est.pop("json", None)
    factor = cfgmod.factor_par(cfg)
    base = {"nodo": nodo, "nombre_nodo": cfg["nombre_nodo"], "ahora": t, "alertas_activas": n_alertas,
            "offline_min": cfg["offline_min"], "receptora": est, "umbrales": cfg["umbrales"],
            "factor_par": factor, "par_actual": None, "dli_hoy": dli_hoy(cx, nodo, t, factor),
            "caja_condensacion_pct": None, "caja_punto_rocio": None}
    if not r:
        return dict(base, hay_datos=False, en_linea=False)
    sensor = lambda e, **v: {"ok": e == 0, "error": None if e == 0 else texto_error(e), "codigo": e, **v}
    h1, h2 = _humedades_mostradas(cx, nodo, r)
    a1 = sensor(r["e_a1"], t=r["t1"], h=h1)
    a2 = sensor(r["e_a2"], t=r["t2"], h=h2)
    npk = None
    if r["ts_npk"] is not None:
        npk = {"ec": r["ec"], "ph": r["ph"], "n": r["n"], "p": r["p"], "k": r["k"], "ts": r["ts_npk"],
               "n_npk": r["n_npk"]}
    ult_c = cx.uno("SELECT ts, n_npk FROM estacion_lecturas WHERE nodo = ? AND tipo = 'C' ORDER BY ts DESC LIMIT 1", (nodo,))
    td = punto_rocio(r.get("t_int"), r.get("h_int"))
    pct = r.get("caja_condensacion_pct")
    if pct is None:
        pct = condensacion_pct(r.get("t_int"), r.get("h_int"))
    return dict(base, hay_datos=True, en_linea=(t - r["ts"]) <= cfg["offline_min"] * 60,
                ts=r["ts"], ts_servidor=r["ts_servidor"], sin_hora_emisora=r["ts_emisora"] == 0, seq=r["seq"],
                tipo=r["tipo"], rssi=r["rssi"], snr=r["snr"],
                aire={"a1": a1, "a2": a2, "t": _prom(r["t1"], r["t2"]), "h": _prom(h1, h2)},
                interno=None if r.get("e_int") is None else sensor(r["e_int"], t=r["t_int"], h=r["h_int"]),
                caja_condensacion_pct=pct,
                caja_punto_rocio=None if td is None else round(td, 1),
                pir=sensor(r["e_pir"], v=r["pir"]),
                par_actual=None if r["pir"] is None or r["e_pir"] != 0 else round(float(r["pir"]) * factor, 1),
                suelo=sensor(r["e_suelo"], t=r["t_suelo"], h=r["h_suelo"], ts=r["ts_suelo"]),
                npk=npk, npk_ultimo_fallo=bool(ult_c and ult_c["n_npk"] < 3),
                fase={"fase": r["fase"], "min": r["min_fase"], "tot": r["tot_fase"]})


VARS_HIST = {
    # var: (expresión SQL, columna de tiempo, filtro extra)
    "pir": ("pir", "ts", ""),
    "t_aire": ("CASE WHEN t1 IS NOT NULL AND t2 IS NOT NULL THEN (t1 + t2) / 2 ELSE COALESCE(t1, t2) END", "ts", ""),
    "h_aire": ("CASE WHEN h1 IS NOT NULL AND h2 IS NOT NULL THEN (h1 + h2) / 2 ELSE COALESCE(h1, h2) END", "ts", ""),
    "t1": ("t1", "ts", ""), "t2": ("t2", "ts", ""), "h1": ("h1", "ts", ""), "h2": ("h2", "ts", ""),
    "t_suelo": ("t_suelo", "ts_suelo", "AND suelo_nuevo = 1"),
    "h_suelo": ("h_suelo", "ts_suelo", "AND suelo_nuevo = 1"),
    "ph": ("ph", "ts_npk", "AND npk_nuevo = 1"), "ec": ("ec", "ts_npk", "AND npk_nuevo = 1"),
    "n": ("n", "ts_npk", "AND npk_nuevo = 1"), "p": ("p", "ts_npk", "AND npk_nuevo = 1"),
    "k": ("k", "ts_npk", "AND npk_nuevo = 1"),
    "t_caja": ("t_int", "ts", ""), "h_caja": ("h_int", "ts", ""),
    "caja_condensacion_pct": ("caja_condensacion_pct", "ts", ""),
    "rssi": ("rssi", "ts", ""), "snr": ("snr", "ts", ""),
    # Luz PAR: la misma serie del piranómetro, escalada por factor_par al armar la respuesta.
    "par": ("pir", "ts", ""),
}
RANGOS = {   # rango: (duración s, paso s, fuente)
    "8h": (8 * 3600, 120, "crudo"),
    "24h": (86400, 300, "crudo"), "7d": (7 * 86400, 1800, "crudo"), "30d": (30 * 86400, 7200, "hora"),
    "90d": (90 * 86400, 21600, "hora"), "365d": (365 * 86400, 86400, "hora"),
}
# Historial de la caja interna (XY-MD01). Cualquier usuario de la estación puede leerlas.
VARS_CAJA = {"t_caja", "h_caja", "caja_condensacion_pct"}
# Segundos máximos entre dos lecturas seguidas que aún cuentan como “se mantuvo”.
# Un hueco mayor (emisora callada, ciclo sin muestra) no suma tiempo.
_HUECO_RAPIDO_S = 10 * 60     # aire, radiación, caja: paquete ~2 min
_HUECO_SUELO_S = 25 * 60      # T/H de suelo: muestra nueva ~6–12 min
_HUECO_NPK_S = 75 * 60        # CE, pH y NPK: un ciclo ~30 min
HUECO_EXTREMO_S = {
    "t_aire": _HUECO_RAPIDO_S, "h_aire": _HUECO_RAPIDO_S, "pir": _HUECO_RAPIDO_S,
    "t1": _HUECO_RAPIDO_S, "t2": _HUECO_RAPIDO_S, "h1": _HUECO_RAPIDO_S, "h2": _HUECO_RAPIDO_S,
    "t_caja": _HUECO_RAPIDO_S, "h_caja": _HUECO_RAPIDO_S, "caja_condensacion_pct": _HUECO_RAPIDO_S,
    "rssi": _HUECO_RAPIDO_S, "snr": _HUECO_RAPIDO_S,
    "par": _HUECO_RAPIDO_S,
    "t_suelo": _HUECO_SUELO_S, "h_suelo": _HUECO_SUELO_S,
    "ec": _HUECO_NPK_S, "ph": _HUECO_NPK_S, "n": _HUECO_NPK_S, "p": _HUECO_NPK_S, "k": _HUECO_NPK_S,
}
_MUESTRA_RAPIDA_S = 5 * 60      # aire, radiación, caja
_MUESTRA_SUELO_S = 6 * 60
_MUESTRA_NPK_S = 30 * 60
MUESTRA_EXTREMO_S = {
    "t_aire": _MUESTRA_RAPIDA_S, "h_aire": _MUESTRA_RAPIDA_S, "pir": _MUESTRA_RAPIDA_S,
    "t1": _MUESTRA_RAPIDA_S, "t2": _MUESTRA_RAPIDA_S, "h1": _MUESTRA_RAPIDA_S, "h2": _MUESTRA_RAPIDA_S,
    "t_caja": _MUESTRA_RAPIDA_S, "h_caja": _MUESTRA_RAPIDA_S, "caja_condensacion_pct": _MUESTRA_RAPIDA_S,
    "rssi": _MUESTRA_RAPIDA_S, "snr": _MUESTRA_RAPIDA_S,
    "par": _MUESTRA_RAPIDA_S,
    "t_suelo": _MUESTRA_SUELO_S, "h_suelo": _MUESTRA_SUELO_S,
    "ec": _MUESTRA_NPK_S, "ph": _MUESTRA_NPK_S, "n": _MUESTRA_NPK_S, "p": _MUESTRA_NPK_S, "k": _MUESTRA_NPK_S,
}
DECIMALES_VISTA = {
    "t_aire": 1, "h_aire": 0, "pir": 0, "t1": 1, "t2": 1, "h1": 0, "h2": 0,
    "t_caja": 1, "h_caja": 0, "caja_condensacion_pct": 1, "t_suelo": 1, "h_suelo": 0, "par": 0,
    "ec": 2, "ph": 1, "n": 0, "p": 0, "k": 0, "rssi": 0, "snr": 1,
}
BANDAS_DIA = {"t_aire": 0.3, "h_aire": 1.0, "pir": 20.0, "t_suelo": 0.3, "h_suelo": 1.0,
              "ec": 0.05, "ph": 0.1, "n": 5.0, "p": 5.0, "k": 5.0}


_LOOKBACK_ROCIO_S = 20 * 3600


def _filas_humedad(cx, nodo, desde, hasta):
    return cx.todos(
        "SELECT ts, h1, t1, e_a1, h2, t2, e_a2 FROM estacion_lecturas "
        "WHERE nodo = ? AND ts >= ? AND ts <= ? ORDER BY ts, id",
        (nodo, desde, hasta))


def _muestras_canal(filas, canal):
    if canal == "h1":
        return [(f["ts"], f["h1"], f["t1"], f["e_a1"]) for f in filas]
    return [(f["ts"], f["h2"], f["t2"], f["e_a2"]) for f in filas]


def _serie_humedad(cx, nodo, var, desde, hasta):
    """Humedad que se muestra: el 0 que sigue a un 100 % se queda en 100. El CSV no se toca."""
    filas = _filas_humedad(cx, nodo, desde - _LOOKBACK_ROCIO_S, hasta)
    prev = [f for f in filas if int(f["ts"]) < desde]
    vent = [f for f in filas if int(f["ts"]) >= desde]
    if var == "h_aire":
        a = aplicar_canal(_muestras_canal(prev, "h1"), _muestras_canal(vent, "h1"))
        b = aplicar_canal(_muestras_canal(prev, "h2"), _muestras_canal(vent, "h2"))
        return promedio_aire(a, b)
    return aplicar_canal(_muestras_canal(prev, var), _muestras_canal(vent, var))


def _valor_en(serie, ts):
    for t, v in reversed(serie):
        if t == int(ts):
            return v
    return None


def _humedades_mostradas(cx, nodo, r):
    """Humedad de la fila ya sostenida. Un error de sensor sigue en nulo."""
    h1 = r["h1"] if r.get("e_a1") != 0 else _valor_en(_serie_humedad(cx, nodo, "h1", r["ts"], r["ts"]), r["ts"])
    h2 = r["h2"] if r.get("e_a2") != 0 else _valor_en(_serie_humedad(cx, nodo, "h2", r["ts"], r["ts"]), r["ts"])
    return h1, h2


def _con_humedad_sostenida(cx, nodo, r):
    h1, h2 = _humedades_mostradas(cx, nodo, r)
    rr = dict(r)
    rr["h1"], rr["h2"] = h1, h2
    return rr


def _buckets(serie, paso):
    grupos = {}
    for ts, v in serie:
        b = (int(ts) // paso) * paso
        grupos.setdefault(b, []).append(float(v))
    pts = []
    for b in sorted(grupos):
        vals = grupos[b]
        pts.append({"t": b, "prom": round(sum(vals) / len(vals), 3), "min": min(vals), "max": max(vals), "n": len(vals)})
    return pts


def _puntos_humedad(cx, nodo, var, desde, hasta, paso, fuente):
    pts = _buckets(_serie_humedad(cx, nodo, var, desde, hasta), paso)
    if fuente != "hora":
        return pts
    tienen = {p["t"] for p in pts}
    filas = cx.todos(
        "SELECT (hora / ?) * ? AS b, SUM(prom * n) / SUM(n) AS prom, MIN(vmin) AS mn, MAX(vmax) AS mx, SUM(n) AS n "
        "FROM estacion_agregados_hora WHERE nodo = ? AND var = ? AND hora >= ? AND hora <= ? "
        "GROUP BY b ORDER BY b", (paso, paso, nodo, var, desde - desde % 3600, hasta))
    for f in filas:
        b = int(f["b"])
        if b in tienen or f["prom"] is None:
            continue
        pts.append({"t": b, "prom": round(float(f["prom"]), 3), "min": float(f["mn"]), "max": float(f["mx"]), "n": int(f["n"])})
    pts.sort(key=lambda p: p["t"])
    return pts


def _puntos(cx, nodo, var, desde, hasta, paso, fuente):
    if var in ("h1", "h2", "h_aire"):
        return _puntos_humedad(cx, nodo, var, desde, hasta, paso, fuente)
    origen = "pir" if var == "par" else var
    if fuente == "crudo":
        expr, tcol, filtro = VARS_HIST[origen]
        filas = cx.todos(
            f"SELECT ({tcol} / ?) * ? AS b, AVG({expr}) AS prom, MIN({expr}) AS mn, MAX({expr}) AS mx, COUNT(*) AS n "
            f"FROM estacion_lecturas WHERE nodo = ? AND {tcol} >= ? AND {tcol} <= ? AND ({expr}) IS NOT NULL {filtro} "
            f"GROUP BY b ORDER BY b", (paso, paso, nodo, desde, hasta))
    else:   # agregados horarios (se conservan indefinidamente). PAR no tiene fila propia: sale de pir.
        filas = cx.todos(
            "SELECT (hora / ?) * ? AS b, SUM(prom * n) / SUM(n) AS prom, MIN(vmin) AS mn, MAX(vmax) AS mx, SUM(n) AS n "
            "FROM estacion_agregados_hora WHERE nodo = ? AND var = ? AND hora >= ? AND hora <= ? "
            "GROUP BY b ORDER BY b", (paso, paso, nodo, origen, desde - desde % 3600, hasta))
    pts = [{"t": int(f["b"]), "prom": round(float(f["prom"]), 3), "min": float(f["mn"]), "max": float(f["mx"]),
            "n": int(f["n"])} for f in filas]
    if var == "par" and pts:
        fct = cfgmod.factor_par(cfgmod.leer(cx))
        for p in pts:
            p["prom"] = round(p["prom"] * fct, 3)
            p["min"] = round(float(p["min"]) * fct, 3)
            p["max"] = round(float(p["max"]) * fct, 3)
    return pts


def redondear_vista(valor: float, decimales: int) -> float:
    """Misma cifra que muestra la tarjeta (toFixed)."""
    return float(format(float(valor), f".{decimales}f"))


def segundos_en_extremo(puntos, decimales: int, hueco_max_s: int, muestra_s: int) -> dict | None:
    """Min y máx del periodo a la precisión de la tarjeta, y cuántos segundos se sostuvieron.

    El tramo hasta la lectura siguiente cuenta si cabe en el ciclo (hueco_max_s).
    Si no hay siguiente, o el silencio es más largo que el ciclo, esa lectura cuenta
    como un intervalo de muestreo (muestra_s): nunca queda en 0 si hubo una lectura.
    """
    limpios = [(int(t), float(v)) for t, v in puntos if t is not None and v is not None]
    if not limpios:
        return None
    limpios.sort(key=lambda p: p[0])
    vistos = [(t, redondear_vista(v, decimales)) for t, v in limpios]
    valores = [v for _, v in vistos]
    vmax, vmin = max(valores), min(valores)
    s_max = s_min = 0
    ultimo = len(vistos) - 1
    for i, (_ts, valor) in enumerate(vistos):
        if i < ultimo:
            dt = vistos[i + 1][0] - vistos[i][0]
            credito = dt if 0 < dt <= hueco_max_s else muestra_s
        else:
            credito = muestra_s
        if valor == vmax:
            s_max += credito
        if valor == vmin:
            s_min += credito
    return {"min": vmin, "max": vmax, "min_s": s_min, "max_s": s_max,
            "min_min": int(round(s_min / 60)), "max_min": int(round(s_max / 60))}


def _lecturas_crudas(cx, nodo, var, desde, hasta):
    if var in ("h1", "h2", "h_aire"):
        return _serie_humedad(cx, nodo, var, desde, hasta)
    origen = "pir" if var == "par" else var
    expr, tcol, filtro = VARS_HIST[origen]
    filas = cx.todos(
        f"SELECT {tcol} AS t, ({expr}) AS v FROM estacion_lecturas WHERE nodo = ? AND {tcol} >= ? AND {tcol} <= ? "
        f"AND ({expr}) IS NOT NULL {filtro} ORDER BY {tcol}", (nodo, desde, hasta))
    out = [(f["t"], f["v"]) for f in filas if f["t"] is not None and f["v"] is not None]
    if var == "par" and out:
        fct = cfgmod.factor_par(cfgmod.leer(cx))
        out = [(t, v * fct) for t, v in out]
    return out


def _extremo_periodo(cx, nodo, var, desde, hasta):
    return segundos_en_extremo(
        _lecturas_crudas(cx, nodo, var, desde, hasta),
        DECIMALES_VISTA.get(var, 1), HUECO_EXTREMO_S.get(var, _HUECO_RAPIDO_S),
        MUESTRA_EXTREMO_S.get(var, _MUESTRA_RAPIDA_S))


def historial(cx, nodo, var, rango, t=None):
    t = t or ahora()
    if var not in VARS_HIST or rango not in RANGOS:
        raise ValueError("variable o rango inválido")
    dur, paso, fuente = RANGOS[rango]
    desde = t - dur
    return _anotar_luz(cx, nodo, var, desde, t, t, {
        "var": var, "rango": rango, "paso_s": paso, "fuente": fuente, "desde": desde, "hasta": t,
        "puntos": _puntos(cx, nodo, var, desde, t, paso, fuente),
        "extremo": _extremo_periodo(cx, nodo, var, desde, t)})


def historial_ventana(cx, nodo, var, desde, hasta, t=None):
    """Zoom: la ventana visible, con el paso más fino que cabe."""
    if var not in VARS_HIST or hasta <= desde or hasta - desde > 400 * 86400:
        raise ValueError("ventana inválida")
    span = hasta - desde
    if span <= 2 * 86400:
        paso, fuente = 120, "crudo"
    elif span <= 30 * 86400:
        paso, fuente = 300, "crudo"
    else:
        paso, fuente = 3600, "hora"
    return _anotar_luz(cx, nodo, var, desde, hasta, t or ahora(), {
        "var": var, "rango": "ventana", "paso_s": paso, "fuente": fuente, "desde": desde, "hasta": hasta,
        "puntos": _puntos(cx, nodo, var, desde, hasta, paso, fuente),
        "extremo": _extremo_periodo(cx, nodo, var, desde, hasta)})


def _inicio_dia_hmo(t):
    local = t - 7 * 3600
    return local - (local % 86400) + 7 * 3600


# Un salto mayor no se integra como si la luz se hubiera mantenido.
HUECO_DLI_S = 20 * 60


def integrar_dli(puntos, factor, hueco_max_s=HUECO_DLI_S):
    """DLI (mol/m²) por suma izquierda: W/m² × factor × dt_s / 1_000_000.

    Cada tramo usa la radiación del extremo izquierdo. Si dt <= 0 o dt > hueco_max_s
    (por defecto 20 min) el tramo no suma: un hueco largo no cuenta como luz constante.
    Un salto de exactamente hueco_max_s sí entra.
    """
    total = 0.0
    fac = float(factor)
    for i in range(len(puntos) - 1):
        t0, w0 = puntos[i]
        dt = puntos[i + 1][0] - t0
        if dt <= 0 or dt > hueco_max_s or w0 is None or w0 < 0:
            continue
        total += float(w0) * fac * dt / 1_000_000
    return total


def _pir_valido(cx, nodo, desde, hasta):
    filas = cx.todos(
        "SELECT ts AS t, pir AS v FROM estacion_lecturas WHERE nodo = ? AND ts >= ? AND ts <= ? "
        "AND pir IS NOT NULL AND e_pir = 0 ORDER BY ts", (nodo, desde, hasta))
    return [(int(f["t"]), float(f["v"])) for f in filas if f["t"] is not None and f["v"] is not None]


def dli_hoy(cx, nodo, t, factor):
    """Integral de hoy (America/Hermosillo) desde 00:00 local hasta la última lectura <= t."""
    pts = _pir_valido(cx, nodo, _inicio_dia_hmo(t), t)
    if len(pts) < 2:
        return None
    return round(integrar_dli(pts, factor), 4)


def dli_promedio_periodo(cx, nodo, desde, hasta, factor):
    """Promedio de los DLI diarios del periodo. Días sin dos lecturas válidas no entran.

    Con crudo se usa el mismo tope de 20 min. Si el crudo ya se purgó, cada hora
    guardada de pir aporta su promedio × 3600 s; las horas sin fila no se rellenan.
    """
    pts = _pir_valido(cx, nodo, desde, hasta)
    if len(pts) >= 2:
        por_dia = {}
        for ts, w in pts:
            por_dia.setdefault(_inicio_dia_hmo(ts), []).append((ts, w))
        dlis = [integrar_dli(v, factor) for v in por_dia.values() if len(v) >= 2]
        if dlis:
            return round(sum(dlis) / len(dlis), 4)
    filas = cx.todos(
        "SELECT hora, prom FROM estacion_agregados_hora WHERE nodo = ? AND var = 'pir' AND hora >= ? AND hora <= ? "
        "ORDER BY hora", (nodo, desde, hasta))
    if not filas:
        return None
    por_dia = {}
    for f in filas:
        if f["hora"] is None or f["prom"] is None:
            continue
        dia = _inicio_dia_hmo(int(f["hora"]))
        por_dia[dia] = por_dia.get(dia, 0.0) + float(f["prom"]) * float(factor) * 3600 / 1_000_000
    if not por_dia:
        return None
    return round(sum(por_dia.values()) / len(por_dia), 4)


def _anotar_luz(cx, nodo, var, desde, hasta, t, salida):
    if var != "par":
        return salida
    factor = cfgmod.factor_par(cfgmod.leer(cx))
    salida["factor_par"] = factor
    salida["dli_hoy"] = dli_hoy(cx, nodo, t, factor)
    salida["dli_promedio"] = dli_promedio_periodo(cx, nodo, desde, hasta, factor)
    return salida


def resumen_dia(cx, nodo, t=None):
    """Máximo y mínimo de hoy (Hermosillo) y segundos cerca de cada extremo."""
    t = t or ahora()
    desde = _inicio_dia_hmo(t)
    vars_out = {}
    for var, banda in BANDAS_DIA.items():
        if var == "h_aire":
            vals = _serie_humedad(cx, nodo, "h_aire", desde, t)
        else:
            expr, tcol, filtro = VARS_HIST[var]
            filas = cx.todos(
                f"SELECT {tcol} AS t, ({expr}) AS v FROM estacion_lecturas WHERE nodo = ? AND {tcol} >= ? AND {tcol} <= ? "
                f"AND ({expr}) IS NOT NULL {filtro} ORDER BY {tcol}", (nodo, desde, t))
            vals = [(int(f["t"]), float(f["v"])) for f in filas if f["t"] is not None and f["v"] is not None]
        if not vals:
            vars_out[var] = None
            continue
        ts_max, vmax = max(vals, key=lambda x: (x[1], x[0]))
        ts_min, vmin = min(vals, key=lambda x: (x[1], -x[0]))

        def cerca(objetivo, _vals=vals, _banda=banda):
            s = 0
            for i, (ts, v) in enumerate(_vals):
                if abs(v - objetivo) > _banda:
                    continue
                paso = (_vals[i + 1][0] - ts) if i + 1 < len(_vals) else 120
                s += max(60, min(paso, 600))
            return s

        vars_out[var] = {"max": round(vmax, 3), "min": round(vmin, 3), "ts_max": ts_max, "ts_min": ts_min,
                         "s_max": cerca(vmax), "s_min": cerca(vmin), "banda": banda, "paso_s": 120, "n": len(vals)}
    return {"nodo": nodo, "zona": "America/Hermosillo", "desde": desde, "hasta": t, "vars": vars_out}


ORDEN_REPORTE = ["t_aire", "h_aire", "pir", "t_suelo", "h_suelo", "ec", "ph", "n", "p", "k"]
EXTRAS_REPORTE = {"t_aire": ["t1", "t2"], "h_aire": ["h1", "h2"]}
NOMBRE_CAJA = {"t_caja": ("Temp. caja", "°C"), "h_caja": ("Hum. caja", "%"),
               "caja_condensacion_pct": ("Condensación caja", "%"), "par": ("Luz PAR", "µmol/m²/s")}


def _resumen_puntos(pts, umbral):
    if not pts:
        return None
    n = sum(p["n"] for p in pts)
    prom = sum(p["prom"] * p["n"] for p in pts) / n
    dentro = 0
    lo, hi = (umbral or {}).get("min"), (umbral or {}).get("max")
    for p in pts:
        v = p["prom"]
        mal = (lo is not None and v < lo) or (hi is not None and v > hi)
        if not mal:
            dentro += p["n"]
    return {"min": min(p["min"] for p in pts), "max": max(p["max"] for p in pts),
            "prom": round(prom, 3), "n": n,
            "en_rango_pct": round(1000 * dentro / n) / 10 if (lo is not None or hi is not None) else None}


def reporte(cx, nodo, rango, incluir_caja=False, t=None):
    t = t or ahora()
    if rango not in ("24h", "7d", "30d", "365d"):
        raise ValueError("rango inválido")
    cfg = cfgmod.leer(cx)
    orden = list(ORDEN_REPORTE)
    i = orden.index("pir") + 1
    orden[i:i] = ["par"]
    if incluir_caja:
        orden[i:i] = ["t_caja", "h_caja", "caja_condensacion_pct"]
    variables = {}
    cab = None
    for var in orden:
        h = historial(cx, nodo, var, rango, t)
        cab = cab or h
        if var in NOMBRE_CAJA:
            nombre, unidad = NOMBRE_CAJA[var]
            umbral = None
        else:
            nombre, unidad = cfgmod.VARIABLES[var][0], cfgmod.VARIABLES[var][1]
            umbral = cfg["umbrales"].get(var)
        extras = {}
        for ex in EXTRAS_REPORTE.get(var, []):
            extras[ex] = historial(cx, nodo, ex, rango, t)["puntos"]
        variables[var] = {"nombre": nombre, "unidad": unidad, "fuente": h["fuente"],
                          "resumen": _resumen_puntos(h["puntos"], umbral), "puntos": h["puntos"],
                          "umbral": umbral, "extras": extras}
    return {"nodo": nodo, "nombre_nodo": cfg["nombre_nodo"], "rango": rango, "generado": t,
            "desde": cab["desde"], "hasta": cab["hasta"], "paso_s": cab["paso_s"], "fuente": cab["fuente"],
            "orden": orden, "variables": variables, "rango_banda": True}


# ============================================================ trabajo en segundo plano
def _marca(cx, nombre, defecto=0):
    r = cx.uno("SELECT valor FROM estacion_trabajos WHERE nombre = ?", (nombre,))
    return int(r["valor"]) if r else defecto


def _fijar_marca(cx, nombre, valor):
    if cx.ejecutar("UPDATE estacion_trabajos SET valor = ? WHERE nombre = ?", (valor, nombre)) == 0:
        cx.ejecutar("INSERT INTO estacion_trabajos (nombre, valor) VALUES (?, ?)", (nombre, valor))


def procesar_nuevas(cx, t=None, max_filas=5000):
    """Procesa lecturas con id > marca: marca lecturas nuevas de suelo/NPK, evalúa alertas en orden
    cronológico y recalcula los agregados horarios afectados. Devuelve cuántas filas procesó."""
    t = t or ahora()
    marca = _marca(cx, "procesado_id")
    filas = cx.todos("SELECT * FROM estacion_lecturas WHERE id > ? ORDER BY id LIMIT ?", (marca, max_filas))
    if not filas:
        return 0
    cfg = cfgmod.leer(cx)
    horas = {}
    for f in sorted(filas, key=lambda x: (x["nodo"], x["ts"], x["id"])):
        nodo = f["nodo"]
        if f["e_suelo"] == 0 and f["ts_suelo"] is not None:
            f["suelo_nuevo"] = 0 if cx.uno(
                "SELECT 1 AS x FROM estacion_lecturas WHERE nodo = ? AND suelo_nuevo = 1 AND ts_suelo BETWEEN ? AND ?",
                (nodo, f["ts_suelo"] - VENTANA_SUELO_S, f["ts_suelo"] + VENTANA_SUELO_S)) else 1
        if f["ts_npk"] is not None:
            f["npk_nuevo"] = 0 if cx.uno(
                "SELECT 1 AS x FROM estacion_lecturas WHERE nodo = ? AND npk_nuevo = 1 AND ts_npk BETWEEN ? AND ?",
                (nodo, f["ts_npk"] - VENTANA_NPK_S, f["ts_npk"] + VENTANA_NPK_S)) else 1
        if f["suelo_nuevo"] or f["npk_nuevo"]:
            cx.ejecutar("UPDATE estacion_lecturas SET suelo_nuevo = ?, npk_nuevo = ? WHERE id = ?",
                        (f["suelo_nuevo"], f["npk_nuevo"], f["id"]))
        f["npk_fallo"] = 1 if (f["tipo"] == "C" and f["n_npk"] < 3) else 0
        ev = cx.uno("SELECT nodo, ultimo_ts, ultimo_seq FROM estacion_nodo_eval WHERE nodo = ?", (nodo,))
        if not ev or f["ts"] > ev["ultimo_ts"]:
            evaluar_registro(cx, cfg, nodo, f, ev, t)
            if ev:
                cx.ejecutar("UPDATE estacion_nodo_eval SET ultimo_ts = ?, ultimo_seq = ? WHERE nodo = ?",
                            (f["ts"], f["seq"], nodo))
            else:
                cx.ejecutar("INSERT INTO estacion_nodo_eval (nodo, ultimo_ts, ultimo_seq) VALUES (?, ?, ?)",
                            (nodo, f["ts"], f["seq"]))
        hs = horas.setdefault(nodo, set())
        for x in (f["ts"], f["ts_suelo"], f["ts_npk"]):
            if x:
                hs.add(x - x % 3600)
    for nodo, hs in horas.items():
        reagregar(cx, nodo, min(hs), max(hs) + 3600)
    _fijar_marca(cx, "procesado_id", max(f["id"] for f in filas))
    return len(filas)


VARS_AGREGADAS = ["pir", "t_aire", "h_aire", "t1", "t2", "h1", "h2", "t_suelo", "h_suelo", "ph", "ec", "n", "p", "k",
                  "t_caja", "h_caja", "caja_condensacion_pct", "rssi", "snr"]


def reagregar(cx, nodo, desde, hasta):
    """Recalcula estacion_agregados_hora de [desde, hasta) desde el crudo (idempotente)."""
    lim = t_limite_crudo()
    desde = max(desde, lim - lim % 3600 + 3600)   # no pisar horas cuyo crudo ya se purgó (parcial)
    if desde >= hasta:
        return
    cx.ejecutar("DELETE FROM estacion_agregados_hora WHERE nodo = ? AND hora >= ? AND hora < ?", (nodo, desde, hasta))
    for var in VARS_AGREGADAS:
        expr, tcol, filtro = VARS_HIST[var]
        cx.ejecutar(
            f"INSERT INTO estacion_agregados_hora (nodo, hora, var, prom, vmin, vmax, n) "
            f"SELECT nodo, ({tcol} / 3600) * 3600 AS h, '{var}', AVG({expr}), MIN({expr}), MAX({expr}), COUNT(*) "
            f"FROM estacion_lecturas WHERE nodo = ? AND {tcol} >= ? AND {tcol} < ? AND ({expr}) IS NOT NULL {filtro} "
            f"GROUP BY nodo, ({tcol} / 3600) * 3600", (nodo, desde, hasta))


def t_limite_crudo(t=None):
    return (t or ahora()) - ajustes.retencion_dias * 86400


def purgar(cx, t=None, lote=5000):
    """Retención: crudo y latidos > retención se borran por lotes (sin bloquear tablas);
    los agregados horarios se conservan."""
    lim = t_limite_crudo(t)
    marca = _marca(cx, "procesado_id")
    n = cx.ejecutar("DELETE FROM estacion_lecturas WHERE id IN (SELECT id FROM estacion_lecturas WHERE ts < ? AND id <= ? "
                    "ORDER BY id LIMIT ?)", (lim, marca, lote))
    m = cx.ejecutar("DELETE FROM estacion_estado_receptora WHERE id IN (SELECT id FROM estacion_estado_receptora "
                    "WHERE ts < ? ORDER BY id LIMIT ?)", (lim, lote))
    return n, m


TABLAS = ["estacion_lecturas", "estacion_agregados_hora", "estacion_estado_receptora", "estacion_alertas",
          "estacion_comandos", "estacion_config", "estacion_nodo_eval", "estacion_trabajos", "estacion_usuarios"]


def tamano_mb(cx):
    """MB ocupados por las tablas estacion_* (Postgres: pg_total_relation_size; SQLite: tamaño del archivo)."""
    if cx.dialecto() == "postgresql":
        r = cx.uno("SELECT COALESCE(SUM(pg_total_relation_size(c.oid)), 0) AS b FROM pg_class c "
                   "JOIN pg_namespace n ON n.oid = c.relnamespace "
                   "WHERE c.relkind = 'r' AND c.relname LIKE 'estacion\\_%' AND n.nspname = current_schema()")
        return float(r["b"]) / 1048576
    pc = cx.uno("PRAGMA page_count")
    ps = cx.uno("PRAGMA page_size")
    fl = cx.uno("PRAGMA freelist_count")
    return (list(pc.values())[0] - list(fl.values())[0]) * list(ps.values())[0] / 1048576


def controlar_disco(cx, t=None):
    """Tope duro ESTACION_MAX_MB: si se supera, borra el 10 % más antiguo del crudo (y si ya casi no hay crudo,
    agregados viejos) y abre una alerta 'disco'. Postgres reutiliza el espacio liberado (autovacuum), así que el
    tamaño queda acotado aunque el archivo no se encoja."""
    t = t or ahora()
    mb = tamano_mb(cx)
    nodo = nodo_actual(cx)
    if mb <= ajustes.max_mb:
        if mb < ajustes.max_mb * 0.9:
            alerta_resolver(cx, nodo, "disco", t)
        return mb, 0
    total = cx.uno("SELECT COUNT(*) AS n FROM estacion_lecturas")["n"]
    borrar = max(1000, total // 10)
    n = cx.ejecutar("DELETE FROM estacion_lecturas WHERE id IN (SELECT id FROM estacion_lecturas ORDER BY ts LIMIT ?)",
                    (borrar,)) if total > 720 else 0
    if total <= 720:   # menos de ~1 día de crudo: recortar agregados más viejos
        n = cx.ejecutar("DELETE FROM estacion_agregados_hora WHERE hora IN (SELECT DISTINCT hora FROM "
                        "estacion_agregados_hora ORDER BY hora LIMIT 24 * 30)")
    cx.ejecutar("DELETE FROM estacion_estado_receptora WHERE id IN (SELECT id FROM estacion_estado_receptora "
                "ORDER BY id LIMIT ?)", (borrar,))
    alerta_abrir(cx, nodo, "disco", "disco", f"Tope de disco de la estación superado: {mb:.1f} MB > "
                 f"{ajustes.max_mb:g} MB; se purgaron {n} registros antiguos", mb, t)
    return mb, n


def ciclo_mantenimiento(cx, t=None, max_filas=20000):
    """Un ciclo del trabajo ligero (una transacción): procesar nuevas + sin datos + expirar comandos +
    purga y control de disco (1 vez cada 10 min). En Postgres: advisory lock (no corre en paralelo en
    varios procesos) y statement_timeout del trabajo acotado."""
    t = t or ahora()
    if cx.dialecto() == "postgresql":
        cx.ejecutar(f"SET LOCAL statement_timeout = {int(ajustes.timeout_trabajo_ms)}")
        if not cx.uno("SELECT pg_try_advisory_xact_lock(72291) AS ok")["ok"]:
            return 0
    n = procesar_nuevas(cx, t, max_filas)
    revisar_sin_datos(cx, t)
    if t - _marca(cx, "ultima_purga") >= 600:
        purgar(cx, t)
        controlar_disco(cx, t)
        _fijar_marca(cx, "ultima_purga", t)
    cx.commit()
    return n

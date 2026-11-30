"""El Impostor: juego de palabra secreta para 5 a 12 jugadores.
Todos reciben la palabra menos el/los impostor(es), que solo saben la categoría y tienen que disimular.
El servidor es el que manda: sortea roles y palabra, lleva los turnos y los tiempos, cuenta los votos y reparte las estrellas.
A cada celular le manda SOLO lo que le corresponde ver (nadie puede espiar el rol de otro).

Local:      python server.py            (abre http://localhost:5000)
En Render:  gunicorn -w 1 --threads 100 server:app
Palabras y nombres: editá palabras.json y nombres.json (si tienen un error, se usa una lista de respaldo).
"""
import difflib
import json
import os
import random
import re
import threading
import time
import unicodedata
from collections import Counter

from flask import Flask, render_template, request
from flask_socketio import SocketIO, emit

app = Flask(__name__)
socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading")
cerrojo = threading.RLock()  # varios hilos atienden a los jugadores: el estado se toca de a uno
AQUI = os.path.dirname(os.path.abspath(__file__))

# ---------- Ajustes (tocá acá para cambiar el juego) ----------
MIN_JUGADORES = 5            # con menos no empieza
MAX_JUGADORES = 12
RONDAS_PISTAS = 2            # cada jugador da este número de pistas
TIEMPO_REVELAR = 10          # segundos para mirar tu rol antes de la primera pista
TIEMPO_PISTA = 30            # segundos por turno de pista
TIEMPO_VOTO = 60             # segundos para votar
TIEMPO_ULTIMA = 30           # segundos que tiene el impostor atrapado para adivinar la palabra
MAX_LARGO_PISTA = 40
MAX_LARGO_NOMBRE = 16
GRACIA_DESCONEXION = 45      # en la sala, quien se desconecta sale de la lista pasado este tiempo
PUNTOS_VOTO_ACERTADO = 1     # estrellas por cada impostor señalado correctamente
PUNTOS_IMPOSTOR = 2          # estrellas para cada impostor si se salvan o adivinan la palabra


def n_impostores(n):
    """1 impostor hasta 7 jugadores, 2 de 8 a 11, 3 desde 12."""
    return 1 if n <= 7 else 2 if n <= 11 else 3


# ---------- Listas editables (palabras.json y nombres.json) ----------
NOMBRES_RESPALDO = ["Superman", "Cable Pelado", "Gatito Ninja", "Chancho Volador", "Milanesa con Papas", "Mate Amargo",
                    "Don Pirulo", "Capitán Zapallo", "Tortuga Veloz", "Pulpo Paul", "Dulce de Leche", "Chimichurri",
                    "Doña Empanada", "Zorro Gris", "Carpincho Zen", "Tero Alerta", "Mulita Astuta", "Pirata Jubilado"]
PALABRAS_RESPALDO = [{"categoria": "Animal", "palabra": "Carpincho"}, {"categoria": "Comida", "palabra": "Asado"},
                     {"categoria": "Lugar", "palabra": "Torre Eiffel"}, {"categoria": "Objeto", "palabra": "Mate"},
                     {"categoria": "Deportista", "palabra": "Lionel Messi"}, {"categoria": "Carrera", "palabra": "Tour de Francia"}]


def validar_palabra(x):
    if isinstance(x, str) and x.strip():
        return {"palabra": x.strip(), "categoria": ""}
    if isinstance(x, dict) and isinstance(x.get("palabra"), str) and x["palabra"].strip():
        return {"palabra": x["palabra"].strip(), "categoria": str(x.get("categoria") or "").strip()}
    return None


def validar_nombre(x):
    if isinstance(x, str) and x.strip():
        return re.sub(r"\s+", " ", x).strip()[:MAX_LARGO_NOMBRE]
    return None


def cargar_json(archivo, respaldo, validar):
    """Lee la lista; si el archivo no existe o tiene un error (por ejemplo una coma de más), usa la lista de respaldo."""
    try:
        with open(os.path.join(AQUI, archivo), encoding="utf-8") as f:
            datos = json.load(f)
        if isinstance(datos, dict):  # también acepta {"palabras": [ ... ]}
            datos = next((v for v in datos.values() if isinstance(v, list)), [])
        validos = [d for d in (validar(x) for x in datos) if d]
        if validos:
            return validos
        print(f"  Aviso: {archivo} no tiene datos válidos; se usa la lista de respaldo.")
    except FileNotFoundError:
        print(f"  Aviso: no se encontró {archivo}; se usa la lista de respaldo.")
    except (ValueError, OSError) as err:
        print(f"  Aviso: no se pudo leer {archivo} ({err}); se usa la lista de respaldo.")
    return respaldo


PALABRAS = cargar_json("palabras.json", PALABRAS_RESPALDO, validar_palabra)
NOMBRES = list(dict.fromkeys(cargar_json("nombres.json", NOMBRES_RESPALDO, validar_nombre)))
usadas = set()  # palabras ya jugadas en esta sesión (no se repiten hasta agotar la lista)

# ---------- Estado ----------
jugadores = {}    # token -> jugador (el token es la identidad secreta que guarda el navegador)
conexiones = {}   # sid -> token (el que no es jugador está mirando)
juego = {"fase": "sala", "limite": None, "chat": [], "res": None}
contador_id = [0]


def norm(t):
    """Minúsculas, sin tildes ni signos: para comparar pistas y respuestas."""
    t = unicodedata.normalize("NFD", str(t).lower())
    return re.sub(r"[^a-z0-9 ]", "", "".join(c for c in t if unicodedata.category(c) != "Mn")).strip()


def fuga(pista, palabra):
    """¿La pista contiene la palabra secreta (o una parte importante)? Solo se controla a los civiles."""
    nc, nw = norm(pista), norm(palabra)
    if not nw:
        return False
    if nw in nc:
        return True
    return any(t in nc.split() for t in nw.split() if len(t) >= 5)


def acierta(texto, palabra):
    g, w = norm(texto), norm(palabra)
    if not g:
        return False
    return g == w or difflib.SequenceMatcher(None, g, w).ratio() >= 0.85 or (len(w.split()) > 1 and any(g == t for t in w.split() if len(t) >= 5))


def limpiar(t, largo):
    return re.sub(r"\s+", " ", str(t or "")).strip()[:largo]


def por_id(i):
    return next((p for p in jugadores.values() if p["id"] == i), None)


def impostores():
    return [p for p in jugadores.values() if p["rol"] == "impostor"]


def k_votos():
    return min(n_impostores(len(jugadores)), max(1, len(jugadores) - 1))


def nombre_libre():
    usados = {p["nombre"].casefold() for p in jugadores.values()}
    libres = [n for n in NOMBRES if n.casefold() not in usados]
    if libres:
        return random.choice(libres)
    return f"{random.choice(NOMBRES)} {random.randint(2, 99)}"


def crear_jugador(token, sid):
    contador_id[0] += 1
    jugadores[token] = {"id": contador_id[0], "token": token, "sid": sid, "nombre": nombre_libre(), "listo": False,
                        "conectado": True, "desde": None, "estrellas": 0, "rol": None, "voto": None, "casilla": None}


def poner_limite(seg):
    juego["limite"] = time.time() + seg


def turno_id():
    orden = juego.get("orden") or []
    return orden[juego["turno_idx"] % len(orden)] if orden and juego["fase"] == "pistas" else None


# ---------- Lo que ve cada celular ----------
def vista(p):
    ahora = time.time()
    f = juego["fase"]
    n = len(jugadores)
    lista = sorted(jugadores.values(), key=lambda q: (q["casilla"] if f != "sala" and q["casilla"] else 999, q["id"]))
    orden_n = len(juego.get("orden") or []) or 1
    v = {"fase": f, "fin_en": max(0.0, juego["limite"] - ahora) if juego["limite"] else None,
         "min": MIN_JUGADORES, "max": MAX_JUGADORES, "rondas": RONDAS_PISTAS, "impostores": n_impostores(max(n, 1)),
         "yo": p["id"] if p else None, "chat": juego["chat"],
         "jugadores": [{"id": q["id"], "nombre": q["nombre"], "listo": q["listo"], "conectado": q["conectado"],
                        "estrellas": q["estrellas"], "casilla": q["casilla"]} for q in lista]}
    if f == "pistas":
        v["turno"] = turno_id()
        v["ronda"] = juego["turno_idx"] // orden_n + 1
    if f == "votacion":
        v["k"] = k_votos()
        v["votaron"] = sum(1 for q in jugadores.values() if q["voto"] is not None)
        v["yo_voto"] = p["voto"] if p else None
    if p and p["rol"] and f in ("revelar", "pistas", "votacion", "ultima"):  # el secreto solo viaja a quien le toca
        v["rol"] = p["rol"]
        v["categoria"] = juego["categoria"]
        if p["rol"] == "civil":
            v["palabra"] = juego["palabra"]
        else:
            v["companeros"] = [q["id"] for q in impostores() if q is not p]
    if f == "ultima":
        v["acusados"] = juego["acusados"]
        v["intentos"] = juego["intentos"]
        v["yo_adivino"] = bool(p and p["id"] in juego["intentos_usados"])
    if f == "resultado":
        v["res"] = juego["res"]
    return v


def difundir():
    for sid, token in list(conexiones.items()):
        socketio.emit("estado", vista(jugadores.get(token)), to=sid)


def aviso(sid, msg):
    socketio.emit("aviso", {"msg": msg}, to=sid)


# ---------- Fases ----------
def revisar_inicio():
    """En la sala: empieza cuando hay al menos el mínimo conectado y todos tocaron «Estoy listo»."""
    if juego["fase"] != "sala":
        return
    conectados = [p for p in jugadores.values() if p["conectado"]]
    if len(conectados) >= MIN_JUGADORES and all(p["listo"] for p in conectados):
        iniciar_partida()


def iniciar_partida():
    for t in [t for t, p in jugadores.items() if not p["conectado"]]:
        del jugadores[t]
    ps = list(jugadores.values())
    libres = [i for i in range(len(PALABRAS)) if i not in usadas]
    if not libres:
        usadas.clear()
        libres = list(range(len(PALABRAS)))
    i = random.choice(libres)
    usadas.add(i)
    random.shuffle(ps)  # el orden de las casillas es el orden de las pistas
    for n, p in enumerate(ps, 1):
        p.update(casilla=n, rol="civil", voto=None, listo=False)
    for p in random.sample(ps, n_impostores(len(ps))):
        p["rol"] = "impostor"
    juego.update(fase="revelar", palabra=PALABRAS[i]["palabra"], categoria=PALABRAS[i]["categoria"], orden=[p["id"] for p in ps],
                 turno_idx=0, chat=[], res=None, acusados=[], intentos=[], intentos_usados=set(), ganancia={})
    poner_limite(TIEMPO_REVELAR)


def poner_turno():
    p = por_id(turno_id())
    poner_limite(TIEMPO_PISTA if p and p["conectado"] else 8)  # si no está conectado, no se espera mucho


def avanzar_turno():
    juego["turno_idx"] += 1
    if juego["turno_idx"] >= len(juego["orden"]) * RONDAS_PISTAS:
        juego["fase"] = "votacion"
        for p in jugadores.values():
            p["voto"] = None
        poner_limite(TIEMPO_VOTO)
    else:
        poner_turno()


def revisar_votacion():
    if juego["fase"] != "votacion":
        return
    conectados = [p for p in jugadores.values() if p["conectado"]]
    if conectados and all(p["voto"] is not None for p in conectados):
        resolver_votacion()


def resolver_votacion():
    ps = list(jugadores.values())
    imps = {p["id"] for p in ps if p["rol"] == "impostor"}
    votos = Counter(i for p in ps for i in (p["voto"] or []))
    # Los más votados son los acusados. En un empate se acusa primero al civil: los empates favorecen a los impostores.
    orden = sorted(ps, key=lambda p: (-votos[p["id"]], p["rol"] == "impostor"))
    acusados = [p["id"] for p in orden[:len(imps)]]
    juego["acusados"] = acusados
    juego["votos"] = {p["id"]: votos[p["id"]] for p in ps}
    juego["detalle"] = {p["id"]: p["voto"] or [] for p in ps}
    juego["ganancia"] = {p["id"]: sum(PUNTOS_VOTO_ACERTADO for i in (p["voto"] or []) if i in imps) if p["rol"] == "civil" else 0 for p in ps}
    if imps <= set(acusados):  # atraparon a todos: el impostor tiene una última chance
        juego.update(fase="ultima", intentos=[], intentos_usados=set())
        poner_limite(TIEMPO_ULTIMA)
    else:
        cerrar("impostores", "no_atrapados")


def cerrar(ganan, por):
    ps = list(jugadores.values())
    if ganan == "impostores":
        for p in ps:
            if p["rol"] == "impostor":
                juego["ganancia"][p["id"]] = juego["ganancia"].get(p["id"], 0) + PUNTOS_IMPOSTOR
    for p in ps:
        p["estrellas"] += juego["ganancia"].get(p["id"], 0)
    juego["res"] = {"ganan": ganan, "por": por, "palabra": juego["palabra"], "categoria": juego["categoria"],
                    "impostores": [p["id"] for p in ps if p["rol"] == "impostor"], "acusados": juego["acusados"],
                    "votos": juego["votos"], "detalle": juego["detalle"], "ganancia": juego["ganancia"], "intentos": juego["intentos"]}
    juego.update(fase="resultado", limite=None)


# ---------- Reloj del juego: pasa de fase cuando se acaba el tiempo ----------
def vigilante():
    while True:
        time.sleep(0.5)
        with cerrojo:
            ahora, f, cambio = time.time(), juego["fase"], False
            if f == "sala":
                for t, p in list(jugadores.items()):
                    if not p["conectado"] and p["desde"] and ahora - p["desde"] > GRACIA_DESCONEXION:
                        del jugadores[t]
                        cambio = True
                if cambio:
                    revisar_inicio()
            elif juego["limite"] and ahora >= juego["limite"]:
                cambio = True
                if f == "revelar":
                    juego["fase"] = "pistas"
                    poner_turno()
                elif f == "pistas":  # se quedó sin pista: se salta su turno
                    p = por_id(turno_id())
                    if p:
                        juego["chat"].append({"id": p["id"], "nombre": p["nombre"], "casilla": p["casilla"], "texto": "(se quedó sin pista)", "omitida": True})
                    avanzar_turno()
                elif f == "votacion":
                    resolver_votacion()
                elif f == "ultima":
                    cerrar("civiles", "atrapados")
            if cambio:
                difundir()


# ---------- Mensajes de los celulares ----------
@app.route("/")
def inicio():
    return render_template("index.html")


@socketio.on("connect")
def conectar():
    token = (request.args.get("token") or "")[:40]
    with cerrojo:
        conexiones[request.sid] = token
        p = jugadores.get(token)
        if p:
            p.update(sid=request.sid, conectado=True, desde=None)  # vuelve con su mismo nombre y rol
        elif token and juego["fase"] == "sala" and len(jugadores) < MAX_JUGADORES:
            crear_jugador(token, request.sid)
        revisar_inicio()
        difundir()


@socketio.on("disconnect")
def desconectar():
    with cerrojo:
        token = conexiones.pop(request.sid, None)
        p = jugadores.get(token)
        if p and p["sid"] == request.sid:
            p.update(conectado=False, desde=time.time())
            revisar_inicio()
            revisar_votacion()
        difundir()


def jugador_de(sid):
    return jugadores.get(conexiones.get(sid))


@socketio.on("nombre")
def nombre(data):
    with cerrojo:
        p = jugador_de(request.sid)
        if not p or juego["fase"] != "sala":
            return
        n = limpiar((data or {}).get("nombre"), MAX_LARGO_NOMBRE)
        if not n:
            return aviso(request.sid, "Escribí un nombre")
        if any(q is not p and q["nombre"].casefold() == n.casefold() for q in jugadores.values()):
            return aviso(request.sid, "Ese nombre ya lo usa otro jugador")
        p["nombre"] = n
        difundir()


@socketio.on("azar")
def azar():
    with cerrojo:
        p = jugador_de(request.sid)
        if p and juego["fase"] == "sala":
            p["nombre"] = nombre_libre()
            difundir()


@socketio.on("listo")
def listo():
    with cerrojo:
        p = jugador_de(request.sid)
        if not p or juego["fase"] != "sala":
            return
        p["listo"] = not p["listo"]
        revisar_inicio()
        difundir()


@socketio.on("unirme")
def unirme():
    with cerrojo:
        token = conexiones.get(request.sid)
        if token and token not in jugadores and juego["fase"] == "sala":
            if len(jugadores) >= MAX_JUGADORES:
                return aviso(request.sid, f"La sala está llena ({MAX_JUGADORES} jugadores)")
            crear_jugador(token, request.sid)
            difundir()


@socketio.on("salir")
def salir():
    with cerrojo:
        token = conexiones.get(request.sid)
        p = jugadores.get(token)
        if p:
            if juego["fase"] == "sala":
                del jugadores[token]
                revisar_inicio()
            else:  # en plena partida: queda como ausente
                p.update(conectado=False, desde=None, sid=None)
                revisar_votacion()
        conexiones[request.sid] = ""
        difundir()


@socketio.on("pista")
def pista(data):
    with cerrojo:
        p = jugador_de(request.sid)
        if not p or juego["fase"] != "pistas" or p["id"] != turno_id():
            return aviso(request.sid, "No es tu turno")
        t = limpiar((data or {}).get("texto"), MAX_LARGO_PISTA)
        if not t:
            return aviso(request.sid, "Escribí una pista")
        if p["rol"] == "civil" and fuga(t, juego["palabra"]):
            return aviso(request.sid, "Esa pista contiene la palabra secreta. Probá con otra")
        juego["chat"].append({"id": p["id"], "nombre": p["nombre"], "casilla": p["casilla"], "texto": t, "omitida": False})
        avanzar_turno()
        difundir()


@socketio.on("votar")
def votar(data):
    with cerrojo:
        p = jugador_de(request.sid)
        if not p or juego["fase"] != "votacion" or p["voto"] is not None:
            return
        try:
            ids = [int(i) for i in (data or {}).get("sospechosos", [])]
        except (TypeError, ValueError):
            return
        if len(set(ids)) != k_votos() or len(ids) != k_votos() or any(por_id(i) is None or i == p["id"] for i in ids):
            return aviso(request.sid, f"Elegí {k_votos()} sospechoso(s) distinto(s) de vos")
        p["voto"] = ids
        revisar_votacion()
        difundir()


@socketio.on("adivinar")
def adivinar(data):
    with cerrojo:
        p = jugador_de(request.sid)
        if not p or juego["fase"] != "ultima" or p["rol"] != "impostor" or p["id"] in juego["intentos_usados"]:
            return
        t = limpiar((data or {}).get("texto"), 60)
        if not t:
            return aviso(request.sid, "Escribí tu respuesta")
        juego["intentos_usados"].add(p["id"])
        ok = acierta(t, juego["palabra"])
        juego["intentos"].append({"nombre": p["nombre"], "texto": t, "ok": ok})
        if ok:
            cerrar("impostores", "adivinaron")
        elif len(juego["intentos_usados"]) >= len(impostores()):
            cerrar("civiles", "atrapados")
        difundir()


@socketio.on("revancha")
def revancha():
    """Del resultado vuelve a la sala: cada jugador tiene que volver a tocar «Estoy listo»."""
    with cerrojo:
        if juego["fase"] != "resultado" or not jugador_de(request.sid):
            return
        for t in [t for t, p in jugadores.items() if not p["conectado"]]:
            del jugadores[t]
        for p in jugadores.values():
            p.update(listo=False, rol=None, voto=None, casilla=None)
        juego.update(fase="sala", limite=None, chat=[], res=None, orden=[])
        difundir()


if not globals().get("_vigilante_iniciado"):
    _vigilante_iniciado = True
    threading.Thread(target=vigilante, daemon=True).start()

if __name__ == "__main__":
    puerto = int(os.environ.get("PORT", 5000))
    print(f"\n  Palabras: {len(PALABRAS)} | Nombres: {len(NOMBRES)} | Mínimo de jugadores: {MIN_JUGADORES}")
    print(f"  Abrí http://localhost:{puerto} desde cada jugador (navegadores o ventanas privadas distintas)\n")
    try:
        socketio.run(app, host="0.0.0.0", port=puerto, allow_unsafe_werkzeug=True)
    except TypeError:  # versiones viejas de Flask-SocketIO no conocen ese parámetro
        socketio.run(app, host="0.0.0.0", port=puerto)

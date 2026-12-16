import os
import json
import hmac
import time
import uuid
import re
import threading
from decimal import Decimal, ROUND_HALF_UP
import requests
from flask import Flask, request
from datetime import datetime

TOKEN_BOT = os.environ.get("TOKEN_BOT")
API_KEY_TIENDA = os.environ.get("API_KEY_TIENDA")
URL_TELEGRAM = f"https://api.telegram.org/bot{TOKEN_BOT}"
URL_TIENDA = "https://tiendagiftven.tech/api/v1"
SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY")

# Vigilante de pedidos pendientes (pendientes_tcg). Sirve TCG CO y TCG RG.
ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID")  # chat de Telegram del Admin para avisos de revision manual
CHECK_TOKEN = os.environ.get("CHECK_TOKEN")      # opcional: protege /check-pendientes
TCG_WATCHER = os.environ.get("TCG_WATCHER", "1") != "0"  # 0 = no iniciar el hilo vigilante
TCG_WATCH_SEGUNDOS = int(os.environ.get("TCG_WATCH_SEGUNDOS", "30"))
TCG_MAX_HORAS = 24

HEADERS_SB = {
    "apikey": SUPABASE_KEY,
    "Authorization": f"Bearer {SUPABASE_KEY}",
    "Content-Type": "application/json"
}

app = Flask(__name__)
sesiones = {}

# TiendaGift (colaboradores): precios ordinarios, sin markup extra
PRODUCTOS = [
    {"id": 1,   "nombre": "100+10 💎",       "precio": 1},
    {"id": 127, "nombre": "200+20 💎",       "precio": 2},
    {"id": 2,   "nombre": "310+31 💎",       "precio": 3},
    {"id": 3,   "nombre": "520+52 💎",       "precio": 5},
    {"id": 4,   "nombre": "1060+106 💎",     "precio": 10},
    {"id": 5,   "nombre": "2180+218 💎",     "precio": 20},
    {"id": 6,   "nombre": "5600+560 💎",     "precio": 50},
    {"id": 155, "nombre": "Tarjeta Basica",  "precio": 1},
    {"id": 156, "nombre": "Tarjeta Semanal", "precio": 3},
    {"id": 157, "nombre": "Tarjeta Mensual", "precio": 11},
    {"id": 158, "nombre": "Pase Booyah",     "precio": 4},
]

# =====================================================================
# PRECIOS DE VENTA FIJOS de Free Fire (USD) - EDITA AQUI
# Es lo que se le cobra al local. El costo del mayorista se consulta solo para
# mostrar la ganancia en /tcgcocatalogo y /tcgrgcatalogo. Si un dia el costo
# llega a ser igual o mayor que el precio de venta, ese paquete se BLOQUEA
# (no se vende a perdida) y se avisa al Admin.
# =====================================================================
PRECIOS_CO = {   # TCG CO (Central One)
    110: "0.82", 341: "2.45", 572: "3.94", 1166: "7.42", 2398: "14.35", 6160: "35.25",
}
PRECIOS_RG = {   # TCG RG (RechargeGames)
    110: "0.85", 341: "2.50", 572: "4.00", 1166: "7.50", 2398: "14.50", 6160: "35.50",
}

# =====================================================================
# PERFILES de usuario (columna usuarios.perfil en Supabase)
#   cliente = clientes de Telegram: solo TiendaGift (/recargar)
#   local   = tus locales/revendedores: TiendaGift + TCG CO + TCG RG
#   El Admin siempre ve todo.
# =====================================================================
PERFIL_CLIENTE = "cliente"
PERFIL_LOCAL = "local"
PERFILES = (PERFIL_CLIENTE, PERFIL_LOCAL)
NO_DISPONIBLE = "Esa opcion no esta disponible para tu cuenta."

# Boton para volver al menu desde cualquier paso
MENU_BTN = "⬅️ Menu"
MENU_TEXTOS = ("menu", "/menu", "/start", "⬅️ menu", "⬅ menu", "volver", "volver al menu")

def es_menu(texto):
    t = (texto or "").strip().lower()
    return t in MENU_TEXTOS or t.replace("⬅️", "").replace("⬅", "").strip() == "menu"

def etiqueta_precio(p):
    return f"{p['nombre']} ${p['precio']:.2f}"

# Un candado por usuario para el paso de confirmar/cobrar
_candados = {}
_candados_lock = threading.Lock()

def candado_usuario(nombre):
    with _candados_lock:
        if nombre not in _candados:
            _candados[nombre] = threading.Lock()
        return _candados[nombre]

_CLAVES_SECRETAS = ("secret", "sign", "key", "token", "password", "member_code", "authorization", "api_key", "apikey")

def _sin_secretos(obj):
    if isinstance(obj, dict):
        return {k: ("***" if any(c in str(k).lower() for c in _CLAVES_SECRETAS) else _sin_secretos(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sin_secretos(v) for v in obj]
    return obj

def _norm_clave(k):
    return re.sub(r"[^a-z0-9]", "", str(k).lower())

def cobra_saldo(usuario, es_admin):
    """Revendedores siempre pagan. El Admin solo si tiene un valor de saldo en su fila."""
    if not es_admin:
        return True
    u = sb_get_usuario(usuario)
    return bool(u) and u.get("saldo") is not None

def sb_get_usuario(nombre):
    r = requests.get(
        f"{SUPABASE_URL}/rest/v1/usuarios?nombre=eq.{nombre}&select=*",
        headers=HEADERS_SB
    )
    data = r.json()
    return data[0] if data else None

def sb_rpc(funcion, nombre, monto):
    """Llama la funcion SQL. Devuelve (True, valor) o (False, None) si la funcion no existe (404)."""
    r = requests.post(
        f"{SUPABASE_URL}/rest/v1/rpc/{funcion}",
        headers=HEADERS_SB,
        json={"p_nombre": nombre, "p_monto": monto},
        timeout=15
    )
    if r.status_code == 404:
        return False, None
    r.raise_for_status()
    valor = r.json()
    if isinstance(valor, list):
        valor = valor[0] if valor else None
    if isinstance(valor, dict):
        valor = next(iter(valor.values()), None)
    return True, (float(valor) if valor is not None else None)

def sb_descontar_saldo(nombre, monto):
    """Descuenta de forma atomica. Devuelve el nuevo saldo, o None si no alcanzaba."""
    existe, nuevo = sb_rpc("descontar_saldo", nombre, monto)
    if existe:
        return nuevo
    # Respaldo (antes de ejecutar supabase_rpc.sql): leer y luego actualizar
    u = sb_get_usuario(nombre)
    if float(u["saldo"]) < monto:
        return None
    nuevo = float(u["saldo"]) - monto
    requests.patch(
        f"{SUPABASE_URL}/rest/v1/usuarios?nombre=eq.{nombre}",
        headers=HEADERS_SB,
        json={"saldo": nuevo}
    )
    return nuevo

def sb_recargar_saldo(nombre, monto):
    existe, nuevo = sb_rpc("sumar_saldo", nombre, monto)
    if existe:
        return nuevo
    u = sb_get_usuario(nombre)
    nuevo = float(u["saldo"]) + monto
    requests.patch(
        f"{SUPABASE_URL}/rest/v1/usuarios?nombre=eq.{nombre}",
        headers=HEADERS_SB,
        json={"saldo": nuevo}
    )
    return nuevo

def _falta_columna_perfil(r):
    """True si Supabase responde que la columna 'perfil' no existe (falta correr supabase_rpc.sql)."""
    try:
        if r.status_code < 400:
            return False
        d = r.json()
        txt = json.dumps(d).lower() if not isinstance(d, str) else d.lower()
    except Exception:
        txt = str(getattr(r, "text", "")).lower()
    return "perfil" in txt

_aviso_perfil = {"enviado": False}

def aviso_falta_perfil():
    """Avisa UNA vez al Admin que falta la columna perfil. Mientras tanto todos son 'cliente'."""
    print("[PERFIL] La columna usuarios.perfil no existe; todos se tratan como 'cliente'. Corre supabase_rpc.sql", flush=True)
    if not _aviso_perfil["enviado"]:
        _aviso_perfil["enviado"] = True
        _avisar_admin("Falta la columna 'perfil' en la tabla usuarios de Supabase. Mientras tanto todos los usuarios "
                      "se tratan como 'cliente' (solo /recargar). Corre el SQL de supabase_rpc.sql.")

def normalizar_perfil(valor):
    v = str(valor or "").strip().lower()
    return v if v in PERFILES else None

def perfil_de_fila(u):
    """Perfil de una fila de usuarios. Sin columna o valor raro -> 'cliente' (lo mas restringido)."""
    if not u:
        return PERFIL_CLIENTE
    if "perfil" not in u:
        aviso_falta_perfil()
        return PERFIL_CLIENTE
    return normalizar_perfil(u.get("perfil")) or PERFIL_CLIENTE

def perfil_usuario(usuario, es_admin=False):
    """Perfil actual leido de Supabase (asi un cambio con /perfil aplica al instante)."""
    if es_admin:
        return "admin"
    try:
        return perfil_de_fila(sb_get_usuario(usuario))
    except Exception:
        return PERFIL_CLIENTE

def ve_mayoristas(usuario, es_admin):
    """TCG CO / TCG RG: Admin siempre; los demas solo con perfil 'local'."""
    return bool(es_admin) or perfil_usuario(usuario) == PERFIL_LOCAL

def sb_crear_usuario(nombre, password, perfil=PERFIL_CLIENTE):
    """Crea el usuario. Devuelve True si el perfil quedo guardado (False si falta la columna)."""
    fila = {"nombre": nombre, "password": password, "saldo": 0, "es_admin": False, "perfil": perfil}
    r = requests.post(f"{SUPABASE_URL}/rest/v1/usuarios", headers=HEADERS_SB, json=fila)
    if r is not None and _falta_columna_perfil(r):
        aviso_falta_perfil()
        fila.pop("perfil")
        requests.post(f"{SUPABASE_URL}/rest/v1/usuarios", headers=HEADERS_SB, json=fila)
        return False
    return True

def sb_cambiar_perfil(nombre, perfil):
    """'ok' | 'sin_columna' | 'error'."""
    r = requests.patch(f"{SUPABASE_URL}/rest/v1/usuarios?nombre=eq.{nombre}", headers=HEADERS_SB, json={"perfil": perfil})
    if _falta_columna_perfil(r):
        aviso_falta_perfil()
        return "sin_columna"
    return "ok" if r.status_code < 400 else "error"

def sb_listar_locales():
    """[(nombre, saldo, perfil|None)] de los usuarios no admin. perfil None = falta la columna."""
    r = requests.get(f"{SUPABASE_URL}/rest/v1/usuarios?select=nombre,saldo,perfil&es_admin=eq.false", headers=HEADERS_SB)
    if _falta_columna_perfil(r):
        aviso_falta_perfil()
        r = requests.get(f"{SUPABASE_URL}/rest/v1/usuarios?select=nombre,saldo&es_admin=eq.false", headers=HEADERS_SB)
        return [(u["nombre"], u["saldo"], None) for u in r.json()]
    return [(u["nombre"], u["saldo"], normalizar_perfil(u.get("perfil")) or PERFIL_CLIENTE) for u in r.json()]

def texto_saldos_locales():
    filas = sb_listar_locales()
    msg = "Saldos por local:\n\n"
    for nombre, saldo, perfil in filas:
        msg += f"👤 {nombre}: ${saldo}" + (f" ({perfil})" if perfil else "") + "\n"
    if filas and filas[0][2] is None:
        msg += "\n⚠️ Falta la columna 'perfil' en Supabase: todos se tratan como cliente. Corre supabase_rpc.sql."
    return msg

def precio_venta(tabla, n):
    return float(Decimal(str(tabla[n])).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

def ganancia(costo, precio):
    """(ganancia $, % sobre costo) con 2 decimales."""
    c, p = Decimal(str(costo)), Decimal(str(precio))
    g = (p - c).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    pct = ((p - c) / c * 100).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP) if c > 0 else Decimal("0")
    return g, pct

def linea_ganancia(costo, precio):
    try:
        g, pct = ganancia(costo, precio)
    except Exception:
        return f"costo ? -> venta ${precio:.2f}"
    estado = " ⛔ BLOQUEADO (costo >= venta)" if g <= 0 else ""
    return f"costo ${Decimal(str(costo)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)} -> venta ${precio:.2f} = ${g} ({pct}%){estado}"

_avisos_perdida = set()

def avisar_paquete_bloqueado(proveedor, n, costo, precio):
    """Avisa al Admin (una vez por proveedor/paquete/costo) que un paquete quedo bloqueado."""
    clave = (proveedor, n, str(costo))
    print(f"[{proveedor}] paquete {n} BLOQUEADO: costo ${costo} >= venta ${precio:.2f}", flush=True)
    if clave in _avisos_perdida:
        return
    _avisos_perdida.add(clave)
    _avisar_admin(f"⚠️ {proveedor}: el paquete {n} Diamantes quedo BLOQUEADO porque el costo del mayorista "
                  f"(${costo}) es igual o mayor que tu precio de venta (${precio:.2f}). Sube el precio en "
                  f"PRECIOS_{'CO' if 'CO' in proveedor else 'RG'} (app.py) si quieres seguir vendiendolo.")

_aviso_costo = {"enviado": False}

def sb_guardar_recarga(usuario, producto, monto, id_jugador, pedido_id, costo=None):
    """costo (opcional) = lo que cobra el mayorista; columna recargas.costo. Si la columna no existe se guarda sin ella."""
    from datetime import datetime, timezone, timedelta

    # Calculamos la hora exacta en UTC-5
    zona = timezone(timedelta(hours=-5))
    ahora_local = datetime.now(zona).strftime("%Y-%m-%dT%H:%M:%S")

    fila = {
        "usuario": usuario,
        "producto": producto,
        "monto": monto,
        "id_jugador": id_jugador,
        "pedido_id": pedido_id,
        "fecha": ahora_local  # Forzamos la hora local aquí
    }
    if costo is not None:
        fila["costo"] = float(Decimal(str(costo)))
    r = requests.post(f"{SUPABASE_URL}/rest/v1/recargas", headers=HEADERS_SB, json=fila)
    try:
        falta = "costo" in fila and r is not None and r.status_code >= 400 and "costo" in str(getattr(r, "text", "") or r.json()).lower()
    except Exception:
        falta = False
    if falta:
        if not _aviso_costo["enviado"]:
            _aviso_costo["enviado"] = True
            print("[RECARGAS] falta la columna recargas.costo (opcional); se guarda sin costo", flush=True)
        fila.pop("costo")
        requests.post(f"{SUPABASE_URL}/rest/v1/recargas", headers=HEADERS_SB, json=fila)

def sb_get_recargas_hoy(usuario=None):
    from datetime import datetime, timezone, timedelta

    zona = timezone(timedelta(hours=-5))
    ahora = datetime.now(zona)

    # Creamos los límites del día actual en hora local
    inicio_local = ahora.strftime("%Y-%m-%dT00:00:00")
    fin_local = ahora.strftime("%Y-%m-%dT23:59:59")

    url = f"{SUPABASE_URL}/rest/v1/recargas?fecha=gte.{inicio_local}&fecha=lte.{fin_local}&select=*&order=fecha.desc"

    if usuario:
        url += f"&usuario=eq.{usuario}"

    r = requests.get(url, headers=HEADERS_SB)
    return r.json()


def enviar(chat_id, texto, teclado=None):
    datos = {"chat_id": chat_id, "text": texto}
    if teclado:
        datos["reply_markup"] = teclado
    requests.post(f"{URL_TELEGRAM}/sendMessage", json=datos)

def teclado_menu():
    """Teclado solo con el boton de menu (para pasos donde se escribe: ID, monto, nombre...)."""
    return {"keyboard": [[{"text": MENU_BTN}]], "resize_keyboard": True, "one_time_keyboard": True}

def botones(opciones, menu=True):
    filas = []
    fila = []
    for op in opciones:
        fila.append({"text": op})
        if len(fila) == 2:
            filas.append(fila)
            fila = []
    if fila:
        filas.append(fila)
    if menu:
        filas.append([{"text": MENU_BTN}])
    return {"keyboard": filas, "resize_keyboard": True, "one_time_keyboard": True}

QUITAR_TECLADO = {"remove_keyboard": True}

def menu_principal(chat_id, usuario, saldo, es_admin=False, perfil=None):
    if usuario == "Admin" or es_admin:
        enviar(chat_id,
            f"Bienvenido {usuario}\n\n"
            f"/recargar - Nueva recarga\n/saldo - Saldo tienda\n/reporte - Reportes\n/usuarios - Saldo por local\n"
            f"/asignar - Asignar saldo a local\n/nuevo - Crear usuario (/nuevo local)\n"
            f"/perfil <usuario> cliente|local - Cambiar perfil\n\n"
            f"TCG CO:\n/tcgco - Recarga TCG CO Free Fire\n"
            f"/tcgcosaldo - Saldo TCG CO\n/tcgcoestado <pedido> - Estado de pedido TCG CO\n\n"
            f"TCG RG:\n/tcgrg - Recarga TCG RG Free Fire\n"
            f"/tcgrgsaldo - Saldo TCG RG\n/tcgrgestado <pedido> - Estado de pedido TCG RG\n\n"
            f"Blood Strike:\n/bloodstrike - Recarga Blood Strike (/bs)\n/bscatalogo - Paquetes y ganancia\n\n"
            f"Robux:\n/robux - Recarga Robux (18+)\n/robuxcatalogo - Paquetes 18+ y ganancia\n\n"
            f"Ventas manuales:\n/v <ID> <monto> - Registrar venta\n/historial <ID> - Historial de un ID\n"
            f"/cargarpines <monto> - Cargar pines\n/stock - Pines disponibles\n/quitarpin <pin> - Anular pin\n"
            f"/nota <ref> <texto> - Nota a una venta\n/reportecsv - Excel del mes (/reporte dias 7)\n"
            f"/promos - Cuando vuelve la promo RD\n\n"
            f"/menu - Volver a este menu\n/salir - Cerrar sesion", QUITAR_TECLADO)
    else:
        extra = ""
        if perfil is None:
            perfil = perfil_usuario(usuario)
        if perfil == PERFIL_LOCAL:
            if not C1_SOLO_ADMIN:
                extra += "\n/tcgco - Recarga TCG CO Free Fire\n/tcgcoestado <pedido> - Estado de pedido TCG CO"
            if not RG_SOLO_ADMIN:
                extra += "\n/tcgrg - Recarga TCG RG Free Fire\n/tcgrgestado <pedido> - Estado de pedido TCG RG"
            if not BS_SOLO_ADMIN:
                extra += "\n/bloodstrike - Recarga Blood Strike"
            if not RBX_SOLO_ADMIN:
                extra += "\n/robux - Recarga Robux"
        enviar(chat_id,
            f"Bienvenido {usuario}\nTu saldo: ${saldo}\n\n/recargar - Nueva recarga\n/saldo - Ver mi saldo\n"
            f"/reporte - Mis recargas de hoy{extra}\n\n/menu - Volver a este menu\n/salir - Cerrar sesion", QUITAR_TECLADO)

def volver_menu(chat_id, sesion):
    """Boton Menu / /menu / /start: deja la sesion en el menu (sin cerrar sesion) y muestra el menu segun el rol.
    Si hay un pedido en curso ('procesando') no se toca: el pedido sigue y avisa al terminar."""
    usuario, es_admin = sesion.get("usuario", ""), sesion.get("es_admin", False)
    if sesion.get("paso") == "procesando":
        enviar(chat_id, "Tu pedido sigue en proceso, te aviso por aqui cuando termine.")
    else:
        sesiones[chat_id] = {"paso": "menu", "usuario": usuario, "es_admin": es_admin}
    saldo, perfil = "-", PERFIL_CLIENTE
    try:
        u = sb_get_usuario(usuario)
        if u and u.get("saldo") is not None:
            saldo = u["saldo"]
        if not es_admin:
            perfil = perfil_de_fila(u)
    except Exception:
        pass
    menu_principal(chat_id, usuario, saldo, es_admin, perfil)
    return {"status": "ok"}

@app.route("/webhook", methods=["POST"])
def webhook():
    datos = request.json
    if not datos or "message" not in datos:
        return {"status": "ok"}

    chat_id = datos["message"]["chat"]["id"]
    texto = datos["message"].get("text", "").strip()
    message_id = datos["message"].get("message_id")
    sesion = sesiones.get(chat_id, {})

    if texto == "/salir":
        sesiones[chat_id] = {"paso": "login_nombre"}
        enviar(chat_id, "Sesion cerrada.\nEscribe tu nombre de usuario:", QUITAR_TECLADO)
        return {"status": "ok"}

    if sesion.get("usuario") and es_menu(texto):
        return volver_menu(chat_id, sesion)

    if texto == "/start" or (es_menu(texto) and sesion.get("paso") in ("login_nombre", "login_password")):
        sesiones[chat_id] = {"paso": "login_nombre"}
        enviar(chat_id, "Escribe tu nombre de usuario:")
        return {"status": "ok"}

    if not sesion:
        sesiones[chat_id] = {"paso": "login_nombre"}
        enviar(chat_id, "Escribe tu nombre de usuario:")
        return {"status": "ok"}

    paso = sesion.get("paso", "")
    usuario = sesion.get("usuario", "")
    es_admin = sesion.get("es_admin", False)

    if paso == "login_nombre":
        sesiones[chat_id]["nombre_tmp"] = texto
        sesiones[chat_id]["paso"] = "login_password"
        enviar(chat_id, "Escribe tu contrasena:")
        return {"status": "ok"}

    if paso == "login_password":
        nombre = sesion.get("nombre_tmp")
        u = sb_get_usuario(nombre)
        if u and u["password"] == texto:
            sesiones[chat_id] = {
                "paso": "menu",
                "usuario": u["nombre"],
                "es_admin": u["es_admin"]
            }
            menu_principal(chat_id, u["nombre"], u["saldo"], u.get("es_admin"),
                           None if u.get("es_admin") else perfil_de_fila(u))
        else:
            enviar(chat_id, "Usuario o contrasena incorrectos. Escribe /start para intentar de nuevo.")
            sesiones.pop(chat_id, None)
        return {"status": "ok"}

    # Un comando ("/...") en medio de un flujo lo cancela y se ejecuta el comando.
    # Excepto en el login; 'procesando' se respeta.
    if texto.startswith("/"):
        if paso not in ("menu", "procesando"):
            sesiones[chat_id]["paso"] = "menu"
            paso = "menu"

    r = webhook_vm(chat_id, texto, sesion, paso, usuario, es_admin)
    if r is not None:
        return r

    if texto == "/saldo":
        if es_admin:
            try:
                resp = requests.get(f"{URL_TIENDA}/saldo", headers={"X-API-Key": API_KEY_TIENDA}, timeout=20).json()
                enviar(chat_id, f"Saldo en tienda: ${resp.get('saldo')}")
            except Exception:
                enviar(chat_id, "No se pudo consultar el saldo de la tienda. Intenta de nuevo.")
        else:
            u = sb_get_usuario(usuario)
            enviar(chat_id, f"Tu saldo: ${u['saldo']}")
        return {"status": "ok"}

    if texto == "/usuarios":
        if not es_admin:
            enviar(chat_id, "Solo el admin puede ver esto.")
            return {"status": "ok"}
        enviar(chat_id, texto_saldos_locales())
        return {"status": "ok"}

    if texto.split()[:1] == ["/perfil"]:
        return comando_perfil(chat_id, texto, es_admin)

    if texto == "/reporte":
        if es_admin:
            sesiones[chat_id]["paso"] = "reporte_tipo"
            enviar(chat_id, "Que reporte deseas ver?", botones(["Ventas de hoy", "Saldos por local"]))
        else:
            recargas = sb_get_recargas_hoy(usuario)
            if not recargas:
                enviar(chat_id, "No hay recargas hoy.")
                return {"status": "ok"}
            msg = "Recargas de hoy:\n\n"
            total = 0
            oculto = es_cliente(usuario, es_admin)
            for r in recargas:
                prod, ped = r['producto'], r['pedido_id']
                if oculto:
                    prod, ped = producto_cliente(prod), ref_cliente(ped)
                msg += f"{prod} | ${r['monto']} | ID: {r['id_jugador']} | Pedido #{ped}\n"
                total += float(r['monto'])
            msg += f"\nTotal: ${total:.2f}"
            enviar(chat_id, msg)
        return {"status": "ok"}

    if paso == "reporte_tipo":
        if texto == "Saldos por local":
            enviar(chat_id, texto_saldos_locales())
            sesiones[chat_id]["paso"] = "menu"
        elif texto == "Ventas de hoy":
            r = requests.get(
                f"{SUPABASE_URL}/rest/v1/usuarios?select=nombre&es_admin=eq.false",
                headers=HEADERS_SB
            )
            usuarios_db = [u["nombre"] for u in r.json()]
            opciones = ["Todos"] + usuarios_db
            sesiones[chat_id]["paso"] = "reporte_elegir"
            enviar(chat_id, "De que usuario?", botones(opciones))
        return {"status": "ok"}

    if paso == "reporte_elegir":
        filtro = None if texto == "Todos" else texto
        recargas = sb_get_recargas_hoy(filtro)
        titulo = f"Ventas de hoy - {texto}:"
        if not recargas:
            enviar(chat_id, f"No hay recargas hoy para {texto}.")
            sesiones[chat_id]["paso"] = "menu"
            return {"status": "ok"}
        msg = f"{titulo}\n\n"
        total = 0
        costo_t, venta_c, n_c = Decimal("0"), Decimal("0"), 0
        for r in recargas:
            extra = ""
            if r.get("costo") not in (None, "") and float(r.get("monto") or 0) > 0:
                c, v = Decimal(str(r["costo"])), Decimal(str(r["monto"]))
                costo_t += c; venta_c += v; n_c += 1
                extra = f" | costo ${c.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)} | gana ${(v - c).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)}"
            msg += f"{r['usuario']} | {r['producto']} | ${r['monto']}{extra} | ID: {r['id_jugador']} | Pedido #{r['pedido_id']}\n"
            total += float(r['monto'])
        msg += f"\nTotal: ${total:.2f}"
        if n_c:
            msg += (f"\nCon costo registrado ({n_c}): venta ${venta_c.quantize(Decimal('0.01'))} - costo "
                    f"${costo_t.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)} = ganancia "
                    f"${(venta_c - costo_t).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)}")
        enviar(chat_id, msg)
        sesiones[chat_id]["paso"] = "menu"
        return {"status": "ok"}
    if texto.split()[0:1] == ["/nuevo"]:
        if not es_admin:
            enviar(chat_id, "Solo el admin puede crear usuarios.")
            return {"status": "ok"}
        partes = texto.split()
        perfil_nuevo = PERFIL_CLIENTE
        if len(partes) > 1:
            perfil_nuevo = normalizar_perfil(partes[1])
            if not perfil_nuevo:
                enviar(chat_id, "Perfil no valido. Usa /nuevo (cliente) o /nuevo local")
                return {"status": "ok"}
        sesiones[chat_id]["paso"] = "nuevo_nombre"
        sesiones[chat_id]["nuevo_perfil"] = perfil_nuevo
        enviar(chat_id, f"Nuevo usuario con perfil: {perfil_nuevo}\nEscribe el nombre del nuevo usuario:", teclado_menu())
        return {"status": "ok"}

    if paso == "nuevo_nombre":
        nombre_nuevo = texto
        u = sb_get_usuario(nombre_nuevo)
        if u:
            enviar(chat_id, f"Ya existe un usuario con ese nombre. Escribe otro:", teclado_menu())
            return {"status": "ok"}
        import random, string
        letras = random.choices(string.ascii_uppercase, k=2)
        numeros = random.choices(string.digits, k=2)
        pwd_sugerida = "".join(letras + numeros)
        sesiones[chat_id]["nuevo_nombre"] = nombre_nuevo
        sesiones[chat_id]["pwd_sugerida"] = pwd_sugerida
        sesiones[chat_id]["paso"] = "nuevo_password"
        enviar(chat_id, 
            f"Usuario: {nombre_nuevo}\n"
            f"Contrasena sugerida: {pwd_sugerida}\n\n"
            f"Escribe una contrasena o envía 'ok' para usar la sugerida:",
            botones(["ok"])
        )
        return {"status": "ok"}

    if paso == "nuevo_password":
        texto_limpio = texto.strip().lower().replace("👍", "ok").replace("✅", "ok")
        if texto_limpio == "ok":
            pwd_final = sesiones[chat_id]["pwd_sugerida"]
        elif len(texto) < 4:
            enviar(chat_id, "La contrasena debe tener al menos 4 caracteres. Intenta de nuevo o escribe 'ok' para usar la sugerida:", teclado_menu())
            return {"status": "ok"}
        else:
            import re
            if not re.match(r'^[a-zA-Z0-9]+$', texto):
                enviar(chat_id, "Solo letras y numeros permitidos. Intenta de nuevo o escribe 'ok' para usar la sugerida:", teclado_menu())
                return {"status": "ok"}
            pwd_final = texto
        
        nombre_nuevo = sesiones[chat_id]["nuevo_nombre"]
        sesiones[chat_id]["paso"] = "nuevo_saldo"
        sesiones[chat_id]["nuevo_password"] = pwd_final
        enviar(chat_id, f"Cuanto saldo inicial para {nombre_nuevo}? (escribe 0 si ninguno)", teclado_menu())
        return {"status": "ok"}

    if paso == "nuevo_saldo":
        try:
            saldo_inicial = float(texto)
            nombre_nuevo = sesiones[chat_id]["nuevo_nombre"]
            pwd_final = sesiones[chat_id]["nuevo_password"]
            perfil_nuevo = sesiones[chat_id].get("nuevo_perfil") or PERFIL_CLIENTE
            guardado = sb_crear_usuario(nombre_nuevo, pwd_final, perfil_nuevo)
            if saldo_inicial > 0:
                sb_recargar_saldo(nombre_nuevo, saldo_inicial)
            sesiones[chat_id]["paso"] = "menu"
            nota = "" if guardado else "\n⚠️ Falta la columna 'perfil' en Supabase: queda como cliente hasta correr supabase_rpc.sql."
            enviar(chat_id,
                f"Usuario creado!\n\n"
                f"Nombre: {nombre_nuevo}\n"
                f"Contrasena: {pwd_final}\n"
                f"Saldo inicial: ${saldo_inicial}\n"
                f"Perfil: {perfil_nuevo if guardado else PERFIL_CLIENTE}{nota}"
            )
        except:
            enviar(chat_id, "Escribe un numero valido.", teclado_menu())
        return {"status": "ok"}
    
    if texto == "/asignar":
        if not es_admin:
            enviar(chat_id, "Solo el admin puede asignar saldo.")
            return {"status": "ok"}
        r = requests.get(
            f"{SUPABASE_URL}/rest/v1/usuarios?select=nombre&es_admin=eq.false",
            headers=HEADERS_SB
        )
        usuarios_db = [u["nombre"] for u in r.json()]
        sesiones[chat_id]["paso"] = "asignar_local"
        enviar(chat_id, "A que local asignar saldo?", botones(usuarios_db))
        return {"status": "ok"}

    if paso == "asignar_local":
        u = sb_get_usuario(texto)
        if u and not u["es_admin"]:
            sesiones[chat_id]["asignar_a"] = texto
            sesiones[chat_id]["paso"] = "asignar_monto"
            enviar(chat_id, f"Cuanto saldo asignar a {texto}?", teclado_menu())
        else:
            enviar(chat_id, "Local no valido.", teclado_menu())
        return {"status": "ok"}

    if paso == "asignar_monto":
        try:
            monto = float(texto)
            local = sesion["asignar_a"]
            sb_recargar_saldo(local, monto)
            sesiones[chat_id]["paso"] = "menu"
            enviar(chat_id, f"Se asignaron ${monto} a {local}.")
        except:
            enviar(chat_id, "Escribe un numero valido.", teclado_menu())
        return {"status": "ok"}

    if texto == "/recargar":
        if not es_admin:
            u = sb_get_usuario(usuario)
            if float(u["saldo"]) <= 0:
                enviar(chat_id, "No tienes saldo. Contacta al admin.")
                return {"status": "ok"}
        sesiones[chat_id]["paso"] = "elegir_producto"
        ops = [f"{p['nombre']} ${p['precio']}" for p in PRODUCTOS]
        enviar(chat_id, "Elige el monto:", botones(ops))
        return {"status": "ok"}

    if paso == "elegir_producto":
        producto = next((p for p in PRODUCTOS if f"{p['nombre']} ${p['precio']}" == texto), None)
        if not producto:
            ops = [f"{p['nombre']} ${p['precio']}" for p in PRODUCTOS]
            enviar(chat_id, "Elige una opcion valida.", botones(ops))
            return {"status": "ok"}
        if not es_admin:
            u = sb_get_usuario(usuario)
            if float(u["saldo"]) < producto["precio"]:
                enviar(chat_id, f"Saldo insuficiente. Tu saldo: ${u['saldo']}")
                sesiones[chat_id]["paso"] = "menu"
                return {"status": "ok"}
        sesiones[chat_id]["producto"] = producto
        sesiones[chat_id]["paso"] = "pedir_id"
        enviar(chat_id, f"{producto['nombre']} ${producto['precio']}\n\nEscribe el ID del jugador en Free Fire:", teclado_menu())
        return {"status": "ok"}

    if paso == "pedir_id":
        sesiones[chat_id]["id_jugador"] = texto
        sesiones[chat_id]["paso"] = "confirmar"
        p = sesion["producto"]
        enviar(chat_id,
            f"Confirma la recarga:\n\n"
            f"ID: {texto}\n"
            f"{p['nombre']}\n"
            f"${p['precio']}\n\n"
            f"Confirmas?",
            botones(["Confirmar", "Cancelar"])
        )
        return {"status": "ok"}

    if paso == "confirmar":
        if texto == "Confirmar":
            p = sesion["producto"]
            id_jugador = sesion["id_jugador"]
            sesiones[chat_id]["paso"] = "procesando"
            with candado_usuario(usuario):
                return confirmar_recargar(chat_id, usuario, es_admin, p, id_jugador)
        else:
            enviar(chat_id, "Recarga cancelada.")
        sesiones[chat_id]["paso"] = "menu"
        return {"status": "ok"}

    r = webhook_rbx(chat_id, texto, sesion, paso, usuario, es_admin)
    if r is not None:
        return r
    r = webhook_bs(chat_id, texto, sesion, paso, usuario, es_admin)
    if r is not None:
        return r
    r = webhook_c1(chat_id, texto, sesion, paso, usuario, es_admin)
    if r is not None:
        return r
    r = webhook_rg(chat_id, texto, sesion, paso, usuario, es_admin)
    if r is not None:
        return r
    enviar(chat_id, "Usa /recargar, /saldo o /reporte")
    return {"status": "ok"}



def comando_perfil(chat_id, texto, es_admin):
    """/perfil <usuario|chat_id> cliente|local  (solo Admin)."""
    if not es_admin:
        enviar(chat_id, "Solo el admin puede cambiar perfiles.")
        return {"status": "ok"}
    partes = texto.split()
    perfil = normalizar_perfil(partes[-1]) if len(partes) >= 3 else None
    if not perfil:
        enviar(chat_id, "Uso: /perfil <usuario o chat_id> cliente|local\n\n"
                        "cliente = solo /recargar\nlocal = /recargar + TCG CO + TCG RG\n\n" + texto_saldos_locales())
        return {"status": "ok"}
    quien = " ".join(partes[1:-1])
    u = sb_get_usuario(quien)
    if not u and quien.lstrip("-").isdigit():
        s = sesiones.get(int(quien)) or {}
        if s.get("usuario"):
            u = sb_get_usuario(s["usuario"])
    if not u:
        enviar(chat_id, f"No encontre el usuario '{quien}'. Usa el nombre exacto (mira /usuarios) o el chat_id de una sesion abierta.")
        return {"status": "ok"}
    if u.get("es_admin"):
        enviar(chat_id, f"{u['nombre']} es Admin: siempre ve todas las opciones.")
        return {"status": "ok"}
    res = sb_cambiar_perfil(u["nombre"], perfil)
    if res == "sin_columna":
        enviar(chat_id, "Falta la columna 'perfil' en Supabase. Corre el SQL de supabase_rpc.sql y vuelve a intentar.")
    elif res == "ok":
        enviar(chat_id, f"Listo: {u['nombre']} ahora es {perfil}." +
               (" Ve TiendaGift, TCG CO y TCG RG." if perfil == PERFIL_LOCAL else " Solo ve /recargar."))
    else:
        enviar(chat_id, "No se pudo cambiar el perfil. Intenta de nuevo.")
    return {"status": "ok"}

def confirmar_tienda(chat_id, usuario, es_admin, p, id_jugador, aviso=True):
    if aviso:
        enviar(chat_id, "Procesando recarga...")
    try:
        resp = requests.post(f"{URL_TIENDA}/comprar",
            headers={"X-API-Key": API_KEY_TIENDA},
            json={"producto_id": p["id"], "id_juego": id_jugador},
            timeout=60
        ).json()
    except Exception:
        enviar(chat_id, "La tienda no respondio. Revisa con /reporte o en la tienda antes de reintentar, la recarga pudo haberse hecho.")
        sesiones[chat_id]["paso"] = "menu"
        return {"status": "ok"}
    if resp.get("ok"):
        if not es_admin:
            sb_descontar_saldo(usuario, p["precio"])
        sb_guardar_recarga(usuario, p["nombre"], p["precio"], id_jugador, resp.get("pedido_id"))
        u = sb_get_usuario(usuario)
        saldo_local = u["saldo"] if not es_admin else "-"
        enviar(chat_id,
            f"Recarga exitosa!\n\n"
            f"Jugador: {resp.get('nombre_jugador', id_jugador)}\n"
            f"{p['nombre']}\n"
            f"Pedido #: {resp.get('pedido_id')}\n"
            f"Tu saldo restante: ${saldo_local}\n"
            f"Operador: {usuario}"
        )
    else:
        enviar(chat_id, f"Error: {resp.get('error')}")
    sesiones[chat_id]["paso"] = "menu"
    return {"status": "ok"}

# =====================================================================
# ===== TCG CO = proveedor Central One (Free Fire LATAM, recarga directa) =====
# Docs: centralone_api.md. Auth: Authorization: Bearer <C1_API_KEY>. Sin sandbox: todo pedido mueve saldo real.
# =====================================================================
C1_API_KEY = os.environ.get("C1_API_KEY")
C1_URL = os.environ.get("C1_BASE_URL", "https://portal.centraloneglobal.com/api/v1").rstrip("/")
C1_SOLO_ADMIN = os.environ.get("C1_SOLO_ADMIN", "0") == "1"   # 1 = forzar solo Admin; defecto: segun perfil (local)
C1_NAME_CHECK = os.environ.get("C1_NAME_CHECK", "1") != "0"   # 0 = no validar el ID/nombre
C1_REGION = os.environ.get("C1_REGION", "LAT").upper()        # texto que debe tener la region/mercado del producto
C1_PREFIJO = "[TCG CO] "
C1_CMD = ("/tcgco", "/tcg2", "/central")
C1_SALDO = ("/tcgcosaldo", "/tcg2saldo", "/centralsaldo")
C1_ESTADO = ("/tcgcoestado", "/tcg2estado", "/centralestado")
C1_CATALOGO = ("/tcgcocatalogo", "/tcg2catalogo")
C1_CACHE_SEG = 15 * 60

# Precio de venta TCG CO: ver PRECIOS_CO arriba del archivo.
# Costos de respaldo (USD, 4 decimales como los da Central One) si el catalogo no responde
C1_COSTOS = {110: "0.6254", 341: "1.8764", 572: "3.1727", 1166: "5.8933", 2398: "11.6960", 6160: "29.7380"}  # costos portal 2026-11-30
C1_PAQUETES = [110, 341, 572, 1166, 2398, 6160]

C1_PEND = ("CREATED", "CONFIRMED", "PROCESSING", "PENDING", "RESERVED")
C1_EXITO = ("COMPLETED",)
C1_PARCIAL = ("PARTIALLY_COMPLETED",)
C1_FALLO = ("FAILED", "CANCELLED", "REFUNDED")

C1_ERRORES = {
    "insufficient_balance": "Saldo insuficiente en el proveedor TCG CO",
    "insufficient_stock": "Sin stock en TCG CO por ahora",
    "invalid_request": "Datos invalidos para TCG CO",
    "invalid_api_key": "Llave de TCG CO invalida o inactiva",
    "insufficient_scope": "La llave de TCG CO no tiene permiso para esto",
    "not_found": "Producto no disponible en TCG CO",
    "idempotency_key_reused": "Referencia repetida en TCG CO",
    "rate_limited": "Demasiadas solicitudes a TCG CO, intenta en un minuto",
}

_c1_cache = {"t": 0, "items": None}
c1_refs_cortos = {}   # ref corta (8) -> idempotency key completa

def _c1_ids_env():
    """C1_IDS opcional: JSON {"110": "<product_id UUID>", ...} para fijar los productos a mano."""
    try:
        d = json.loads(os.environ.get("C1_IDS") or "{}")
        return {int(k): str(v) for k, v in d.items() if v}
    except Exception:
        print("[TCG CO] C1_IDS no es un JSON valido; se ignora", flush=True)
        return {}

def c1_headers(idem=None):
    h = {"Authorization": f"Bearer {C1_API_KEY}", "Content-Type": "application/json"}
    if idem:
        h["Idempotency-Key"] = idem
    return h

def _c1_json(r):
    try:
        d = r.json()
        return d if isinstance(d, (dict, list)) else {}
    except Exception:
        return {}

def c1_get(ruta, timeout=20):
    r = requests.get(f"{C1_URL}{ruta}", headers=c1_headers(), timeout=timeout)
    return r.status_code, _c1_json(r)

def c1_post(ruta, cuerpo, idem=None, timeout=30):
    r = requests.post(f"{C1_URL}{ruta}", json=cuerpo, headers=c1_headers(idem), timeout=timeout)
    return r.status_code, _c1_json(r)

def c1_log(etiqueta, status, resp):
    try:
        print(f"[TCG CO DEBUG] {etiqueta} HTTP {status}: {json.dumps(_sin_secretos(resp), ensure_ascii=False)}", flush=True)
    except Exception:
        pass

def c1_error(resp):
    """(code, texto en espanol) desde el sobre {"error": {...}}."""
    err = resp.get("error") if isinstance(resp, dict) and isinstance(resp.get("error"), dict) else {}
    code = str(err.get("code") or "")
    return code, C1_ERRORES.get(code) or err.get("message") or "Error desconocido"

# ---- catalogo y precios ----
def c1_catalogo(forzar=False):
    if not forzar and _c1_cache["items"] is not None and time.time() - _c1_cache["t"] < C1_CACHE_SEG:
        return _c1_cache["items"]
    try:
        st, d = c1_get("/catalog", timeout=15)
        if st == 200 and isinstance(d.get("items"), list):
            _c1_cache.update(t=time.time(), items=d["items"])
            return d["items"]
        c1_log("catalog", st, d)
    except Exception as e:
        print(f"[TCG CO] catalogo no disponible: {e}", flush=True)
    return _c1_cache["items"]  # ultima copia buena (o None)

_C1_EXCLUIR = ("pase", "pass", "tarjeta", "card", "semanal", "mensual", "weekly", "monthly", "booyah", "pin", "voucher")

def _c1_cantidades(nombre):
    """Numeros del nombre, incluyendo sumas tipo 100+10."""
    nums = set()
    t = nombre.replace(".", "").replace(",", "")
    for a, b in re.findall(r"(\d+)\s*\+\s*(\d+)", t):
        nums.add(int(a) + int(b))
    nums.update(int(x) for x in re.findall(r"\d+", t))
    return nums

def _c1_es_ff_region(it):
    texto = " ".join(str(it.get(k) or "") for k in ("name", "product_family_name", "product_family_id", "sku")).lower()
    if "free fire" not in texto and "freefire" not in texto.replace(" ", "").replace("-", ""):
        return False
    if any(w in texto for w in _C1_EXCLUIR):
        return False
    if not it.get("requires_target"):
        return False  # buscamos recarga directa al ID, no PIN/gift card
    reg = " ".join(str(it.get(k) or "") for k in ("region", "market", "name", "product_family_name")).upper()
    return C1_REGION in reg

def c1_emparejar(items, paquetes=None):
    """paquete -> item del catalogo. C1_IDS manda; si no, busca Free Fire de la region C1_REGION por cantidad (solo si es unico)."""
    por_id = {str(it.get("product_id")): it for it in (items or [])}
    fijos = _c1_ids_env()
    res = {}
    candidatos = [it for it in (items or []) if _c1_es_ff_region(it)]
    for n in (paquetes or C1_PAQUETES):
        if n in fijos:
            res[n] = por_id.get(fijos[n]) or {"product_id": fijos[n]}
            continue
        hits = [it for it in candidatos if n in _c1_cantidades(str(it.get("name") or ""))]
        if len(hits) == 1:
            res[n] = hits[0]
        elif len(hits) > 1:
            print(f"[TCG CO] paquete {n}: {len(hits)} productos posibles, fija C1_IDS", flush=True)
    return res

def c1_productos_con_precio():
    """Paquetes TCG CO que se pueden comprar ahora (con product_id). Precio = PRECIOS_CO (fijo).
    Si el costo vivo (o de respaldo) es >= precio, el paquete se bloquea y se avisa al Admin."""
    items = c1_catalogo()
    mapa = c1_emparejar(items)
    productos = []
    for n in C1_PAQUETES:
        it = mapa.get(n)
        if not it or not it.get("product_id"):
            continue
        if it.get("in_stock") is False:
            continue
        costo = C1_COSTOS[n]
        try:
            if it.get("reseller_price") not in (None, ""):
                costo = str(Decimal(str(it["reseller_price"])))
        except Exception:
            pass
        precio = precio_venta(PRECIOS_CO, n)
        if Decimal(str(costo)) >= Decimal(str(precio)):
            avisar_paquete_bloqueado("TCG CO", n, costo, precio)
            continue
        productos.append({
            "paquete": n, "nombre": f"{n} Diamantes", "costo": costo,
            "precio": precio, "product_id": str(it["product_id"]),
            "requires_target": it.get("requires_target", True),
            "target_schema": it.get("target_schema") or [], "target_fields": it.get("target_fields") or [],
        })
    return productos

# v15: se agregan las claves de nombre de usuario (Roblox). Solo cuentan si el producto declara esa clave.
_C1_CLAVES_ID = ("player_id", "playerid", "user_id", "userid", "uid", "id", "game_id", "gameid", "account_id", "id_jugador",
                 "username", "user_name", "usuario", "roblox_username")

def c1_target(p, id_jugador, region=None):
    """(target_payload, campos_que_faltan). Lee target_schema del producto; no inventa campos."""
    schema = list(p.get("target_schema") or [])
    if not schema:
        schema = [{"key": k, "type": "text"} for k in (p.get("target_fields") or [])]
    if not schema:
        if p.get("requires_target") is False:
            return None, []
        return {"player_id": id_jugador}, []  # sin catalogo: forma de la doc (si falta algo se rechaza sin cobrar)
    payload, faltan = {}, []
    for f in schema:
        key = str(f.get("key") or "")
        tipo = str(f.get("type") or "text").lower()
        ops = f.get("options") or []
        if tipo == "select":
            if len(ops) == 1:
                payload[key] = ops[0].get("value")
                continue
            region_ops = [o for o in ops if (region or C1_REGION) in f"{o.get('value', '')} {o.get('label', '')}".upper()]
            if len(region_ops) == 1:
                payload[key] = region_ops[0].get("value")
                continue
            faltan.append(f.get("label") or key)
        elif _norm_clave(key) in [_norm_clave(k) for k in _C1_CLAVES_ID]:
            payload[key] = id_jugador
        else:
            faltan.append(f.get("label") or key)
    return payload, faltan

def c1_validar(p, payload):
    """('valid'|'invalid'|'unverified'|None, nombre). Solo informativo."""
    if not C1_NAME_CHECK or payload is None:
        return None, None
    try:
        st, d = c1_post("/player/validate", {"product_id": p["product_id"], "target_payload": payload}, timeout=15)
    except Exception:
        return None, None
    if st != 200 or not isinstance(d, dict):
        return None, None
    estado = str(d.get("status") or "").lower()
    nombre = (d.get("player") or {}).get("name") if isinstance(d.get("player"), dict) else None
    return estado or None, nombre

# ---- pedidos ----
def c1_pedido(resp):
    if isinstance(resp, dict) and isinstance(resp.get("order"), dict):
        return resp["order"]
    return resp if isinstance(resp, dict) else {}

def c1_clasificar(orden):
    """Estado en mayusculas; una linea 'refunded' en un pedido completado cuenta como REFUNDED."""
    estado = str(orden.get("status") or "").upper()
    lineas = orden.get("items") if isinstance(orden.get("items"), list) else []
    if estado in C1_EXITO and lineas and all(str(l.get("status") or "").lower() == "refunded" for l in lineas):
        return "REFUNDED"
    if estado in C1_EXITO and isinstance(orden.get("refund"), dict) and orden["refund"].get("scope") == "full" \
            and orden["refund"].get("refunded"):
        return "REFUNDED"
    return estado

def c1_motivo(orden):
    f = orden.get("failure")
    if not isinstance(f, dict):
        for l in orden.get("items") or []:
            if isinstance(l, dict) and isinstance(l.get("failure"), dict):
                f = l["failure"]
                break
    if not isinstance(f, dict):
        return ""
    return str(f.get("message_es") or f.get("message") or f.get("code") or "")

def c1_consultar(ref):
    """GET /orders/{id o reference_code}. Devuelve (orden|None)."""
    st, d = c1_get(f"/orders/{ref}", timeout=20)
    c1_log("order-status", st, d)
    return c1_pedido(d) if st == 200 else None

def c1_buscar_por_nota(idem):
    """Si no supimos el reference_code (sin respuesta al crear), lo buscamos por la nota = idempotency key."""
    st, d = c1_get("/orders?limit=50", timeout=20)
    if st != 200:
        return None
    for o in d.get("orders") or []:
        if isinstance(o, dict) and o.get("reseller_note") == idem:
            return o
    return None

def c1_crear(p, payload, idem):
    """POST /orders con reintentos SEGUROS (misma Idempotency-Key). (status, resp) o (None, None) si nunca respondio."""
    linea = {"catalog_item_id": p["product_id"], "quantity": 1}
    if payload is not None:
        linea["target_payload"] = payload
    cuerpo = {"items": [linea], "note": idem}
    ultimo = (None, None)
    for intento in range(3):
        try:
            st, d = c1_post("/orders", cuerpo, idem=idem, timeout=30)
            c1_log("order-create", st, d)
            ultimo = (st, d)
            if st < 500:
                return st, d
        except Exception as e:
            print(f"[TCG CO] order-create sin respuesta (intento {intento + 1}): {e}", flush=True)
        time.sleep(2)
    return ultimo

def c1_activo_para(usuario, es_admin):
    if es_admin:
        return True
    return not C1_SOLO_ADMIN and ve_mayoristas(usuario, es_admin)

def no_disponible(chat_id, usuario, es_admin):
    """Opcion no permitida para el perfil: aviso amable + menu (sin nombrar mayoristas)."""
    sesion = sesiones.get(chat_id, {})
    if sesion.get("paso") != "procesando":
        sesiones[chat_id] = {"paso": "menu", "usuario": usuario, "es_admin": es_admin}
    enviar(chat_id, NO_DISPONIBLE)
    return volver_menu(chat_id, sesiones[chat_id])

def webhook_c1(chat_id, texto, sesion, paso, usuario, es_admin):
    """Devuelve la respuesta si el mensaje es de TCG CO, o None para seguir con los demas."""
    partes = texto.split()
    cmd = partes[0] if partes else ""
    if not (cmd in C1_CMD + C1_SALDO + C1_ESTADO + C1_CATALOGO or paso.startswith("c1_")):
        return None
    if not c1_activo_para(usuario, es_admin):
        return no_disponible(chat_id, usuario, es_admin)
    if not C1_API_KEY:
        enviar(chat_id, "TCG CO no esta configurado (falta C1_API_KEY en Render).")
        sesiones[chat_id]["paso"] = "menu"
        return {"status": "ok"}

    if texto in C1_CMD:
        productos = c1_productos_con_precio()
        if not productos:
            enviar(chat_id, "TCG CO: no pude cargar los paquetes de Free Fire del catalogo de Central One.\n"
                            "Revisa con /tcgcocatalogo o fija C1_IDS en Render.")
            return {"status": "ok"}
        sesiones[chat_id]["c1_productos"] = productos
        sesiones[chat_id]["paso"] = "c1_elegir"
        enviar(chat_id, "TCG CO\nElige el monto:", botones([etiqueta_precio(p) for p in productos]))
        return {"status": "ok"}

    if cmd in C1_SALDO and es_admin:
        try:
            st, d = c1_get("/balance", timeout=20)
            if st == 200:
                enviar(chat_id, f"Saldo TCG CO: ${d.get('available_balance')} disponible\n"
                                f"Retenido: ${d.get('held_balance')} | Total: ${d.get('total_balance')}")
            else:
                enviar(chat_id, f"Error TCG CO: {c1_error(d)[1]}")
        except Exception:
            enviar(chat_id, "No se pudo consultar el saldo de TCG CO.")
        return {"status": "ok"}

    if cmd in C1_CATALOGO and es_admin:
        return c1_mostrar_catalogo(chat_id)

    if cmd in C1_ESTADO:
        if len(partes) < 2:
            sesiones[chat_id]["paso"] = "c1_estado_pedir"
            enviar(chat_id, "Escribe el numero de pedido TCG CO:", teclado_menu())
            return {"status": "ok"}
        return c1_estado(chat_id, partes[1])

    if paso == "c1_estado_pedir":
        sesiones[chat_id]["paso"] = "menu"
        return c1_estado(chat_id, texto.strip())

    if paso == "c1_elegir":
        productos = sesion.get("c1_productos", [])
        producto = next((p for p in productos if etiqueta_precio(p) == texto), None)
        if not producto:
            enviar(chat_id, "Elige una opcion valida.", botones([etiqueta_precio(p) for p in productos]))
            return {"status": "ok"}
        if cobra_saldo(usuario, es_admin):
            u = sb_get_usuario(usuario)
            if float(u["saldo"]) <= 0 or producto["precio"] > float(u["saldo"]):
                enviar(chat_id, f"Saldo insuficiente. Tu saldo: ${u['saldo']}")
                sesiones[chat_id]["paso"] = "menu"
                return {"status": "ok"}
        _, faltan = c1_target(producto, "0")
        if faltan:
            enviar(chat_id, f"Este paquete pide datos que el bot no maneja: {', '.join(map(str, faltan))}.\nUsa el portal de Central One.")
            sesiones[chat_id]["paso"] = "menu"
            return {"status": "ok"}
        sesiones[chat_id]["c1_producto"] = producto
        sesiones[chat_id]["paso"] = "c1_pedir_id"
        enviar(chat_id, f"{C1_PREFIJO}{etiqueta_precio(producto)}\n\nEscribe el ID del jugador en Free Fire:", teclado_menu())
        return {"status": "ok"}

    if paso == "c1_pedir_id":
        p = sesion["c1_producto"]
        payload, _ = c1_target(p, texto)
        estado_id, nombre = c1_validar(p, payload)
        if estado_id == "valid" and nombre:
            linea = f"Jugador (verificar): {nombre}"
        elif estado_id == "invalid":
            linea = "⚠️ Central One dice que este ID NO existe en esta region. Si confirmas, la recarga fallara y se te devuelve el saldo."
        else:
            linea = "Nombre: no disponible"
        sesiones[chat_id]["c1_id_jugador"] = texto
        sesiones[chat_id]["c1_nombre"] = nombre if estado_id == "valid" else None
        sesiones[chat_id]["paso"] = "c1_confirmar"
        enviar(chat_id,
            f"Confirma la recarga TCG CO:\n\n"
            f"ID: {texto}\n"
            f"{linea}\n"
            f"{p['nombre']}\n"
            f"${p['precio']:.2f}\n\n"
            f"Confirmas?",
            botones(["Confirmar", "Cancelar"])
        )
        return {"status": "ok"}

    if paso == "c1_confirmar":
        if texto != "Confirmar":
            sesiones[chat_id]["paso"] = "menu"
            enviar(chat_id, "Recarga cancelada.")
            return {"status": "ok"}
        sesiones[chat_id]["paso"] = "procesando"
        with candado_usuario(usuario):
            return confirmar_c1(chat_id, usuario, es_admin, sesion)

    return None

def c1_mostrar_catalogo(chat_id):
    items = c1_catalogo(forzar=True)
    if items is None:
        enviar(chat_id, "No se pudo leer el catalogo de TCG CO.")
        return {"status": "ok"}
    ff = [it for it in items if "free fire" in str(it.get("name") or "").lower() or "freefire" in str(it.get("sku") or "").lower().replace("-", "")]
    mapa = c1_emparejar(items)
    lineas = [f"Free Fire en tu catalogo TCG CO ({len(ff)}):"]
    for it in ff[:40]:
        lineas.append(f"- {it.get('name')} | {it.get('region') or it.get('market')} | ${it.get('reseller_price')} | "
                      f"{'stock' if it.get('in_stock') else 'agotado'} | {it.get('product_id')}")
    lineas.append("\nPaquetes del bot (costo -> venta = ganancia):")
    for n in C1_PAQUETES:
        it = mapa.get(n)
        if not it:
            lineas.append(f"{n}: NO ENCONTRADO")
            continue
        costo = it.get("reseller_price") if it.get("reseller_price") not in (None, "") else C1_COSTOS[n]
        lineas.append(f"{n}: {it.get('name', it.get('product_id'))} | {it.get('region') or it.get('market') or 'sin region'}\n   " + linea_ganancia(costo, precio_venta(PRECIOS_CO, n)))
    enviar(chat_id, "\n".join(lineas)[:4000])
    return {"status": "ok"}

def confirmar_c1(chat_id, usuario, es_admin, sesion):
    p = sesion["c1_producto"]
    id_jugador = sesion["c1_id_jugador"]
    cobra = cobra_saldo(usuario, es_admin)
    if cobra:
        u = sb_get_usuario(usuario)
        if float(u["saldo"]) <= 0 or p["precio"] > float(u["saldo"]):
            enviar(chat_id, f"Saldo insuficiente. Tu saldo: ${u['saldo']}")
            sesiones[chat_id]["paso"] = "menu"
            return {"status": "ok"}
        try:
            nuevo = sb_descontar_saldo(usuario, p["precio"])
        except Exception:
            nuevo = None
        if nuevo is None:
            enviar(chat_id, "Saldo insuficiente o no se pudo cobrar. Recarga cancelada.")
            sesiones[chat_id]["paso"] = "menu"
            return {"status": "ok"}

    def devolver():
        if cobra:
            try:
                sb_recargar_saldo(usuario, p["precio"])
            except Exception as e:
                print(f"[TCG CO] FALLO la devolucion a {usuario} ${p['precio']}: {e}", flush=True)
                _avisar_admin(f"Revisar: no se pudo devolver ${p['precio']:.2f} a {usuario} (TCG CO).")

    def saldo_restante():
        if not cobra:
            return "-"
        return _saldo_de(usuario)

    idem = "co-" + uuid.uuid4().hex
    ref_corta = idem[3:11]
    c1_refs_cortos[ref_corta] = idem
    payload, _ = c1_target(p, id_jugador)
    enviar(chat_id, "Procesando recarga TCG CO...")
    st, resp = c1_crear(p, payload, idem)

    if st is None or st >= 500:
        # No sabemos si entro: el cobro se mantiene y el vigilante lo busca por la nota (= idempotency key)
        sb_guardar_recarga(usuario, f"{C1_PREFIJO}{p['nombre']} (sin confirmar)", p["precio"], id_jugador, ref_corta)
        vigilado = sb_pend_crear(chat_id, usuario, None, None, idem, ref_corta, p, cobra, id_jugador, "co")
        sesiones[chat_id]["paso"] = "menu"
        aviso = "\nTe aviso por aqui cuando se confirme." if vigilado else ""
        enviar(chat_id, f"TCG CO no respondio. Ref: {ref_corta}\nRevisa con /tcgcoestado {ref_corta} antes de reintentar.\n"
                        f"Tu saldo restante: ${saldo_restante()}{aviso}")
        return {"status": "ok"}

    orden = c1_pedido(resp)
    if st not in (200, 201) or not orden.get("id"):
        devolver()
        sesiones[chat_id]["paso"] = "menu"
        enviar(chat_id, f"Error TCG CO: {c1_error(resp)[1]}\nNo se cobro. Tu saldo restante: ${saldo_restante()}")
        return {"status": "ok"}

    oid = orden.get("id")
    pedido = orden.get("reference_code") or oid
    estado = c1_clasificar(orden)
    intentos = 0
    while estado in C1_PEND and intentos < 5:
        time.sleep(3)
        intentos += 1
        try:
            o2 = c1_consultar(oid)
            if o2:
                orden = o2
                estado = c1_clasificar(o2) or estado
                pedido = o2.get("reference_code") or pedido
        except Exception:
            pass

    sesiones[chat_id]["tcgco_ultimo"] = {"pedido": pedido, "id": oid, "idem": idem}
    if estado in C1_FALLO:
        devolver()
        motivo = c1_motivo(orden)
        enviar(chat_id, f"Pedido TCG CO #{pedido} fallido ({estado}).{(' ' + motivo) if motivo else ''}\nNo se cobro.\n"
                        f"Tu saldo restante: ${saldo_restante()}")
        sesiones[chat_id]["paso"] = "menu"
        return {"status": "ok"}

    sb_guardar_recarga(usuario, f"{C1_PREFIJO}{p['nombre']}" + (" (PARCIAL)" if estado in C1_PARCIAL else ""),
                       p["precio"], id_jugador, pedido)
    if estado in C1_EXITO:
        enviar(chat_id,
            f"Recarga TCG CO exitosa!\n\n"
            f"Jugador: {sesion.get('c1_nombre') or id_jugador}\n"
            f"{p['nombre']}\n"
            f"Pedido #: {pedido}\n"
            f"Tu saldo restante: ${saldo_restante()}\n"
            f"Operador: {usuario}"
        )
    elif estado in C1_PARCIAL:
        _c1_aviso_parcial(chat_id, usuario, p["nombre"], id_jugador, pedido, saldo_restante())
    else:
        vigilado = sb_pend_crear(chat_id, usuario, None, None, idem, pedido, p, cobra, id_jugador, "co")
        aviso = "\nTe aviso por aqui cuando termine." if vigilado else ""
        enviar(chat_id,
            f"Pedido TCG CO en proceso.\n\n"
            f"{p['nombre']} | ID: {id_jugador}\n"
            f"Pedido #{pedido}\n"
            f"Tu saldo restante: ${saldo_restante()}\n\n"
            f"Consulta luego con:\n/tcgcoestado {pedido}{aviso}"
        )
    sesiones[chat_id]["paso"] = "menu"
    return {"status": "ok"}

def _c1_aviso_parcial(chat_id, usuario, producto, id_jugador, pedido, saldo):
    enviar(chat_id,
        f"Pedido TCG CO #{pedido} entregado en parte (partially_completed).\n\n"
        f"{producto} | ID: {id_jugador}\n"
        f"No se devolvio saldo; el admin lo va a revisar.\n"
        f"Tu saldo: ${saldo}")
    if not (ADMIN_CHAT_ID and str(ADMIN_CHAT_ID) == str(chat_id)):
        _avisar_admin(f"Revisar TCG CO: pedido #{pedido} entregado en parte (partially_completed).\n"
                      f"Usuario: {usuario} | {producto} | ID: {id_jugador}. No se devolvio saldo.")

def c1_estado(chat_id, ref):
    ref = ref.lstrip("#").strip()
    try:
        idem = c1_refs_cortos.get(ref) or (ref if ref.startswith(("c1-", "co-", "cl-", "bs-")) else None)
        orden = c1_buscar_por_nota(idem) if idem else c1_consultar(ref)
        if orden and idem and orden.get("id"):
            orden = c1_consultar(orden["id"]) or orden
        if not orden:
            enviar(chat_id, f"Pedido TCG CO #{ref} no encontrado.")
            return {"status": "ok"}
        motivo = c1_motivo(orden)
        enviar(chat_id, f"Pedido TCG CO #{orden.get('reference_code') or ref}\nEstado: {c1_clasificar(orden) or 'desconocido'}"
                        + (f"\nMotivo: {motivo}" if motivo else ""))
    except Exception:
        enviar(chat_id, "No se pudo consultar el estado en TCG CO.")
    return {"status": "ok"}

# ---- vigilante TCG CO ----
def es_fila_c1(fila):
    t = str(fila.get("tipo") or "")
    ref = str(fila.get("client_ref") or "")
    return t in ("c1", "co", "cli") or ref.startswith(("c1-", "co-", "cl-", "bs-"))

def _c1_toca_revisar(fila):
    """Docs: sondear cada 30 s los primeros 5 min y despues cada 5 min."""
    from datetime import timedelta
    ahora = ahora_utc()
    if ahora - _creado_dt(fila) <= timedelta(minutes=5) or not fila.get("revisado"):
        return True
    try:
        rev = datetime.fromisoformat(str(fila["revisado"]).replace("Z", "+00:00"))
        return ahora - rev >= timedelta(minutes=5)
    except Exception:
        return True

def vigilar_fila_c1(fila):
    if not C1_API_KEY:
        return _vencido_manual(fila, "TCG CO")
    if not _c1_toca_revisar(fila):
        return None
    if es_fila_cli(fila):
        return vigilar_fila_cli(fila)
    fid = fila["id"]
    if not sb_pend_cambiar(fid, "pendiente", {"estado": "revisando", "revisado": ahora_utc().strftime("%Y-%m-%dT%H:%M:%SZ")}):
        return None
    idem, ref = fila.get("client_ref"), fila.get("pedido_ref")
    sin_ref = ref == str(idem or "")[3:11]
    orden = None
    try:
        if sin_ref:
            o = c1_buscar_por_nota(idem)
            orden = (c1_consultar(o["id"]) or o) if o and o.get("id") else None
        else:
            orden = c1_consultar(ref)
            if not orden:  # respaldo: buscar por la nota (= idempotency key) y consultar por UUID
                o = c1_buscar_por_nota(idem)
                orden = (c1_consultar(o["id"]) or o) if o and o.get("id") else None
    except Exception:
        orden = None
    estado = c1_clasificar(orden) if orden else ""
    pedido = (orden or {}).get("reference_code") or ref
    chat_id, usuario = fila["chat_id"], fila["usuario"]
    monto = float(fila.get("monto") or 0)
    linea = f"{fila['producto']} | ID: {fila.get('id_jugador')}"

    if estado in C1_EXITO:
        if sb_pend_cambiar(fid, "revisando", {"estado": "completado"}):
            sb_marcar_recarga(usuario, ref, {"producto": f"{C1_PREFIJO}{fila['producto']}", "pedido_id": pedido})
            saldo = _saldo_de(usuario) if fila.get("cobrado") else "-"
            enviar(chat_id, f"Recarga TCG CO completada\n\n{fila['producto']}\nID: {fila.get('id_jugador')}\nPedido #{pedido}\nTu saldo: ${saldo}")
        return "completado"

    if estado in C1_PARCIAL:
        if sb_pend_cambiar(fid, "revisando", {"estado": "parcial"}):
            sb_marcar_recarga(usuario, ref, {"producto": f"{C1_PREFIJO}{fila['producto']} (PARCIAL)", "pedido_id": pedido})
            saldo = _saldo_de(usuario) if fila.get("cobrado") else "-"
            _c1_aviso_parcial(chat_id, usuario, fila["producto"], fila.get("id_jugador"), pedido, saldo)
        return "parcial"

    if estado in C1_FALLO:
        if sb_pend_cambiar(fid, "revisando", {"estado": "reembolsado"}):
            sb_marcar_recarga(usuario, ref, {"producto": f"{C1_PREFIJO}{fila['producto']} (REEMBOLSADO)", "monto": 0, "pedido_id": pedido})
            motivo = c1_motivo(orden)
            extra = f"\n{motivo}" if motivo else ""
            if fila.get("cobrado"):
                try:
                    sb_recargar_saldo(usuario, monto)
                    enviar(chat_id, f"Pedido TCG CO #{pedido} fallido ({estado}).{extra}\n\n{linea}\n"
                                    f"Se te devolvieron ${monto:.2f}\nTu saldo: ${_saldo_de(usuario)}")
                except Exception as e:
                    print(f"[TCG CO WATCH] FALLO el reembolso de {usuario} ${monto} pedido {pedido}: {e}", flush=True)
                    _avisar_admin(f"Revisar: no se pudo devolver ${monto:.2f} a {usuario} (pedido TCG CO #{pedido}).")
            else:
                enviar(chat_id, f"Pedido TCG CO #{pedido} fallido ({estado}).{extra}\n{linea}\nNo se cobro saldo.")
        return "reembolsado"

    vencido = (ahora_utc() - _creado_dt(fila)).total_seconds() > TCG_MAX_HORAS * 3600
    if vencido:
        if sb_pend_cambiar(fid, "revisando", {"estado": "revision_manual"}):
            _avisar_admin(
                f"Revision manual TCG CO: pedido #{pedido} lleva mas de {TCG_MAX_HORAS}h sin terminar.\n"
                f"Usuario: {usuario} | {linea}\n"
                f"Monto: ${monto:.2f} ({'cobrado' if fila.get('cobrado') else 'no cobrado'}). El cobro se mantiene.")
        return "revision_manual"
    sb_pend_cambiar(fid, "revisando", {"estado": "pendiente", "intentos": int(fila.get("intentos") or 0) + 1})
    return None


# =====================================================================
# ===== CLIENTES (perfil 'cliente') -> /recargar despachado por Central One =====
# El cliente ve y paga EXACTAMENTE lo mismo que con TiendaGift (PRODUCTOS, precio oficial),
# pero el pedido sale por Central One (mas barato). Nunca se le nombra al mayorista.
# CLIENTE_PROVEEDOR=co (defecto) | tienda  -> 'tienda' vuelve todo a TiendaGift sin tocar codigo.
# Locales y Admin: /recargar sigue por TiendaGift.
# =====================================================================
CLI_PREFIJO = "[CLI CO] "      # prefijo en recargas.producto (solo lo ve el Admin)
CLI_TIPO = "cli"               # pendientes_tcg.tipo
# id de producto TiendaGift -> diamantes en Central One. Lo que no esta aqui (tarjetas, pase) va por TiendaGift.
# 220 (200+20) se usa solo si Central One tiene ese paquete en su catalogo (o en C1_IDS); si no, TiendaGift.
CLI_PAQUETES = {1: 110, 127: 220, 2: 341, 3: 572, 4: 1166, 5: 2398, 6: 6160}
# Errores 4xx de Central One: el pedido NO se creo -> seguro pasar a TiendaGift
CLI_4XX_RESPALDO = ("insufficient_balance", "insufficient_stock", "rate_limited", "invalid_api_key",
                    "insufficient_scope", "not_found", "invalid_request", "forbidden", "ip_not_allowed")

def cliente_proveedor():
    """Se lee en cada pedido (en Render, cambiar la variable reinicia el bot)."""
    v = str(os.environ.get("CLIENTE_PROVEEDOR") or "co").strip().lower()
    return "tienda" if v in ("tienda", "tiendagift", "tg", "0", "off", "no") else "co"

def es_cliente(usuario, es_admin):
    return not es_admin and perfil_usuario(usuario) == PERFIL_CLIENTE

def ref_cliente(pedido):
    """Numero de pedido para mostrar al cliente, sin el prefijo del mayorista."""
    return re.sub(r"^CO-(ORD-)?", "", str(pedido if pedido is not None else ""), flags=re.I)

def producto_cliente(producto):
    """Nombre del producto para el cliente, sin el prefijo [..] del proveedor."""
    return re.sub(r"^\[[^\]]*\]\s*", "", str(producto or ""))

_NOMBRES_MAYORISTA = re.compile(r"central\s*one(\s*global)?|centraloneglobal|tcg\s*co\b|CO-ORD-", re.I)

def _neutro(texto):
    return _NOMBRES_MAYORISTA.sub("", str(texto or "")).strip()

_avisos_cli = {}

def _avisar_admin_cli(clave, texto, cada_seg=3600):
    """Aviso al Admin como mucho una vez por hora por motivo (no llenar el chat)."""
    ahora = time.time()
    if ahora - _avisos_cli.get(clave, -1e9) < cada_seg:
        return
    _avisos_cli[clave] = ahora
    _avisar_admin(texto)

def cli_co_producto(p):
    """(producto Central One listo para pedir, None) o (None, motivo) para despachar por TiendaGift."""
    n = CLI_PAQUETES.get(p.get("id"))
    if not n:
        return None, "sin_equivalente"
    it = c1_emparejar(c1_catalogo(), [n]).get(n)
    if not it or not it.get("product_id"):
        return None, "no_encontrado"
    if it.get("in_stock") is False:
        return None, "agotado"
    costo = C1_COSTOS.get(n)
    try:
        if it.get("reseller_price") not in (None, ""):
            costo = str(Decimal(str(it["reseller_price"])))
    except Exception:
        pass
    if costo is None:
        return None, "sin_costo"
    precio = float(p["precio"])
    if Decimal(str(costo)) >= Decimal(str(precio)):
        clave = ("cli", n, str(costo))
        if clave not in _avisos_perdida:
            _avisos_perdida.add(clave)
            _avisar_admin(f"⚠️ Clientes: {p['nombre']} se despacha por TiendaGift porque el costo en TCG CO "
                          f"(${costo}) es igual o mayor que el precio oficial (${precio:.2f}).")
        print(f"[CLI CO] {p['nombre']}: costo ${costo} >= ${precio:.2f}; va por TiendaGift", flush=True)
        return None, "costo"
    prod = {"paquete": n, "nombre": p["nombre"], "costo": costo, "precio": p["precio"], "tienda_id": p["id"],
            "product_id": str(it["product_id"]), "requires_target": it.get("requires_target", True),
            "target_schema": it.get("target_schema") or [], "target_fields": it.get("target_fields") or []}
    if c1_target(prod, "0")[1]:
        return None, "datos"
    return prod, None

def confirmar_recargar(chat_id, usuario, es_admin, p, id_jugador):
    """/recargar confirmado: cliente -> Central One (si se puede); los demas -> TiendaGift."""
    if not es_cliente(usuario, es_admin) or cliente_proveedor() != "co" or not C1_API_KEY:
        return confirmar_tienda(chat_id, usuario, es_admin, p, id_jugador)
    try:
        cp, motivo = cli_co_producto(p)
    except Exception as e:
        cp, motivo = None, f"error {e}"
    if not cp:
        print(f"[CLI CO] {p['nombre']} por TiendaGift ({motivo})", flush=True)
        return confirmar_tienda(chat_id, usuario, es_admin, p, id_jugador)
    return confirmar_cliente_co(chat_id, usuario, es_admin, p, cp, id_jugador)

_ERRORES_CONEXION = ("newconnectionerror", "failed to establish", "name or service not known", "nameresolution",
                     "temporary failure in name resolution", "connection refused", "no route to host")

def _solo_conexion(e):
    """True si la peticion NUNCA llego a Central One (no se pudo abrir la conexion)."""
    if isinstance(e, requests.exceptions.ConnectTimeout):
        return True
    if isinstance(e, requests.exceptions.ConnectionError) and not isinstance(e, requests.exceptions.ReadTimeout):
        return any(x in str(e).lower() for x in _ERRORES_CONEXION)
    return False

def cli_c1_crear(cp, payload, idem):
    """Como c1_crear (misma Idempotency-Key, reintenta solo 5xx/sin respuesta).
    Devuelve (status, resp, nunca_llego). nunca_llego=True solo si todos los intentos fallaron al conectar."""
    linea = {"catalog_item_id": cp["product_id"], "quantity": 1}
    if payload is not None:
        linea["target_payload"] = payload
    cuerpo = {"items": [linea], "note": idem}
    ultimo, nunca_llego = (None, None), True
    for intento in range(3):
        try:
            st, d = c1_post("/orders", cuerpo, idem=idem, timeout=30)
            c1_log("cli-order-create", st, d)
            ultimo, nunca_llego = (st, d), False
            if st < 500:
                return st, d, False
        except Exception as e:
            if not _solo_conexion(e):
                nunca_llego = False
            print(f"[CLI CO] order-create sin respuesta (intento {intento + 1}): {e}", flush=True)
        time.sleep(2)
    return ultimo[0], ultimo[1], nunca_llego

def confirmar_cliente_co(chat_id, usuario, es_admin, p, cp, id_jugador):
    enviar(chat_id, "Procesando recarga...")
    precio = cp["precio"]

    def a_tienda(motivo, aviso_admin=None):
        print(f"[CLI CO] {p['nombre']} por TiendaGift ({motivo})", flush=True)
        if aviso_admin:
            _avisar_admin_cli(motivo, aviso_admin)
        return confirmar_tienda(chat_id, usuario, es_admin, p, id_jugador, aviso=False)

    u = sb_get_usuario(usuario)
    if float(u["saldo"]) <= 0 or float(precio) > float(u["saldo"]):
        enviar(chat_id, f"Saldo insuficiente. Tu saldo: ${u['saldo']}")
        sesiones[chat_id]["paso"] = "menu"
        return {"status": "ok"}
    payload, _ = c1_target(cp, id_jugador)
    estado_id, nombre = c1_validar(cp, payload)
    if estado_id == "invalid":
        # Central One dice que el ID no existe: no gastamos un pedido alla; TiendaGift decide (cobra solo si sale)
        return a_tienda("id_invalido_en_co")
    try:
        nuevo = sb_descontar_saldo(usuario, precio)
    except Exception:
        nuevo = None
    if nuevo is None:
        enviar(chat_id, "Saldo insuficiente o no se pudo cobrar. Recarga cancelada.")
        sesiones[chat_id]["paso"] = "menu"
        return {"status": "ok"}

    def devolver():
        try:
            sb_recargar_saldo(usuario, precio)
            return True
        except Exception as e:
            print(f"[CLI CO] FALLO la devolucion a {usuario} ${precio}: {e}", flush=True)
            _avisar_admin(f"Revisar: no se pudo devolver ${float(precio):.2f} a {usuario} (cliente, TCG CO).")
            return False

    idem = "cl-" + uuid.uuid4().hex
    ref_corta = idem[3:11]
    c1_refs_cortos[ref_corta] = idem
    st, resp, nunca_llego = cli_c1_crear(cp, payload, idem)

    if st is None and nunca_llego:
        # Ni siquiera se pudo conectar: seguro que no hay pedido en Central One
        if not devolver():
            enviar(chat_id, "Error: no se pudo procesar la recarga. El admin la va a revisar.")
            sesiones[chat_id]["paso"] = "menu"
            return {"status": "ok"}
        return a_tienda("co_sin_conexion", "⚠️ Clientes: TCG CO no responde (sin conexion). Los pedidos de clientes "
                                           "se estan despachando por TiendaGift.")

    if st is None or st >= 500:
        # Puede haber entrado: el cobro se mantiene y el vigilante lo busca por la nota (= idempotency key)
        sb_guardar_recarga(usuario, f"{CLI_PREFIJO}{p['nombre']} (sin confirmar)", precio, id_jugador, ref_corta, cp["costo"])
        vigilado = sb_pend_crear(chat_id, usuario, None, None, idem, ref_corta, p, True, id_jugador, CLI_TIPO)
        sesiones[chat_id]["paso"] = "menu"
        _avisar_admin(f"Revisar cliente TCG CO: sin respuesta al crear el pedido (ref {ref_corta}, nota {idem}). "
                      f"{usuario} | {p['nombre']} | ID: {id_jugador}. Cobro retenido; el vigilante lo sigue.")
        enviar(chat_id, f"Tu recarga esta en verificacion. Ref: {ref_corta}\n"
                        f"Tu saldo restante: ${_saldo_de(usuario)}" + ("\nTe aviso por aqui cuando se confirme." if vigilado else ""))
        return {"status": "ok"}

    orden = c1_pedido(resp)
    if st not in (200, 201) or not orden.get("id"):
        code, texto = c1_error(resp)
        if code != "idempotency_key_reused" and 400 <= st < 500:
            # Central One rechazo la solicitud: NO se creo pedido -> seguro pasar a TiendaGift
            if not devolver():
                enviar(chat_id, "Error: no se pudo procesar la recarga. El admin la va a revisar.")
                sesiones[chat_id]["paso"] = "menu"
                return {"status": "ok"}
            aviso = None
            if code in ("insufficient_balance", "invalid_api_key", "insufficient_scope", "forbidden", "ip_not_allowed") or st in (401, 403):
                aviso = f"⚠️ Clientes: TCG CO rechazo el pedido ({code or st}: {texto}). Se despacha por TiendaGift mientras tanto."
            return a_tienda(f"co_{code or st}", aviso)
        devolver()
        sesiones[chat_id]["paso"] = "menu"
        enviar(chat_id, f"Error: no se pudo procesar la recarga.\nNo se cobro. Tu saldo restante: ${_saldo_de(usuario)}")
        return {"status": "ok"}

    oid = orden.get("id")
    pedido = orden.get("reference_code") or oid
    estado = c1_clasificar(orden)
    intentos = 0
    while estado in C1_PEND and intentos < 5:
        time.sleep(3)
        intentos += 1
        try:
            o2 = c1_consultar(oid)
            if o2:
                orden = o2
                estado = c1_clasificar(o2) or estado
                pedido = o2.get("reference_code") or pedido
        except Exception:
            pass

    if estado in C1_FALLO:
        devolver()
        motivo = _neutro(c1_motivo(orden))
        enviar(chat_id, f"Error: la recarga no se pudo completar.{(' ' + motivo) if motivo else ''}\n"
                        f"No se cobro. Tu saldo restante: ${_saldo_de(usuario)}")
        sesiones[chat_id]["paso"] = "menu"
        return {"status": "ok"}

    sb_guardar_recarga(usuario, f"{CLI_PREFIJO}{p['nombre']}" + (" (PARCIAL)" if estado in C1_PARCIAL else ""),
                       precio, id_jugador, pedido, cp["costo"])
    if estado in C1_EXITO:
        enviar(chat_id,
            f"Recarga exitosa!\n\n"
            f"Jugador: {nombre if estado_id == 'valid' and nombre else id_jugador}\n"
            f"{p['nombre']}\n"
            f"Pedido #: {ref_cliente(pedido)}\n"
            f"Tu saldo restante: ${_saldo_de(usuario)}\n"
            f"Operador: {usuario}"
        )
    elif estado in C1_PARCIAL:
        _cli_aviso_parcial(chat_id, usuario, p["nombre"], id_jugador, pedido, _saldo_de(usuario))
    else:
        vigilado = sb_pend_crear(chat_id, usuario, None, None, idem, pedido, p, True, id_jugador, CLI_TIPO)
        enviar(chat_id,
            f"Tu recarga esta en proceso.\n\n"
            f"{p['nombre']} | ID: {id_jugador}\n"
            f"Pedido #{ref_cliente(pedido)}\n"
            f"Tu saldo restante: ${_saldo_de(usuario)}" + ("\n\nTe aviso por aqui cuando termine." if vigilado else ""))
    sesiones[chat_id]["paso"] = "menu"
    return {"status": "ok"}

def _cli_aviso_parcial(chat_id, usuario, producto, id_jugador, pedido, saldo):
    enviar(chat_id,
        f"Tu recarga #{ref_cliente(pedido)} se entrego en parte.\n\n"
        f"{producto} | ID: {id_jugador}\n"
        f"No se devolvio saldo; el admin lo va a revisar.\n"
        f"Tu saldo: ${saldo}")
    _avisar_admin(f"Revisar cliente TCG CO: pedido #{pedido} entregado en parte (partially_completed).\n"
                  f"Usuario: {usuario} | {producto} | ID: {id_jugador}. No se devolvio saldo.")

def es_fila_cli(fila):
    return str(fila.get("tipo") or "") == CLI_TIPO or str(fila.get("client_ref") or "").startswith("cl-")

def vigilar_fila_cli(fila):
    """Vigilante de pedidos de clientes en Central One: mismas reglas que TCG CO, mensajes sin nombrar al mayorista."""
    fid = fila["id"]
    if not sb_pend_cambiar(fid, "pendiente", {"estado": "revisando", "revisado": ahora_utc().strftime("%Y-%m-%dT%H:%M:%SZ")}):
        return None
    idem, ref = fila.get("client_ref"), fila.get("pedido_ref")
    sin_ref = ref == str(idem or "")[3:11]
    orden = None
    try:
        if not sin_ref:
            orden = c1_consultar(ref)
        if not orden:
            o = c1_buscar_por_nota(idem)
            orden = (c1_consultar(o["id"]) or o) if o and o.get("id") else None
    except Exception:
        orden = None
    estado = c1_clasificar(orden) if orden else ""
    pedido = (orden or {}).get("reference_code") or ref
    chat_id, usuario = fila["chat_id"], fila["usuario"]
    monto = float(fila.get("monto") or 0)
    linea = f"{fila['producto']} | ID: {fila.get('id_jugador')}"

    if estado in C1_EXITO:
        if sb_pend_cambiar(fid, "revisando", {"estado": "completado"}):
            sb_marcar_recarga(usuario, ref, {"producto": f"{CLI_PREFIJO}{fila['producto']}", "pedido_id": pedido})
            enviar(chat_id, f"Recarga exitosa!\n\n{fila['producto']}\nID: {fila.get('id_jugador')}\n"
                            f"Pedido #: {ref_cliente(pedido)}\nTu saldo: ${_saldo_de(usuario)}")
        return "completado"

    if estado in C1_PARCIAL:
        if sb_pend_cambiar(fid, "revisando", {"estado": "parcial"}):
            sb_marcar_recarga(usuario, ref, {"producto": f"{CLI_PREFIJO}{fila['producto']} (PARCIAL)", "pedido_id": pedido})
            _cli_aviso_parcial(chat_id, usuario, fila["producto"], fila.get("id_jugador"), pedido, _saldo_de(usuario))
        return "parcial"

    if estado in C1_FALLO:
        if sb_pend_cambiar(fid, "revisando", {"estado": "reembolsado"}):
            sb_marcar_recarga(usuario, ref, {"producto": f"{CLI_PREFIJO}{fila['producto']} (REEMBOLSADO)", "monto": 0, "pedido_id": pedido})
            motivo = _neutro(c1_motivo(orden))
            extra = f"\n{motivo}" if motivo else ""
            if fila.get("cobrado"):
                try:
                    sb_recargar_saldo(usuario, monto)
                    enviar(chat_id, f"Tu recarga #{ref_cliente(pedido)} no se pudo completar.{extra}\n\n{linea}\n"
                                    f"Se te devolvieron ${monto:.2f}\nTu saldo: ${_saldo_de(usuario)}")
                except Exception as e:
                    print(f"[CLI CO WATCH] FALLO el reembolso de {usuario} ${monto} pedido {pedido}: {e}", flush=True)
                    _avisar_admin(f"Revisar: no se pudo devolver ${monto:.2f} a {usuario} (cliente, pedido TCG CO #{pedido}).")
            else:
                enviar(chat_id, f"Tu recarga #{ref_cliente(pedido)} no se pudo completar.{extra}\n{linea}\nNo se cobro saldo.")
        return "reembolsado"

    vencido = (ahora_utc() - _creado_dt(fila)).total_seconds() > TCG_MAX_HORAS * 3600
    if vencido:
        if sb_pend_cambiar(fid, "revisando", {"estado": "revision_manual"}):
            _avisar_admin(
                f"Revision manual cliente TCG CO: pedido #{pedido} (nota {idem}) lleva mas de {TCG_MAX_HORAS}h sin terminar.\n"
                f"Usuario: {usuario} | {linea}\n"
                f"Monto: ${monto:.2f} ({'cobrado' if fila.get('cobrado') else 'no cobrado'}). El cobro se mantiene.")
        return "revision_manual"
    sb_pend_cambiar(fid, "revisando", {"estado": "pendiente", "intentos": int(fila.get("intentos") or 0) + 1})
    return None


# =====================================================================
# ===== BLOOD STRIKE (Central One, region GLOBAL, recarga directa con el ID del jugador) =====
# Visible SOLO para locales y Admin (los clientes reciben "opcion no disponible"). Nunca se nombra al mayorista.
# Orden de la lista: arriba 51 BC + 7 packs de ORO (precios fijos); abajo los DEAL 0.49..9.99
# (precio fijo = valor del DEAL redondeado, p.ej. 0.99 -> 1.00).
# Env: C1_API_KEY (la misma de TCG CO), BS_IDS (JSON {"105": "<uuid>", "0.99": "<uuid>"}), BS_REGION, BS_SOLO_ADMIN=1.
# =====================================================================
BS_SOLO_ADMIN = os.environ.get("BS_SOLO_ADMIN", "0") == "1"   # 1 = solo Admin; defecto: locales + Admin
BS_REGION = os.environ.get("BS_REGION", "GLOBAL").upper()
BS_PREFIJO = "[BS] "
BS_NOMBRE = "Blood Strike"
BS_TIPO = "bs"                       # pendientes_tcg.tipo
BS_CMD = ("/bloodstrike", "/bs")
BS_CATALOGO = ("/bscatalogo",)
BS_DEAL_MARKUP = Decimal("1.15")

# Precios de venta FIJOS (USD) - EDITA AQUI
BS_PRECIOS_FIJOS = {   # clave = paquete
    "51": "0.50",      # 51 BC (va arriba, junto al oro)
    "0.49": "0.50",    # 0.49 DEAL (va con los DEAL)
    "105": "0.85", "320": "2.60", "540": "4.30", "645": "5.15", "1100": "8.60", "2260": "17.20", "5800": "43.00",
    # DEAL: valor redondeado (0.99 -> 1.00)
    "0.99": "1.00", "1.99": "2.00", "2.99": "3.00", "3.99": "4.00", "4.99": "5.00",
    "5.99": "6.00", "6.99": "7.00", "7.99": "8.00", "8.99": "9.00", "9.99": "10.00",
}
BS_ARRIBA = ["51", "105", "320", "540", "645", "1100", "2260", "5800"]   # oro (BC), 51 primero
BS_DEALS = ["0.49", "0.99", "1.99", "2.99", "3.99", "4.99", "5.99", "6.99", "7.99", "8.99", "9.99"]   # costo x 1.15
# Costos de respaldo (4 decimales) si el catalogo no responde - portal 2026-12-09
BS_COSTOS = {
    "51": "0.3915", "105": "0.7149", "320": "2.1417", "540": "3.5686", "645": "4.2977", "1100": "7.1373", "2260": "14.2772", "5800": "35.6889",
    "0.49": "0.3915", "0.99": "0.7626", "1.99": "1.5453", "2.99": "2.3281", "3.99": "3.1108", "4.99": "3.9047",
    "5.99": "4.6258", "6.99": "5.3985", "7.99": "6.1913", "8.99": "7.0256", "9.99": "7.7982",
}
BS_EXCLUIR = re.compile(r"\b(lucky|chest|skin|pase|pass|passes|membresia|membership|member|mensual|semanal|weekly|monthly|"
                        r"card|tarjeta|pin|voucher)\b", re.I)

def bs_es_deal(clave):
    return "." in clave

def bs_nombre_corto(clave):
    return f"{clave} DEAL" if bs_es_deal(clave) else f"{clave} Oro"

def bs_precio_deal(costo):
    return float((Decimal(str(costo)) * BS_DEAL_MARKUP).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

def bs_precio(clave, costo):
    """Precio de venta: fijo (oro y DEAL) o costo x 1.15 (resto de DEAL)."""
    if clave in BS_PRECIOS_FIJOS:
        return precio_venta(BS_PRECIOS_FIJOS, clave)
    return bs_precio_deal(costo)

def _bs_ids_env():
    try:
        d = json.loads(os.environ.get("BS_IDS") or "{}")
        return {str(k).strip(): str(v) for k, v in d.items() if v}
    except Exception:
        print("[BS] BS_IDS no es un JSON valido; se ignora", flush=True)
        return {}

def _bs_numeros(nombre):
    t = re.sub(r"(?<=\d),(?=\d{3})", "", str(nombre))
    return [int(x) for x in re.findall(r"(?<![\d.])\d+(?![\d.])", t)]

def _bs_decimales(nombre):
    return [Decimal(x) for x in re.findall(r"\d+\.\d+", str(nombre))]

def _bs_es_item(it):
    fam = " ".join(str(it.get(k) or "") for k in ("name", "product_family_name", "product_family_id", "sku")).lower()
    if "bloodstrike" not in re.sub(r"[\s\-_]", "", fam):
        return False
    if not it.get("requires_target"):
        return False
    if BS_EXCLUIR.search(str(it.get("name") or "")):
        return False
    reg = " ".join(str(it.get(k) or "") for k in ("region", "market")).upper().strip()
    if reg and BS_REGION not in reg.split():
        return False
    # nombre con region entre parentesis, p.ej. "Blood Strike (MENA)": solo vale si es la region elegida
    for m in re.findall(r"\(([^)]*)\)", str(it.get("name") or "")):
        if BS_REGION not in m.upper():
            return False
    return True

def bs_emparejar(items, claves=None):
    """clave -> item del catalogo. BS_IDS manda; si no, busca por nombre (solo si el candidato es unico)."""
    por_id = {str(it.get("product_id")): it for it in (items or [])}
    fijos = _bs_ids_env()
    candidatos = [it for it in (items or []) if _bs_es_item(it)]
    res = {}
    for clave in (claves or (BS_ARRIBA + BS_DEALS)):
        if clave in fijos:
            res[clave] = por_id.get(fijos[clave]) or {"product_id": fijos[clave]}
            continue
        hits = []
        if bs_es_deal(clave):
            for it in candidatos:
                nom = str(it.get("name") or "")
                if re.search(r"\bdeal\b", nom, re.I) and Decimal(clave) in _bs_decimales(nom):
                    hits.append(it)
        else:
            n = int(clave)
            for it in candidatos:
                nom = str(it.get("name") or "")
                if re.search(r"\bdeal\b", nom, re.I):
                    continue
                nums = _bs_numeros(nom)
                if n in nums:
                    hits.append(it)
            if len(hits) > 1:
                hits = [it for it in hits if (_bs_numeros(it.get("name"))[:1] == [n])]
            if len(hits) > 1:
                # preferir el nombre exacto "... N BC" / "N Gold" / "N Oro" (sin extras)
                exactos = [it for it in hits if re.search(rf"(?<![\d.]){n}\s*(bc|gold|oro)\s*$", str(it.get("name") or ""), re.I)]
                if exactos:
                    hits = exactos
        if len(hits) == 1:
            res[clave] = hits[0]
        elif len(hits) > 1:
            print(f"[BS] paquete {clave}: {len(hits)} productos posibles, fija BS_IDS", flush=True)
            _bs_ambiguos[clave] = hits
    return res

_bs_ambiguos = {}

def _bs_costo(clave, it):
    costo = BS_COSTOS[clave]
    try:
        if it and it.get("reseller_price") not in (None, ""):
            costo = str(Decimal(str(it["reseller_price"])))
    except Exception:
        pass
    return costo

def avisar_bs_bloqueado(clave, costo, precio):
    k = ("BS", clave, str(costo))
    print(f"[BS] {bs_nombre_corto(clave)} BLOQUEADO: costo ${costo} >= venta ${precio:.2f}", flush=True)
    if k in _avisos_perdida:
        return
    _avisos_perdida.add(k)
    _avisar_admin(f"⚠️ {BS_NOMBRE}: el paquete {bs_nombre_corto(clave)} quedo BLOQUEADO porque el costo del mayorista "
                  f"(${costo}) es igual o mayor que tu precio de venta (${precio:.2f}). Sube el precio en "
                  f"BS_PRECIOS_FIJOS (app.py) si quieres seguir vendiendolo.")

def bs_productos_con_precio():
    """Paquetes comprables ahora, en orden: 51 BC + oro (seccion 'oro'), luego DEAL 0.49..9.99 (seccion 'deal')."""
    mapa = bs_emparejar(c1_catalogo())
    productos = []
    for clave in BS_ARRIBA + BS_DEALS:
        it = mapa.get(clave)
        if not it or not it.get("product_id"):
            continue
        if it.get("in_stock") is False:
            continue
        costo = _bs_costo(clave, it)
        precio = bs_precio(clave, costo)
        if Decimal(str(costo)) >= Decimal(str(precio)):
            avisar_bs_bloqueado(clave, costo, precio)
            continue
        productos.append({
            "clave": clave, "seccion": "deal" if clave in BS_DEALS else "oro",
            "corto": bs_nombre_corto(clave), "nombre": f"{BS_NOMBRE} {bs_nombre_corto(clave)}",
            "costo": costo, "precio": precio, "product_id": str(it["product_id"]),
            "requires_target": it.get("requires_target", True),
            "target_schema": it.get("target_schema") or [], "target_fields": it.get("target_fields") or [],
        })
    return productos

def bs_etiqueta(p):
    return f"{p['corto']} ${p['precio']:.2f}"

def bs_teclado(productos):
    """Teclado: primero la seccion de arriba (51 BC + oro), fila nueva para los DEAL, y Menu."""
    filas = []
    for sec in ("oro", "deal"):
        fila = []
        for p in [x for x in productos if x["seccion"] == sec]:
            fila.append({"text": bs_etiqueta(p)})
            if len(fila) == 2:
                filas.append(fila); fila = []
        if fila:
            filas.append(fila)
    filas.append([{"text": MENU_BTN}])
    return {"keyboard": filas, "resize_keyboard": True, "one_time_keyboard": True}

def bs_texto_lista(productos):
    # solo un encabezado corto: los montos ya salen en los botones (arriba ORO, abajo DEAL)
    return f"{BS_NOMBRE}\nElige el monto en los botones de abajo:\nArriba ORO, abajo DEAL."

def bs_activo_para(usuario, es_admin):
    """Admin siempre; locales (no clientes) salvo BS_SOLO_ADMIN=1."""
    if es_admin:
        return True
    return not BS_SOLO_ADMIN and perfil_usuario(usuario) == PERFIL_LOCAL

def ref_bs(pedido, es_admin=False):
    return str(pedido if pedido is not None else "") if es_admin else ref_cliente(pedido)

def bs_error_texto(code, es_admin, resp):
    if code == "insufficient_stock":
        txt = "Sin stock por ahora, intenta mas tarde."
    else:
        txt = "No se pudo procesar la recarga."
    if es_admin:
        txt += f" (detalle: {c1_error(resp)[1]})"
    return txt

def webhook_bs(chat_id, texto, sesion, paso, usuario, es_admin):
    """Devuelve la respuesta si el mensaje es de Blood Strike, o None para seguir con los demas."""
    partes = texto.split()
    cmd = partes[0] if partes else ""
    if not (cmd in BS_CMD + BS_CATALOGO or paso.startswith("bs_")):
        return None
    if not bs_activo_para(usuario, es_admin):
        return no_disponible(chat_id, usuario, es_admin)
    if not C1_API_KEY:
        enviar(chat_id, f"{BS_NOMBRE} no esta disponible por ahora." + (" (falta C1_API_KEY en Render)" if es_admin else ""))
        sesiones[chat_id]["paso"] = "menu"
        return {"status": "ok"}

    if cmd in BS_CMD:
        productos = bs_productos_con_precio()
        if not productos:
            enviar(chat_id, f"{BS_NOMBRE} no esta disponible por ahora." + (" Revisa con /bscatalogo o fija BS_IDS en Render." if es_admin else ""))
            sesiones[chat_id]["paso"] = "menu"
            return {"status": "ok"}
        sesiones[chat_id]["bs_productos"] = productos
        sesiones[chat_id]["paso"] = "bs_elegir"
        enviar(chat_id, bs_texto_lista(productos), bs_teclado(productos))
        return {"status": "ok"}

    if cmd in BS_CATALOGO:
        if not es_admin:
            return no_disponible(chat_id, usuario, es_admin)
        return bs_mostrar_catalogo(chat_id)

    if paso == "bs_elegir":
        productos = sesion.get("bs_productos", [])
        producto = next((p for p in productos if bs_etiqueta(p) == texto), None)
        if not producto:
            enviar(chat_id, "Elige una opcion valida.", bs_teclado(productos))
            return {"status": "ok"}
        if cobra_saldo(usuario, es_admin):
            u = sb_get_usuario(usuario)
            if float(u["saldo"]) <= 0 or producto["precio"] > float(u["saldo"]):
                enviar(chat_id, f"Saldo insuficiente. Tu saldo: ${u['saldo']}")
                sesiones[chat_id]["paso"] = "menu"
                return {"status": "ok"}
        _, faltan = c1_target(producto, "0", BS_REGION)
        if faltan:
            enviar(chat_id, f"Este paquete pide datos que el bot no maneja ({', '.join(map(str, faltan))}). Avisa al admin.")
            if es_admin is False:
                _avisar_admin_cli("bs_datos", f"⚠️ {BS_NOMBRE}: {producto['corto']} pide datos extra en el catalogo: {', '.join(map(str, faltan))}.")
            sesiones[chat_id]["paso"] = "menu"
            return {"status": "ok"}
        sesiones[chat_id]["bs_producto"] = producto
        sesiones[chat_id]["paso"] = "bs_pedir_id"
        enviar(chat_id, f"{(BS_PREFIJO if es_admin else '')}{BS_NOMBRE} {bs_etiqueta(producto)}\n\nEscribe el ID del jugador en Blood Strike:", teclado_menu())
        return {"status": "ok"}

    if paso == "bs_pedir_id":
        p = sesion["bs_producto"]
        payload, _ = c1_target(p, texto, BS_REGION)
        estado_id, nombre = c1_validar(p, payload)
        if estado_id == "valid" and nombre:
            linea = f"Jugador (verificar): {nombre}"
        elif estado_id == "invalid":
            linea = "⚠️ Este ID parece NO existir. Si confirmas, la recarga fallara y se te devuelve el saldo."
        else:
            linea = "Nombre: no disponible"
        sesiones[chat_id]["bs_id_jugador"] = texto
        sesiones[chat_id]["bs_nombre"] = nombre if estado_id == "valid" else None
        sesiones[chat_id]["paso"] = "bs_confirmar"
        enviar(chat_id,
            f"Confirma la recarga {BS_NOMBRE}:\n\n"
            f"ID: {texto}\n"
            f"{linea}\n"
            f"{p['corto']}\n"
            f"${p['precio']:.2f}\n\n"
            f"Confirmas?",
            botones(["Confirmar", "Cancelar"])
        )
        return {"status": "ok"}

    if paso == "bs_confirmar":
        if texto != "Confirmar":
            sesiones[chat_id]["paso"] = "menu"
            enviar(chat_id, "Recarga cancelada.")
            return {"status": "ok"}
        sesiones[chat_id]["paso"] = "procesando"
        with candado_usuario(usuario):
            return confirmar_bs(chat_id, usuario, es_admin, sesion)

    return None

def bs_mostrar_catalogo(chat_id):
    items = c1_catalogo(forzar=True)
    if items is None:
        enviar(chat_id, f"No se pudo leer el catalogo ({BS_NOMBRE}).")
        return {"status": "ok"}
    bs = [it for it in items if "bloodstrike" in re.sub(r"[\s\-_]", "", " ".join(
        str(it.get(k) or "") for k in ("name", "product_family_name", "sku")).lower())]
    lineas = [f"{BS_NOMBRE} en el catalogo ({len(bs)}):"]
    for it in bs[:30]:
        lineas.append(f"- {it.get('name')} | {it.get('region') or it.get('market')} | ${it.get('reseller_price')} | "
                      f"{'stock' if it.get('in_stock') else 'agotado'} | target {it.get('target_fields') or '-'}")
    if len(bs) > 30:
        lineas.append(f"... y {len(bs) - 30} mas")
    enviar(chat_id, "\n".join(lineas)[:4000])
    _bs_ambiguos.clear()
    mapa = bs_emparejar(items)
    lineas = ["Paquetes del bot (costo -> venta = ganancia):"]
    for clave in BS_ARRIBA + BS_DEALS:
        it = mapa.get(clave)
        if not it:
            amb = _bs_ambiguos.get(clave)
            if amb:
                lineas.append(f"{bs_nombre_corto(clave)}: VARIOS posibles: " + " / ".join(
                    f"{x.get('name')} [{x.get('product_id')}]" for x in amb[:4]))
            else:
                lineas.append(f"{bs_nombre_corto(clave)}: NO ENCONTRADO")
            continue
        costo = _bs_costo(clave, it)
        extra = ""
        if it.get("in_stock") is False:
            extra = " AGOTADO (oculto)"
        _, faltan = c1_target(dict(it, target_schema=it.get("target_schema") or [], target_fields=it.get("target_fields") or []), "0", BS_REGION)
        if faltan:
            extra += f" ⚠️ pide: {', '.join(map(str, faltan))}"
        tipo = "fijo" if clave in BS_PRECIOS_FIJOS else "costo x1.15"
        lineas.append(f"{bs_nombre_corto(clave)}: {it.get('name', it.get('product_id'))} | {it.get('region') or it.get('market') or 'sin region'}\n   "
                      + linea_ganancia(costo, bs_precio(clave, costo)) + f" [{tipo}]{extra}")
    enviar(chat_id, "\n".join(lineas)[:4000])
    return {"status": "ok"}

def confirmar_bs(chat_id, usuario, es_admin, sesion):
    p = sesion["bs_producto"]
    id_jugador = sesion["bs_id_jugador"]
    cobra = cobra_saldo(usuario, es_admin)
    if cobra:
        u = sb_get_usuario(usuario)
        if float(u["saldo"]) <= 0 or p["precio"] > float(u["saldo"]):
            enviar(chat_id, f"Saldo insuficiente. Tu saldo: ${u['saldo']}")
            sesiones[chat_id]["paso"] = "menu"
            return {"status": "ok"}
        try:
            nuevo = sb_descontar_saldo(usuario, p["precio"])
        except Exception:
            nuevo = None
        if nuevo is None:
            enviar(chat_id, "Saldo insuficiente o no se pudo cobrar. Recarga cancelada.")
            sesiones[chat_id]["paso"] = "menu"
            return {"status": "ok"}

    def devolver():
        if cobra:
            try:
                sb_recargar_saldo(usuario, p["precio"])
            except Exception as e:
                print(f"[BS] FALLO la devolucion a {usuario} ${p['precio']}: {e}", flush=True)
                _avisar_admin(f"Revisar: no se pudo devolver ${p['precio']:.2f} a {usuario} ({BS_NOMBRE}).")

    def saldo_restante():
        return _saldo_de(usuario) if cobra else "-"

    prod_reg = {"nombre": p["nombre"], "precio": p["precio"]}   # lo que ve el vigilante
    idem = "bs-" + uuid.uuid4().hex
    ref_corta = idem[3:11]
    c1_refs_cortos[ref_corta] = idem
    payload, _ = c1_target(p, id_jugador, BS_REGION)
    enviar(chat_id, f"Procesando recarga {BS_NOMBRE}...")
    st, resp = c1_crear(p, payload, idem)

    if st is None or st >= 500:
        # No sabemos si entro: el cobro se mantiene y el vigilante lo busca por la nota (= idempotency key)
        sb_guardar_recarga(usuario, f"{BS_PREFIJO}{p['nombre']} (sin confirmar)", p["precio"], id_jugador, ref_corta, p["costo"])
        vigilado = sb_pend_crear(chat_id, usuario, None, None, idem, ref_corta, prod_reg, cobra, id_jugador, BS_TIPO)
        sesiones[chat_id]["paso"] = "menu"
        _avisar_admin(f"Revisar {BS_NOMBRE}: sin respuesta al crear el pedido (ref {ref_corta}, nota {idem}). "
                      f"{usuario} | {p['nombre']} | ID: {id_jugador}. Cobro retenido; el vigilante lo sigue.")
        enviar(chat_id, f"Tu recarga esta en verificacion. Ref: {ref_corta}\nTu saldo restante: ${saldo_restante()}"
                        + ("\nTe aviso por aqui cuando se confirme." if vigilado else ""))
        return {"status": "ok"}

    orden = c1_pedido(resp)
    if st not in (200, 201) or not orden.get("id"):
        devolver()
        code = c1_error(resp)[0]
        if code in ("insufficient_balance", "invalid_api_key", "insufficient_scope", "forbidden", "ip_not_allowed") or st in (401, 403):
            _avisar_admin_cli(f"bs_{code or st}", f"⚠️ {BS_NOMBRE}: Central One rechazo el pedido ({code or st}: {c1_error(resp)[1]}).")
        sesiones[chat_id]["paso"] = "menu"
        enviar(chat_id, f"Error: {bs_error_texto(code, es_admin, resp)}\nNo se cobro. Tu saldo restante: ${saldo_restante()}")
        return {"status": "ok"}

    oid = orden.get("id")
    pedido = orden.get("reference_code") or oid
    estado = c1_clasificar(orden)
    intentos = 0
    while estado in C1_PEND and intentos < 5:
        time.sleep(3)
        intentos += 1
        try:
            o2 = c1_consultar(oid)
            if o2:
                orden = o2
                estado = c1_clasificar(o2) or estado
                pedido = o2.get("reference_code") or pedido
        except Exception:
            pass

    if estado in C1_FALLO:
        devolver()
        motivo = _neutro(c1_motivo(orden))
        enviar(chat_id, f"Error: la recarga {BS_NOMBRE} no se pudo completar.{(' ' + motivo) if motivo else ''}\n"
                        f"No se cobro. Tu saldo restante: ${saldo_restante()}")
        sesiones[chat_id]["paso"] = "menu"
        return {"status": "ok"}

    sb_guardar_recarga(usuario, f"{BS_PREFIJO}{p['nombre']}" + (" (PARCIAL)" if estado in C1_PARCIAL else ""),
                       p["precio"], id_jugador, pedido, p["costo"])
    if estado in C1_EXITO:
        enviar(chat_id,
            f"Recarga {BS_NOMBRE} exitosa!\n\n"
            f"Jugador: {sesion.get('bs_nombre') or id_jugador}\n"
            f"{p['corto']}\n"
            f"Pedido #: {ref_bs(pedido, es_admin)}\n"
            f"Tu saldo restante: ${saldo_restante()}\n"
            f"Operador: {usuario}"
        )
    elif estado in C1_PARCIAL:
        _bs_aviso_parcial(chat_id, usuario, p["nombre"], id_jugador, pedido, saldo_restante())
    else:
        vigilado = sb_pend_crear(chat_id, usuario, None, None, idem, pedido, prod_reg, cobra, id_jugador, BS_TIPO)
        enviar(chat_id,
            f"Tu recarga {BS_NOMBRE} esta en proceso.\n\n"
            f"{p['corto']} | ID: {id_jugador}\n"
            f"Pedido #{ref_bs(pedido, es_admin)}\n"
            f"Tu saldo restante: ${saldo_restante()}" + ("\n\nTe aviso por aqui cuando termine." if vigilado else ""))
    sesiones[chat_id]["paso"] = "menu"
    return {"status": "ok"}

def _bs_aviso_parcial(chat_id, usuario, producto, id_jugador, pedido, saldo):
    enviar(chat_id,
        f"Tu recarga #{ref_cliente(pedido)} se entrego en parte.\n\n"
        f"{producto} | ID: {id_jugador}\n"
        f"No se devolvio saldo; el admin lo va a revisar.\n"
        f"Tu saldo: ${saldo}")
    _avisar_admin(f"Revisar {BS_NOMBRE}: pedido #{pedido} entregado en parte (partially_completed).\n"
                  f"Usuario: {usuario} | {producto} | ID: {id_jugador}. No se devolvio saldo.")

def es_fila_bs(fila):
    return str(fila.get("tipo") or "") == BS_TIPO or str(fila.get("client_ref") or "").startswith("bs-")

def vigilar_fila_bs(fila):
    """Vigilante de pedidos Blood Strike: mismas reglas que TCG CO, mensajes sin nombrar al mayorista."""
    if not C1_API_KEY:
        return _vencido_manual(fila, BS_NOMBRE)
    if not _c1_toca_revisar(fila):
        return None
    fid = fila["id"]
    if not sb_pend_cambiar(fid, "pendiente", {"estado": "revisando", "revisado": ahora_utc().strftime("%Y-%m-%dT%H:%M:%SZ")}):
        return None
    idem, ref = fila.get("client_ref"), fila.get("pedido_ref")
    sin_ref = ref == str(idem or "")[3:11]
    orden = None
    try:
        if not sin_ref:
            orden = c1_consultar(ref)
        if not orden:
            o = c1_buscar_por_nota(idem)
            orden = (c1_consultar(o["id"]) or o) if o and o.get("id") else None
    except Exception:
        orden = None
    estado = c1_clasificar(orden) if orden else ""
    pedido = (orden or {}).get("reference_code") or ref
    chat_id, usuario = fila["chat_id"], fila["usuario"]
    monto = float(fila.get("monto") or 0)
    linea = f"{fila['producto']} | ID: {fila.get('id_jugador')}"

    if estado in C1_EXITO:
        if sb_pend_cambiar(fid, "revisando", {"estado": "completado"}):
            sb_marcar_recarga(usuario, ref, {"producto": f"{BS_PREFIJO}{fila['producto']}", "pedido_id": pedido})
            saldo = _saldo_de(usuario) if fila.get("cobrado") else "-"
            enviar(chat_id, f"Recarga exitosa!\n\n{fila['producto']}\nID: {fila.get('id_jugador')}\n"
                            f"Pedido #: {ref_cliente(pedido)}\nTu saldo: ${saldo}")
        return "completado"

    if estado in C1_PARCIAL:
        if sb_pend_cambiar(fid, "revisando", {"estado": "parcial"}):
            sb_marcar_recarga(usuario, ref, {"producto": f"{BS_PREFIJO}{fila['producto']} (PARCIAL)", "pedido_id": pedido})
            saldo = _saldo_de(usuario) if fila.get("cobrado") else "-"
            _bs_aviso_parcial(chat_id, usuario, fila["producto"], fila.get("id_jugador"), pedido, saldo)
        return "parcial"

    if estado in C1_FALLO:
        if sb_pend_cambiar(fid, "revisando", {"estado": "reembolsado"}):
            sb_marcar_recarga(usuario, ref, {"producto": f"{BS_PREFIJO}{fila['producto']} (REEMBOLSADO)", "monto": 0, "pedido_id": pedido})
            motivo = _neutro(c1_motivo(orden))
            extra = f"\n{motivo}" if motivo else ""
            if fila.get("cobrado"):
                try:
                    sb_recargar_saldo(usuario, monto)
                    enviar(chat_id, f"Tu recarga #{ref_cliente(pedido)} no se pudo completar.{extra}\n\n{linea}\n"
                                    f"Se te devolvieron ${monto:.2f}\nTu saldo: ${_saldo_de(usuario)}")
                except Exception as e:
                    print(f"[BS WATCH] FALLO el reembolso de {usuario} ${monto} pedido {pedido}: {e}", flush=True)
                    _avisar_admin(f"Revisar: no se pudo devolver ${monto:.2f} a {usuario} (pedido {BS_NOMBRE} #{pedido}).")
            else:
                enviar(chat_id, f"Tu recarga #{ref_cliente(pedido)} no se pudo completar.{extra}\n{linea}\nNo se cobro saldo.")
        return "reembolsado"

    vencido = (ahora_utc() - _creado_dt(fila)).total_seconds() > TCG_MAX_HORAS * 3600
    if vencido:
        if sb_pend_cambiar(fid, "revisando", {"estado": "revision_manual"}):
            _avisar_admin(
                f"Revision manual {BS_NOMBRE}: pedido #{pedido} (nota {idem}) lleva mas de {TCG_MAX_HORAS}h sin terminar.\n"
                f"Usuario: {usuario} | {linea}\n"
                f"Monto: ${monto:.2f} ({'cobrado' if fila.get('cobrado') else 'no cobrado'}). El cobro se mantiene.")
        return "revision_manual"
    sb_pend_cambiar(fid, "revisando", {"estado": "pendiente", "intentos": int(fila.get("intentos") or 0) + 1})
    return None


# =====================================================================
# ===== v15: Robux por usuario (Central One), SOLO version 18+ =====
# Env: C1_API_KEY (la misma), RBX_IDS (JSON {"100": "<uuid>", ...}), RBX_SOLO_ADMIN=1 (solo Admin).
# Solo locales + Admin (igual que Blood Strike). Precio de venta: $1 por cada 100 Robux.
# =====================================================================
RBX_SOLO_ADMIN = os.environ.get("RBX_SOLO_ADMIN", "0") == "1"
RBX_PREFIJO = "[RBX] "
RBX_NOMBRE = "Robux"
RBX_TIPO = "rbx"                     # pendientes_tcg.tipo (NO 'roblox', que es de las filas viejas de LioGames)
RBX_CMD = ("/robux",)
RBX_CATALOGO = ("/robuxcatalogo",)
RBX_PAQUETES = [100, 200, 500, 1000, 2000, 5000]   # 5000 solo si existe en el catalogo
# Costos de la tarjeta del portal (18+, 2026-12-16), solo de respaldo si el producto no trae precio
RBX_COSTOS = {"100": "0.8189", "200": "1.6006", "500": "3.9241", "1000": "7.7871", "2000": "15.6333"}
RBX_EXCLUIR = re.compile(r"\b(gift\s*card|giftcard|card|tarjeta|pin|pins|code|codigo|código|voucher|premium|plus|"
                         r"game\s*pass|gamepass|login)\b", re.I)
_RBX_U18 = re.compile(r"(?<![a-z0-9])u\s*-?\s*18(?![0-9+])|under\s*18|menor(?:es)?\s*(?:de\s*)?18|<\s*18", re.I)
_RBX_18 = re.compile(r"(?<![a-z0-9u.\-])18\s*\+|(?<![a-z0-9])18\s*plus\b|\+\s*18(?![0-9])", re.I)
_RBX_CLAVES_USUARIO = ("username", "user_name", "usuario", "usuario_roblox", "roblox_username", "roblox_user",
                       "nombre_usuario", "nombre_de_usuario", "player_id", "user_id", "userid", "uid", "id", "account")
_RBX_2FA = re.compile(r"2\s*fa|two[\s_-]*factor|2[\s_-]*step|dos[\s_-]*pasos|2[\s_-]*pasos|verificacion|verification|authenticator", re.I)
_RBX_SI = re.compile(r"^\s*(s[ií]|yes|true|on|1|activ\w*|enabled|y)\b", re.I)
_RBX_NO = re.compile(r"^\s*(no|false|off|0|inactiv\w*|disabled)\b", re.I)

def rbx_precio(n):
    return float(Decimal(int(n)) / Decimal(100))

def rbx_activo_para(usuario, es_admin):
    """Admin siempre; locales (no clientes) salvo RBX_SOLO_ADMIN=1."""
    if es_admin:
        return True
    return not RBX_SOLO_ADMIN and perfil_usuario(usuario) == PERFIL_LOCAL

def _rbx_ids_env():
    try:
        d = json.loads(os.environ.get("RBX_IDS") or "{}")
        return {str(k).strip(): str(v) for k, v in d.items() if v}
    except Exception:
        print("[RBX] RBX_IDS no es un JSON valido; se ignora", flush=True)
        return {}

def _rbx_texto(it):
    return " ".join(str(it.get(k) or "") for k in ("name", "product_family_name", "product_family_id", "sku"))

def _rbx_es_robux(it):
    """Producto de Robux por usuario (recarga directa al nombre de usuario), sin mirar la edad."""
    t = _rbx_texto(it)
    if "robux" not in t.lower() and "roblox" not in t.lower():
        return False
    if not it.get("requires_target"):
        return False   # gift card / PIN: no es por usuario
    if RBX_EXCLUIR.search(str(it.get("name") or "")):
        return False
    return True

def rbx_etiqueta_edad(it):
    """'18+' | 'u18' | 'ambas' | None. Mira nombre, familia y SKU."""
    t = _rbx_texto(it)
    u18 = bool(_RBX_U18.search(t))
    mas = bool(_RBX_18.search(_RBX_U18.sub(" ", t)))
    if u18 and mas:
        return "ambas"
    if u18:
        return "u18"
    if mas:
        return "18+"
    return None

def _rbx_cantidades(it):
    t = _RBX_18.sub(" ", _RBX_U18.sub(" ", str(it.get("name") or "")))
    t = re.sub(r"(?<=\d)[,.\s](?=\d{3}\b)", "", t)
    return {int(x) for x in re.findall(r"\d+", t)}

def _rbx_precio_num(it):
    try:
        return Decimal(str(it.get("reseller_price")))
    except Exception:
        return None

_rbx_ambiguos = {}      # clave -> [items] empatados en el precio mas bajo
_rbx_sin_etiqueta = {}  # clave -> [items] de Robux con esa cantidad pero sin 18+ ni U18
_rbx_opciones = {}      # clave -> texto de la eleccion entre varios 18+ (el mas barato)

def rbx_emparejar(items, paquetes=None):
    """clave -> item 18+. RBX_IDS manda (pero nunca un U18). Si hay varios 18+ se toma el mas barato."""
    por_id = {str(it.get("product_id")): it for it in (items or [])}
    fijos = _rbx_ids_env()
    robux = [it for it in (items or []) if _rbx_es_robux(it)]
    res = {}
    for n in (paquetes or RBX_PAQUETES):
        clave = str(n)
        mismos = [it for it in robux if int(n) in _rbx_cantidades(it)]
        sin = [it for it in mismos if rbx_etiqueta_edad(it) is None]
        if sin:
            _rbx_sin_etiqueta[clave] = sin
        if clave in fijos:
            it = por_id.get(fijos[clave])
            if it is not None and rbx_etiqueta_edad(it) in ("u18", "ambas"):
                print(f"[RBX] RBX_IDS {clave} apunta a un producto U18; se ignora", flush=True)
                continue
            res[clave] = it or {"product_id": fijos[clave]}
            continue
        hits = [it for it in mismos if rbx_etiqueta_edad(it) == "18+"]
        if len(hits) == 1:
            res[clave] = hits[0]
        elif len(hits) > 1:
            con_precio = [it for it in hits if _rbx_precio_num(it) is not None]
            if len(con_precio) == len(hits):
                minimo = min(_rbx_precio_num(it) for it in hits)
                baratos = [it for it in hits if _rbx_precio_num(it) == minimo]
                if len(baratos) == 1:
                    res[clave] = baratos[0]
                    _rbx_opciones[clave] = (f"{len(hits)} productos 18+: se usa el mas barato "
                                            f"({baratos[0].get('name')} ${minimo})")
                    continue
                _rbx_ambiguos[clave] = baratos
            else:
                _rbx_ambiguos[clave] = hits
            print(f"[RBX] paquete {clave}: varios productos 18+ sin poder elegir; fija RBX_IDS", flush=True)
    return res

# ---- datos del pedido: usuario de Roblox + verificacion en 2 pasos = si ----
def _rbx_schema(p):
    schema = list(p.get("target_schema") or [])
    if not schema:
        schema = [{"key": k, "type": "text"} for k in (p.get("target_fields") or [])]
    return schema

def _rbx_es_2fa(f):
    return bool(_RBX_2FA.search(f"{f.get('key', '')} {f.get('label', '')}"))

def _rbx_opcion_si(ops):
    si = [o for o in ops if _RBX_SI.search(str(o.get("label") or "")) or _RBX_SI.search(str(o.get("value") or ""))]
    si = [o for o in si if not _RBX_NO.search(str(o.get("label") or ""))]
    return si[0] if len(si) == 1 else None

def _rbx_opcion_barata(ops):
    """Opcion de entrega mas barata, solo si cada opcion trae un precio en el catalogo."""
    precios = []
    for o in ops:
        pr = None
        for k in ("price", "reseller_price", "cost", "amount"):
            if o.get(k) not in (None, ""):
                try:
                    pr = Decimal(str(o[k]))
                except Exception:
                    pr = None
                break
        if pr is None:
            return None
        precios.append((pr, o))
    if not precios:
        return None
    minimo = min(p for p, _ in precios)
    baratas = [o for p, o in precios if p == minimo]
    return baratas[0] if len(baratas) == 1 else None

def rbx_target(p, usuario_roblox):
    """(target_payload, campos_que_faltan). Lee target_schema; no inventa campos."""
    schema = _rbx_schema(p)
    if not schema:
        if p.get("requires_target") is False:
            return None, ["el producto no pide usuario (parece gift card)"]
        return None, ["catalogo sin campos del producto"]
    payload, faltan = {}, []
    textos = [f for f in schema if str(f.get("type") or "text").lower() != "select"]
    for f in schema:
        key = str(f.get("key") or "")
        tipo = str(f.get("type") or "text").lower()
        ops = f.get("options") or []
        etiqueta = f.get("label") or key
        if tipo == "select":
            if _rbx_es_2fa(f):
                o = _rbx_opcion_si(ops)
                if o is not None:
                    payload[key] = o.get("value")
                else:
                    faltan.append(f"{etiqueta} (no encuentro la opcion 'Si')")
                continue
            if len(ops) == 1:
                payload[key] = ops[0].get("value")
                continue
            o = _rbx_opcion_barata(ops)
            if o is not None:
                payload[key] = o.get("value")
                continue
            faltan.append(f"{etiqueta} (varias opciones; no se cual es la mas barata)")
        else:
            claves = [_norm_clave(k) for k in _RBX_CLAVES_USUARIO]
            if _norm_clave(key) in claves or re.search(r"usuario|username|user\s*name", str(f.get("label") or ""), re.I) \
                    or len(textos) == 1:
                if any(payload.get(str(t.get("key"))) is not None for t in textos if t is not f):
                    faltan.append(etiqueta)   # ya hay otro campo de texto usado como usuario
                else:
                    payload[key] = usuario_roblox
            else:
                faltan.append(etiqueta)
    return payload, faltan

def rbx_usuario_valido(texto):
    """Nombre de usuario de Roblox: 3 a 20 letras, numeros o _ . Devuelve el usuario limpio o None."""
    t = str(texto or "").strip()
    if t.startswith("@"):
        t = t[1:]
    return t if re.fullmatch(r"[A-Za-z0-9_]{3,20}", t) else None

def _rbx_costo(clave, it):
    costo = RBX_COSTOS.get(clave)
    pr = _rbx_precio_num(it) if it else None
    if pr is not None:
        costo = str(pr)
    return costo

def avisar_rbx_bloqueado(clave, costo, precio):
    k = ("RBX", clave, str(costo))
    print(f"[RBX] {clave} Robux BLOQUEADO: costo ${costo} >= venta ${precio:.2f}", flush=True)
    if k in _avisos_perdida:
        return
    _avisos_perdida.add(k)
    _avisar_admin(f"⚠️ {RBX_NOMBRE}: el paquete {clave} Robux quedo BLOQUEADO porque el costo del mayorista "
                  f"(${costo}) es igual o mayor que tu precio de venta (${precio:.2f}).")

def rbx_productos_con_precio():
    mapa = rbx_emparejar(c1_catalogo())
    productos = []
    for n in RBX_PAQUETES:
        clave = str(n)
        it = mapa.get(clave)
        if not it or not it.get("product_id") or it.get("in_stock") is False:
            continue
        costo = _rbx_costo(clave, it)
        precio = rbx_precio(n)
        if costo is not None and Decimal(str(costo)) >= Decimal(str(precio)):
            avisar_rbx_bloqueado(clave, costo, precio)
            continue
        productos.append({
            "clave": clave, "corto": f"{clave} Robux", "nombre": f"{RBX_NOMBRE} {clave} (18+)",
            "costo": costo, "precio": precio, "product_id": str(it["product_id"]),
            "requires_target": it.get("requires_target", True),
            "target_schema": it.get("target_schema") or [], "target_fields": it.get("target_fields") or [],
        })
    return productos

def rbx_etiqueta(p):
    return f"{p['corto']} ${p['precio']:.2f}"

def rbx_teclado(productos):
    filas, fila = [], []
    for p in productos:
        fila.append({"text": rbx_etiqueta(p)})
        if len(fila) == 2:
            filas.append(fila); fila = []
    if fila:
        filas.append(fila)
    filas.append([{"text": MENU_BTN}])
    return {"keyboard": filas, "resize_keyboard": True, "one_time_keyboard": True}

def ref_rbx(pedido, es_admin=False):
    return str(pedido if pedido is not None else "") if es_admin else ref_cliente(pedido)

def rbx_error_texto(code, es_admin, resp):
    txt = "Sin stock por ahora, intenta mas tarde." if code == "insufficient_stock" else "No se pudo procesar la recarga."
    if es_admin:
        txt += f" (detalle: {c1_error(resp)[1]})"
    return txt

RBX_PEDIR_USUARIO = ("Escribe el nombre de USUARIO de Roblox (el de la cuenta, no el nombre visible).\n"
                     "La cuenta debe tener la verificacion en 2 pasos activa.")

def webhook_rbx(chat_id, texto, sesion, paso, usuario, es_admin):
    """Devuelve la respuesta si el mensaje es de Robux, o None para seguir con los demas."""
    partes = texto.split()
    cmd = partes[0] if partes else ""
    if not (cmd in RBX_CMD + RBX_CATALOGO or paso.startswith("rbx_")):
        return None
    if not rbx_activo_para(usuario, es_admin):
        return no_disponible(chat_id, usuario, es_admin)
    if not C1_API_KEY:
        enviar(chat_id, f"{RBX_NOMBRE} no esta disponible por ahora." + (" (falta C1_API_KEY en Render)" if es_admin else ""))
        sesiones[chat_id]["paso"] = "menu"
        return {"status": "ok"}

    if cmd in RBX_CMD:
        _rbx_ambiguos.clear(); _rbx_sin_etiqueta.clear(); _rbx_opciones.clear()
        productos = rbx_productos_con_precio()
        if not productos:
            enviar(chat_id, f"{RBX_NOMBRE} no esta disponible por ahora." + (" Revisa con /robuxcatalogo o fija RBX_IDS en Render." if es_admin else ""))
            sesiones[chat_id]["paso"] = "menu"
            return {"status": "ok"}
        sesiones[chat_id]["rbx_productos"] = productos
        sesiones[chat_id]["paso"] = "rbx_elegir"
        enviar(chat_id, f"{RBX_NOMBRE}\nElige el paquete en los botones de abajo:", rbx_teclado(productos))
        return {"status": "ok"}

    if cmd in RBX_CATALOGO:
        if not es_admin:
            return no_disponible(chat_id, usuario, es_admin)
        return rbx_mostrar_catalogo(chat_id)

    if paso == "rbx_elegir":
        productos = sesion.get("rbx_productos", [])
        producto = next((p for p in productos if rbx_etiqueta(p) == texto), None)
        if not producto:
            enviar(chat_id, "Elige una opcion valida.", rbx_teclado(productos))
            return {"status": "ok"}
        if cobra_saldo(usuario, es_admin):
            u = sb_get_usuario(usuario)
            if float(u["saldo"]) <= 0 or producto["precio"] > float(u["saldo"]):
                enviar(chat_id, f"Saldo insuficiente. Tu saldo: ${u['saldo']}")
                sesiones[chat_id]["paso"] = "menu"
                return {"status": "ok"}
        _, faltan = rbx_target(producto, "usuario")
        if faltan:
            enviar(chat_id, f"Este paquete pide datos que el bot no maneja ({', '.join(map(str, faltan))}). Avisa al admin.")
            if not es_admin:
                _avisar_admin_cli("rbx_datos", f"⚠️ {RBX_NOMBRE}: {producto['corto']} pide datos extra en el catalogo: {', '.join(map(str, faltan))}.")
            sesiones[chat_id]["paso"] = "menu"
            return {"status": "ok"}
        sesiones[chat_id]["rbx_producto"] = producto
        sesiones[chat_id]["paso"] = "rbx_pedir_usuario"
        enviar(chat_id, f"{(RBX_PREFIJO if es_admin else '')}{producto['corto']} ${producto['precio']:.2f}\n\n{RBX_PEDIR_USUARIO}", teclado_menu())
        return {"status": "ok"}

    if paso == "rbx_pedir_usuario":
        p = sesion["rbx_producto"]
        u_rbx = rbx_usuario_valido(texto)
        if not u_rbx:
            enviar(chat_id, "Ese usuario no parece valido. El usuario de Roblox tiene de 3 a 20 letras, numeros o _ , sin espacios.\n\n"
                            + RBX_PEDIR_USUARIO, teclado_menu())
            return {"status": "ok"}
        payload, _ = rbx_target(p, u_rbx)
        estado, nombre = c1_validar(p, payload) if payload is not None else (None, None)
        if estado == "valid" and nombre:
            linea = f"Nombre visible (verificar): {nombre}"
        elif estado == "invalid":
            linea = "⚠️ Este usuario parece NO existir. Si confirmas, la recarga fallara y se te devuelve el saldo."
        else:
            linea = "Nombre visible: no disponible"
        sesiones[chat_id]["rbx_usuario"] = u_rbx
        sesiones[chat_id]["rbx_nombre"] = nombre if estado == "valid" else None
        sesiones[chat_id]["paso"] = "rbx_confirmar"
        enviar(chat_id,
            f"Confirma la recarga {RBX_NOMBRE}:\n\n"
            f"Usuario de Roblox: {u_rbx}\n"
            f"{linea}\n"
            f"{p['corto']}\n"
            f"${p['precio']:.2f}\n\n"
            f"Confirmas?",
            botones(["Confirmar", "Cancelar"]))
        return {"status": "ok"}

    if paso == "rbx_confirmar":
        if texto != "Confirmar":
            sesiones[chat_id]["paso"] = "menu"
            enviar(chat_id, "Recarga cancelada.")
            return {"status": "ok"}
        sesiones[chat_id]["paso"] = "procesando"
        with candado_usuario(usuario):
            return confirmar_rbx(chat_id, usuario, es_admin, sesion)

    return None

def rbx_mostrar_catalogo(chat_id):
    items = c1_catalogo(forzar=True)
    if items is None:
        enviar(chat_id, f"No se pudo leer el catalogo ({RBX_NOMBRE}).")
        return {"status": "ok"}
    rbx = [it for it in items if "robux" in _rbx_texto(it).lower() or "roblox" in _rbx_texto(it).lower()]
    lineas = [f"{RBX_NOMBRE} en el catalogo ({len(rbx)}):"]
    for it in rbx[:40]:
        edad = rbx_etiqueta_edad(it) or "sin 18+/U18"
        campos = [f"{f.get('key')}({f.get('type', 'text')})" for f in (it.get("target_schema") or [])] or (it.get("target_fields") or [])
        lineas.append(f"- {it.get('name')} | {edad} | {it.get('region') or it.get('market')} | ${it.get('reseller_price')} | "
                      f"{'stock' if it.get('in_stock') else 'agotado'} | {'por usuario' if it.get('requires_target') else 'sin datos (codigo)'} | "
                      f"campos {campos or '-'}")
    if len(rbx) > 40:
        lineas.append(f"... y {len(rbx) - 40} mas")
    enviar(chat_id, "\n".join(lineas)[:4000])
    _rbx_ambiguos.clear(); _rbx_sin_etiqueta.clear(); _rbx_opciones.clear()
    mapa = rbx_emparejar(items)
    lineas = ["Paquetes del bot, solo 18+ (costo -> venta = ganancia):"]
    for n in RBX_PAQUETES:
        clave = str(n)
        it = mapa.get(clave)
        notas = []
        if _rbx_sin_etiqueta.get(clave):
            notas.append("sin etiqueta 18+/U18 (no se usa): " + " / ".join(
                f"{x.get('name')} [{x.get('product_id')}]" for x in _rbx_sin_etiqueta[clave][:4]))
        if not it:
            amb = _rbx_ambiguos.get(clave)
            txt = ("VARIOS 18+ posibles: " + " / ".join(f"{x.get('name')} [{x.get('product_id')}] ${x.get('reseller_price')}" for x in amb[:4])
                   + ". Fija RBX_IDS.") if amb else "NO ENCONTRADO"
            lineas.append(f"{clave} Robux: {txt}" + ("\n   " + "; ".join(notas) if notas else ""))
            continue
        costo = _rbx_costo(clave, it)
        extra = ""
        if it.get("in_stock") is False:
            extra = " AGOTADO (oculto)"
        _, faltan = rbx_target(dict(it, target_schema=it.get("target_schema") or [], target_fields=it.get("target_fields") or []), "usuario")
        if faltan:
            extra += f" ⚠️ pide: {', '.join(map(str, faltan))}"
        if clave in _rbx_opciones:
            notas.append(_rbx_opciones[clave])
        gan = linea_ganancia(costo, rbx_precio(n)) if costo is not None else f"costo ? -> venta ${rbx_precio(n):.2f}"
        lineas.append(f"{clave} Robux: {it.get('name', it.get('product_id'))} [{it.get('product_id')}]\n   " + gan + extra
                      + ("\n   " + "; ".join(notas) if notas else ""))
    enviar(chat_id, "\n".join(lineas)[:4000])
    return {"status": "ok"}

def confirmar_rbx(chat_id, usuario, es_admin, sesion):
    p = sesion["rbx_producto"]
    u_rbx = sesion["rbx_usuario"]
    cobra = cobra_saldo(usuario, es_admin)
    if cobra:
        u = sb_get_usuario(usuario)
        if float(u["saldo"]) <= 0 or p["precio"] > float(u["saldo"]):
            enviar(chat_id, f"Saldo insuficiente. Tu saldo: ${u['saldo']}")
            sesiones[chat_id]["paso"] = "menu"
            return {"status": "ok"}
        try:
            nuevo = sb_descontar_saldo(usuario, p["precio"])
        except Exception:
            nuevo = None
        if nuevo is None:
            enviar(chat_id, "Saldo insuficiente o no se pudo cobrar. Recarga cancelada.")
            sesiones[chat_id]["paso"] = "menu"
            return {"status": "ok"}

    def devolver():
        if cobra:
            try:
                sb_recargar_saldo(usuario, p["precio"])
            except Exception as e:
                print(f"[RBX] FALLO la devolucion a {usuario} ${p['precio']}: {e}", flush=True)
                _avisar_admin(f"Revisar: no se pudo devolver ${p['precio']:.2f} a {usuario} ({RBX_NOMBRE}).")

    def saldo_restante():
        return _saldo_de(usuario) if cobra else "-"

    prod_reg = {"nombre": p["nombre"], "precio": p["precio"]}
    idem = "rbx-" + uuid.uuid4().hex
    ref_corta = idem[4:12]
    payload, faltan = rbx_target(p, u_rbx)
    if faltan:
        devolver()
        enviar(chat_id, f"Este paquete pide datos que el bot no maneja. No se cobro. Tu saldo restante: ${saldo_restante()}")
        sesiones[chat_id]["paso"] = "menu"
        return {"status": "ok"}
    enviar(chat_id, f"Procesando recarga {RBX_NOMBRE}...")
    st, resp = c1_crear(p, payload, idem)

    if st is None or st >= 500:
        sb_guardar_recarga(usuario, f"{RBX_PREFIJO}{p['nombre']} (sin confirmar)", p["precio"], u_rbx, ref_corta, p["costo"])
        vigilado = sb_pend_crear(chat_id, usuario, None, None, idem, ref_corta, prod_reg, cobra, u_rbx, RBX_TIPO)
        sesiones[chat_id]["paso"] = "menu"
        _avisar_admin(f"Revisar {RBX_NOMBRE}: sin respuesta al crear el pedido (ref {ref_corta}, nota {idem}). "
                      f"{usuario} | {p['nombre']} | Usuario: {u_rbx}. Cobro retenido; el vigilante lo sigue.")
        enviar(chat_id, f"Tu recarga esta en verificacion. Ref: {ref_corta}\nTu saldo restante: ${saldo_restante()}"
                        + ("\nTe aviso por aqui cuando se confirme." if vigilado else ""))
        return {"status": "ok"}

    orden = c1_pedido(resp)
    if st not in (200, 201) or not orden.get("id"):
        devolver()
        code = c1_error(resp)[0]
        if code in ("insufficient_balance", "invalid_api_key", "insufficient_scope", "forbidden", "ip_not_allowed") or st in (401, 403):
            _avisar_admin_cli(f"rbx_{code or st}", f"⚠️ {RBX_NOMBRE}: Central One rechazo el pedido ({code or st}: {c1_error(resp)[1]}).")
        sesiones[chat_id]["paso"] = "menu"
        enviar(chat_id, f"Error: {rbx_error_texto(code, es_admin, resp)}\nNo se cobro. Tu saldo restante: ${saldo_restante()}")
        return {"status": "ok"}

    oid = orden.get("id")
    pedido = orden.get("reference_code") or oid
    estado = c1_clasificar(orden)
    intentos = 0
    while estado in C1_PEND and intentos < 5:
        time.sleep(3)
        intentos += 1
        try:
            o2 = c1_consultar(oid)
            if o2:
                orden = o2
                estado = c1_clasificar(o2) or estado
                pedido = o2.get("reference_code") or pedido
        except Exception:
            pass

    if estado in C1_FALLO:
        devolver()
        motivo = _neutro(c1_motivo(orden))
        enviar(chat_id, f"Error: la recarga {RBX_NOMBRE} no se pudo completar.{(' ' + motivo) if motivo else ''}\n"
                        f"No se cobro. Tu saldo restante: ${saldo_restante()}")
        sesiones[chat_id]["paso"] = "menu"
        return {"status": "ok"}

    sb_guardar_recarga(usuario, f"{RBX_PREFIJO}{p['nombre']}" + (" (PARCIAL)" if estado in C1_PARCIAL else ""),
                       p["precio"], u_rbx, pedido, p["costo"])
    if estado in C1_EXITO:
        enviar(chat_id,
            f"Recarga {RBX_NOMBRE} exitosa!\n\n"
            f"Usuario de Roblox: {u_rbx}\n"
            f"{p['corto']}\n"
            f"Pedido #: {ref_rbx(pedido, es_admin)}\n"
            f"Tu saldo restante: ${saldo_restante()}\n"
            f"Operador: {usuario}")
    elif estado in C1_PARCIAL:
        _rbx_aviso_parcial(chat_id, usuario, p["nombre"], u_rbx, pedido, saldo_restante())
    else:
        vigilado = sb_pend_crear(chat_id, usuario, None, None, idem, pedido, prod_reg, cobra, u_rbx, RBX_TIPO)
        enviar(chat_id,
            f"Tu recarga {RBX_NOMBRE} esta en proceso.\n\n"
            f"{p['corto']} | Usuario: {u_rbx}\n"
            f"Pedido #{ref_rbx(pedido, es_admin)}\n"
            f"Tu saldo restante: ${saldo_restante()}" + ("\n\nTe aviso por aqui cuando termine." if vigilado else ""))
    sesiones[chat_id]["paso"] = "menu"
    return {"status": "ok"}

def _rbx_aviso_parcial(chat_id, usuario, producto, u_rbx, pedido, saldo):
    enviar(chat_id,
        f"Tu recarga #{ref_cliente(pedido)} se entrego en parte.\n\n"
        f"{producto} | Usuario: {u_rbx}\n"
        f"No se devolvio saldo; el admin lo va a revisar.\n"
        f"Tu saldo: ${saldo}")
    _avisar_admin(f"Revisar {RBX_NOMBRE}: pedido #{pedido} entregado en parte (partially_completed).\n"
                  f"Usuario: {usuario} | {producto} | Usuario Roblox: {u_rbx}. No se devolvio saldo.")

def es_fila_rbx(fila):
    return str(fila.get("tipo") or "") == RBX_TIPO or str(fila.get("client_ref") or "").startswith("rbx-")

def vigilar_fila_rbx(fila):
    """Vigilante de pedidos Robux: mismas reglas que Blood Strike, mensajes sin nombrar al mayorista."""
    if not C1_API_KEY:
        return _vencido_manual(fila, RBX_NOMBRE)
    if not _c1_toca_revisar(fila):
        return None
    fid = fila["id"]
    if not sb_pend_cambiar(fid, "pendiente", {"estado": "revisando", "revisado": ahora_utc().strftime("%Y-%m-%dT%H:%M:%SZ")}):
        return None
    idem, ref = fila.get("client_ref"), fila.get("pedido_ref")
    sin_ref = ref == str(idem or "")[4:12]
    orden = None
    try:
        if not sin_ref:
            orden = c1_consultar(ref)
        if not orden:
            o = c1_buscar_por_nota(idem)
            orden = (c1_consultar(o["id"]) or o) if o and o.get("id") else None
    except Exception:
        orden = None
    estado = c1_clasificar(orden) if orden else ""
    pedido = (orden or {}).get("reference_code") or ref
    chat_id, usuario = fila["chat_id"], fila["usuario"]
    monto = float(fila.get("monto") or 0)
    linea = f"{fila['producto']} | Usuario: {fila.get('id_jugador')}"

    if estado in C1_EXITO:
        if sb_pend_cambiar(fid, "revisando", {"estado": "completado"}):
            sb_marcar_recarga(usuario, ref, {"producto": f"{RBX_PREFIJO}{fila['producto']}", "pedido_id": pedido})
            saldo = _saldo_de(usuario) if fila.get("cobrado") else "-"
            enviar(chat_id, f"Recarga exitosa!\n\n{fila['producto']}\nUsuario: {fila.get('id_jugador')}\n"
                            f"Pedido #: {ref_cliente(pedido)}\nTu saldo: ${saldo}")
        return "completado"

    if estado in C1_PARCIAL:
        if sb_pend_cambiar(fid, "revisando", {"estado": "parcial"}):
            sb_marcar_recarga(usuario, ref, {"producto": f"{RBX_PREFIJO}{fila['producto']} (PARCIAL)", "pedido_id": pedido})
            saldo = _saldo_de(usuario) if fila.get("cobrado") else "-"
            _rbx_aviso_parcial(chat_id, usuario, fila["producto"], fila.get("id_jugador"), pedido, saldo)
        return "parcial"

    if estado in C1_FALLO:
        if sb_pend_cambiar(fid, "revisando", {"estado": "reembolsado"}):
            sb_marcar_recarga(usuario, ref, {"producto": f"{RBX_PREFIJO}{fila['producto']} (REEMBOLSADO)", "monto": 0, "pedido_id": pedido})
            motivo = _neutro(c1_motivo(orden))
            extra = f"\n{motivo}" if motivo else ""
            if fila.get("cobrado"):
                try:
                    sb_recargar_saldo(usuario, monto)
                    enviar(chat_id, f"Tu recarga #{ref_cliente(pedido)} no se pudo completar.{extra}\n\n{linea}\n"
                                    f"Se te devolvieron ${monto:.2f}\nTu saldo: ${_saldo_de(usuario)}")
                except Exception as e:
                    print(f"[RBX WATCH] FALLO el reembolso de {usuario} ${monto} pedido {pedido}: {e}", flush=True)
                    _avisar_admin(f"Revisar: no se pudo devolver ${monto:.2f} a {usuario} (pedido {RBX_NOMBRE} #{pedido}).")
            else:
                enviar(chat_id, f"Tu recarga #{ref_cliente(pedido)} no se pudo completar.{extra}\n{linea}\nNo se cobro saldo.")
        return "reembolsado"

    vencido = (ahora_utc() - _creado_dt(fila)).total_seconds() > TCG_MAX_HORAS * 3600
    if vencido:
        if sb_pend_cambiar(fid, "revisando", {"estado": "revision_manual"}):
            _avisar_admin(
                f"Revision manual {RBX_NOMBRE}: pedido #{pedido} (nota {idem}) lleva mas de {TCG_MAX_HORAS}h sin terminar.\n"
                f"Usuario: {usuario} | {linea}\n"
                f"Monto: ${monto:.2f} ({'cobrado' if fila.get('cobrado') else 'no cobrado'}). El cobro se mantiene.")
        return "revision_manual"
    sb_pend_cambiar(fid, "revisando", {"estado": "pendiente", "intentos": int(fila.get("intentos") or 0) + 1})
    return None



# =====================================================================
# ===== TCG RG = proveedor RechargeGames (Free Fire LATAM, recarga directa) =====
# Docs: https://api.rechargegame.games/docs  (notas en rechargegames_api.md)
# Auth: header X-API-Key: gv_live_...  Base sin barra final (un POST a /v1/orders/ redirige 307 y se rompe).
# =====================================================================
RG_API_KEY = os.environ.get("RG_API_KEY")
RG_URL = os.environ.get("RG_BASE_URL", "https://api.rechargegame.games").rstrip("/")
RG_SOLO_ADMIN = os.environ.get("RG_SOLO_ADMIN", "0") == "1"   # 1 = forzar solo Admin; defecto: segun perfil (local)
RG_NAME_CHECK = os.environ.get("RG_NAME_CHECK", "1") != "0"   # 0 = no consultar region-check
RG_TEST = os.environ.get("RG_TEST", "0") == "1"               # pedidos de prueba (no cobran, no entregan de verdad)
RG_PREFIJO = "[TCG RG] "
RG_CMD = ("/tcgrg",)
RG_SALDO = ("/tcgrgsaldo",)
RG_ESTADO = ("/tcgrgestado",)
RG_CATALOGO = ("/tcgrgcatalogo",)
RG_CACHE_SEG = 15 * 60
RG_REGION = "LATAM"

# Mismos markups que TCG CO: 110 y 341 +21%; 572/1166/2398 +15%; 6160 +11%
# Costos de respaldo (USD, lista publica de RG al 2026-11-11) si GET /v1/products no responde
RG_COSTOS = {110: "0.68", 341: "2.04", 572: "3.43", 1166: "6.35", 2398: "12.65", 6160: "31.90"}
RG_PAQUETES = [110, 341, 572, 1166, 2398, 6160]
RG_KEYS = {
    110: "topup/free-fire/latam/110 Diamonds",
    341: "topup/free-fire/latam/341 Diamonds",
    572: "topup/free-fire/latam/572 Diamonds",
    1166: "topup/free-fire/latam/1166 Diamonds",
    2398: "topup/free-fire/latam/2398 Diamonds",
    6160: "topup/free-fire/latam/6160 Diamonds",
}

RG_PEND = ("PENDING",)
RG_EXITO = ("DELIVERED", "COMPLETED")
RG_PARCIAL = ("PARTIALLY_COMPLETED", "PARTIALLY_DELIVERED")
RG_FALLO = ("FAILED", "CANCELLED", "CANCELED", "REFUNDED")

RG_ERRORES = {
    "insufficient_balance": "Saldo insuficiente en el proveedor TCG RG",
    "out_of_stock": "Sin stock en TCG RG por ahora",
    "unknown_product": "Producto no disponible en TCG RG",
    "invalid_request": "Datos invalidos para TCG RG",
    "missing_api_key": "Falta la llave de TCG RG",
    "invalid_api_key": "Llave de TCG RG invalida o inactiva",
    "resellers_only": "La cuenta de TCG RG no es de revendedor",
    "not_found": "Pedido no encontrado en TCG RG",
    "rate_limited": "Demasiadas solicitudes a TCG RG, intenta en un minuto",
}

_rg_cache = {"t": 0, "items": None}
rg_refs_cortos = {}   # ref corta (8) -> buyer_ref completa

def _rg_ids_env():
    """RG_IDS opcional: JSON {"110": "topup/free-fire/latam/110 Diamonds", ...} para fijar las claves a mano."""
    try:
        d = json.loads(os.environ.get("RG_IDS") or "{}")
        return {int(k): str(v) for k, v in d.items() if v}
    except Exception:
        print("[TCG RG] RG_IDS no es un JSON valido; se ignora", flush=True)
        return {}

def rg_headers():
    return {"X-API-Key": RG_API_KEY, "Content-Type": "application/json"}

def _rg_json(r):
    try:
        d = r.json()
        return d if isinstance(d, (dict, list)) else {}
    except Exception:
        return {}

def rg_get(ruta, timeout=20, auth=True):
    # Nunca barra final: /v1/orders/ redirige 307 y rompe.
    url = f"{RG_URL}{ruta}"
    headers = rg_headers() if auth else {"Accept": "application/json"}
    r = requests.get(url, headers=headers, timeout=timeout)
    return r.status_code, _rg_json(r)

def rg_post(ruta, cuerpo, timeout=30):
    r = requests.post(f"{RG_URL}{ruta}", json=cuerpo, headers=rg_headers(), timeout=timeout)
    return r.status_code, _rg_json(r)

def rg_log(etiqueta, status, resp):
    try:
        print(f"[TCG RG DEBUG] {etiqueta} HTTP {status}: {json.dumps(_sin_secretos(resp), ensure_ascii=False)}", flush=True)
    except Exception:
        pass

def rg_error(resp):
    err = resp.get("error") if isinstance(resp, dict) and isinstance(resp.get("error"), dict) else {}
    code = str(err.get("code") or "")
    return code, RG_ERRORES.get(code) or err.get("message") or "Error desconocido"

def rg_catalogo(forzar=False):
    """GET /v1/products?game=free-fire. Cache ~15 min. Devuelve la lista plana de productos o None."""
    if not forzar and _rg_cache["items"] is not None and time.time() - _rg_cache["t"] < RG_CACHE_SEG:
        return _rg_cache["items"]
    try:
        st, d = rg_get("/v1/products?game=free-fire", timeout=15)
        if st == 200 and isinstance(d, dict):
            planos = []
            for cat in d.get("categories") or []:
                for grp in cat.get("groups") or []:
                    for it in grp.get("products") or []:
                        if not isinstance(it, dict):
                            continue
                        item = dict(it)
                        item["_game"] = cat.get("slug") or ""
                        item["_group"] = grp.get("slug") or ""
                        planos.append(item)
            _rg_cache.update(t=time.time(), items=planos)
            return planos
        rg_log("products", st, d)
    except Exception as e:
        print(f"[TCG RG] catalogo no disponible: {e}", flush=True)
    return _rg_cache["items"]  # ultima copia buena (o None)

def _rg_cantidades(nombre):
    nums = set()
    t = str(nombre or "").replace(".", "").replace(",", "")
    for a, b in re.findall(r"(\d+)\s*\+\s*(\d+)", t):
        nums.add(int(a) + int(b))
    nums.update(int(x) for x in re.findall(r"\d+", t))
    return nums

def _rg_es_ff_latam(it):
    key = str(it.get("product_key") or "").lower()
    grupo = str(it.get("_group") or "").lower()
    if "free-fire" not in key and "free fire" not in str(it.get("name") or "").lower():
        return False
    return grupo == "latam" or "/latam/" in key

def rg_emparejar(items):
    """paquete -> item del catalogo. RG_IDS manda; si no, busca Free Fire LATAM por cantidad (solo si es unico)."""
    por_key = {str(it.get("product_key")): it for it in (items or []) if it.get("product_key")}
    fijos = _rg_ids_env()
    res = {}
    candidatos = [it for it in (items or []) if _rg_es_ff_latam(it)]
    for n in RG_PAQUETES:
        if n in fijos:
            res[n] = por_key.get(fijos[n]) or {"product_key": fijos[n], "name": f"{n} Diamonds"}
            continue
        hits = [it for it in candidatos if n in _rg_cantidades(str(it.get("name") or it.get("product_key") or ""))]
        if len(hits) == 1:
            res[n] = hits[0]
        elif len(hits) > 1:
            # desempate: clave por defecto
            defk = RG_KEYS[n]
            exact = [it for it in hits if it.get("product_key") == defk]
            if len(exact) == 1:
                res[n] = exact[0]
            else:
                print(f"[TCG RG] paquete {n}: {len(hits)} productos posibles, fija RG_IDS", flush=True)
        elif RG_KEYS.get(n):
            res[n] = por_key.get(RG_KEYS[n]) or {"product_key": RG_KEYS[n], "name": f"{n} Diamonds"}
    return res

def rg_productos_con_precio():
    """Paquetes TCG RG. Precio = PRECIOS_RG (fijo). Las claves por defecto sirven sin catalogo.
    Si el costo vivo (o de respaldo) es >= precio, el paquete se bloquea y se avisa al Admin."""
    items = rg_catalogo()
    mapa = rg_emparejar(items)
    productos = []
    for n in RG_PAQUETES:
        it = mapa.get(n) or {"product_key": RG_KEYS[n], "name": f"{n} Diamonds"}
        key = str(it.get("product_key") or RG_KEYS[n])
        if it.get("out_of_stock") is True:
            continue
        costo = RG_COSTOS[n]
        try:
            if it.get("price") not in (None, ""):
                costo = str(Decimal(str(it["price"])))
        except Exception:
            pass
        precio = precio_venta(PRECIOS_RG, n)
        if Decimal(str(costo)) >= Decimal(str(precio)):
            avisar_paquete_bloqueado("TCG RG", n, costo, precio)
            continue
        productos.append({
            "paquete": n, "nombre": f"{n} Diamantes", "costo": costo,
            "precio": precio, "product_key": key,
            "product_label": it.get("name") or f"Free Fire {n} Diamonds",
        })
    return productos

def rg_validar(id_jugador):
    """('OK'|'WRONG_REGION'|...|None, nickname). Region-check es publico; el apodo NO es fiable."""
    if not RG_NAME_CHECK:
        return None, None
    try:
        st, d = rg_get(f"/v1/region-check?game=free-fire&uid={requests.utils.quote(str(id_jugador))}&region={RG_REGION}",
                       timeout=15, auth=False)
    except Exception:
        return None, None
    if st != 200 or not isinstance(d, dict):
        return None, None
    estado = str(d.get("status") or "") or None
    nombre = d.get("nickname") or d.get("username") or d.get("name")
    return estado, (str(nombre) if nombre else None)

def rg_clasificar(orden):
    return str((orden or {}).get("status") or "").upper()

def rg_motivo(orden):
    return str((orden or {}).get("failure_reason") or (orden or {}).get("delivery_note") or "") if orden else ""

def rg_consultar(ref):
    """GET /v1/orders/{order_id}. Devuelve la orden o None."""
    if not ref:
        return None
    st, d = rg_get(f"/v1/orders/{ref}", timeout=20)
    rg_log("order-status", st, d)
    return d if st == 200 and isinstance(d, dict) else None

def rg_buscar_por_ref(buyer_ref):
    """GET /v1/orders?buyer_ref=... (idempotencia)."""
    if not buyer_ref:
        return None
    st, d = rg_get(f"/v1/orders?buyer_ref={requests.utils.quote(str(buyer_ref))}", timeout=20)
    rg_log("order-list", st, d)
    if st != 200:
        return None
    if isinstance(d, dict):
        for k in ("orders", "data", "items"):
            if isinstance(d.get(k), list):
                return d[k][0] if d[k] else None
        if d.get("order_id"):
            return d
    if isinstance(d, list):
        return d[0] if d else None
    return None

def rg_crear(p, id_jugador, buyer_ref):
    """POST /v1/orders con reintentos SEGUROS (mismo buyer_ref). (status, resp) o (None, None) si nunca respondio."""
    cuerpo = {
        "product": f"Free Fire {p['paquete']} Diamonds",
        "product_key": p["product_key"],
        "region": RG_REGION,
        "quantity": 1,
        "player_id": str(id_jugador),
        "buyer_ref": buyer_ref,
    }
    if RG_TEST:
        cuerpo["test"] = True
    ultimo = (None, None)
    for intento in range(3):
        try:
            st, d = rg_post("/v1/orders", cuerpo, timeout=30)
            rg_log("order-create", st, d)
            ultimo = (st, d)
            if st is not None and st < 500:
                return st, d
        except Exception as e:
            print(f"[TCG RG] order-create sin respuesta (intento {intento + 1}): {e}", flush=True)
        time.sleep(2)
    return ultimo

def rg_activo_para(usuario, es_admin):
    if es_admin:
        return True
    return not RG_SOLO_ADMIN and ve_mayoristas(usuario, es_admin)

def webhook_rg(chat_id, texto, sesion, paso, usuario, es_admin):
    """Devuelve la respuesta si el mensaje es de TCG RG, o None para seguir con los demas."""
    partes = texto.split()
    cmd = partes[0] if partes else ""
    if not (cmd in RG_CMD + RG_SALDO + RG_ESTADO + RG_CATALOGO or paso.startswith("rg_")):
        return None
    if not rg_activo_para(usuario, es_admin):
        return no_disponible(chat_id, usuario, es_admin)
    if not RG_API_KEY:
        enviar(chat_id, "TCG RG no esta configurado (falta RG_API_KEY en Render).")
        sesiones[chat_id]["paso"] = "menu"
        return {"status": "ok"}

    if texto in RG_CMD:
        productos = rg_productos_con_precio()
        if not productos:
            enviar(chat_id, "TCG RG: no pude armar los paquetes de Free Fire.\n"
                            "Revisa con /tcgrgcatalogo o fija RG_IDS en Render.")
            return {"status": "ok"}
        sesiones[chat_id]["rg_productos"] = productos
        sesiones[chat_id]["paso"] = "rg_elegir"
        enviar(chat_id, "TCG RG\nElige el monto:", botones([etiqueta_precio(p) for p in productos]))
        return {"status": "ok"}

    if cmd in RG_SALDO and es_admin:
        try:
            st, d = rg_get("/v1/balance", timeout=20)
            if st == 200:
                enviar(chat_id, f"Saldo TCG RG: ${d.get('balance_usdt')} USDT")
            else:
                enviar(chat_id, f"Error TCG RG: {rg_error(d)[1]}")
        except Exception:
            enviar(chat_id, "No se pudo consultar el saldo de TCG RG.")
        return {"status": "ok"}

    if cmd in RG_CATALOGO and es_admin:
        return rg_mostrar_catalogo(chat_id)

    if cmd in RG_ESTADO:
        if len(partes) < 2:
            sesiones[chat_id]["paso"] = "rg_estado_pedir"
            enviar(chat_id, "Escribe el numero de pedido TCG RG:", teclado_menu())
            return {"status": "ok"}
        return rg_estado(chat_id, partes[1])

    if paso == "rg_estado_pedir":
        sesiones[chat_id]["paso"] = "menu"
        return rg_estado(chat_id, texto.strip())

    if paso == "rg_elegir":
        productos = sesion.get("rg_productos", [])
        producto = next((p for p in productos if etiqueta_precio(p) == texto), None)
        if not producto:
            enviar(chat_id, "Elige una opcion valida.", botones([etiqueta_precio(p) for p in productos]))
            return {"status": "ok"}
        if cobra_saldo(usuario, es_admin):
            u = sb_get_usuario(usuario)
            if float(u["saldo"]) <= 0 or producto["precio"] > float(u["saldo"]):
                enviar(chat_id, f"Saldo insuficiente. Tu saldo: ${u['saldo']}")
                sesiones[chat_id]["paso"] = "menu"
                return {"status": "ok"}
        sesiones[chat_id]["rg_producto"] = producto
        sesiones[chat_id]["paso"] = "rg_pedir_id"
        enviar(chat_id, f"{RG_PREFIJO}{etiqueta_precio(producto)}\n\nEscribe el ID del jugador en Free Fire:", teclado_menu())
        return {"status": "ok"}

    if paso == "rg_pedir_id":
        p = sesion["rg_producto"]
        estado_id, nombre = rg_validar(texto)
        if estado_id == "OK" and nombre:
            linea = f"Jugador (verificar, el nombre puede no ser exacto): {nombre}"
        elif estado_id == "WRONG_REGION":
            linea = "⚠️ RechargeGames indica que este ID no es de la region LATAM. Si confirmas, la recarga puede fallar y se te devuelve el saldo."
        elif estado_id in ("UID_NOT_FOUND", "NO_LOCK"):
            linea = "⚠️ RechargeGames no encontro este ID en LATAM. Si confirmas, la recarga puede fallar y se te devuelve el saldo."
        else:
            linea = "Nombre: no disponible"
        sesiones[chat_id]["rg_id_jugador"] = texto
        sesiones[chat_id]["rg_nombre"] = nombre if estado_id == "OK" else None
        sesiones[chat_id]["paso"] = "rg_confirmar"
        enviar(chat_id,
            f"Confirma la recarga TCG RG:\n\n"
            f"ID: {texto}\n"
            f"{linea}\n"
            f"{p['nombre']}\n"
            f"${p['precio']:.2f}\n\n"
            f"Confirmas?",
            botones(["Confirmar", "Cancelar"])
        )
        return {"status": "ok"}

    if paso == "rg_confirmar":
        if texto != "Confirmar":
            sesiones[chat_id]["paso"] = "menu"
            enviar(chat_id, "Recarga cancelada.")
            return {"status": "ok"}
        sesiones[chat_id]["paso"] = "procesando"
        with candado_usuario(usuario):
            return confirmar_rg(chat_id, usuario, es_admin, sesion)

    return None

def rg_mostrar_catalogo(chat_id):
    items = rg_catalogo(forzar=True)
    vivos = bool(items)
    if items is None:
        enviar(chat_id, "No se pudo leer el catalogo vivo de TCG RG (GET /v1/products requiere la llave).\n"
                        "Se usaran las claves y costos de respaldo (lista publica del 2026-11-11) hasta que responda.")
        items = []
    latam = [it for it in items if _rg_es_ff_latam(it)]
    mapa = rg_emparejar(items)
    lineas = [f"Free Fire LATAM en tu catalogo TCG RG ({len(latam)}):"]
    for it in latam[:40]:
        stock = "agotado" if it.get("out_of_stock") else "stock"
        lineas.append(f"- {it.get('name')} | ${it.get('price')} | {stock} | {it.get('product_key')}")
    if not vivos:
        lineas.append("(catalogo vivo no disponible; se listan las claves de respaldo)")
    lineas.append("\nPaquetes del bot (costo -> venta = ganancia):")
    for n in RG_PAQUETES:
        it = mapa.get(n)
        if it and (it.get("name") or it.get("product_key")):
            lineas.append(f"{n}: {it.get('name') or it.get('product_key')}")
        else:
            lineas.append(f"{n}: {RG_KEYS[n]} (respaldo)")
        costo = (it or {}).get("price")
        if costo in (None, ""):
            costo = RG_COSTOS[n]
        lineas.append("   " + linea_ganancia(costo, precio_venta(PRECIOS_RG, n)))
    enviar(chat_id, "\n".join(lineas)[:4000])
    return {"status": "ok"}

def confirmar_rg(chat_id, usuario, es_admin, sesion):
    p = sesion["rg_producto"]
    id_jugador = sesion["rg_id_jugador"]
    cobra = cobra_saldo(usuario, es_admin)
    if cobra:
        u = sb_get_usuario(usuario)
        if float(u["saldo"]) <= 0 or p["precio"] > float(u["saldo"]):
            enviar(chat_id, f"Saldo insuficiente. Tu saldo: ${u['saldo']}")
            sesiones[chat_id]["paso"] = "menu"
            return {"status": "ok"}
        try:
            nuevo = sb_descontar_saldo(usuario, p["precio"])
        except Exception:
            nuevo = None
        if nuevo is None:
            enviar(chat_id, "Saldo insuficiente o no se pudo cobrar. Recarga cancelada.")
            sesiones[chat_id]["paso"] = "menu"
            return {"status": "ok"}

    def devolver():
        if cobra:
            try:
                sb_recargar_saldo(usuario, p["precio"])
            except Exception as e:
                print(f"[TCG RG] FALLO la devolucion a {usuario} ${p['precio']}: {e}", flush=True)
                _avisar_admin(f"Revisar: no se pudo devolver ${p['precio']:.2f} a {usuario} (TCG RG).")

    def saldo_restante():
        if not cobra:
            return "-"
        return _saldo_de(usuario)

    # No empieza con "test:": en RG ese prefijo reserva el espacio de pedidos de prueba.
    buyer_ref = "rg-" + uuid.uuid4().hex
    ref_corta = buyer_ref[3:11]
    rg_refs_cortos[ref_corta] = buyer_ref
    enviar(chat_id, "Procesando recarga TCG RG...")
    st, resp = rg_crear(p, id_jugador, buyer_ref)

    if st is None or st >= 500:
        # No sabemos si entro: el cobro se mantiene y el vigilante lo busca por buyer_ref
        sb_guardar_recarga(usuario, f"{RG_PREFIJO}{p['nombre']} (sin confirmar)", p["precio"], id_jugador, ref_corta)
        vigilado = sb_pend_crear(chat_id, usuario, None, None, buyer_ref, ref_corta, p, cobra, id_jugador, "rg")
        sesiones[chat_id]["paso"] = "menu"
        aviso = "\nTe aviso por aqui cuando se confirme." if vigilado else ""
        enviar(chat_id, f"TCG RG no respondio. Ref: {ref_corta}\nRevisa con /tcgrgestado {ref_corta} antes de reintentar.\n"
                        f"Tu saldo restante: ${saldo_restante()}{aviso}")
        return {"status": "ok"}

    orden = resp if isinstance(resp, dict) else {}
    if st not in (200, 201) or not (orden.get("order_id") or orden.get("id")):
        devolver()
        sesiones[chat_id]["paso"] = "menu"
        enviar(chat_id, f"Error TCG RG: {rg_error(resp)[1]}\nNo se cobro. Tu saldo restante: ${saldo_restante()}")
        return {"status": "ok"}

    oid = orden.get("order_id") or orden.get("id")
    pedido = oid
    estado = rg_clasificar(orden)
    intentos = 0
    while estado in RG_PEND and intentos < 5:
        time.sleep(3)
        intentos += 1
        try:
            o2 = rg_consultar(oid)
            if o2:
                orden = o2
                estado = rg_clasificar(o2) or estado
                pedido = o2.get("order_id") or o2.get("id") or pedido
        except Exception:
            pass

    sesiones[chat_id]["tcgrg_ultimo"] = {"pedido": pedido, "id": oid, "buyer_ref": buyer_ref}
    if estado in RG_FALLO:
        devolver()
        motivo = rg_motivo(orden)
        extra = f" {motivo}" if motivo else ""
        enviar(chat_id, f"Pedido TCG RG #{pedido} fallido ({estado}).{extra}\nNo se cobro.\n"
                        f"Tu saldo restante: ${saldo_restante()}")
        sesiones[chat_id]["paso"] = "menu"
        return {"status": "ok"}

    sb_guardar_recarga(usuario, f"{RG_PREFIJO}{p['nombre']}" + (" (PARCIAL)" if estado in RG_PARCIAL else ""),
                       p["precio"], id_jugador, pedido)
    if estado in RG_EXITO:
        enviar(chat_id,
            f"Recarga TCG RG exitosa!\n\n"
            f"Jugador: {sesion.get('rg_nombre') or id_jugador}\n"
            f"{p['nombre']}\n"
            f"Pedido #: {pedido}\n"
            f"Tu saldo restante: ${saldo_restante()}\n"
            f"Operador: {usuario}"
        )
    elif estado in RG_PARCIAL:
        _rg_aviso_parcial(chat_id, usuario, p["nombre"], id_jugador, pedido, saldo_restante())
    else:
        vigilado = sb_pend_crear(chat_id, usuario, None, None, buyer_ref, pedido, p, cobra, id_jugador, "rg")
        aviso = "\nTe aviso por aqui cuando termine." if vigilado else ""
        enviar(chat_id,
            f"Pedido TCG RG en proceso.\n\n"
            f"{p['nombre']} | ID: {id_jugador}\n"
            f"Pedido #{pedido}\n"
            f"Tu saldo restante: ${saldo_restante()}\n\n"
            f"Consulta luego con:\n/tcgrgestado {pedido}{aviso}"
        )
    sesiones[chat_id]["paso"] = "menu"
    return {"status": "ok"}

def _rg_aviso_parcial(chat_id, usuario, producto, id_jugador, pedido, saldo):
    enviar(chat_id,
        f"Pedido TCG RG #{pedido} entregado en parte (partially_completed).\n\n"
        f"{producto} | ID: {id_jugador}\n"
        f"No se devolvio saldo; el admin lo va a revisar.\n"
        f"Tu saldo: ${saldo}")
    if not (ADMIN_CHAT_ID and str(ADMIN_CHAT_ID) == str(chat_id)):
        _avisar_admin(f"Revisar TCG RG: pedido #{pedido} entregado en parte (partially_completed).\n"
                      f"Usuario: {usuario} | {producto} | ID: {id_jugador}. No se devolvio saldo.")

def rg_estado(chat_id, ref):
    ref = ref.lstrip("#").strip()
    try:
        buyer = rg_refs_cortos.get(ref) or (ref if ref.startswith("rg-") else None)
        orden = rg_buscar_por_ref(buyer) if buyer else rg_consultar(ref)
        if orden and buyer and (orden.get("order_id") or orden.get("id")):
            orden = rg_consultar(orden.get("order_id") or orden.get("id")) or orden
        if not orden:
            enviar(chat_id, f"Pedido TCG RG #{ref} no encontrado.")
            return {"status": "ok"}
        motivo = rg_motivo(orden)
        estado = rg_clasificar(orden) or "desconocido"
        pedido = orden.get("order_id") or orden.get("id") or ref
        extra = f"\nMotivo: {motivo}" if motivo and estado in RG_FALLO else ""
        enviar(chat_id, f"Pedido TCG RG #{pedido}\nEstado: {estado}{extra}")
    except Exception:
        enviar(chat_id, "No se pudo consultar el estado en TCG RG.")
    return {"status": "ok"}

# ---- vigilante TCG RG ----
def es_fila_rg(fila):
    return fila.get("tipo") == "rg" or str(fila.get("client_ref") or "").startswith("rg-")

def _rg_toca_revisar(fila):
    """Sondear cada 30 s los primeros 5 min y despues cada 5 min."""
    from datetime import timedelta
    ahora = ahora_utc()
    if ahora - _creado_dt(fila) <= timedelta(minutes=5) or not fila.get("revisado"):
        return True
    try:
        rev = datetime.fromisoformat(str(fila["revisado"]).replace("Z", "+00:00"))
        return ahora - rev >= timedelta(minutes=5)
    except Exception:
        return True

def vigilar_fila_rg(fila):
    if not RG_API_KEY:
        return _vencido_manual(fila, "TCG RG")
    if not _rg_toca_revisar(fila):
        return None
    fid = fila["id"]
    if not sb_pend_cambiar(fid, "pendiente", {"estado": "revisando", "revisado": ahora_utc().strftime("%Y-%m-%dT%H:%M:%SZ")}):
        return None
    buyer, ref = fila.get("client_ref"), fila.get("pedido_ref")
    sin_ref = ref == str(buyer or "")[3:11]
    orden = None
    try:
        if sin_ref:
            o = rg_buscar_por_ref(buyer)
            orden = (rg_consultar(o.get("order_id") or o.get("id")) or o) if o else None
        else:
            orden = rg_consultar(ref)
            if not orden:
                o = rg_buscar_por_ref(buyer)
                orden = (rg_consultar(o.get("order_id") or o.get("id")) or o) if o else None
    except Exception:
        orden = None
    estado = rg_clasificar(orden) if orden else ""
    pedido = (orden or {}).get("order_id") or (orden or {}).get("id") or ref
    chat_id, usuario = fila["chat_id"], fila["usuario"]
    monto = float(fila.get("monto") or 0)
    linea = f"{fila['producto']} | ID: {fila.get('id_jugador')}"

    if estado in RG_EXITO:
        if sb_pend_cambiar(fid, "revisando", {"estado": "completado"}):
            sb_marcar_recarga(usuario, ref, {"producto": f"{RG_PREFIJO}{fila['producto']}", "pedido_id": pedido})
            saldo = _saldo_de(usuario) if fila.get("cobrado") else "-"
            enviar(chat_id, f"Recarga TCG RG completada\n\n{fila['producto']}\nID: {fila.get('id_jugador')}\nPedido #{pedido}\nTu saldo: ${saldo}")
        return "completado"

    if estado in RG_PARCIAL:
        if sb_pend_cambiar(fid, "revisando", {"estado": "parcial"}):
            sb_marcar_recarga(usuario, ref, {"producto": f"{RG_PREFIJO}{fila['producto']} (PARCIAL)", "pedido_id": pedido})
            saldo = _saldo_de(usuario) if fila.get("cobrado") else "-"
            _rg_aviso_parcial(chat_id, usuario, fila["producto"], fila.get("id_jugador"), pedido, saldo)
        return "parcial"

    if estado in RG_FALLO:
        if sb_pend_cambiar(fid, "revisando", {"estado": "reembolsado"}):
            sb_marcar_recarga(usuario, ref, {"producto": f"{RG_PREFIJO}{fila['producto']} (REEMBOLSADO)", "monto": 0, "pedido_id": pedido})
            motivo = rg_motivo(orden)
            extra = f"\n{motivo}" if motivo else ""
            if fila.get("cobrado"):
                try:
                    sb_recargar_saldo(usuario, monto)
                    enviar(chat_id, f"Pedido TCG RG #{pedido} fallido ({estado}).{extra}\n\n{linea}\n"
                                    f"Se te devolvieron ${monto:.2f}\nTu saldo: ${_saldo_de(usuario)}")
                except Exception as e:
                    print(f"[TCG RG WATCH] FALLO el reembolso de {usuario} ${monto} pedido {pedido}: {e}", flush=True)
                    _avisar_admin(f"Revisar: no se pudo devolver ${monto:.2f} a {usuario} (pedido TCG RG #{pedido}).")
            else:
                enviar(chat_id, f"Pedido TCG RG #{pedido} fallido ({estado}).{extra}\n{linea}\nNo se cobro saldo.")
        return "reembolsado"

    vencido = (ahora_utc() - _creado_dt(fila)).total_seconds() > TCG_MAX_HORAS * 3600
    if vencido:
        if sb_pend_cambiar(fid, "revisando", {"estado": "revision_manual"}):
            _avisar_admin(
                f"Revision manual TCG RG: pedido #{pedido} lleva mas de {TCG_MAX_HORAS}h sin terminar.\n"
                f"Usuario: {usuario} | {linea}\n"
                f"Monto: ${monto:.2f} ({'cobrado' if fila.get('cobrado') else 'no cobrado'}). El cobro se mantiene.")
        return "revision_manual"
    sb_pend_cambiar(fid, "revisando", {"estado": "pendiente", "intentos": int(fila.get("intentos") or 0) + 1})
    return None

# =====================================================================
# v14: VENTAS MANUALES + STOCK DE PINES + ANALISIS DE LA PROMO RD (solo Admin)
#   /v <ID> <monto>        registrar una venta hecha a mano (tambien /venta)
#   /historial <ID>        linea de tiempo de un ID
#   /cargarpines <monto>   cargar pines Hype (en el mismo mensaje o en el siguiente)
#   /stock [monto]         pines disponibles
#   /quitarpin <pin>       anular un pin
#   /nota <ref> <texto>    nota a una venta
#   /reportecsv, /reporte mes AAAA-MM | /reporte dias N   CSV para Excel
#   /promos                cuando vuelve la promo 50% de PagoStore RD
# Tablas: ventas_manual y pines_stock (bloque v14 de supabase_rpc.sql).
# =====================================================================
from datetime import timezone as _tz, timedelta as _td

TZ_EC = _tz(_td(hours=-5), "EC")    # Guayaquil (sin horario de verano)
TZ_RD = _tz(_td(hours=-4), "RD")    # Republica Dominicana (sin horario de verano)
PIN_ALERTA = int(os.environ.get("PIN_ALERTA", "3") or 3)
URL_VM = f"{SUPABASE_URL}/rest/v1/ventas_manual"
URL_PINES = f"{SUPABASE_URL}/rest/v1/pines_stock"

VM_MONTOS = ["100", "310", "520", "1060", "2180", "5600"]
VM_DOLARES = {"100": 1, "310": 3, "520": 5, "1060": 10, "2180": 20, "5600": 50}
VM_ETIQ = {"100": "110", "310": "341", "520": "572", "1060": "1166", "2180": "2398", "5600": "6160"}
VM_BOTONES_MONTO = [VM_ETIQ[m] for m in VM_MONTOS]

def vm_et(monto):
    """Nombre del monto como lo ve el Admin (110, 341, 572...). En la base se guardan las claves internas."""
    return VM_ETIQ.get(str(monto), str(monto))

VM_ALIAS = {"110": "100", "341": "310", "572": "520", "1166": "1060", "2398": "2180", "6160": "5600",
            "1": "100", "3": "310", "5": "520", "10": "1060", "20": "2180", "50": "5600"}

VM_PROMO_SI = "PagoStore promo ✅"
VM_PROMO_NO = "PagoStore sin promo ❌"
VM_METODOS = {   # boton -> metodo guardado
    VM_PROMO_SI: "pagostore_promo",
    VM_PROMO_NO: "pagostore_sin_promo",
    "PIN Hype": "pin_hype",
    "Central One": "central_one",
    "Pinxtore": "pinxtore",
    "TiendaGift": "tiendagift",
    "Otro": "otro",
}
VM_NOMBRES = {v: k for k, v in VM_METODOS.items()}
VM_NOMBRES.update({"pagostore_promo": "PagoStore promo", "pagostore_sin_promo": "PagoStore sin promo"})
VM_LISTO = "Listo"
VM_FALTA_SQL = ("Faltan las tablas de ventas manuales en Supabase.\n"
                "Ejecuta el bloque v14 de supabase_rpc.sql en Supabase > SQL Editor y vuelve a intentar.")
VM_SOLO_ADMIN = "Solo el admin puede usar esto."
VM_CMDS = ("/v", "/venta", "/historial", "/cargarpines", "/stock", "/quitarpin", "/nota", "/reportecsv", "/promos")
PIN_RE = re.compile(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}")

class FaltaTabla(Exception):
    pass

def vm_monto(valor):
    v = str(valor or "").strip().replace("$", "")
    v = VM_ALIAS.get(v, v)
    return v if v in VM_MONTOS else None

def vm_id_valido(valor):
    return bool(re.fullmatch(r"\d{6,13}", str(valor or "").strip()))

def pin_corto(pin):
    return "..." + str(pin or "")[-4:] if pin else ""

def extraer_pines(texto):
    """Pines tipo UUID, en mayusculas, sin repetir (en el orden en que vienen). Ignora lo demas de la linea."""
    vistos = []
    for m in PIN_RE.findall(texto or ""):
        p = m.upper()
        if p not in vistos:
            vistos.append(p)
    return vistos

def _utc_iso(dt):
    return dt.astimezone(_tz.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def _dt_fila(fila, campo="creado"):
    try:
        v = str(fila.get(campo)).replace("Z", "+00:00")
        dt = datetime.fromisoformat(v)
        return dt if dt.tzinfo else dt.replace(tzinfo=_tz.utc)
    except Exception:
        return None

def _fmt(dt, tz=TZ_EC, hora=True):
    if not dt:
        return "?"
    d = dt.astimezone(tz)
    return d.strftime("%d/%m %H:%M") if hora else d.strftime("%d/%m")

def _vm_req(metodo, url, **kw):
    """Llamada a Supabase. Lanza FaltaTabla si la tabla no existe; RuntimeError en otro error."""
    r = getattr(requests, metodo)(url, headers=kw.pop("headers", HEADERS_SB), timeout=15, **kw)
    if r.status_code >= 300:
        if _sb_tabla_falta(r):
            raise FaltaTabla()
        print(f"[VENTAS] supabase {metodo} {url.split('/rest/v1/')[-1].split('?')[0]} -> {r.status_code}", flush=True)
        raise RuntimeError(f"supabase {r.status_code}")
    try:
        return r.json()
    except Exception:
        return None

_REP = dict(HEADERS_SB, Prefer="return=representation")

def vm_guardar(orden, id_jugador, monto, metodo, promo=None, pin=None, nota=None):
    fila = {"orden": orden, "id_jugador": id_jugador, "monto": monto, "metodo": metodo,
            "promo": promo, "pin": pin, "nota": nota}
    data = _vm_req("post", URL_VM, headers=_REP, json=fila)
    return data[0] if isinstance(data, list) and data else dict(fila, id=None)

def vm_listar(filtro="", limite=100, orden="creado.desc"):
    data = _vm_req("get", f"{URL_VM}?select=*{filtro}&order={orden}&limit={limite}")
    return data if isinstance(data, list) else []

def vm_poner_nota(venta_id, nota):
    data = _vm_req("patch", f"{URL_VM}?id=eq.{venta_id}", headers=_REP, json={"nota": nota[:300]})
    return isinstance(data, list) and len(data) > 0

def pines_cargar(monto, pines):
    """Inserta pines nuevos; los que ya existen se saltan. Devuelve (agregados, duplicados)."""
    if not pines:
        return 0, 0
    filas = [{"pin": p, "monto": monto} for p in pines]
    data = _vm_req("post", f"{URL_PINES}?on_conflict=pin",
                   headers=dict(HEADERS_SB, Prefer="resolution=ignore-duplicates,return=representation"), json=filas)
    agregados = len(data) if isinstance(data, list) else 0
    return agregados, len(pines) - agregados

def pines_contar():
    data = _vm_req("get", f"{URL_PINES}?estado=eq.disponible&select=monto&limit=10000")
    cuenta = {m: 0 for m in VM_MONTOS}
    for f in data or []:
        m = str(f.get("monto"))
        cuenta[m] = cuenta.get(m, 0) + 1
    return cuenta

def pines_disponibles(monto, limite=5):
    data = _vm_req("get", f"{URL_PINES}?monto=eq.{monto}&estado=eq.disponible&select=id,pin,monto"
                          f"&order=cargado.asc,id.asc&limit={limite}")
    return data if isinstance(data, list) else []

def pin_tomar(monto, id_jugador):
    """Toma el pin mas antiguo disponible de ese monto de forma atomica (PATCH condicional).
    Si otro lo gano primero, prueba el siguiente. Devuelve la fila o None si no hay."""
    for _ in range(3):
        candidatos = pines_disponibles(monto)
        if not candidatos:
            return None
        for c in candidatos:
            data = _vm_req("patch", f"{URL_PINES}?id=eq.{c['id']}&estado=eq.disponible", headers=_REP,
                           json={"estado": "usado", "usado": _utc_iso(ahora_utc()), "id_jugador": id_jugador})
            if isinstance(data, list) and data:
                return data[0]
    return None

def pin_ligar_venta(pin_id, venta_id):
    try:
        _vm_req("patch", f"{URL_PINES}?id=eq.{pin_id}", json={"venta_id": venta_id})
    except Exception:
        pass

def pin_anular(pin):
    data = _vm_req("patch", f"{URL_PINES}?pin=eq.{pin}&estado=eq.disponible", headers=_REP, json={"estado": "anulado"})
    return isinstance(data, list) and len(data) > 0

def enviar_pin(chat_id, pin):
    """El pin solo, en monoespaciado, para copiarlo facil."""
    requests.post(f"{URL_TELEGRAM}/sendMessage", json={
        "chat_id": chat_id, "text": pin, "entities": [{"type": "code", "offset": 0, "length": len(pin)}]})

def enviar_documento(chat_id, nombre, contenido, caption=""):
    requests.post(f"{URL_TELEGRAM}/sendDocument", data={"chat_id": chat_id, "caption": caption[:1000]},
                  files={"document": (nombre, contenido, "text/csv")}, timeout=60)

# ---------- historial / avisos ----------
def _dias_entre(a, b, tz=TZ_EC):
    return (b.astimezone(tz).date() - a.astimezone(tz).date()).days

def _mismo_mes(a, b, tz=TZ_EC):
    a, b = a.astimezone(tz), b.astimezone(tz)
    return (a.year, a.month) == (b.year, b.month)

def vm_texto_historial(id_jugador, monto, filas, ahora=None):
    """Resumen corto para /v: ultima observacion por monto y avisos del monto pedido."""
    ahora = ahora or ahora_utc()
    obs = [f for f in filas if f.get("promo") is not None and _dt_fila(f)]
    if not filas:
        return "Sin registros de este ID."
    lineas = []
    ultimo = {}
    for f in sorted(obs, key=_dt_fila, reverse=True):
        ultimo.setdefault(str(f.get("monto")), f)
    if ultimo:
        partes = [f"{vm_et(m)} {'✅' if ultimo[m]['promo'] else '❌'} {_fmt(_dt_fila(ultimo[m]), hora=False)}"
                  for m in VM_MONTOS if m in ultimo]
        lineas.append("Promo por monto: " + " | ".join(partes))
    del_monto = [f for f in obs if str(f.get("monto")) == monto]
    usada = max((f for f in del_monto if f["promo"]), key=_dt_fila, default=None)
    sin = max((f for f in del_monto if not f["promo"]), key=_dt_fila, default=None)
    for f, que in ((usada, "usada"), (sin, "no disponible")):
        if not f:
            continue
        dt = _dt_fila(f)
        dias = _dias_entre(dt, ahora)
        mes = _mismo_mes(dt, ahora)
        aviso = "⚠️ " if (mes or dias <= 30) else ""
        lineas.append(f"{aviso}Promo {vm_et(monto)} {que} el {_fmt(dt, hora=False)} (hace {dias} dias, {'mismo mes' if mes else 'otro mes'})")
    if not usada and not sin:
        lineas.append(f"Promo {vm_et(monto)}: sin datos todavia.")
    ventas = [f for f in filas if f.get("metodo") != "pagostore_sin_promo"]
    if ventas:
        f = max(ventas, key=lambda x: _dt_fila(x) or ahora)
        lineas.append(f"Ultima venta: {_fmt(_dt_fila(f))} | {vm_et(f.get('monto'))} | {VM_NOMBRES.get(f.get('metodo'), f.get('metodo'))}")
    return "\n".join(lineas)

def vm_linea(f):
    promo = "" if f.get("promo") is None else (" | promo ✅" if f["promo"] else " | sin promo ❌")
    pin = f" | pin {pin_corto(f['pin'])}" if f.get("pin") else ""
    nota = f" | {f['nota']}" if f.get("nota") else ""
    return (f"{_fmt(_dt_fila(f))} | {vm_et(f.get('monto'))} | {VM_NOMBRES.get(f.get('metodo'), f.get('metodo'))}"
            f"{promo}{pin}{nota} | #{f.get('id')}")

# ---------- analisis de la promo ----------
def promo_casos(filas):
    """Casos donde la promo 'volvio': una observacion (usada ✅ o no disponible ❌) seguida mas tarde
    por un uso ✅ del mismo ID y monto. Se compara con la observacion anterior mas reciente."""
    grupos = {}
    for f in filas:
        if f.get("promo") is None or not _dt_fila(f):
            continue
        grupos.setdefault((str(f.get("id_jugador")), str(f.get("monto"))), []).append(f)
    casos = []
    for (idj, monto), fs in grupos.items():
        fs.sort(key=_dt_fila)
        for antes, despues in zip(fs, fs[1:]):
            if not despues["promo"]:
                continue
            a, b = _dt_fila(antes), _dt_fila(despues)
            casos.append({"id": idj, "monto": monto, "antes": a, "despues": b,
                          "antes_uso": bool(antes["promo"]),
                          "dias": round((b - a).total_seconds() / 86400, 1),
                          "mes_nuevo": not _mismo_mes(a, b, TZ_EC),
                          "mes_nuevo_rd": not _mismo_mes(a, b, TZ_RD)})
    return casos, grupos

def promo_texto(filas):
    casos, grupos = promo_casos(filas)
    n_obs = sum(len(v) for v in grupos.values())
    if not n_obs:
        return ("Aun no hay datos de la promo RD.\n"
                "Registra cada revision con /v: 'PagoStore promo ✅' si la tenia o 'PagoStore sin promo ❌' si no. "
                "Con el tiempo aqui veras cuando vuelve la promo.")
    cab = f"Promo 50% PagoStore RD\nRevisiones: {n_obs} ({len(grupos)} ID+monto)\n"
    if not casos:
        return (cab + "\nTodavia no hay casos de promo que haya vuelto a un ID.\n"
                "Cuando un ID que ya la uso (o no la tenia) vuelva con promo ✅, aqui aparece.")
    x = sum(1 for c in casos if c["mes_nuevo"])
    y = len(casos) - x
    zmin = min(c["dias"] for c in casos)
    mejor = min(casos, key=lambda c: (c["dias"], not c["antes_uso"]))
    def linea(c):
        mes = "mes nuevo" if c["mes_nuevo"] else "mismo mes"
        if c["mes_nuevo"] != c["mes_nuevo_rd"]:
            mes += f" (en hora RD: {'mes nuevo' if c['mes_nuevo_rd'] else 'mismo mes'})"
        return (f"ID {c['id']} | {vm_et(c['monto'])}: {'usada' if c['antes_uso'] else 'sin promo'} {_fmt(c['antes'])} "
                f"(RD {_fmt(c['antes'], TZ_RD)}) -> volvio {_fmt(c['despues'])} (RD {_fmt(c['despues'], TZ_RD)}) "
                f"= {c['dias']:g} dias, {mes}")
    txt = (cab + f"\n{len(casos)} casos: volvio en mes nuevo {x} veces; volvio dentro del mismo mes {y} veces; "
           f"dias minimos entre uso y vuelta {zmin:g}.\n\n"
           f"Caso mas util (la vuelta mas rapida):\n{linea(mejor)}\n")
    otros = sorted(casos, key=lambda c: c["despues"], reverse=True)[:8]
    txt += "\nUltimos casos:\n" + "\n".join(linea(c) for c in otros) + "\n"
    if y == 0 and zmin < 28:
        lectura = ("Todas las vueltas fueron en un mes nuevo, y algunas en menos de 28 dias: "
                   "apunta a que la promo se reinicia el dia 1 de cada mes.")
    elif y > 0 and x == 0:
        lectura = ("Las vueltas pasan dentro del mismo mes: no depende del mes calendario. "
                   "Mira los dias: si siempre son unos 30, va por jugador (cada ~30 dias).")
    elif y > 0:
        lectura = ("Hay vueltas en mes nuevo y tambien dentro del mismo mes: aun no hay un patron claro. "
                   "Sigue registrando, sobre todo los 'sin promo' a fin y a inicio de mes.")
    else:
        lectura = ("Todas las vueltas fueron en mes nuevo, pero con 28 dias o mas: todavia no se puede "
                   "separar 'dia 1 del mes' de 'cada ~30 dias'. Lo que mas ayuda: revisar IDs que la usaron "
                   "a fin de mes apenas empiece el mes siguiente.")
    hora = " Las horas en RD van entre parentesis, por si el reinicio sigue la hora de RD."
    return txt + "\nComo leerlo: " + lectura + hora

# ---------- reporte CSV ----------
def vm_rango(args, ahora=None):
    """args: [] | ['mes','2026-12'] | ['dias','7'] | ['2026-12']. Devuelve (desde_utc, hasta_utc, titulo) o None."""
    ahora = (ahora or ahora_utc()).astimezone(TZ_EC)
    a = [x.lower() for x in args]
    if a and a[0] == "mes":
        a = a[1:]
    if not a:
        y, m = ahora.year, ahora.month
    elif len(a) == 2 and a[0] == "dias" and a[1].isdigit() and 0 < int(a[1]) <= 3660:
        n = int(a[1])
        desde = (ahora - _td(days=n - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return desde, ahora + _td(minutes=1), f"ultimos {n} dias"
    elif len(a) == 1 and re.fullmatch(r"\d{4}-\d{1,2}", a[0]) and 1 <= int(a[0].split("-")[1]) <= 12:
        y, m = int(a[0].split("-")[0]), int(a[0].split("-")[1])
    else:
        return None
    desde = datetime(y, m, 1, tzinfo=TZ_EC)
    hasta = datetime(y + (m == 12), m % 12 + 1, 1, tzinfo=TZ_EC)
    return desde, hasta, f"{y}-{m:02d}"

def vm_csv(filas):
    import csv, io
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    w.writerow(["fecha", "id_jugador", "monto", "metodo", "promo", "pin", "nota", "orden"])
    for f in filas:
        dt = _dt_fila(f)
        promo = "" if f.get("promo") is None else ("si" if f["promo"] else "no")
        w.writerow([dt.astimezone(TZ_EC).strftime("%Y-%m-%d %H:%M") if dt else "", f.get("id_jugador") or "",
                    vm_et(f.get("monto")) if f.get("monto") else "", VM_NOMBRES.get(f.get("metodo"), f.get("metodo") or ""), promo,
                    str(f.get("pin") or "")[-4:], f.get("nota") or "", f.get("orden") or ""])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")

def vm_resumen(filas, titulo):
    ventas = [f for f in filas if f.get("metodo") != "pagostore_sin_promo"]
    obs_no = len(filas) - len(ventas)
    por_met, por_monto = {}, {}
    for f in ventas:
        k = VM_NOMBRES.get(f.get("metodo"), f.get("metodo"))
        por_met[k] = por_met.get(k, 0) + 1
        por_monto[str(f.get("monto"))] = por_monto.get(str(f.get("monto")), 0) + 1
    t = f"Reporte {titulo}: {len(ventas)} ventas"
    if obs_no:
        t += f" + {obs_no} revisiones sin promo"
    if por_met:
        t += "\nPor metodo: " + ", ".join(f"{k} {v}" for k, v in sorted(por_met.items(), key=lambda x: -x[1]))
        t += "\nPor monto: " + ", ".join(f"{vm_et(m)}: {por_monto[m]}" for m in VM_MONTOS + sorted(set(por_monto) - set(VM_MONTOS)) if m in por_monto)
    return t

def vm_reporte(chat_id, args):
    rango = vm_rango(args)
    if not rango:
        enviar(chat_id, "Uso: /reportecsv (mes actual), /reporte mes 2026-12 o /reporte dias 7")
        return {"status": "ok"}
    desde, hasta, titulo = rango
    filas = vm_listar(f"&creado=gte.{_utc_iso(desde)}&creado=lt.{_utc_iso(hasta)}", limite=10000, orden="creado.asc")
    if not filas:
        enviar(chat_id, f"No hay ventas manuales en {titulo}.")
        return {"status": "ok"}
    resumen = vm_resumen(filas, titulo)
    enviar_documento(chat_id, f"ventas_{titulo.replace(' ', '_')}.csv", vm_csv(filas), resumen)
    enviar(chat_id, resumen)
    return {"status": "ok"}

# ---------- flujo /v ----------
def vm_teclado(sin_pagostore=False, sin_pin=False):
    ops = [k for k in VM_METODOS if not (sin_pagostore and k.startswith("PagoStore")) and not (sin_pin and k == "PIN Hype")]
    return botones(ops)

def vm_texto_stock(cuenta):
    return " | ".join(f"{vm_et(m)}: {cuenta.get(m, 0)}" for m in VM_MONTOS)

def vm_registrar(chat_id, sesion, boton):
    vm = sesion["vm"]
    idj, monto, orden = vm["id"], vm["monto"], vm["orden"]
    metodo = VM_METODOS[boton]
    if metodo == "pagostore_sin_promo":
        vm_guardar(orden, idj, monto, metodo, promo=False)
        vm["sin_pagostore"] = True
        enviar(chat_id, f"Anotado: {vm_et(monto)} sin promo para {idj}. Con que lo recargaste?",
               vm_teclado(True, vm.get("sin_pin", False)))
        return {"status": "ok"}
    pin = None
    if metodo == "pin_hype":
        fila_pin = pin_tomar(monto, idj)
        if not fila_pin:
            vm["sin_pin"] = True
            enviar(chat_id, f"No hay pines de {vm_et(monto)} en stock. Elige otro metodo:",
                   vm_teclado(vm.get("sin_pagostore", False), True))
            return {"status": "ok"}
        pin = fila_pin["pin"]
    venta = vm_guardar(orden, idj, monto, metodo, promo=True if metodo == "pagostore_promo" else None, pin=pin)
    ref = venta.get("id")
    if pin:
        pin_ligar_venta(fila_pin["id"], ref)
        enviar_pin(chat_id, pin)
    sesion["paso"] = "vm_nota"
    sesion["vm"] = {"venta_id": ref}
    enviar(chat_id, f"✅ Registrado #{ref}: {idj} | {vm_et(monto)} | {VM_NOMBRES[metodo]}. "
                    f"Escribe una nota (cliente, precio) o toca Listo.", botones([VM_LISTO]))
    if pin:
        try:
            quedan = pines_contar().get(monto, 0)
            if quedan <= PIN_ALERTA:
                enviar(chat_id, f"⚠️ Quedan {quedan} pines de {vm_et(monto)}. Carga mas con /cargarpines {vm_et(monto)}")
        except Exception:
            pass
    return {"status": "ok"}

def vm_cmd_v(chat_id, partes):
    if len(partes) == 1:   # /v solo: primero el monto con botones, luego el ID
        sesiones[chat_id]["paso"] = "vm_v_monto"
        sesiones[chat_id].pop("vm_v_id", None)
        enviar(chat_id, "Elige el monto:", botones(VM_BOTONES_MONTO))
        return {"status": "ok"}
    if len(partes) == 2 and vm_id_valido(partes[1]):   # /v <ID>: falta el monto
        sesiones[chat_id]["paso"] = "vm_v_monto"
        sesiones[chat_id]["vm_v_id"] = partes[1]
        enviar(chat_id, f"ID {partes[1]}. Elige el monto:", botones(VM_BOTONES_MONTO))
        return {"status": "ok"}
    if len(partes) < 3 or not vm_id_valido(partes[1]) or not vm_monto(partes[2]):
        enviar(chat_id, "Uso: /v (y eliges el monto) o /v <ID> <monto>\nEj: /v 123456789 572\nMontos: 110 341 572 1166 2398 6160\n"
                        "(ID: solo numeros, 6 a 13 cifras)")
        return {"status": "ok"}
    return vm_iniciar_venta(chat_id, partes[1], vm_monto(partes[2]))

def vm_iniciar_venta(chat_id, idj, monto):
    filas = vm_listar(f"&id_jugador=eq.{idj}", limite=200)
    sesiones[chat_id]["paso"] = "vm_metodo"
    sesiones[chat_id].pop("vm_v_id", None)
    sesiones[chat_id]["vm"] = {"id": idj, "monto": monto, "orden": uuid.uuid4().hex[:8]}
    enviar(chat_id, f"ID {idj} | {vm_et(monto)} 💎 (" + "$" + f"{VM_DOLARES[monto]})\n{vm_texto_historial(idj, monto, filas)}\n\nComo salio?",
           vm_teclado())
    return {"status": "ok"}

def vm_pedir_pines(chat_id, monto, aviso=""):
    sesiones[chat_id]["paso"] = "vm_pines"
    sesiones[chat_id]["vm_pines_monto"] = monto
    enviar(chat_id, aviso + f"Pega los pines de {vm_et(monto)} (puedes pegar varios, uno por línea)", teclado_menu())
    return {"status": "ok"}

def vm_cmd_pines(chat_id, monto, texto):
    pines = extraer_pines(texto)
    if not pines:
        return vm_pedir_pines(chat_id, monto)
    agregados, dup = pines_cargar(monto, pines)
    sesiones[chat_id]["paso"] = "menu"
    sesiones[chat_id].pop("vm_pines_monto", None)
    stock = pines_contar().get(monto, 0)
    enviar(chat_id, f"Pines {vm_et(monto)}: {agregados} agregados, {dup} repetidos (ya estaban). Stock de {vm_et(monto)}: {stock}",
           QUITAR_TECLADO)
    return {"status": "ok"}

def _webhook_vm(chat_id, texto, sesion, paso, usuario, es_admin):
    partes = texto.split()
    cmd = partes[0].lower() if partes and texto.startswith("/") else ""
    es_cmd = cmd in VM_CMDS or (cmd == "/reporte" and len(partes) > 1)
    if not es_cmd and paso not in ("vm_metodo", "vm_nota", "vm_pines", "vm_pines_monto", "vm_v_monto", "vm_v_id"):
        return None
    if not es_admin:
        if es_cmd:
            enviar(chat_id, VM_SOLO_ADMIN)
            return {"status": "ok"}
        return None
    if cmd in ("/v", "/venta"):
        return vm_cmd_v(chat_id, partes)
    if cmd == "/historial":
        if len(partes) < 2 or not vm_id_valido(partes[1]):
            enviar(chat_id, "Uso: /historial <ID>")
            return {"status": "ok"}
        filas = vm_listar(f"&id_jugador=eq.{partes[1]}", limite=30)
        if not filas:
            enviar(chat_id, f"No hay registros del ID {partes[1]}.")
        else:
            enviar(chat_id, f"Historial {partes[1]} (lo mas nuevo primero):\n" + "\n".join(vm_linea(f) for f in filas))
        return {"status": "ok"}
    if cmd == "/cargarpines":
        if len(partes) == 1:   # /cargarpines solo: elegir el monto con botones
            sesiones[chat_id]["paso"] = "vm_pines_monto"
            enviar(chat_id, "De que monto son los pines?", botones(VM_BOTONES_MONTO))
            return {"status": "ok"}
        monto = vm_monto(partes[1])
        if not monto:
            enviar(chat_id, "Monto no valido. Usa /cargarpines y elige el monto, o /cargarpines 572")
            return {"status": "ok"}
        return vm_cmd_pines(chat_id, monto, texto.split(None, 2)[2] if len(partes) > 2 else "")
    if cmd == "/stock":
        cuenta = pines_contar()
        msg = f"Pines disponibles:\n{vm_texto_stock(cuenta)}\nTotal: {sum(cuenta.values())}"
        monto = vm_monto(partes[1]) if len(partes) > 1 else None
        if monto:
            lista = pines_disponibles(monto, limite=50)
            msg += f"\n\n{vm_et(monto)} (orden de salida): " + (", ".join(pin_corto(p["pin"]) for p in lista) or "ninguno")
        enviar(chat_id, msg)
        return {"status": "ok"}
    if cmd == "/quitarpin":
        pines = extraer_pines(texto)
        if not pines:
            enviar(chat_id, "Uso: /quitarpin <pin completo>")
            return {"status": "ok"}
        enviar(chat_id, f"Pin {pin_corto(pines[0])} anulado." if pin_anular(pines[0])
               else f"No encontre el pin {pin_corto(pines[0])} disponible (no existe o ya se uso).")
        return {"status": "ok"}
    if cmd == "/nota":
        if len(partes) < 3 or not partes[1].lstrip("#").isdigit():
            enviar(chat_id, "Uso: /nota <ref> <texto>\nEj: /nota 15 Juan pago 4.50")
            return {"status": "ok"}
        ref = partes[1].lstrip("#")
        ok = vm_poner_nota(ref, texto.split(None, 2)[2])
        enviar(chat_id, f"Nota guardada en #{ref}." if ok else f"No encontre la venta #{ref}.")
        return {"status": "ok"}
    if cmd in ("/reportecsv", "/reporte"):
        return vm_reporte(chat_id, partes[1:])
    if cmd == "/promos":
        filas = vm_listar("&promo=not.is.null", limite=10000, orden="creado.asc")
        enviar(chat_id, promo_texto(filas))
        return {"status": "ok"}
    if paso == "vm_pines":
        monto = sesion.get("vm_pines_monto")
        if not extraer_pines(texto):
            return vm_pedir_pines(chat_id, monto, "No encontre ningun pin valido.\n")
        return vm_cmd_pines(chat_id, monto, texto)
    if paso == "vm_pines_monto":
        monto = vm_monto(texto)
        if not monto:
            enviar(chat_id, "Elige un monto de los botones.", botones(VM_BOTONES_MONTO))
            return {"status": "ok"}
        return vm_pedir_pines(chat_id, monto)
    if paso == "vm_v_monto":
        monto = vm_monto(texto)
        if not monto:
            enviar(chat_id, "Elige un monto de los botones.", botones(VM_BOTONES_MONTO))
            return {"status": "ok"}
        idj = sesion.get("vm_v_id")
        if idj:
            return vm_iniciar_venta(chat_id, idj, monto)
        sesion["vm_v_monto"] = monto
        sesion["paso"] = "vm_v_id"
        enviar(chat_id, f"Monto {vm_et(monto)}. Escribe el ID del jugador:", teclado_menu())
        return {"status": "ok"}
    if paso == "vm_v_id":
        if not vm_id_valido(texto):
            enviar(chat_id, "ID no valido. Escribe el ID del jugador (solo numeros, 6 a 13 cifras):", teclado_menu())
            return {"status": "ok"}
        return vm_iniciar_venta(chat_id, texto.strip(), sesion.get("vm_v_monto"))
    if paso == "vm_metodo":
        vm = sesion.get("vm") or {}
        permitidos = [k for k in VM_METODOS if not (vm.get("sin_pagostore") and k.startswith("PagoStore"))
                      and not (vm.get("sin_pin") and k == "PIN Hype")]
        if texto not in permitidos:
            enviar(chat_id, "Elige una opcion de los botones.", vm_teclado(vm.get("sin_pagostore", False), vm.get("sin_pin", False)))
            return {"status": "ok"}
        return vm_registrar(chat_id, sesion, texto)
    if paso == "vm_nota":
        ref = (sesion.get("vm") or {}).get("venta_id")
        sesion["paso"] = "menu"
        sesion.pop("vm", None)
        if texto.strip().lower() == VM_LISTO.lower():
            enviar(chat_id, "Listo.", QUITAR_TECLADO)
        elif ref and vm_poner_nota(ref, texto.strip()):
            enviar(chat_id, f"Nota guardada en #{ref}.", QUITAR_TECLADO)
        else:
            enviar(chat_id, "No se pudo guardar la nota. Usa /nota <ref> <texto>.", QUITAR_TECLADO)
        return {"status": "ok"}
    return None

def webhook_vm(chat_id, texto, sesion, paso, usuario, es_admin):
    """Ventas manuales (solo Admin). Devuelve None si el mensaje no es de esta seccion."""
    try:
        return _webhook_vm(chat_id, texto, sesion, paso, usuario, es_admin)
    except FaltaTabla:
        if chat_id in sesiones:
            sesiones[chat_id]["paso"] = "menu"
        enviar(chat_id, VM_FALTA_SQL, QUITAR_TECLADO)
        return {"status": "ok"}
    except Exception as e:
        print(f"[VENTAS] error: {type(e).__name__}", flush=True)
        enviar(chat_id, "No se pudo completar (error con Supabase). Intenta de nuevo.")
        return {"status": "ok"}

# ===== Vigilante de pedidos TCG pendientes (persistido en Supabase) =====
URL_PEND = f"{SUPABASE_URL}/rest/v1/pendientes_tcg"

def ahora_utc():
    from datetime import timezone
    return datetime.now(timezone.utc)

def _sb_tabla_falta(r):
    if r.status_code == 404:
        return True
    try:
        cuerpo = r.json()
        return isinstance(cuerpo, dict) and str(cuerpo.get("code", "")) in ("PGRST205", "PGRST204", "42P01", "PGRST202")
    except Exception:
        return False

def _falta_columna_tipo(r):
    try:
        cuerpo = r.json()
    except Exception:
        cuerpo = None
    texto = (json.dumps(cuerpo) if cuerpo is not None else str(getattr(r, "text", ""))).lower()
    return r.status_code in (400, 404) and ("pgrst204" in texto or "tipo" in texto or "42703" in texto)

def sb_pend_crear(chat_id, usuario, internal_id, panel, client_ref, pedido_ref, p, cobrado, id_jugador, tipo="ff"):
    """Guarda el pedido pendiente. Devuelve True si quedo vigilado; False si la tabla no existe o falla."""
    fila = {
        "chat_id": chat_id, "usuario": usuario,
        "internal_order_id": internal_id, "panel_id": panel,
        "client_ref": client_ref, "pedido_ref": str(pedido_ref),
        "producto": p["nombre"], "monto": p["precio"], "cobrado": bool(cobrado),
        "id_jugador": id_jugador, "estado": "pendiente", "intentos": 0,
    }
    if tipo and tipo != "ff":
        fila["tipo"] = tipo  # columna opcional; si no existe, el tipo se deduce del nombre del producto
    try:
        r = requests.post(URL_PEND, headers=dict(HEADERS_SB, Prefer="return=minimal"), json=fila, timeout=15)
        if r.status_code >= 300 and "tipo" in fila and _falta_columna_tipo(r):
            print("[TCG WATCH] falta la columna pendientes_tcg.tipo (ejecuta supabase_rpc.sql); guardando sin ella", flush=True)
            fila.pop("tipo")
            r = requests.post(URL_PEND, headers=dict(HEADERS_SB, Prefer="return=minimal"), json=fila, timeout=15)
        if r.status_code >= 300:
            print(f"[TCG WATCH] no se pudo guardar pendiente ({r.status_code}): {getattr(r, "text", "")[:300]}", flush=True)
            return False
        return True
    except Exception as e:
        print(f"[TCG WATCH] error guardando pendiente: {e}", flush=True)
        return False

def sb_pend_liberar_trabados():
    """Si un worker murio a mitad de revision, la fila vuelve a 'pendiente' tras 5 minutos."""
    from datetime import timedelta
    limite = (ahora_utc() - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        requests.patch(f"{URL_PEND}?estado=eq.revisando&revisado=lt.{limite}",
                       headers=HEADERS_SB, json={"estado": "pendiente"}, timeout=15)
    except Exception:
        pass

def sb_pend_listar():
    sb_pend_liberar_trabados()
    try:
        r = requests.get(f"{URL_PEND}?estado=eq.pendiente&select=*&order=creado.asc&limit=50", headers=HEADERS_SB, timeout=15)
        if r.status_code >= 300:
            print(f"[TCG WATCH] tabla pendientes_tcg no disponible ({r.status_code}). Ejecuta supabase_rpc.sql", flush=True)
            return []
        filas = r.json()
        return filas if isinstance(filas, list) else []
    except Exception as e:
        print(f"[TCG WATCH] error listando pendientes: {e}", flush=True)
        return []

def sb_pend_cambiar(fila_id, de_estado, cambios):
    """PATCH condicional (atomico): solo cambia si sigue en de_estado. Devuelve True si esta llamada lo gano."""
    try:
        r = requests.patch(
            f"{URL_PEND}?id=eq.{fila_id}&estado=eq.{de_estado}",
            headers=dict(HEADERS_SB, Prefer="return=representation"),
            json=cambios, timeout=15)
        if r.status_code >= 300:
            return False
        filas = r.json()
        return isinstance(filas, list) and len(filas) > 0
    except Exception:
        return False

def sb_marcar_recarga(usuario, pedido_ref, cambios):
    try:
        requests.patch(
            f"{SUPABASE_URL}/rest/v1/recargas?usuario=eq.{usuario}&pedido_id=eq.{pedido_ref}",
            headers=HEADERS_SB, json=cambios, timeout=15)
    except Exception as e:
        print(f"[TCG WATCH] no se pudo actualizar recargas: {e}", flush=True)

def _creado_dt(fila):
    from datetime import timezone
    try:
        v = str(fila.get("creado")).replace("Z", "+00:00")
        dt = datetime.fromisoformat(v)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return ahora_utc()

def _avisar_admin(texto):
    destinos = [ADMIN_CHAT_ID] if ADMIN_CHAT_ID else [cid for cid, s in sesiones.items() if s.get("es_admin")]
    for cid in destinos:
        try:
            enviar(cid, texto)
        except Exception:
            pass

def _saldo_de(usuario):
    try:
        return sb_get_usuario(usuario)["saldo"]
    except Exception:
        return "?"

def vigilar_fila(fila):
    """Revisa un pendiente. Devuelve el estado final aplicado o None si sigue pendiente."""
    if es_fila_rbx(fila):
        return vigilar_fila_rbx(fila)
    if es_fila_bs(fila):
        return vigilar_fila_bs(fila)
    if es_fila_c1(fila):
        return vigilar_fila_c1(fila)
    if es_fila_rg(fila):
        return vigilar_fila_rg(fila)
    # Filas viejas de LioGames (tipo ff/roblox u otras): ese proveedor ya no se consulta.
    return vigilar_fila_retiro(fila)

def _vencido_manual(fila, etiqueta):
    """Si el pedido lleva mas de TCG_MAX_HORAS, pasa a revision manual y avisa al admin."""
    vencido = (ahora_utc() - _creado_dt(fila)).total_seconds() > TCG_MAX_HORAS * 3600
    if not vencido:
        return None
    fid = fila["id"]
    if not sb_pend_cambiar(fid, "pendiente", {"estado": "revisando", "revisado": ahora_utc().strftime("%Y-%m-%dT%H:%M:%SZ")}):
        return None
    pedido = fila.get("panel_id") or fila.get("internal_order_id") or fila.get("pedido_ref")
    linea = f"{fila.get('producto')} | ID: {fila.get('id_jugador')}"
    monto = float(fila.get("monto") or 0)
    if sb_pend_cambiar(fid, "revisando", {"estado": "revision_manual"}):
        _avisar_admin(
            f"Revision manual {etiqueta}: pedido #{pedido} lleva mas de {TCG_MAX_HORAS}h sin terminar.\n"
            f"Usuario: {fila.get('usuario')} | {linea}\n"
            f"Monto: ${monto:.2f} ({'cobrado' if fila.get('cobrado') else 'no cobrado'}). El cobro se mantiene.")
    return "revision_manual"

def vigilar_fila_retiro(fila):
    """LioGames se retiro del bot. No se llama su API; a las 24 h pasa a revision manual."""
    return _vencido_manual(fila, "LioGames (ya no esta en el bot)")

_pasada_lock = threading.Lock()

def watcher_pasada():
    """Una vuelta del vigilante. Devuelve un resumen."""
    resumen = {"revisados": 0, "finalizados": 0}
    if not SUPABASE_URL or not (C1_API_KEY or RG_API_KEY):
        return resumen
    if not _pasada_lock.acquire(blocking=False):
        resumen["ocupado"] = True
        return resumen
    try:
        for fila in sb_pend_listar():
            resumen["revisados"] += 1
            try:
                if vigilar_fila(fila):
                    resumen["finalizados"] += 1
            except Exception as e:
                print(f"[TCG WATCH] error en fila {fila.get('id')}: {e}", flush=True)
    finally:
        _pasada_lock.release()
    return resumen

def _hilo_vigilante():
    while True:
        try:
            watcher_pasada()
        except Exception as e:
            print(f"[TCG WATCH] error en la pasada: {e}", flush=True)
        time.sleep(TCG_WATCH_SEGUNDOS)

_vigilante_iniciado = False

def iniciar_vigilante():
    global _vigilante_iniciado
    if _vigilante_iniciado or not TCG_WATCHER:
        return False
    _vigilante_iniciado = True
    threading.Thread(target=_hilo_vigilante, name="tcg-vigilante", daemon=True).start()
    return True

@app.route("/check-pendientes")
def check_pendientes():
    if CHECK_TOKEN and not hmac.compare_digest(request.args.get("token", ""), CHECK_TOKEN):
        return {"ok": False, "error": "token invalido"}, 403
    return {"ok": True, **watcher_pasada()}, 200

@app.route("/")
def index():
    return "Bot activo v15", 200

iniciar_vigilante()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)

from fastapi import FastAPI, HTTPException, Request, Response, Depends
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from math import exp, factorial
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request as URLRequest, urlopen
from urllib.error import HTTPError, URLError
from datetime import datetime, time as datetime_time, timedelta
from zoneinfo import ZoneInfo

import os
import json
import time
import base64
import hashlib
import hmac
import secrets
import re

BASE = Path(__file__).resolve().parent
APP_VERSION = "0.6.16"
TIMEZONE = ZoneInfo("America/Bogota")
COOKIE_NAME = "apuesta_session"
SESSION_DAYS = 7
FREE_DAILY_LIMIT = 2
PREMIUM_DAILY_LIMIT = 6
PREMIUM_DURATION_DAYS = 30
ADMIN_EMAIL = "alejandrocaar10@hotmail.com"
REDIS_PREFIX = "apuesta-perfecta:v1:"

app = FastAPI(title="APUESTA PERFECTA PRO", version=APP_VERSION)
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")

# --------------------------------------------------
# UPSTASH REDIS REST
# --------------------------------------------------

CACHE = {}
# Métricas locales de diagnóstico: no generan consultas adicionales a SportAPI
# ni escrituras extra en Redis. Se reinician cuando Render reinicia el proceso.
CACHE_METRICS = {
    "local_hits": 0,
    "redis_hits": 0,
    "misses": 0,
    "expired_local": 0,
    "sportapi_requests": 0,
    "redis_read_errors": 0,
    "redis_write_ok": 0,
    "redis_write_errors": 0,
    "lock_waits": 0,
    "by_path": {}
}


def cache_metric(name, path=None):
    CACHE_METRICS[name] = CACHE_METRICS.get(name, 0) + 1
    if path:
        by_path = CACHE_METRICS["by_path"]
        if path not in by_path and len(by_path) >= 30:
            path = "otros"
        by_path[path] = by_path.get(path, 0) + 1


# Política central de caché compartida en Upstash Redis.
# El caché histórico dura 48 horas para evitar repetir consultas de equipos
# y estadísticas ya descargadas. El calendario se refresca cada 6 horas.
CACHE_SECONDS = 21600
TEAM_CACHE_SECONDS = 172800
FIXTURE_HISTORY_CACHE_SECONDS = 172800
CALENDAR_CACHE_SECONDS = 21600
LEAGUE_CACHE_SECONDS = 21600

REDIS_URL = os.getenv("UPSTASH_REDIS_REST_URL", "").rstrip("/")
REDIS_TOKEN = os.getenv("UPSTASH_REDIS_REST_TOKEN", "")
REDIS_LAST_ERROR = None


def redis_command(command):
    """Ejecuta un comando Redis. None puede ser una respuesta válida de Redis."""
    global REDIS_LAST_ERROR
    if not REDIS_URL or not REDIS_TOKEN:
        REDIS_LAST_ERROR = "Faltan UPSTASH_REDIS_REST_URL o UPSTASH_REDIS_REST_TOKEN."
        return None
    try:
        body = json.dumps(command).encode("utf-8")
        req = URLRequest(
            REDIS_URL,
            data=body,
            headers={
                "Authorization": f"Bearer {REDIS_TOKEN}",
                "Content-Type": "application/json"
            },
            method="POST"
        )
        with urlopen(req, timeout=8) as response:
            result = json.loads(response.read().decode("utf-8"))
        if isinstance(result, dict) and result.get("error"):
            REDIS_LAST_ERROR = str(result["error"])[:300]
            return None
        REDIS_LAST_ERROR = None
        return result.get("result") if isinstance(result, dict) else None
    except HTTPError as error:
        try:
            detail = error.read().decode("utf-8", errors="replace")
        except Exception:
            detail = "Sin detalles adicionales."
        REDIS_LAST_ERROR = f"HTTP {error.code}: {detail[:300]}"
        return None
    except URLError as error:
        REDIS_LAST_ERROR = f"Error de conexión: {str(error.reason)[:200]}"
        return None
    except Exception as error:
        REDIS_LAST_ERROR = f"{type(error).__name__}: {str(error)[:200]}"
        return None


def redis_required(command):
    """
    Exige que Redis responda sin confundir un resultado null válido
    (por ejemplo, GET de una clave inexistente o SET NX duplicado)
    con un error de conexión.
    """
    global REDIS_LAST_ERROR
    REDIS_LAST_ERROR = None
    result = redis_command(command)
    if REDIS_LAST_ERROR is not None:
        diagnostic = REDIS_LAST_ERROR
        # El detalle queda en los logs de Render para identificar el comando fallido.
        print(f"UPSTASH_COMMAND_ERROR: {diagnostic}")
        raise HTTPException(
            status_code=503,
            detail="El servicio de cuentas no está disponible. Revisa la conexión con Upstash."
        )
    return result


def cache_encode(data):
    if isinstance(data, tuple) and len(data) == 2 and isinstance(data[0], bytes):
        return json.dumps({
            "__type": "image",
            "bytes": base64.b64encode(data[0]).decode("ascii"),
            "content_type": data[1]
        })
    return json.dumps(data, ensure_ascii=False)


def cache_decode(value):
    try:
        data = json.loads(value)
        if isinstance(data, dict) and data.get("__type") == "image":
            return (base64.b64decode(data["bytes"]), data["content_type"])
        return data
    except Exception:
        return None


def cache_get(key, max_age=CACHE_SECONDS):
    global REDIS_LAST_ERROR
    item = CACHE.get(key)
    if item:
        if time.time() - item["time"] <= max_age:
            cache_metric("local_hits")
            return item["data"]
        CACHE.pop(key, None)
        cache_metric("expired_local")

    remoto = redis_command(["GET", REDIS_PREFIX + "cache:" + key])
    if REDIS_LAST_ERROR is not None:
        cache_metric("redis_read_errors")
        return None
    if remoto is not None:
        data = cache_decode(remoto)
        if data is not None:
            CACHE[key] = {"time": time.time(), "data": data}
            cache_metric("redis_hits")
            return data
    cache_metric("misses")
    return None


def cache_set(key, data, ttl=CACHE_SECONDS):
    global REDIS_LAST_ERROR
    CACHE[key] = {"time": time.time(), "data": data}
    if ttl <= 0:
        return
    try:
        result = redis_command([
            "SET", REDIS_PREFIX + "cache:" + key,
            cache_encode(data), "EX", int(ttl)
        ])
        if REDIS_LAST_ERROR is not None or result != "OK":
            cache_metric("redis_write_errors")
        else:
            cache_metric("redis_write_ok")
    except Exception:
        cache_metric("redis_write_errors")


# --------------------------------------------------
# CUENTAS, AUTENTICACIÓN Y LÍMITES DIARIOS
# --------------------------------------------------

class RegisterInput(BaseModel):
    email: str = Field(min_length=5, max_length=254)
    password: str = Field(min_length=8, max_length=128)


class LoginInput(BaseModel):
    email: str = Field(min_length=5, max_length=254)
    password: str = Field(min_length=8, max_length=128)


class AdminPlanInput(BaseModel):
    email: str = Field(min_length=5, max_length=254)
    plan: str = Field(pattern="^(free|premium)$")


def normalize_email(email):
    email = email.strip().lower()
    if not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", email):
        raise HTTPException(status_code=400, detail="Correo electrónico no válido.")
    return email


def user_key(email):
    encoded = base64.urlsafe_b64encode(email.encode("utf-8")).decode("ascii").rstrip("=")
    return REDIS_PREFIX + "user:" + encoded


def hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1)
    return {
        "salt": base64.b64encode(salt).decode("ascii"),
        "hash": base64.b64encode(digest).decode("ascii")
    }


def verify_password(password, user):
    try:
        salt = base64.b64decode(user["password_salt"])
        expected = base64.b64decode(user["password_hash"])
        actual = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1)
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def auth_secret():
    secret = os.getenv("AUTH_SECRET", "")
    if len(secret) < 32:
        raise HTTPException(
            status_code=503,
            detail="Falta configurar AUTH_SECRET (mínimo 32 caracteres) en Render."
        )
    return secret.encode("utf-8")


def create_session(email):
    expires = int(time.time()) + SESSION_DAYS * 86400
    payload = base64.urlsafe_b64encode(
        json.dumps({"email": email, "exp": expires}, separators=(",", ":")).encode("utf-8")
    ).decode("ascii").rstrip("=")
    signature = hmac.new(auth_secret(), payload.encode("ascii"), hashlib.sha256).digest()
    token_sig = base64.urlsafe_b64encode(signature).decode("ascii").rstrip("=")
    return payload + "." + token_sig


def read_session(token):
    try:
        payload, supplied_sig = token.split(".", 1)
        expected = hmac.new(auth_secret(), payload.encode("ascii"), hashlib.sha256).digest()
        actual = base64.urlsafe_b64decode(supplied_sig + "=" * (-len(supplied_sig) % 4))
        if not hmac.compare_digest(expected, actual):
            return None
        raw = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        data = json.loads(raw.decode("utf-8"))
        if int(data.get("exp", 0)) < int(time.time()):
            return None
        return normalize_email(data["email"])
    except Exception:
        return None


def actualizar_vencimiento_premium(user, email):
    """
    Aplica y persiste el vencimiento de PREMIUM.
    Los planes nuevos duran 30 días. Las cuentas PREMIUM antiguas que no
    tengan fecha reciben una única fecha de transición de 30 días desde
    su primera validación tras esta actualización.
    """
    if normalize_email(email) == ADMIN_EMAIL:
        return user

    if str(user.get("plan", "free")).lower() != "premium":
        user.pop("premium_expires_at", None)
        return user

    ahora = datetime.now(TIMEZONE)
    vencimiento_raw = user.get("premium_expires_at")

    if not vencimiento_raw:
        vencimiento = ahora + timedelta(days=PREMIUM_DURATION_DAYS)
        user["premium_expires_at"] = vencimiento.isoformat()
        user["updated_at"] = ahora.isoformat()
        redis_required(["SET", user_key(email), json.dumps(user)])
        return user

    try:
        vencimiento = datetime.fromisoformat(str(vencimiento_raw))
        if vencimiento.tzinfo is None:
            vencimiento = vencimiento.replace(tzinfo=TIMEZONE)
        else:
            vencimiento = vencimiento.astimezone(TIMEZONE)
    except (TypeError, ValueError):
        # Una fecha inválida nunca debe conceder PREMIUM indefinidamente.
        vencimiento = ahora

    if ahora >= vencimiento:
        user["plan"] = "free"
        user.pop("premium_expires_at", None)
        user["updated_at"] = ahora.isoformat()
        redis_required(["SET", user_key(email), json.dumps(user)])
        return user

    # Normaliza la fecha para que las respuestas usen siempre la zona Bogotá.
    user["premium_expires_at"] = vencimiento.isoformat()
    return user


def get_current_user(request: Request):
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
    email = read_session(token) if token else None
    if not email:
        raise HTTPException(status_code=401, detail="Inicia sesión para analizar partidos.")
    raw = redis_required(["GET", user_key(email)])
    if not raw:
        raise HTTPException(status_code=401, detail="La cuenta no existe o la sesión ya no es válida.")
    try:
        user = json.loads(raw)
    except Exception:
        raise HTTPException(status_code=503, detail="No se pudo leer la cuenta.")
    user["email"] = email
    user = actualizar_vencimiento_premium(user, email)
    return user


def is_admin_user(user):
    """Reconoce la cuenta administradora por su correo verificado en sesión."""
    return normalize_email(user.get("email", "")) == ADMIN_EMAIL


def has_premium_access(user):
    """El administrador conserva acceso total; PREMIUM requiere no estar vencido."""
    if is_admin_user(user):
        return True
    if str(user.get("plan", "free")).lower() != "premium":
        return False
    vencimiento_raw = user.get("premium_expires_at")
    if not vencimiento_raw:
        return False
    try:
        vencimiento = datetime.fromisoformat(str(vencimiento_raw))
        if vencimiento.tzinfo is None:
            vencimiento = vencimiento.replace(tzinfo=TIMEZONE)
        return datetime.now(TIMEZONE) < vencimiento.astimezone(TIMEZONE)
    except (TypeError, ValueError):
        return False


def require_premium_user(user=Depends(get_current_user)):
    if not has_premium_access(user):
        raise HTTPException(
            status_code=403,
            detail="Esta función es exclusiva del plan PREMIUM. Actualiza tu plan para desbloquearla."
        )
    return user


def public_user(user):
    day = datetime.now(TIMEZONE).date().isoformat()
    if is_admin_user(user):
        return {
            "email": user["email"],
            "plan": "ADMINISTRADOR",
            "daily_limit": "ILIMITADO",
            "analyses_used": 0,
            "analyses_remaining": "ILIMITADOS",
            "is_admin": True,
            "date": day,
            "timezone": "America/Bogota"
        }

    plan = user.get("plan", "free")
    limit = PREMIUM_DAILY_LIMIT if plan == "premium" else FREE_DAILY_LIMIT
    used_value = redis_required(["GET", REDIS_PREFIX + "usage:" + user["email"] + ":" + day])
    try:
        used = int(used_value or 0)
    except (TypeError, ValueError):
        used = 0
    return {
        "email": user["email"],
        "plan": plan,
        "daily_limit": limit,
        "analyses_used": used,
        "analyses_remaining": max(0, limit - used),
        "is_admin": False,
        "premium_expires_at": user.get("premium_expires_at") if plan == "premium" else None,
        "date": day,
        "timezone": "America/Bogota"
    }


def consume_analysis(user):
    # La cuenta administradora no consume cupos ni incrementa el contador diario.
    if is_admin_user(user):
        return 0, None

    now = datetime.now(TIMEZONE)
    day = now.date().isoformat()
    key = REDIS_PREFIX + "usage:" + user["email"] + ":" + day
    plan = user.get("plan", "free")
    limit = PREMIUM_DAILY_LIMIT if plan == "premium" else FREE_DAILY_LIMIT

    # INCR es atómico. El primer uso fija la expiración al siguiente día de Bogotá.
    used = redis_required(["INCR", key])
    used = int(used)
    if used == 1:
        tomorrow = now.date() + timedelta(days=1)
        midnight = datetime.combine(tomorrow, datetime_time.min, tzinfo=TIMEZONE)
        ttl = max(60, int((midnight - now).total_seconds()) + 60)
        redis_required(["EXPIRE", key, ttl])

    if used > limit:
        redis_required(["DECR", key])
        raise HTTPException(
            status_code=429,
            detail=f"Has alcanzado tu límite de {limit} análisis diarios del plan {plan.upper()}."
        )
    return used, limit



# --------------------------------------------------
# CHAT COMUNITARIO TEMPORAL (SIN IA NI SPORTAPI)
# --------------------------------------------------
CHAT_WINDOW_SECONDS = 6 * 60 * 60
CHAT_MAX_MESSAGES = 10
CHAT_PRESENCE_SECONDS = 75
CHAT_JOIN_NOTICE_SECONDS = 120
CHAT_TEXT_MAX_LENGTH = 300
CHAT_LINK_PATTERN = re.compile(
    r"(?i)(https?://|www\.|t\.me(?:/|\b)|telegram\.me(?:/|\b)|"
    r"bit\.ly(?:/|\b)|tinyurl(?:\.com)?(?:/|\b)|"
    r"(?:^|\s)[a-z0-9-]+\.(?:com|net|org|co|io|app|dev|info|biz|me|tv|gg|xyz|site|online|store|link|ly|to|pe|es|uk|us|br|mx|ar|cl|ec|ve|pa|do|gt|hn|sv|ni|cr|bo|py|uy)(?:\b|/))"
)

class ChatMessageInput(BaseModel):
    message: str = Field(min_length=1, max_length=CHAT_TEXT_MAX_LENGTH)


def chat_identity(user):
    email = normalize_email(user.get("email", ""))
    digest = hashlib.sha256(email.encode("utf-8")).hexdigest()
    return digest[:20], "Usuario-" + digest[:4].upper()


def chat_bucket():
    now = int(time.time())
    bucket = now // CHAT_WINDOW_SECONDS
    expires_in = max(1, ((bucket + 1) * CHAT_WINDOW_SECONDS) - now)
    return bucket, expires_in


CHAT_PULSE_SCRIPT = """
local active = KEYS[1]
local joins = KEYS[2]
local messages = KEYS[3]
local uid = ARGV[1]
local label = ARGV[2]
local now = tonumber(ARGV[3])
local presence_ttl = tonumber(ARGV[4])
local join_ttl = tonumber(ARGV[5])
local old = redis.call('ZSCORE', active, uid)
redis.call('ZREMRANGEBYSCORE', active, '-inf', now - presence_ttl)
redis.call('ZADD', active, now, uid)
redis.call('EXPIRE', active, presence_ttl + 60)
if (not old) or tonumber(old) < (now - presence_ttl) then
  redis.call('ZADD', joins, now, label .. '|' .. uid)
end
redis.call('ZREMRANGEBYSCORE', joins, '-inf', now - join_ttl)
redis.call('EXPIRE', joins, join_ttl + 60)
local count = redis.call('ZCARD', active)
local recent = redis.call('ZREVRANGE', joins, 0, 4)
local latest = redis.call('LRANGE', messages, 0, 9)
return {count, recent, latest}
"""

CHAT_SEND_SCRIPT = """
local key = KEYS[1]
local item = ARGV[1]
local ttl = tonumber(ARGV[2])
redis.call('LPUSH', key, item)
redis.call('LTRIM', key, 0, 9)
redis.call('EXPIRE', key, ttl)
return redis.call('LRANGE', key, 0, 9)
"""


def chat_decode_state(raw):
    if not isinstance(raw, list) or len(raw) < 3:
        raise HTTPException(status_code=503, detail="No se pudo leer el estado del chat.")
    count = int(raw[0] or 0)
    joins_raw = raw[1] if isinstance(raw[1], list) else []
    messages_raw = raw[2] if isinstance(raw[2], list) else []
    joins = []
    for item in joins_raw:
        try:
            label = str(item).split("|", 1)[0]
            joins.append(label)
        except Exception:
            continue
    messages = []
    for item in messages_raw:
        try:
            parsed = json.loads(item)
            if isinstance(parsed, dict):
                messages.append(parsed)
        except Exception:
            continue
    return count, joins, list(reversed(messages))


@app.get("/api/chat/state")
def chat_state(user=Depends(get_current_user)):
    uid, label = chat_identity(user)
    bucket, expires_in = chat_bucket()
    prefix = REDIS_PREFIX + "chat:"
    raw = redis_required([
        "EVAL", CHAT_PULSE_SCRIPT, 3,
        prefix + "active", prefix + "joins", prefix + "messages:" + str(bucket),
        uid, label, int(time.time()), CHAT_PRESENCE_SECONDS, CHAT_JOIN_NOTICE_SECONDS
    ])
    count, joins, messages = chat_decode_state(raw)
    return {
        "online": count,
        "recent_joins": joins,
        "messages": messages,
        "messages_kept": CHAT_MAX_MESSAGES,
        "reset_in_seconds": expires_in,
        "text_only": True
    }


@app.post("/api/chat/send")
def chat_send(data: ChatMessageInput, user=Depends(get_current_user)):
    message = str(data.message or "").strip()
    if not message:
        raise HTTPException(status_code=422, detail="Escribe un mensaje antes de enviarlo.")
    if len(message) > CHAT_TEXT_MAX_LENGTH:
        raise HTTPException(status_code=422, detail=f"El mensaje no puede superar {CHAT_TEXT_MAX_LENGTH} caracteres.")
    if CHAT_LINK_PATTERN.search(message):
        raise HTTPException(status_code=400, detail="El chat solo permite texto. No se permiten enlaces ni páginas web.")
    if any(ord(ch) < 32 and ch not in "\n\t" for ch in message):
        raise HTTPException(status_code=400, detail="El mensaje contiene caracteres no permitidos.")
    uid, label = chat_identity(user)
    bucket, expires_in = chat_bucket()
    item = {
        "id": secrets.token_hex(8),
        "user": label,
        "message": message,
        "timestamp": int(time.time())
    }
    redis_required([
        "EVAL", CHAT_SEND_SCRIPT, 1,
        REDIS_PREFIX + "chat:messages:" + str(bucket),
        json.dumps(item, ensure_ascii=False), expires_in
    ])
    return {"sent": True, "message": item, "messages_kept": CHAT_MAX_MESSAGES}


@app.post("/api/auth/register")
def register(data: RegisterInput, response: Response):
    # Validar la firma de sesión antes de guardar al usuario en Redis.
    # Así evitamos crear una cuenta si falta AUTH_SECRET o es demasiado corto.
    session_secret = auth_secret()
    email = normalize_email(data.email)
    password_data = hash_password(data.password)
    user = {
        "email": email,
        "password_salt": password_data["salt"],
        "password_hash": password_data["hash"],
        "plan": "free",
        "created_at": datetime.now(TIMEZONE).isoformat()
    }
    created = redis_required(["SET", user_key(email), json.dumps(user), "NX"])
    if created != "OK":
        raise HTTPException(status_code=409, detail="Ese correo ya está registrado.")
    response.set_cookie(
        COOKIE_NAME, create_session(email),
        max_age=SESSION_DAYS * 86400, httponly=True,
        secure=True, samesite="lax", path="/"
    )
    return {"success": True, "user": public_user(user), "message": "Cuenta creada. Bienvenido."}


@app.post("/api/auth/login")
def login(data: LoginInput, response: Response):
    email = normalize_email(data.email)
    raw = redis_required(["GET", user_key(email)])
    if not raw:
        raise HTTPException(status_code=401, detail="Correo o contraseña incorrectos.")
    try:
        user = json.loads(raw)
    except Exception:
        raise HTTPException(status_code=503, detail="No se pudo leer la cuenta.")
    if not verify_password(data.password, user):
        raise HTTPException(status_code=401, detail="Correo o contraseña incorrectos.")
    response.set_cookie(
        COOKIE_NAME, create_session(email),
        max_age=SESSION_DAYS * 86400, httponly=True,
        secure=True, samesite="lax", path="/"
    )
    return {"success": True, "user": public_user({**user, "email": email}), "message": "Sesión iniciada."}


@app.get("/api/auth/me")
def auth_me(user=Depends(get_current_user)):
    return {"success": True, "user": public_user(user)}


@app.post("/api/auth/logout")
def logout(response: Response):
    response.delete_cookie(COOKIE_NAME, path="/", secure=True, httponly=True, samesite="lax")
    return {"success": True, "message": "Sesión cerrada."}


@app.get("/api/admin/cache-stats")
def admin_cache_stats(admin=Depends(get_current_user)):
    """Diagnóstico de caché sin llamar a SportAPI ni modificar claves de Redis."""
    if not is_admin_user(admin):
        raise HTTPException(status_code=403, detail="Acceso exclusivo del administrador.")
    hits = CACHE_METRICS["local_hits"] + CACHE_METRICS["redis_hits"]
    misses = CACHE_METRICS["misses"]
    total = hits + misses
    hit_rate = round((hits / total) * 100, 2) if total else 0.0
    return {
        "success": True,
        "diagnostic_scope": "proceso_actual_de_render",
        "note": "Los contadores son locales al proceso y se reinician al reiniciar o desplegar Render.",
        "cache_ttl_seconds": {
            "equipos_historicos": TEAM_CACHE_SECONDS,
            "estadisticas_partidos": FIXTURE_HISTORY_CACHE_SECONDS,
            "calendario": CALENDAR_CACHE_SECONDS,
            "ligas_clasificaciones": LEAGUE_CACHE_SECONDS,
            "jugadores": 86400
        },
        "metrics": {
            **CACHE_METRICS,
            "hits_total": hits,
            "lookups_total": total,
            "hit_rate_percent": hit_rate
        },
        "redis_last_error": REDIS_LAST_ERROR
    }


@app.get("/api/admin/users")
def admin_list_users(admin=Depends(get_current_user)):
    """Lista cuentas y uso diario. Solo la cuenta administradora puede consultar."""
    if not is_admin_user(admin):
        raise HTTPException(status_code=403, detail="Acceso exclusivo del administrador.")

    today = datetime.now(TIMEZONE).date().isoformat()
    pattern = REDIS_PREFIX + "user:*"
    cursor = "0"
    users = []
    scanned = 0
    while True:
        result = redis_required(["SCAN", cursor, "MATCH", pattern, "COUNT", 100])
        if not isinstance(result, (list, tuple)) or len(result) != 2:
            raise HTTPException(status_code=503, detail="No se pudo consultar la lista de cuentas.")
        cursor = str(result[0])
        keys = result[1] or []
        for key in keys:
            scanned += 1
            if scanned > 1000:
                break
            raw = redis_required(["GET", key])
            if not raw:
                continue
            try:
                user = json.loads(raw)
                encoded_email = str(key).split(":user:", 1)[1]
                email_from_key = base64.urlsafe_b64decode(
                    encoded_email + "=" * (-len(encoded_email) % 4)
                ).decode("utf-8")
                email = normalize_email(user.get("email") or email_from_key)
                if email == ADMIN_EMAIL:
                    continue
                # La lista también aplica el vencimiento, incluso si el usuario
                # no ha iniciado sesión desde que terminó su suscripción.
                user = actualizar_vencimiento_premium(user, email)
                used_value = redis_required([
                    "GET", REDIS_PREFIX + "usage:" + email + ":" + today
                ])
                try:
                    used = int(used_value or 0)
                except (TypeError, ValueError):
                    used = 0
                plan = "premium" if str(user.get("plan", "free")).lower() == "premium" else "free"
                users.append({
                    "email": email,
                    "plan": plan,
                    "created_at": user.get("created_at"),
                    "analyses_used": used,
                    "daily_limit": PREMIUM_DAILY_LIMIT if plan == "premium" else FREE_DAILY_LIMIT,
                    "premium_expires_at": user.get("premium_expires_at")
                })
            except HTTPException:
                raise
            except Exception as error:
                print(f"ADMIN_USER_READ_ERROR: {type(error).__name__}")
        if cursor == "0" or scanned > 1000:
            break
    users.sort(key=lambda item: item.get("created_at") or "", reverse=True)
    return {
        "success": True, "date": today, "total": len(users),
        "truncated": scanned > 1000, "users": users
    }


@app.post("/api/admin/users/plan")
def admin_update_user_plan(data: AdminPlanInput, admin=Depends(get_current_user)):
    """Cambia FREE/PREMIUM desde el panel privado del administrador."""
    if not is_admin_user(admin):
        raise HTTPException(status_code=403, detail="Acceso exclusivo del administrador.")
    email = normalize_email(data.email)
    if email == ADMIN_EMAIL:
        raise HTTPException(status_code=400, detail="La cuenta administradora conserva su acceso ilimitado.")
    raw = redis_required(["GET", user_key(email)])
    if not raw:
        raise HTTPException(status_code=404, detail="No existe una cuenta con ese correo.")
    user = json.loads(raw)
    ahora = datetime.now(TIMEZONE)
    user["plan"] = data.plan
    user["updated_at"] = ahora.isoformat()
    if data.plan == "premium":
        user["premium_expires_at"] = (ahora + timedelta(days=PREMIUM_DURATION_DAYS)).isoformat()
    else:
        user.pop("premium_expires_at", None)
    redis_required(["SET", user_key(email), json.dumps(user)])
    verificacion = redis_required(["GET", user_key(email)])
    if not verificacion:
        raise HTTPException(status_code=503, detail="No se pudo verificar el cambio de plan.")
    guardado = json.loads(verificacion)
    if guardado.get("plan") != data.plan:
        raise HTTPException(status_code=503, detail="El plan no quedó guardado correctamente.")
    return {
        "success": True,
        "email": email,
        "plan": data.plan,
        "premium_expires_at": guardado.get("premium_expires_at"),
        "duration_days": PREMIUM_DURATION_DAYS if data.plan == "premium" else 0
    }


@app.post("/api/admin/set-plan")
def admin_set_plan(data: AdminPlanInput, request: Request):
    secret = os.getenv("ADMIN_SECRET", "")
    supplied = request.headers.get("X-Admin-Secret", "")
    if not secret or not hmac.compare_digest(secret, supplied):
        raise HTTPException(status_code=403, detail="No autorizado.")
    email = normalize_email(data.email)
    raw = redis_required(["GET", user_key(email)])
    if not raw:
        raise HTTPException(status_code=404, detail="No existe una cuenta con ese correo.")
    if email == ADMIN_EMAIL:
        raise HTTPException(status_code=400, detail="La cuenta administradora conserva su acceso ilimitado y no puede cambiarse de plan.")

    user = json.loads(raw)
    ahora = datetime.now(TIMEZONE)
    user["plan"] = data.plan
    user["updated_at"] = ahora.isoformat()
    if data.plan == "premium":
        vencimiento = ahora + timedelta(days=PREMIUM_DURATION_DAYS)
        user["premium_expires_at"] = vencimiento.isoformat()
    else:
        user.pop("premium_expires_at", None)

    redis_required(["SET", user_key(email), json.dumps(user)])
    verificacion = redis_required(["GET", user_key(email)])
    if not verificacion:
        raise HTTPException(status_code=503, detail="No se pudo verificar el cambio de plan.")
    guardado = json.loads(verificacion)
    if guardado.get("plan") != data.plan:
        raise HTTPException(status_code=503, detail="El plan no quedó guardado correctamente.")
    if data.plan == "premium" and guardado.get("premium_expires_at") != user.get("premium_expires_at"):
        raise HTTPException(status_code=503, detail="No se pudo verificar la fecha de vencimiento PREMIUM.")

    return {
        "success": True,
        "email": email,
        "plan": data.plan,
        "premium_expires_at": guardado.get("premium_expires_at"),
        "duration_days": PREMIUM_DURATION_DAYS if data.plan == "premium" else 0
    }


# --------------------------------------------------
# MODELO DE DATOS DEL ANALIZADOR
# --------------------------------------------------

class MatchInput(BaseModel):
    home_team: str = Field(min_length=1, max_length=80)
    away_team: str = Field(min_length=1, max_length=80)
    home_scored: float = Field(ge=0, le=10)
    home_conceded: float = Field(ge=0, le=10)
    away_scored: float = Field(ge=0, le=10)
    away_conceded: float = Field(ge=0, le=10)
    home_cards: float = Field(default=2, ge=0, le=15)
    away_cards: float = Field(default=2, ge=0, le=15)
    home_shots_on_target: float = Field(default=5, ge=0, le=30)
    away_shots_on_target: float = Field(default=4, ge=0, le=30)
    home_cards_avg: float | None = Field(default=None, ge=0, le=15)
    away_cards_avg: float | None = Field(default=None, ge=0, le=15)
    home_shots_on_target_avg: float | None = Field(default=None, ge=0, le=30)
    away_shots_on_target_avg: float | None = Field(default=None, ge=0, le=30)
    home_fouls_avg: float | None = Field(default=None, ge=0, le=60)
    away_fouls_avg: float | None = Field(default=None, ge=0, le=60)
    home_goals_avg: float | None = None
    away_goals_avg: float | None = None
    odds_over25: float | None = Field(default=None, gt=1, le=100)
    odds_btts: float | None = Field(default=None, gt=1, le=100)


# --------------------------------------------------
# FUNCIONES GENERALES Y SPORTAPI
# --------------------------------------------------

def poisson(lam: float, k: int) -> float:
    return exp(-lam) * (lam ** k) / factorial(k)


def cache_ttl_for_path(path: str) -> int:
    """Asigna un TTL según el tipo de dato; las rutas históricas se comparten entre usuarios."""
    ruta = path.split("?", 1)[0]
    if ruta.startswith("/teams/slug/") or re.fullmatch(r"/teams/\d+", ruta):
        return TEAM_CACHE_SECONDS
    if re.fullmatch(r"/fixtures/\d+/(stats|events)", ruta):
        return FIXTURE_HISTORY_CACHE_SECONDS
    if ruta.startswith("/fixtures/date/"):
        return CALENDAR_CACHE_SECONDS
    if ruta == "/leagues" or ruta.startswith("/leagues/") or ruta.startswith("/standings/"):
        return LEAGUE_CACHE_SECONDS
    if ruta.startswith("/players/"):
        return 86400
    return CACHE_SECONDS


def consultar_sportapi(path: str, timeout: int = 25, cache_seconds: int | None = None):
    if cache_seconds is None:
        cache_seconds = cache_ttl_for_path(path)
    cache_key = "sportapi:" + path
    cached = cache_get(cache_key, cache_seconds)
    if cached is not None:
        return cached
    # Si Redis falla, no saltamos directamente a SportAPI: eso convertiría
    # una caída del caché en una ráfaga de consultas facturables.
    if REDIS_LAST_ERROR is not None:
        raise HTTPException(status_code=503, detail="El caché compartido no responde. Se pausó la consulta para proteger el límite de SportAPI.")

    lock_key = REDIS_PREFIX + "lock:" + hashlib.sha256(cache_key.encode("utf-8")).hexdigest()
    lock_token = secrets.token_urlsafe(18)
    acquired = redis_command(["SET", lock_key, lock_token, "NX", "EX", 45])
    if REDIS_LAST_ERROR is not None:
        raise HTTPException(status_code=503, detail="No se pudo verificar el bloqueo del caché. Consulta pausada para evitar duplicados.")
    if acquired != "OK":
        cache_metric("lock_waits")
        # Otra solicitud está llenando esta misma clave. Esperar su resultado.
        limite = time.time() + 8
        while time.time() < limite:
            time.sleep(0.25)
            cached = cache_get(cache_key, cache_seconds)
            if cached is not None:
                return cached
            if REDIS_LAST_ERROR is not None:
                break
        raise HTTPException(status_code=503, detail="Esta estadística se está consultando en otra solicitud. Intenta nuevamente en unos segundos.")

    try:
        # Revalidar después de tomar el bloqueo por si otra petición terminó
        # justo antes de adquirirlo.
        cached = cache_get(cache_key, cache_seconds)
        if cached is not None:
            return cached
        key = os.getenv("SPORTAPI_KEY")
        if not key:
            raise HTTPException(status_code=500, detail="Falta configurar SPORTAPI_KEY en Render.")
        req = URLRequest(f"https://sportapi.ai/api{path}", headers={"X-Api-Key": key})
        try:
            cache_metric("sportapi_requests", path)
            with urlopen(req, timeout=timeout) as response:
                result = json.loads(response.read().decode("utf-8"))
                cache_set(cache_key, result, cache_seconds)
                if REDIS_LAST_ERROR is not None:
                    print(f"UPSTASH_CACHE_WRITE_ERROR: {REDIS_LAST_ERROR}")
                return result
        except HTTPError as error:
            if error.code == 429:
                raise HTTPException(status_code=429, detail="Límite de consultas de SportAPI alcanzado. Intenta más tarde.")
            raise HTTPException(status_code=error.code, detail="SportAPI rechazó la consulta.")
        except (URLError, TimeoutError):
            raise HTTPException(status_code=502, detail="No se pudo conectar con SportAPI.")
    finally:
        # Liberar solo si el bloqueo todavía pertenece a esta solicitud.
        redis_command(["EVAL", "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end", "1", lock_key, lock_token])


def equipo_slug_valido(slug: str) -> str:
    slug = slug.strip().lower()
    if not slug or any(not (c.isalnum() or c == "-") for c in slug):
        raise HTTPException(status_code=400, detail="Nombre de equipo no válido.")
    return slug


def partido_terminado(partido):
    return (
        str(partido.get("status", "")).upper() in ("FT", "AET", "PENS")
        and partido.get("home_score") is not None
        and partido.get("away_score") is not None
    )


def nombre_equipo(valor):
    if isinstance(valor, dict):
        return valor.get("name") or valor.get("full_name") or ""
    return valor or ""


def normalizar_partido_fecha(partido):
    """Normaliza un encuentro de cualquier estado para el calendario por fecha."""
    if not isinstance(partido, dict):
        return None
    local = partido.get("home_team") or partido.get("home") or partido.get("local") or partido.get("home_name")
    visitante = partido.get("away_team") or partido.get("away") or partido.get("visitor") or partido.get("away_name")
    local, visitante = nombre_equipo(local), nombre_equipo(visitante)
    if not local or not visitante:
        return None
    home_score, away_score = partido.get("home_score"), partido.get("away_score")
    if isinstance(home_score, dict):
        home_score = home_score.get("current") if home_score.get("current") is not None else home_score.get("total")
    if isinstance(away_score, dict):
        away_score = away_score.get("current") if away_score.get("current") is not None else away_score.get("total")
    liga = partido.get("league") or partido.get("competition") or {}
    if isinstance(liga, dict):
        liga_nombre = liga.get("name") or partido.get("league_name")
        league_id = liga.get("id") or partido.get("league_id")
        pais = liga.get("country") or partido.get("country")
    else:
        liga_nombre = partido.get("league_name") or str(liga)
        league_id = partido.get("league_id")
        pais = partido.get("country")
    fecha = partido.get("datetime") or partido.get("date") or partido.get("fixture_date")
    return {
        "id": partido.get("id") or partido.get("fixture_id"),
        "date": fecha, "datetime": fecha,
        "status": str(partido.get("status") or partido.get("fixture_status") or "NS").upper(),
        "home_team": str(local), "away_team": str(visitante),
        "home_score": home_score, "away_score": away_score,
        "league_name": liga_nombre or "Competición no disponible",
        "league_id": league_id, "country": pais or "Internacional",
        "stage": partido.get("stage") or partido.get("round") or ""
    }


# --------------------------------------------------
# LIGAS
# --------------------------------------------------

@app.get("/api/leagues")
def obtener_ligas():
    result = consultar_sportapi("/leagues", cache_seconds=LEAGUE_CACHE_SECONDS)
    if not result.get("success"):
        raise HTTPException(status_code=502, detail="No se pudieron obtener las ligas.")
    ligas = []
    for pais in result.get("data", []):
        if not isinstance(pais, dict):
            continue
        nombre_pais = pais.get("country", "Otros")
        for liga in pais.get("leagues", []):
            if isinstance(liga, dict) and liga.get("id"):
                ligas.append({
                    "id": liga["id"], "name": liga.get("name"), "country": nombre_pais,
                    "teams_count": liga.get("teams_count", 0),
                    "has_fixtures": liga.get("has_fixtures", False),
                    "has_standings": liga.get("has_standings", False)
                })
    return {"success": True, "total": len(ligas), "leagues": ligas}


@app.get("/api/leagues/{league_id}/standings")
def obtener_clasificacion(league_id: int):
    if league_id <= 0:
        raise HTTPException(status_code=400, detail="ID de liga no válido.")
    result = consultar_sportapi(f"/standings/{league_id}")
    if not result.get("success"):
        raise HTTPException(status_code=404, detail="No hay clasificación disponible para esta liga.")
    return result


@app.get("/api/leagues/{league_id}/teams")
def obtener_equipos_liga(league_id: int):
    if league_id <= 0:
        raise HTTPException(status_code=400, detail="ID de liga no válido.")
    result = consultar_sportapi(f"/leagues/{league_id}")
    if not result.get("success"):
        raise HTTPException(status_code=404, detail="No se encontró la liga.")
    equipos = []
    for equipo in result.get("teams", []):
        if not isinstance(equipo, dict):
            continue
        equipo_actualizado = dict(equipo)
        equipo_id = equipo_actualizado.get("id")
        if equipo_id:
            equipo_actualizado["logo_url"] = f"/api/team/{equipo_id}/logo"
        equipos.append(equipo_actualizado)
    proximos = []
    for partido in result.get("upcoming_fixtures", []):
        if not isinstance(partido, dict):
            continue
        local = nombre_equipo(partido.get("home_team") or partido.get("equipo_local") or partido.get("home"))
        visitante = nombre_equipo(partido.get("away_team") or partido.get("equipo_visitante") or partido.get("away"))
        fecha = partido.get("date") or partido.get("fecha") or ""
        fecha_hora = partido.get("datetime") or partido.get("fecha_hora") or fecha
        if local and visitante:
            proximos.append({
                "id": partido.get("id"), "date": fecha, "datetime": fecha_hora,
                "stage": partido.get("stage") or partido.get("etapa") or "",
                "home_team": str(local), "away_team": str(visitante)
            })
    return {
        "success": True, "league": result.get("name"), "league_id": league_id,
        "total": len(equipos), "fixtures_total": len(proximos),
        "upcoming_fixtures": proximos, "teams": equipos
    }


@app.get("/api/team/{team_id}/logo")
def obtener_escudo_equipo(team_id: int):
    if team_id <= 0:
        raise HTTPException(status_code=400, detail="ID de equipo no válido.")

    cache_key = f"team_logo:{team_id}"
    cache_seconds = 86400
    sportapi_path = f"/teams/{team_id}/logo"
    cached = cache_get(cache_key, cache_seconds)

    if cached is None:
        # Bloqueo compartido: evita que varios usuarios descarguen el mismo
        # escudo simultáneamente cuando la clave aún no existe en Redis.
        if REDIS_LAST_ERROR is not None:
            raise HTTPException(status_code=503, detail="El caché compartido no responde. Se pausó la consulta para proteger el límite de SportAPI.")

        lock_key = REDIS_PREFIX + "lock:" + hashlib.sha256(cache_key.encode("utf-8")).hexdigest()
        lock_token = secrets.token_urlsafe(18)
        acquired = redis_command(["SET", lock_key, lock_token, "NX", "EX", 45])
        if REDIS_LAST_ERROR is not None:
            raise HTTPException(status_code=503, detail="No se pudo verificar el bloqueo del caché. Consulta pausada para evitar duplicados.")

        if acquired != "OK":
            cache_metric("lock_waits")
            limite = time.time() + 8
            while time.time() < limite:
                time.sleep(0.25)
                cached = cache_get(cache_key, cache_seconds)
                if cached is not None:
                    break
                if REDIS_LAST_ERROR is not None:
                    break
            if cached is None:
                raise HTTPException(status_code=503, detail="Este escudo se está consultando en otra solicitud. Intenta nuevamente en unos segundos.")
        else:
            try:
                # Revalidar después de adquirir el bloqueo.
                cached = cache_get(cache_key, cache_seconds)
                if cached is None:
                    key = os.getenv("SPORTAPI_KEY")
                    if not key:
                        raise HTTPException(status_code=500, detail="Falta configurar SPORTAPI_KEY en Render.")
                    req = URLRequest(
                        f"https://sportapi.ai/api{sportapi_path}",
                        headers={"X-Api-Key": key}
                    )
                    try:
                        # Contar únicamente la llamada saliente real a SportAPI.
                        cache_metric("sportapi_requests", sportapi_path)
                        with urlopen(req, timeout=20) as response:
                            image_bytes = response.read()
                            content_type = response.headers.get("Content-Type", "image/png").split(";")[0]
                            if not content_type.startswith("image/"):
                                raise HTTPException(status_code=502, detail="SportAPI no devolvió una imagen válida.")
                            cache_set(cache_key, (image_bytes, content_type), cache_seconds)
                            if REDIS_LAST_ERROR is not None:
                                print(f"UPSTASH_LOGO_CACHE_WRITE_ERROR: {REDIS_LAST_ERROR}")
                            cached = (image_bytes, content_type)
                    except HTTPError as error:
                        if error.code == 429:
                            raise HTTPException(status_code=429, detail="Límite de consultas de SportAPI alcanzado.")
                        raise HTTPException(status_code=error.code, detail="No se pudo obtener el escudo del equipo.")
                    except (URLError, TimeoutError):
                        raise HTTPException(status_code=502, detail="No se pudo conectar con SportAPI.")
            finally:
                # Liberar solo si el bloqueo todavía pertenece a esta solicitud.
                redis_command(["EVAL", "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end", "1", lock_key, lock_token])

    image_bytes, content_type = cached
    return Response(content=image_bytes, media_type=content_type, headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/fixtures/date/{fecha}")
def obtener_partidos_por_fecha(fecha: str):
    try:
        fecha_validada = datetime.strptime(fecha, "%Y-%m-%d").date().isoformat()
    except ValueError:
        raise HTTPException(status_code=400, detail="Fecha no válida. Usa el formato AAAA-MM-DD.")
    result = consultar_sportapi(f"/fixtures/date/{fecha_validada}", timeout=25, cache_seconds=CALENDAR_CACHE_SECONDS)
    if not result.get("success"):
        raise HTTPException(status_code=502, detail="SportAPI no pudo consultar los partidos de la fecha seleccionada.")
    origen = result.get("data")
    if isinstance(origen, dict):
        partidos = origen.get("fixtures") or origen.get("matches") or origen.get("results") or []
    elif isinstance(origen, list):
        partidos = origen
    else:
        partidos = result.get("fixtures") or result.get("matches") or result.get("results") or []
    normalizados = []
    for partido in partidos:
        item = normalizar_partido_fecha(partido)
        if item:
            # Evita mezclar encuentros de otras fechas si el proveedor devuelve datos adicionales.
            raw_fecha = str(item.get("datetime") or "")
            if raw_fecha[:10] == fecha_validada:
                normalizados.append(item)
    normalizados.sort(key=lambda x: (str(x.get("league_name") or ""), str(x.get("datetime") or "")))
    return {"success": True, "date": fecha_validada, "timezone": "America/Bogota",
            "total": len(normalizados), "matches": normalizados,
            "message": "Partidos de la fecha consultados." if normalizados else "No hay partidos programados para esta fecha."}


# --------------------------------------------------
# ÚLTIMOS 12 PARTIDOS
# --------------------------------------------------

def obtener_ultimos_partidos(slug: str, venue: str = None):
    slug = equipo_slug_valido(slug)
    if venue not in (None, "home", "away"):
        raise HTTPException(status_code=400, detail="Condición de local/visitante no válida.")
    resultado = consultar_sportapi(f"/teams/slug/{slug}")
    if not resultado.get("success"):
        raise HTTPException(status_code=404, detail="Equipo no encontrado.")
    equipo = resultado.get("team", {})
    team_id, team_name = equipo.get("id"), equipo.get("name", slug)
    partidos_slug = resultado.get("results", [])
    partidos_id = []
    if team_id:
        try:
            resultado_id = consultar_sportapi(f"/teams/{team_id}")
            if resultado_id.get("success"):
                partidos_id = resultado_id.get("matches", [])
        except HTTPException as error:
            if error.status_code == 429:
                raise error
    combinados, vistos = [], set()
    for partido, fuente_id in ([(p, False) for p in partidos_slug] + [(p, True) for p in partidos_id]):
        if not isinstance(partido, dict):
            continue
        partido_id = partido.get("id")
        if not partido_id or partido_id in vistos:
            continue
        home_id, away_id = partido.get("home_id"), partido.get("away_id")
        home_slug, away_slug = str(partido.get("home_slug", "")).lower(), str(partido.get("away_slug", "")).lower()
        home_name, away_name = str(partido.get("home_team", "")).strip().lower(), str(partido.get("away_team", "")).strip().lower()
        nombre = team_name.strip().lower()
        if home_id is not None or away_id is not None:
            pertenece = str(home_id) == str(team_id) or str(away_id) == str(team_id)
        elif home_slug or away_slug:
            pertenece = home_slug == slug or away_slug == slug
        elif home_name or away_name:
            pertenece = home_name == nombre or away_name == nombre
        else:
            pertenece = fuente_id
        if not pertenece or not partido_terminado(partido):
            continue
        vistos.add(partido_id)
        if not home_slug and home_name == nombre:
            partido["home_slug"] = slug
        if not away_slug and away_name == nombre:
            partido["away_slug"] = slug
        combinados.append(partido)
    combinados.sort(key=lambda p: p.get("date") or p.get("datetime") or "", reverse=True)
    if venue == "home":
        combinados = [p for p in combinados if str(p.get("home_slug", "")).lower() == slug]
    elif venue == "away":
        combinados = [p for p in combinados if str(p.get("away_slug", "")).lower() == slug]
    ultimos = combinados[:12]
    if not ultimos:
        condicion = " como local" if venue == "home" else " como visitante" if venue == "away" else ""
        raise HTTPException(status_code=404, detail="No hay partidos terminados disponibles" + condicion + " para este equipo.")
    return {
        "team": team_name, "team_id": team_id, "matches": ultimos,
        "matches_found": len(ultimos), "requested_matches": 12,
        "venue": venue or "all"
    }


@app.get("/api/team/{slug}/last12")
def team_last12(slug: str):
    resultado = obtener_ultimos_partidos(slug)
    forma = []
    victorias = empates = derrotas = goles_favor = goles_contra = 0
    team_id = resultado.get("team_id")
    team_slug = slug.lower()

    for partido in resultado["matches"]:
        home_slug = str(partido.get("home_slug", "")).lower()
        away_slug = str(partido.get("away_slug", "")).lower()
        home_id = partido.get("home_id")
        away_id = partido.get("away_id")
        es_local = (home_slug == team_slug or
                    (team_id is not None and str(home_id) == str(team_id)))
        es_visitante = (away_slug == team_slug or
                        (team_id is not None and str(away_id) == str(team_id)))
        if not es_local and not es_visitante:
            nombre = str(resultado.get("team", "")).strip().lower()
            es_local = str(partido.get("home_team", "")).strip().lower() == nombre
            es_visitante = str(partido.get("away_team", "")).strip().lower() == nombre
        if not es_local and not es_visitante:
            continue

        gf = partido.get("home_score") if es_local else partido.get("away_score")
        gc = partido.get("away_score") if es_local else partido.get("home_score")
        try:
            gf, gc = int(gf), int(gc)
        except (TypeError, ValueError):
            continue

        goles_favor += gf
        goles_contra += gc
        if gf > gc:
            resultado_partido = "W"
            victorias += 1
        elif gf == gc:
            resultado_partido = "D"
            empates += 1
        else:
            resultado_partido = "L"
            derrotas += 1

        rival = partido.get("away_team") if es_local else partido.get("home_team")
        forma.append({
            "result": resultado_partido,
            "goals_for": gf,
            "goals_against": gc,
            "opponent": rival or "Rival",
            "date": partido.get("date") or partido.get("datetime") or "",
            "home_away": "Local" if es_local else "Visitante"
        })

    partidos_validos = len(forma)
    return {
        "team": resultado["team"],
        "matches_found": partidos_validos,
        "requested_matches": 12,
        "matches": resultado["matches"],
        "form": forma,
        "summary": {
            "wins": victorias,
            "draws": empates,
            "losses": derrotas,
            "goals_for_avg": round(goles_favor / partidos_validos, 2) if partidos_validos else None,
            "goals_against_avg": round(goles_contra / partidos_validos, 2) if partidos_validos else None
        },
        "message": "Forma y resultados calculados con los últimos partidos terminados disponibles."
    }


@app.get("/api/team/{slug}/last12-venue/{venue}")
def team_last12_venue(slug: str, venue: str):
    """Últimos 12 partidos terminados del equipo en una condición concreta."""
    venue = venue.strip().lower()
    if venue not in ("home", "away"):
        raise HTTPException(status_code=400, detail="Usa home o away.")
    resultado = obtener_ultimos_partidos(slug, venue=venue)
    matches = resultado["matches"]
    goals_for = goals_against = wins = draws = losses = 0
    for match in matches:
        is_home = venue == "home"
        gf = match.get("home_score") if is_home else match.get("away_score")
        ga = match.get("away_score") if is_home else match.get("home_score")
        if gf is None or ga is None:
            continue
        gf, ga = float(gf), float(ga)
        goals_for += gf
        goals_against += ga
        if gf > ga:
            wins += 1
        elif gf == ga:
            draws += 1
        else:
            losses += 1
    counted = wins + draws + losses
    return {
        "team": resultado["team"],
        "venue": venue,
        "requested_matches": 12,
        "matches_found": len(matches),
        "matches_counted": counted,
        "record": {"wins": wins, "draws": draws, "losses": losses},
        "goals": {
            "for": round(goals_for / counted, 2) if counted else None,
            "against": round(goals_against / counted, 2) if counted else None
        },
        "matches": matches,
        "message": "Rendimiento por condición calculado con partidos finalizados disponibles."
    }


# --------------------------------------------------
# INICIO, SALUD Y PRUEBAS
# --------------------------------------------------

@app.get("/google627ec248731bf4f9.html", include_in_schema=False)
def google_site_verification():
    verification_file = BASE / "static" / "google627ec248731bf4f9.html"
    if not verification_file.is_file():
        raise HTTPException(status_code=404, detail="Archivo de verificación no encontrado")
    return FileResponse(verification_file, media_type="text/html")


@app.get("/")
def home():
    return FileResponse(BASE / "static" / "index.html")


@app.get("/api/health")
def health():
    return {"status": "ok", "app": "APUESTA PERFECTA PRO", "version": APP_VERSION}


@app.get("/api/cache/test")
def test_cache():
    # Comprueba las mismas operaciones básicas que necesita el registro,
    # usando una clave temporal que se elimina al terminar.
    if not REDIS_URL or not REDIS_TOKEN:
        return {
            "configured": False, "connected": False,
            "message": "Faltan las variables de conexión de Upstash.",
            "diagnostic": REDIS_LAST_ERROR
        }

    ping = redis_command(["PING"])
    if ping != "PONG" or REDIS_LAST_ERROR is not None:
        return {
            "configured": True, "connected": False,
            "message": "Upstash no respondió al PING.",
            "diagnostic": REDIS_LAST_ERROR
        }

    test_key = REDIS_PREFIX + "diagnostic:" + secrets.token_hex(8)
    test_value = "apuesta-perfecta-ok"
    saved = redis_command(["SET", test_key, test_value, "EX", 60])
    if saved != "OK" or REDIS_LAST_ERROR is not None:
        return {
            "configured": True, "connected": True, "read_write": False,
            "message": "Upstash responde, pero no permite guardar datos.",
            "diagnostic": REDIS_LAST_ERROR
        }

    read = redis_command(["GET", test_key])
    if read != test_value or REDIS_LAST_ERROR is not None:
        redis_command(["DEL", test_key])
        return {
            "configured": True, "connected": True, "read_write": False,
            "message": "Upstash guarda datos, pero falla al leerlos.",
            "diagnostic": REDIS_LAST_ERROR
        }

    deleted = redis_command(["DEL", test_key])
    if REDIS_LAST_ERROR is not None:
        return {
            "configured": True, "connected": True, "read_write": True,
            "message": "Upstash permite guardar y leer; falló la limpieza de la clave temporal.",
            "diagnostic": REDIS_LAST_ERROR
        }

    return {
        "configured": True, "connected": True, "read_write": True,
        "message": "Upstash conectado: lectura y escritura funcionando.",
        "diagnostic": None
    }


@app.get("/api/sportapi/test")
def test_sportapi():
    result = consultar_sportapi("/leagues")
    if not result.get("success"):
        raise HTTPException(status_code=502, detail="SportAPI no devolvió una respuesta válida.")
    countries = result.get("data", [])
    total = sum(len(c.get("leagues", [])) for c in countries if isinstance(c, dict))
    return {"connected": True, "countries": len(countries), "leagues": total, "message": "Conexión con SportAPI funcionando."}


# --------------------------------------------------
# ESTADÍSTICAS Y EVENTOS DE PARTIDO
# --------------------------------------------------

@app.get("/api/fixture/{fixture_id}/stats")
def fixture_stats(fixture_id: int, user=Depends(require_premium_user)):
    if fixture_id <= 0:
        raise HTTPException(status_code=400, detail="ID de partido no válido.")
    result = consultar_sportapi(f"/fixtures/{fixture_id}/stats", cache_seconds=FIXTURE_HISTORY_CACHE_SECONDS)
    if not result.get("success"):
        raise HTTPException(status_code=404, detail="No hay estadísticas disponibles.")
    return result


@app.get("/api/fixture/{fixture_id}/events")
def fixture_events(fixture_id: int, user=Depends(require_premium_user)):
    if fixture_id <= 0:
        raise HTTPException(status_code=400, detail="ID de partido no válido.")
    result = consultar_sportapi(f"/fixtures/{fixture_id}/events", cache_seconds=FIXTURE_HISTORY_CACHE_SECONDS)
    if not result.get("success"):
        raise HTTPException(status_code=404, detail="No hay eventos disponibles para este partido.")
    return result


# --------------------------------------------------
# PROMEDIOS DE LOS ÚLTIMOS 12 PARTIDOS
# --------------------------------------------------

@app.get("/api/team/{slug}/averages12")
def team_averages12(slug: str, user=Depends(get_current_user)):
    slug = equipo_slug_valido(slug)
    resultado = obtener_ultimos_partidos(slug)
    ultimos = resultado["matches"]
    premium_access = has_premium_access(user)
    if not premium_access:
        # FREE recibe únicamente los promedios de goles; no consultamos estadísticas
        # avanzadas de SportAPI para evitar consumo innecesario de consultas.
        cantidad = len(ultimos)
        goles_favor = goles_contra = 0.0
        for partido in ultimos:
            local = str(partido.get("home_slug", "")).lower() == slug
            visitante = str(partido.get("away_slug", "")).lower() == slug
            if local:
                goles_favor += float(partido["home_score"])
                goles_contra += float(partido["away_score"])
            elif visitante:
                goles_favor += float(partido["away_score"])
                goles_contra += float(partido["home_score"])
        return {
            "team": resultado["team"], "matches_found": cantidad,
            "requested_matches": 12, "premium_access": False,
            "stats_matches_found": 0, "events_matches_found": 0,
            "averages": {
                "goals_for": round(goles_favor / cantidad, 2),
                "goals_against": round(goles_contra / cantidad, 2)
            },
            "message": "Análisis básico FREE calculado con los últimos partidos terminados disponibles."
        }
    campos = ["shots", "shots_on_target", "shots_off_target", "fouls", "total_passes",
              "pass_accuracy", "tackles", "tackle_success", "saves", "yellow_cards"]
    totales = {campo: 0 for campo in campos}
    cantidades = {campo: 0 for campo in campos}
    totales.update({"red_cards": 0, "assists": 0})
    cantidades.update({"red_cards": 0, "assists": 0})
    goles_favor = goles_contra = 0
    partidos_con_estadisticas = partidos_con_eventos = 0
    # PREMIUM: conservar los últimos 12 para forma y goles, pero consultar
    # estadísticas avanzadas solo en los 5 encuentros más recientes.
    # Los eventos se omiten: cada llamada adicional elevaba mucho el consumo.
    partidos_para_estadisticas = ultimos[:5]
    for partido in ultimos:
        home_slug, away_slug = str(partido.get("home_slug", "")).lower(), str(partido.get("away_slug", "")).lower()
        local, visitante = home_slug == slug, away_slug == slug
        if not local and not visitante:
            continue
        lado = "home" if local else "away"
        if local:
            goles_favor += float(partido["home_score"])
            goles_contra += float(partido["away_score"])
        else:
            goles_favor += float(partido["away_score"])
            goles_contra += float(partido["home_score"])
        fixture_id = partido.get("id")
        if not fixture_id or partido not in partidos_para_estadisticas:
            continue
        try:
            estadisticas = consultar_sportapi(
                f"/fixtures/{fixture_id}/stats",
                cache_seconds=FIXTURE_HISTORY_CACHE_SECONDS
            )
            if estadisticas.get("success") and estadisticas.get("available"):
                valores = estadisticas.get("data", {}).get(lado, {})
                if isinstance(valores, dict) and valores:
                    partidos_con_estadisticas += 1
                    for campo in campos:
                        valor = valores.get(campo)
                        if isinstance(valor, (int, float)):
                            totales[campo] += valor
                            cantidades[campo] += 1
        except HTTPException as error:
            if error.status_code == 429:
                raise error

    cantidad = len(ultimos)
    promedios = {
        "goals_for": round(goles_favor / cantidad, 2),
        "goals_against": round(goles_contra / cantidad, 2)
    }
    for campo in campos + ["red_cards", "assists"]:
        promedios[campo] = round(totales[campo] / cantidades[campo], 2) if cantidades[campo] > 0 else None
    return {
        "team": resultado["team"], "matches_found": cantidad, "requested_matches": 12,
        "premium_access": premium_access,
        "stats_matches_found": partidos_con_estadisticas, "events_matches_found": 0,
        "advanced_stats_requested": len(partidos_para_estadisticas),
        # IMPORTANTE: el frontend necesita estos dos promedios para construir
        # el payload de /api/analyze tanto en FREE como en PREMIUM.
        "averages": promedios,
        "message": f"Forma y goles calculados con los últimos {cantidad} partidos. Las estadísticas avanzadas PREMIUM se consultan solo en los 5 más recientes para reducir solicitudes; tarjetas rojas y asistencias por eventos no se consultan."
    }


# --------------------------------------------------
# RANKING DE REMATES DE JUGADORES
# --------------------------------------------------

@app.get("/api/team/{slug}/shooters")
def analizar_remates_jugadores(slug: str, limit: int = 3, user=Depends(require_premium_user)):
    slug = equipo_slug_valido(slug)
    if limit < 1 or limit > 3:
        raise HTTPException(status_code=400, detail="El límite PREMIUM de rematadores es de 3 jugadores para controlar el consumo de API.")

    # Guarda el ranking completo durante 24 horas. Así, las siguientes
    # visitas reutilizan un único resultado sin volver a consultar plantilla
    # ni hacer tres lecturas individuales de estadísticas de jugadores.
    ranking_cache_key = f"team_shooters:{slug}:{limit}"
    ranking_cached = cache_get(ranking_cache_key, 86400)
    if ranking_cached is not None:
        return ranking_cached

    resultado = consultar_sportapi(f"/teams/slug/{slug}")
    if not resultado.get("success"):
        raise HTTPException(status_code=404, detail="No se encontró el equipo.")
    equipo, team_id, plantilla = resultado.get("team", {}), resultado.get("team", {}).get("id"), resultado.get("squad", [])
    if not team_id:
        raise HTTPException(status_code=404, detail="No se encontró el ID del equipo.")
    if not isinstance(plantilla, list) or not plantilla:
        raise HTTPException(status_code=404, detail="SportAPI no entregó una plantilla disponible para este equipo.")
    jugadores = []
    for jugador in plantilla:
        if not isinstance(jugador, dict):
            continue
        nombre = jugador.get("full_name") or jugador.get("name")
        posicion = str(jugador.get("position", "")).strip().lower()
        codigo_posicion = posicion.upper()
        if not nombre or any(x in posicion for x in ("goalkeeper", "portero", "goal keeper")):
            continue
        # Prioriza atacantes y extremos. Se siguen consultando como máximo
        # tres jugadores, por lo que no aumenta el consumo de SportAPI.
        if any(x in posicion for x in ("forward", "striker", "winger", "wing", "attacking", "second striker", "attacker")) or codigo_posicion in {"F", "FW", "ST", "CF", "LW", "RW", "AM", "AMF"}:
            prioridad = 0
        elif "midfield" in posicion or codigo_posicion in {"M", "MF", "CM", "DM", "LM", "RM"}:
            prioridad = 1
        elif "defend" in posicion or codigo_posicion in {"D", "DF", "CB", "LB", "RB", "LWB", "RWB"}:
            prioridad = 2
        else:
            prioridad = 3
        jugador = dict(jugador)
        jugador["_shooting_priority"] = prioridad
        jugadores.append(jugador)
    jugadores.sort(key=lambda jugador: jugador.get("_shooting_priority", 3))
    jugadores = jugadores[:limit]
    ranking, jugadores_consultados = [], 0
    for jugador in jugadores:
        nombre, camiseta = jugador.get("full_name") or jugador.get("name"), jugador.get("jersey_number")
        parametros = {"name": nombre, "team_id": team_id}
        if camiseta is not None:
            parametros["shirt_number"] = camiseta
        ruta = "/players/stats?" + urlencode(parametros)
        try:
            datos = consultar_sportapi(ruta)
            jugadores_consultados += 1
            if not datos.get("success"):
                continue
            partidos = datos.get("matches", [])
            if not isinstance(partidos, list):
                continue
            con_remates = [p for p in partidos if isinstance(p, dict) and isinstance(p.get("shots_total"), (int, float))]
            con_remates.sort(key=lambda p: p.get("date") or "", reverse=True)
            ultimos = con_remates[:10]
            if not ultimos:
                continue
            remates = [float(p["shots_total"]) for p in ultimos]
            tiros_arco = [float(p["shots_on_target"]) for p in ultimos if isinstance(p.get("shots_on_target"), (int, float))]
            promedio = sum(remates) / len(remates)
            promedio_arco = round(sum(tiros_arco) / len(tiros_arco), 2) if tiros_arco else None
            ranking.append({
                "player": nombre, "position": jugador.get("position"), "shirt_number": camiseta,
                "matches_found": len(ultimos), "total_shots": round(sum(remates), 1),
                "shots_per_match": round(promedio, 2), "shots_on_target_per_match": promedio_arco,
                "last_5_shots": round(sum(remates[:5]) / min(5, len(remates)), 2),
                "last_10_shots": round(promedio, 2),
                "matches": [{
                    "date": p.get("date"),
                    "opponent": p.get("away_team") if str(p.get("home_id")) == str(team_id) else p.get("home_team"),
                    "shots": p.get("shots_total"), "shots_on_target": p.get("shots_on_target")
                } for p in ultimos]
            })
        except HTTPException as error:
            if error.status_code == 429:
                raise error
            continue
    ranking.sort(key=lambda p: p["shots_per_match"], reverse=True)
    respuesta = {
        "success": True, "team": equipo.get("name", slug), "team_id": team_id,
        "players_consulted": jugadores_consultados, "players_with_shot_data": len(ranking),
        "ranking": ranking,
        "message": "Evaluación de hasta 3 jugadores priorizando posiciones ofensivas para controlar el consumo de API. Se utilizan los últimos 10 partidos disponibles por jugador. Los tiros al arco solo aparecen cuando SportAPI los proporciona; no representa un ranking completo de toda la plantilla."
    }
    cache_set(ranking_cache_key, respuesta, 86400)
    return respuesta


# --------------------------------------------------
# ANALIZADOR: CADA SOLICITUD CONSUME 1 ANÁLISIS DEL PLAN
# --------------------------------------------------

@app.post("/api/analyze")
def analyze(data: MatchInput, user=Depends(get_current_user)):
    # Validar primero para no descontar análisis cuando los equipos son iguales.
    home_name = data.home_team.strip()
    away_name = data.away_team.strip()
    if home_name.lower() == away_name.lower():
        raise HTTPException(status_code=400, detail="Selecciona dos equipos diferentes.")

    used, limit = consume_analysis(user)
    lh = max(0.05, (data.home_scored + data.away_conceded) / 2)
    la = max(0.05, (data.away_scored + data.home_conceded) / 2)
    ph, pa = [poisson(lh, i) for i in range(11)], [poisson(la, i) for i in range(11)]
    total = sum(ph) * sum(pa)
    home_win = sum(ph[i] * pa[j] for i in range(11) for j in range(11) if i > j) / total
    draw = sum(ph[i] * pa[j] for i in range(11) for j in range(11) if i == j) / total
    away_win = sum(ph[i] * pa[j] for i in range(11) for j in range(11) if i < j) / total
    over = {}
    for line in (0.5, 1.5, 2.5, 3.5):
        over[str(line)] = sum(ph[i] * pa[j] for i in range(11) for j in range(11) if i + j > line) / total
    btts = sum(ph[i] * pa[j] for i in range(1, 11) for j in range(1, 11)) / total
    best = max(((i, j, ph[i] * pa[j]) for i in range(11) for j in range(11)), key=lambda x: x[2])

    def ev(prob, odds):
        return round((prob * odds - 1) * 100, 2) if odds else None

    home_cards = data.home_cards_avg if data.home_cards_avg is not None else data.home_cards
    away_cards = data.away_cards_avg if data.away_cards_avg is not None else data.away_cards
    home_shots = data.home_shots_on_target_avg if data.home_shots_on_target_avg is not None else data.home_shots_on_target
    away_shots = data.away_shots_on_target_avg if data.away_shots_on_target_avg is not None else data.away_shots_on_target
    home_fouls, away_fouls = data.home_fouls_avg, data.away_fouls_avg
    fouls_total = home_fouls + away_fouls if home_fouls is not None and away_fouls is not None else None

    premium_access = has_premium_access(user)
    response_data = {
        "home_team": home_name, "away_team": away_name,
        "expected_goals": {"home": round(lh, 2), "away": round(la, 2)},
        "probabilities": {
            "home_win": round(home_win * 100, 1), "draw": round(draw * 100, 1),
            "away_win": round(away_win * 100, 1), "over_0_5": round(over["0.5"] * 100, 1),
            "over_1_5": round(over["1.5"] * 100, 1), "over_2_5": round(over["2.5"] * 100, 1),
            "over_3_5": round(over["3.5"] * 100, 1), "btts": round(btts * 100, 1)
        },
        "cards": {"home": home_cards, "away": away_cards, "total": home_cards + away_cards},
        "shots_on_target": {"home": home_shots, "away": away_shots, "total": home_shots + away_shots},
        "fouls": {"home": home_fouls, "away": away_fouls, "total": fouls_total},
        "predicted_score": f"{best[0]}-{best[1]}",
        "ev": {"over_2_5": ev(over["2.5"], data.odds_over25), "btts": ev(btts, data.odds_btts)},
        "usage": {
            "plan": "ADMINISTRADOR" if is_admin_user(user) else user.get("plan", "free"),
            "analyses_used": 0 if is_admin_user(user) else used,
            "daily_limit": "ILIMITADO" if is_admin_user(user) else limit,
            "analyses_remaining": "ILIMITADOS" if is_admin_user(user) else max(0, limit - used),
            "is_admin": is_admin_user(user),
            "date": datetime.now(TIMEZONE).date().isoformat(),
            "timezone": "America/Bogota"
        },
        "note": "Goles estimados con Poisson. Las faltas, tarjetas y tiros a puerta se muestran cuando hay datos disponibles de SportAPI."
    }
    if not premium_access:
        # El servidor no entrega métricas premium ni EV a cuentas FREE,
        # aunque intenten enviar manualmente valores avanzados al endpoint.
        for campo_premium in ("cards", "shots_on_target", "fouls", "ev"):
            response_data.pop(campo_premium, None)
        response_data["premium_locked"] = True
        response_data["premium_message"] = "Las estadísticas avanzadas, remates por jugador y análisis EV son exclusivos de PREMIUM."
    else:
        response_data["premium_locked"] = False
    return response_data


# --------------------------------------------------
# PRUEBA DE HIGHLIGHTLY
# --------------------------------------------------

@app.get("/api/highlightly/test")
def probar_highlightly():
    import requests
    key = os.getenv("HIGHLIGHTLY_API_KEY")
    if not key:
        return {"ok": False, "mensaje": "Falta la clave HIGHLIGHTLY_API_KEY"}
    try:
        response = requests.get(
            "https://soccer.highlightly.net/leagues",
            params={"season": 2026, "leagueName": "Premier League"},
            headers={"x-rapidapi-key": key}, timeout=15
        )
        try:
            data = response.json()
        except ValueError:
            data = {}
        return {
            "ok": response.status_code == 200, "codigo": response.status_code,
            "consultas_restantes": response.headers.get("x-ratelimit-requests-remaining"),
            "respuesta": data.get("data", [])[:1] if isinstance(data, dict) else str(data)[:300]
        }
    except Exception as error:
        return {"ok": False, "mensaje": type(error).__name__}

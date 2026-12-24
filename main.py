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
APP_VERSION = "0.5.2"
TIMEZONE = ZoneInfo("America/Bogota")
COOKIE_NAME = "apuesta_session"
SESSION_DAYS = 7
FREE_DAILY_LIMIT = 2
PREMIUM_DAILY_LIMIT = 15
ADMIN_EMAIL = "alejandrocaar10@hotmail.com"
REDIS_PREFIX = "apuesta-perfecta:v1:"

app = FastAPI(title="APUESTA PERFECTA PRO", version=APP_VERSION)
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")

# --------------------------------------------------
# UPSTASH REDIS REST
# --------------------------------------------------

CACHE = {}
CACHE_SECONDS = 600
LIVE_CACHE_SECONDS = 45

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
    item = CACHE.get(key)
    if item:
        if time.time() - item["time"] <= max_age:
            return item["data"]
        CACHE.pop(key, None)
    remoto = redis_command(["GET", REDIS_PREFIX + "cache:" + key])
    if remoto is not None:
        data = cache_decode(remoto)
        if data is not None:
            CACHE[key] = {"time": time.time(), "data": data}
            return data
    return None


def cache_set(key, data, ttl=CACHE_SECONDS):
    CACHE[key] = {"time": time.time(), "data": data}
    if ttl <= 0:
        return
    try:
        redis_command([
            "SET", REDIS_PREFIX + "cache:" + key,
            cache_encode(data), "EX", int(ttl)
        ])
    except Exception:
        pass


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
    return user


def is_admin_user(user):
    """Reconoce la cuenta administradora por su correo verificado en sesión."""
    return normalize_email(user.get("email", "")) == ADMIN_EMAIL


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
    user = json.loads(raw)
    user["plan"] = data.plan
    user["updated_at"] = datetime.now(TIMEZONE).isoformat()
    redis_required(["SET", user_key(email), json.dumps(user)])
    return {"success": True, "email": email, "plan": data.plan}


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
    home_corners: float = Field(default=5, ge=0, le=30)
    away_corners: float = Field(default=5, ge=0, le=30)
    home_cards: float = Field(default=2, ge=0, le=15)
    away_cards: float = Field(default=2, ge=0, le=15)
    home_shots_on_target: float = Field(default=5, ge=0, le=30)
    away_shots_on_target: float = Field(default=4, ge=0, le=30)
    home_corners_avg: float | None = Field(default=None, ge=0, le=30)
    away_corners_avg: float | None = Field(default=None, ge=0, le=30)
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


def consultar_sportapi(path: str, timeout: int = 25, cache_seconds: int = CACHE_SECONDS):
    cache_key = "sportapi:" + path
    cached = cache_get(cache_key, cache_seconds)
    if cached is not None:
        return cached
    key = os.getenv("SPORTAPI_KEY")
    if not key:
        raise HTTPException(status_code=500, detail="Falta configurar SPORTAPI_KEY en Render.")
    req = URLRequest(f"https://sportapi.ai/api{path}", headers={"X-Api-Key": key})
    try:
        with urlopen(req, timeout=timeout) as response:
            result = json.loads(response.read().decode("utf-8"))
            cache_set(cache_key, result, cache_seconds)
            return result
    except HTTPError as error:
        if error.code == 429:
            raise HTTPException(status_code=429, detail="Límite de consultas de SportAPI alcanzado. Intenta más tarde.")
        raise HTTPException(status_code=error.code, detail="SportAPI rechazó la consulta.")
    except (URLError, TimeoutError):
        raise HTTPException(status_code=502, detail="No se pudo conectar con SportAPI.")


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


def normalizar_partido_en_vivo(partido, league_name=None, league_id=None):
    if not isinstance(partido, dict):
        return None
    status = str(partido.get("status") or partido.get("fixture_status") or "").upper()
    if status not in ("LIVE", "1H", "2H", "HT", "ET", "P", "INT"):
        return None
    local = partido.get("home_team") or partido.get("home") or partido.get("local") or partido.get("home_name")
    visitante = partido.get("away_team") or partido.get("away") or partido.get("visitor") or partido.get("away_name")
    local, visitante = nombre_equipo(local), nombre_equipo(visitante)
    if not local or not visitante:
        return None
    home_score, away_score = partido.get("home_score"), partido.get("away_score")
    if isinstance(home_score, dict):
        home_score = home_score.get("current") or home_score.get("total")
    if isinstance(away_score, dict):
        away_score = away_score.get("current") or away_score.get("total")
    liga = partido.get("league") or partido.get("competition") or {}
    if isinstance(liga, dict):
        liga_nombre = liga.get("name") or league_name
        league_id = liga.get("id") or league_id
    else:
        liga_nombre = league_name or str(liga)
    return {
        "id": partido.get("id") or partido.get("fixture_id"),
        "date": partido.get("date") or partido.get("datetime"),
        "datetime": partido.get("datetime") or partido.get("date"),
        "minute": partido.get("minute") or partido.get("elapsed") or partido.get("time"),
        "status": status, "home_team": str(local), "away_team": str(visitante),
        "home_score": home_score, "away_score": away_score,
        "league_name": liga_nombre or "Competición no disponible",
        "league_id": league_id, "stage": partido.get("stage") or partido.get("round") or ""
    }


# --------------------------------------------------
# LIGAS
# --------------------------------------------------

@app.get("/api/leagues")
def obtener_ligas():
    result = consultar_sportapi("/leagues", cache_seconds=21600)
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
                    "teams_count": liga

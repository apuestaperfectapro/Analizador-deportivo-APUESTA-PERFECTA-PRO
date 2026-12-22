from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from math import exp, factorial
from pathlib import Path

import os
import json
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

BASE = Path(__file__).resolve().parent
app = FastAPI(title="APUESTA PERFECTA PRO", version="0.2.0")
app.mount('/static', StaticFiles(directory=BASE / 'static'), name='static')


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

    odds_over25: float | None = Field(default=None, gt=1, le=100)
    odds_btts: float | None = Field(default=None, gt=1, le=100)


def poisson(lam: float, k: int) -> float:
    return exp(-lam) * (lam ** k) / factorial(k)

@app.get('/')
def home():
    return FileResponse(BASE / 'static' / 'index.html')

@app.get('/api/health')
def health():
    return {"status": "ok", "app": "APUESTA PERFECTA PRO", "version": "0.2.0"}

@app.get('/api/sportapi/test')
def test_sportapi():
    key = os.getenv("SPORTAPI_KEY")

    if not key:
        raise HTTPException(
            status_code=500,
            detail="Falta configurar SPORTAPI_KEY en Render."
        )

    req = Request(
        "https://sportapi.ai/api/leagues",
        headers={"X-Api-Key": key}
    )

    try:
        with urlopen(req, timeout=20) as response:
            result = json.loads(
                response.read().decode("utf-8")
            )
    except HTTPError as error:
        raise HTTPException(
            status_code=error.code,
            detail="SportAPI rechazó la solicitud."
        )
    except (URLError, TimeoutError):
        raise HTTPException(
            status_code=502,
            detail="No se pudo conectar con SportAPI."
        )

    if not result.get("success"):
        raise HTTPException(
            status_code=502,
            detail="La API no devolvió una respuesta válida."
        )

    countries = result.get("data", [])
    total = sum(
        len(country.get("leagues", []))
        for country in countries
        if isinstance(country, dict)
    )

    return {
        "connected": True,
        "countries": len(countries),
        "leagues": total,
        "message": "Conexión con SportAPI funcionando."
    }

@app.get('/api/team/{slug}/last12')
def team_last12(slug: str):
    key = os.getenv("SPORTAPI_KEY")

    if not key:
        raise HTTPException(status_code=500, detail="Falta SPORTAPI_KEY")

    slug = slug.strip().lower()

    if not slug or any(
        not (c.isalnum() or c == "-") for c in slug
    ):
        raise HTTPException(status_code=400, detail="Nombre de equipo no válido")

    req = Request(
        f"https://sportapi.ai/api/teams/slug/{slug}",
        headers={"X-Api-Key": key}
    )

    try:
        with urlopen(req, timeout=20) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        raise HTTPException(status_code=error.code, detail="Error de SportAPI")
    except URLError:
        raise HTTPException(status_code=502, detail="No se pudo conectar")

    if not result.get("success"):
        raise HTTPException(status_code=404, detail="Equipo no encontrado")

    matches = result.get("results", [])

    finished = [
        m for m in matches
        if m.get("status") in ("FT", "AET", "PENS")
        and m.get("home_score") is not None
        and m.get("away_score") is not None
    ]

    finished.sort(key=lambda m: m.get("date", ""), reverse=True)
    last12 = finished[:12]

    if not last12:
        raise HTTPException(status_code=404, detail="No hay resultados disponibles")

    return {
        "team": result.get("team", {}).get("name", slug),
        "matches_found": len(last12),
        "matches": last12,
        "message": "Se muestran los resultados disponibles; pueden ser menos de 12."
    }


@app.get('/api/fixture/{fixture_id}/stats')
def fixture_stats(fixture_id: int):
    key = os.getenv("SPORTAPI_KEY")

    if not key:
        raise HTTPException(status_code=500, detail="Falta SPORTAPI_KEY")

    req = Request(
        f"https://sportapi.ai/api/fixtures/{fixture_id}/stats",
        headers={"X-Api-Key": key}
    )

    try:
        with urlopen(req, timeout=20) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        raise HTTPException(
            status_code=error.code,
            detail="SportAPI rechazó la consulta de estadísticas."
        )
    except (URLError, TimeoutError):
        raise HTTPException(
            status_code=502,
            detail="No se pudo conectar con SportAPI."
        )

    if not result.get("success"):
        raise HTTPException(
            status_code=404,
            detail="No hay estadísticas disponibles."
        )

    return result

@app.get('/api/team/{slug}/averages12')
def team_averages12(slug: str):
    key = os.getenv("SPORTAPI_KEY")

    if not key:
        raise HTTPException(status_code=500, detail="Falta SPORTAPI_KEY")

    slug = slug.strip().lower()

    if not slug or any(not (c.isalnum() or c == "-") for c in slug):
        raise HTTPException(status_code=400, detail="Nombre de equipo no válido")

    headers = {"X-Api-Key": key}

    def consultar(url):
        req = Request(url, headers=headers)
        with urlopen(req, timeout=25) as response:
            return json.loads(response.read().decode("utf-8"))

    try:
        equipo = consultar(
            f"https://sportapi.ai/api/teams/slug/{slug}"
        )
    except HTTPError as error:
        raise HTTPException(status_code=error.code, detail="Error buscando equipo")
    except (URLError, TimeoutError):
        raise HTTPException(status_code=502, detail="No se pudo conectar con SportAPI")

    if not equipo.get("success"):
        raise HTTPException(status_code=404, detail="Equipo no encontrado")

    partidos = equipo.get("results", [])

    terminados = [
        m for m in partidos
        if m.get("status") in ("FT", "AET", "PENS")
        and m.get("home_score") is not None
        and m.get("away_score") is not None
    ]

    terminados.sort(key=lambda m: m.get("date", ""), reverse=True)
    ultimos = terminados[:12]

    if not ultimos:
        raise HTTPException(status_code=404, detail="No hay partidos terminados")

    campos = [
    "shots",
    "shots_on_target",
    "shots_off_target",
    "yellow_cards",
    "red_cards",
    "fouls",
    "saves",
    "total_passes",
    "pass_accuracy",
    "tackles",
    "tackle_success"
    ]

    totales = {campo: 0 for campo in campos}
    cantidades = {campo: 0 for campo in campos}

    goles_favor = 0
    goles_contra = 0
    partidos_con_estadisticas = 0

    for partido in ultimos:
        local = partido.get("home_slug", "").lower() == slug
        visitante = partido.get("away_slug", "").lower() == slug

        if not local and not visitante:
            continue

        if local:
            goles_favor += float(partido["home_score"])
            goles_contra += float(partido["away_score"])
        else:
            goles_favor += float(partido["away_score"])
            goles_contra += float(partido["home_score"])

        fixture_id = partido.get("id")

        if not fixture_id:
            continue

        try:
            estadisticas = consultar(
                f"https://sportapi.ai/api/fixtures/{fixture_id}/stats"
            )
        except (HTTPError, URLError, TimeoutError):
            continue

        if not estadisticas.get("success") or not estadisticas.get("available"):
            continue

        datos = estadisticas.get("data", {})
        lado = "home" if local else "away"
        valores = datos.get(lado, {})

        if not valores:
            continue

        partidos_con_estadisticas += 1

        for campo in campos:
            valor = valores.get(campo)
            if isinstance(valor, (int, float)):
                totales[campo] += valor
                cantidades[campo] += 1

    cantidad = len(ultimos)

    promedios = {
        "goals_for": round(goles_favor / cantidad, 2),
        "goals_against": round(goles_contra / cantidad, 2)
    }

    for campo in campos:
        promedios[campo] = (
            round(totales[campo] / cantidades[campo], 2)

@app.get('/api/team/{slug}/averages12')
def team_averages12(slug: str):
    key = os.getenv("SPORTAPI_KEY")

    if not key:
        raise HTTPException(status_code=500, detail="Falta SPORTAPI_KEY")

    slug = slug.strip().lower()

    if not slug or any(not (c.isalnum() or c == "-") for c in slug):
        raise HTTPException(status_code=400, detail="Nombre de equipo no válido")

    headers = {"X-Api-Key": key}

    def consultar(url):
        req = Request(url, headers=headers)
        with urlopen(req, timeout=25) as response:
            return json.loads(response.read().decode("utf-8"))

    try:
        equipo = consultar(
            f"https://sportapi.ai/api/teams/slug/{slug}"
        )
    except HTTPError as error:
        raise HTTPException(status_code=error.code, detail="Error buscando equipo")
    except (URLError, TimeoutError):
        raise HTTPException(status_code=502, detail="No se pudo conectar con SportAPI")

    if not equipo.get("success"):
        raise HTTPException(status_code=404, detail="Equipo no encontrado")

    partidos = equipo.get("results", [])

    terminados = [
        m for m in partidos
        if m.get("status") in ("FT", "AET", "PENS")
        and m.get("home_score") is not None
        and m.get("away_score") is not None
    ]

    terminados.sort(key=lambda m: m.get("date", ""), reverse=True)
    ultimos = terminados[:12]

    if not ultimos:
        raise HTTPException(status_code=404, detail="No hay partidos terminados")

    campos = [
        "shots",
        "shots_on_target",
        "shots_off_target",
        "fouls",
        "total_passes",
        "pass_accuracy",
        "tackles",
        "tackle_success",
        "saves",
        "yellow_cards"
    ]

    totales = {campo: 0 for campo in campos}
    cantidades = {campo: 0 for campo in campos}

    totales["red_cards"] = 0
    cantidades["red_cards"] = 0
    totales["assists"] = 0
    cantidades["assists"] = 0

    goles_favor = 0
    goles_contra = 0
    partidos_con_estadisticas = 0

    for partido in ultimos:
        local = partido.get("home_slug", "").lower() == slug
        visitante = partido.get("away_slug", "").lower() == slug

        if not local and not visitante:
            continue

        if local:
            goles_favor += float(partido["home_score"])
            goles_contra += float(partido["away_score"])
        else:
            goles_favor += float(partido["away_score"])
            goles_contra += float(partido["home_score"])

        fixture_id = partido.get("id")

        if not fixture_id:
            continue

        try:
            estadisticas = consultar(
                f"https://sportapi.ai/api/fixtures/{fixture_id}/stats"
            )
        except (HTTPError, URLError, TimeoutError):
            estadisticas = {}

        if estadisticas.get("success") and estadisticas.get("available"):
            datos = estadisticas.get("data", {})
            lado = "home" if local else "away"
            valores = datos.get(lado, {})

            if valores:
                partidos_con_estadisticas += 1

                for campo in campos:
                    valor = valores.get(campo)
                    if isinstance(valor, (int, float)):
                        totales[campo] += valor
                        cantidades[campo] += 1

        try:
            eventos = consultar(
                f"https://sportapi.ai/api/fixtures/{fixture_id}/events"
            )

            if eventos.get("success"):
                lista_eventos = eventos.get("data", [])

                rojas = sum(
                    1 for e in lista_eventos
                    if e.get("team_side") == ("home" if local else "away")
                    and e.get("event_type") in ("red_card", "second_yellow")
                )

                asistencias = sum(
                    1 for e in lista_eventos
                    if e.get("team_side") == ("home" if local else "away")
                    and e.get("event_type") == "assist"
                )

                totales["red_cards"] += rojas
                cantidades["red_cards"] += 1
                totales["assists"] += asistencias
                cantidades["assists"] += 1

        except (HTTPError, URLError, TimeoutError):
            pass

    cantidad = len(ultimos)

    promedios = {
        "goals_for": round(goles_favor / cantidad, 2),
        "goals_against": round(goles_contra / cantidad, 2)
    }

    for campo in campos + ["red_cards", "assists"]:
        promedios[campo] = (
            round(totales[campo] / cantidades[campo], 2)
            if cantidades[campo] else None
        )

    return {
        "team": slug,
        "matches_found": cantidad,
        "stats_matches_found": partidos_con_estadisticas,
        "averages": promedios,
        "corners": None,
        "message": "Promedios calculados con los datos disponibles de SportAPI."
    }


@app.post('/api/analyze')
def analyze(data: MatchInput):
    if data.home_team.strip().lower() == data.away_team.strip().lower():
        raise HTTPException(status_code=400, detail='Selecciona dos equipos diferentes.')

    # Goles esperados
    lh = max(0.05, (data.home_scored + data.away_conceded) / 2)
    la = max(0.05, (data.away_scored + data.home_conceded) / 2)

    ph = [poisson(lh, i) for i in range(11)]
    pa = [poisson(la, i) for i in range(11)]
    total = sum(ph) * sum(pa)

    home_win = sum(ph[i] * pa[j] for i in range(11) for j in range(11) if i > j) / total
    draw = sum(ph[i] * pa[j] for i in range(11) for j in range(11) if i == j) / total
    away_win = sum(ph[i] * pa[j] for i in range(11) for j in range(11) if i < j) / total

    over = {}
    for line in (0.5, 1.5, 2.5, 3.5):
        p = sum(ph[i] * pa[j] for i in range(11) for j in range(11) if i + j > line) / total
        over[str(line)] = p

    btts = sum(ph[i] * pa[j] for i in range(1, 11) for j in range(1, 11)) / total

    best = max(
        ((i, j, ph[i] * pa[j]) for i in range(11) for j in range(11)),
        key=lambda x: x[2]
    )

    def ev(prob, odds):
        return round((prob * odds - 1) * 100, 2) if odds else None

    # Nuevos mercados: valores introducidos manualmente
    corners_total = data.home_corners + data.away_corners
    cards_total = data.home_cards + data.away_cards
    shots_total = data.home_shots_on_target + data.away_shots_on_target

    return {
        "home_team": data.home_team.strip(),
        "away_team": data.away_team.strip(),

        "expected_goals": {
            "home": round(lh, 2),
            "away": round(la, 2)
        },

        "probabilities": {
            "home_win": round(home_win * 100, 1),
            "draw": round(draw * 100, 1),
            "away_win": round(away_win * 100, 1),
            "over_0_5": round(over['0.5'] * 100, 1),
            "over_1_5": round(over['1.5'] * 100, 1),
            "over_2_5": round(over['2.5'] * 100, 1),
            "over_3_5": round(over['3.5'] * 100, 1),
            "btts": round(btts * 100, 1)
        },

        "corners": {
            "home": data.home_corners,
            "away": data.away_corners,
            "total": corners_total
        },

        "cards": {
            "home": data.home_cards,
            "away": data.away_cards,
            "total": cards_total
        },

        "shots_on_target": {
            "home": data.home_shots_on_target,
            "away": data.away_shots_on_target,
            "total": shots_total
        },

        "predicted_score": f"{best[0]}-{best[1]}",

        "ev": {
            "over_2_5": ev(over['2.5'], data.odds_over25),
            "btts": ev(btts, data.odds_btts)
        },

        "note": "Goles estimados con Poisson. Corners, tarjetas y tiros a puerta son promedios manuales, no probabilidades basadas en datos históricos."
    }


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

app = FastAPI(
    title="APUESTA PERFECTA PRO",
    version="0.3.0"
)

app.mount(
    "/static",
    StaticFiles(directory=BASE / "static"),
    name="static"
)


# --------------------------------------------------
# MODELO DE DATOS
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

    odds_over25: float | None = Field(default=None, gt=1, le=100)
    odds_btts: float | None = Field(default=None, gt=1, le=100)


# --------------------------------------------------
# FUNCIONES GENERALES
# --------------------------------------------------

def poisson(lam: float, k: int) -> float:
    return exp(-lam) * (lam ** k) / factorial(k)


def consultar_sportapi(path: str, timeout: int = 25):
    key = os.getenv("SPORTAPI_KEY")

    if not key:
        raise HTTPException(
            status_code=500,
            detail="Falta configurar SPORTAPI_KEY en Render."
        )

    req = Request(
        f"https://sportapi.ai/api{path}",
        headers={"X-Api-Key": key}
    )

    try:
        with urlopen(req, timeout=timeout) as response:
            return json.loads(
                response.read().decode("utf-8")
            )

    except HTTPError as error:
        raise HTTPException(
            status_code=error.code,
            detail="SportAPI rechazó la consulta."
        )

    except (URLError, TimeoutError):
        raise HTTPException(
            status_code=502,
            detail="No se pudo conectar con SportAPI."
        )


def equipo_slug_valido(slug: str) -> str:
    slug = slug.strip().lower()

    if not slug or any(
        not (c.isalnum() or c == "-") for c in slug
    ):
        raise HTTPException(
            status_code=400,
            detail="Nombre de equipo no válido."
        )

    return slug


# --------------------------------------------------
# INICIO
# --------------------------------------------------

@app.get("/")
def home():
    return FileResponse(
        BASE / "static" / "index.html"
    )


@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "app": "APUESTA PERFECTA PRO",
        "version": "0.3.0"
    }


# --------------------------------------------------
# PRUEBA DE CONEXIÓN SPORTAPI
# --------------------------------------------------

@app.get("/api/sportapi/test")
def test_sportapi():
    result = consultar_sportapi("/leagues")

    if not result.get("success"):
        raise HTTPException(
            status_code=502,
            detail="SportAPI no devolvió una respuesta válida."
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


# --------------------------------------------------
# ÚLTIMOS 12 PARTIDOS
# --------------------------------------------------

@app.get("/api/team/{slug}/last12")
def team_last12(slug: str):

    slug = equipo_slug_valido(slug)

    try:
        result = consultar_sportapi(
            f"/teams/slug/{slug}"
        )
    except HTTPException as error:
        raise error

    if not result.get("success"):
        raise HTTPException(
            status_code=404,
            detail="Equipo no encontrado."
        )

    matches = result.get("results", [])

    finished = [
        match for match in matches
        if match.get("status") in ("FT", "AET", "PENS")
        and match.get("home_score") is not None
        and match.get("away_score") is not None
    ]

    finished.sort(
        key=lambda match: match.get("date", ""),
        reverse=True
    )

    last12 = finished[:12]

    if not last12:
        raise HTTPException(
            status_code=404,
            detail="No hay resultados disponibles."
        )

    return {
        "team": result.get("team", {}).get("name", slug),
        "matches_found": len(last12),
        "matches": last12,
        "message": "Se muestran los resultados disponibles."
    }


# --------------------------------------------------
# ESTADÍSTICAS DE UN PARTIDO
# --------------------------------------------------

@app.get("/api/fixture/{fixture_id}/stats")
def fixture_stats(fixture_id: int):

    result = consultar_sportapi(
        f"/fixtures/{fixture_id}/stats"
    )

    if not result.get("success"):
        raise HTTPException(
            status_code=404,
            detail="No hay estadísticas disponibles."
        )

    return result


# --------------------------------------------------
# PROMEDIOS DE LOS ÚLTIMOS 12 PARTIDOS
# --------------------------------------------------

@app.get("/api/team/{slug}/averages12")
def team_averages12(slug: str):

    slug = equipo_slug_valido(slug)

    equipo = consultar_sportapi(
        f"/teams/slug/{slug}"
    )

    if not equipo.get("success"):
        raise HTTPException(
            status_code=404,
            detail="Equipo no encontrado."
        )

    partidos = equipo.get("results", [])

    terminados = [
        partido for partido in partidos
        if partido.get("status") in ("FT", "AET", "PENS")
        and partido.get("home_score") is not None
        and partido.get("away_score") is not None
    ]

    terminados.sort(
        key=lambda partido: partido.get("date", ""),
        reverse=True
    )

    ultimos = terminados[:12]

    if not ultimos:
        raise HTTPException(
            status_code=404,
            detail="No hay partidos terminados."
        )

    # Campos documentados por SportAPI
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

    totales = {
        campo: 0 for campo in campos
    }

    cantidades = {
        campo: 0 for campo in campos
    }

    # Eventos
    totales["red_cards"] = 0
    cantidades["red_cards"] = 0

    totales["assists"] = 0
    cantidades["assists"] = 0

    goles_favor = 0
    goles_contra = 0

    partidos_con_estadisticas = 0
    partidos_con_eventos = 0

    for partido in ultimos:

        local = (
            partido.get("home_slug", "").lower() == slug
        )

        visitante = (
            partido.get("away_slug", "").lower() == slug
        )

        if not local and not visitante:
            continue

        lado = "home" if local else "away"

        # Goles
        if local:
            goles_favor += float(partido["home_score"])
            goles_contra += float(partido["away_score"])
        else:
            goles_favor += float(partido["away_score"])
            goles_contra += float(partido["home_score"])

        fixture_id = partido.get("id")

        if not fixture_id:
            continue

        # ------------------------------------------
        # ESTADÍSTICAS DEL PARTIDO
        # ------------------------------------------

        try:
            estadisticas = consultar_sportapi(
                f"/fixtures/{fixture_id}/stats"
            )

            if (
                estadisticas.get("success")
                and estadisticas.get("available")
            ):

                datos = estadisticas.get("data", {})
                valores = datos.get(lado, {})

                if isinstance(valores, dict) and valores:

                    partidos_con_estadisticas += 1

                    for campo in campos:

                        valor = valores.get(campo)

                        if isinstance(valor, (int, float)):
                            totales[campo] += valor
                            cantidades[campo] += 1

        except HTTPException:
            pass

        # ------------------------------------------
        # EVENTOS: ROJAS Y ASISTENCIAS
        # ------------------------------------------

        try:
            eventos = consultar_sportapi(
                f"/fixtures/{fixture_id}/events"
            )

            if eventos.get("success"):

                lista_eventos = eventos.get("data", [])

                if isinstance(lista_eventos, list):

                    partidos_con_eventos += 1

                    rojas = 0
                    asistencias = 0

                    for evento in lista_eventos:

                        if not isinstance(evento, dict):
                            continue

                        if evento.get("team_side") != lado:
                            continue

                        tipo = str(
                            evento.get("event_type", "")
                        ).lower()

                        extra = str(
                            evento.get("extra_info") or ""
                        ).lower()

                        if tipo in (
                            "red_card",
                            "second_yellow"
                        ):
                            rojas += 1

                        if (
                            tipo == "assist"
                            or "assist" in extra
                        ):
                            asistencias += 1

                    totales["red_cards"] += rojas
                    cantidades["red_cards"] += 1

                    totales["assists"] += asistencias
                    cantidades["assists"] += 1

        except HTTPException:
            pass

    # ------------------------------------------
    # CÁLCULO DE PROMEDIOS
    # ------------------------------------------

    cantidad = len(ultimos)

    promedios = {
        "goals_for": round(
            goles_favor / cantidad, 2
        ),
        "goals_against": round(
            goles_contra / cantidad, 2
        )
    }

    for campo in campos + ["red_cards", "assists"]:

        promedios[campo] = (
            round(
                totales[campo] / cantidades[campo],
                2
            )
            if cantidades[campo] > 0
            else None
        )

    return {
        "team": slug,
        "matches_found": cantidad,
        "stats_matches_found": partidos_con_estadisticas,
        "events_matches_found": partidos_con_eventos,
        "averages": promedios,
        "corners": None,
        "message": (
            "Promedios calculados con los datos "
            "disponibles de SportAPI."
        )
    }


# --------------------------------------------------
# ANALIZADOR DEPORTIVO
# --------------------------------------------------

@app.post("/api/analyze")
def analyze(data: MatchInput):

    if (
        data.home_team.strip().lower()
        == data.away_team.strip().lower()
    ):
        raise HTTPException(
            status_code=400,
            detail="Selecciona dos equipos diferentes."
        )

    # Goles esperados
    lh = max(
        0.05,
        (data.home_scored + data.away_conceded) / 2
    )

    la = max(
        0.05,
        (data.away_scored + data.home_conceded) / 2
    )

    ph = [
        poisson(lh, i) for i in range(11)
    ]

    pa = [
        poisson(la, i) for i in range(11)
    ]

    total = sum(ph) * sum(pa)

    home_win = sum(
        ph[i] * pa[j]
        for i in range(11)
        for j in range(11)
        if i > j
    ) / total

    draw = sum(
        ph[i] * pa[j]
        for i in range(11)
        for j in range(11)
        if i == j
    ) / total

    away_win = sum(
        ph[i] * pa[j]
        for i in range(11)
        for j in range(11)
        if i < j
    ) / total

    # Mercados de goles
    over = {}

    for line in (0.5, 1.5, 2.5, 3.5):

        probability = sum(
            ph[i] * pa[j]
            for i in range(11)
            for j in range(11)
            if i + j > line
        ) / total

        over[str(line)] = probability

    # Ambos equipos marcan
    btts = sum(
        ph[i] * pa[j]
        for i in range(1, 11)
        for j in range(1, 11)
    ) / total

    # Marcador más probable
    best = max(
        (
            (i, j, ph[i] * pa[j])
            for i in range(11)
            for j in range(11)
        ),
        key=lambda x: x[2]
    )

    # Valor esperado
    def ev(prob, odds):
        return (
            round((prob * odds - 1) * 100, 2)
            if odds else None
        )

    # Mercados introducidos manualmente
    corners_total = (
        data.home_corners + data.away_corners
    )

    cards_total = (
        data.home_cards + data.away_cards
    )

    shots_total = (
        data.home_shots_on_target
        + data.away_shots_on_target
    )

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
            "over_0_5": round(over["0.5"] * 100, 1),
            "over_1_5": round(over["1.5"] * 100, 1),
            "over_2_5": round(over["2.5"] * 100, 1),
            "over_3_5": round(over["3.5"] * 100, 1),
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

        "predicted_score": (
            f"{best[0]}-{best[1]}"
        ),

        "ev": {
            "over_2_5": ev(
                over["2.5"],
                data.odds_over25
            ),
            "btts": ev(
                btts,
                data.odds_btts
            )
        },

        "note": (
            "Goles estimados con Poisson. "
            "Corners, tarjetas y tiros a puerta "
            "son valores introducidos en el análisis."
        )
    }

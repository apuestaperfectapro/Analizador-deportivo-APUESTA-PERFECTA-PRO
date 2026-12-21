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

@app.post('/api/analyze')
def analyze(data: MatchInput):
    if data.home_team.strip().lower() == data.away_team.strip().lower():
        raise HTTPException(status_code=400, detail='Selecciona dos equipos diferentes.')
    # Estimación sencilla basada en promedios introducidos por el usuario.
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
    best = max(((i, j, ph[i] * pa[j]) for i in range(11) for j in range(11)), key=lambda x: x[2])
    def ev(prob, odds):
        return round((prob * odds - 1) * 100, 2) if odds else None
    return {
        "home_team": data.home_team.strip(), "away_team": data.away_team.strip(),
        "expected_goals": {"home": round(lh, 2), "away": round(la, 2)},
        "probabilities": {"home_win": round(home_win*100, 1), "draw": round(draw*100, 1), "away_win": round(away_win*100, 1),
                          "over_0_5": round(over['0.5']*100, 1), "over_1_5": round(over['1.5']*100, 1),
                          "over_2_5": round(over['2.5']*100, 1), "over_3_5": round(over['3.5']*100, 1), "btts": round(btts*100, 1)},
        "predicted_score": f"{best[0]}-{best[1]}",
        "ev": {"over_2_5": ev(over['2.5'], data.odds_over25), "btts": ev(btts, data.odds_btts)},
        "note": "Estimación matemática basada únicamente en los promedios introducidos. No consulta todavía estadísticas reales ni cuotas en vivo."
    }

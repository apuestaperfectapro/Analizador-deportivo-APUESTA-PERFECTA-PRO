# APUESTA PERFECTA PRO — módulo inicial de análisis

## Archivos
- `main.py`: API FastAPI y cálculo Poisson sencillo.
- `requirements.txt`: dependencias.
- `static/index.html`: panel móvil en español.

## Render
Build Command: `pip install -r requirements.txt`
Start Command: `uvicorn main:app --host 0.0.0.0 --port $PORT`

Este módulo calcula estimaciones a partir de promedios introducidos manualmente. Todavía no consulta automáticamente últimos partidos, cuotas BetPlay/Rushbet ni estadísticas en vivo. No usar sus resultados como garantía de acierto.

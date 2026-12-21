from fastapi import FastAPI
from fastapi.responses import HTMLResponse

app = FastAPI(title="APUESTA PERFECTA PRO", version="1.0.0")

HTML = """<!doctype html>
<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>APUESTA PERFECTA PRO</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#0b1220;color:#eef3ff;font-family:Arial,sans-serif}
header{padding:22px 18px;background:#111c30;border-bottom:1px solid #263650}
h1{font-size:22px;margin:0}header p{margin:7px 0 0;color:#9eb0ca;font-size:13px}
main{padding:16px;max-width:760px;margin:auto}.card{background:#142139;border:1px solid #263b5b;border-radius:14px;padding:16px;margin:13px 0}
h2{font-size:17px;margin:0 0 12px}.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
label{display:block;font-size:12px;color:#aebed5;margin-bottom:5px}
input{width:100%;padding:12px;border-radius:9px;border:1px solid #3b5275;background:#0c1729;color:white;font-size:16px}
button{background:#18a66a;color:white;border:0;border-radius:10px;padding:13px;width:100%;margin-top:12px;font-size:15px;font-weight:bold}
.result{font-size:19px;font-weight:bold;color:#68e3a8;margin-top:12px}.muted{color:#aebed5;font-size:13px;line-height:1.5}
.status{display:inline-block;border-radius:20px;background:#173e35;color:#83e8bd;padding:6px 10px;font-size:12px}
@media(max-width:420px){.grid{grid-template-columns:1fr}}
</style></head><body>
<header><h1>⚽ APUESTA PERFECTA PRO</h1><p>Analizador deportivo · Panel móvil</p></header>
<main>
<div class="card"><span class="status">Panel inicial</span><p class="muted">Las estadísticas automáticas y las cuotas de BetPlay/Rushbet se conectarán cuando configuremos fuentes de datos autorizadas.</p></div>
<div class="card"><h2>Calculadora de cuota de valor (EV)</h2>
<div class="grid">
<div><label>Probabilidad estimada (%)</label><input id="prob" type="number" min="1" max="99" value="60"></div>
<div><label>Cuota decimal</label><input id="odds" type="number" min="1.01" step="0.01" value="1.90"></div>
</div><button onclick="calc()">Calcular EV</button><div id="out" class="result">EV: —</div>
<p class="muted">EV = (probabilidad × cuota) − 1. Un EV positivo no garantiza una apuesta ganadora.</p></div>
<div class="card"><h2>Módulos previstos</h2><p class="muted">Últimos 12 partidos · Goles · Ambos marcan · Primer tiempo · Córners · Tarjetas · Tiros a puerta · Probabilidades 1X2 · Marcador probable · Comparador BetPlay/Rushbet · Combinadas.</p></div>
</main>
<script>
function calc(){let p=Number(document.getElementById('prob').value)/100,o=Number(document.getElementById('odds').value);if(!(p>0&&p<1&&o>1)){document.getElementById('out').textContent='Revisa los valores';return;}let ev=(p*o-1)*100;document.getElementById('out').textContent='EV: '+ev.toFixed(2)+'%';}
</script></body></html>"""

@app.get("/", response_class=HTMLResponse)
def home():
    return HTML

@app.get("/api/health")
def health():
    return {"status": "ok", "app": "APUESTA PERFECTA PRO"}

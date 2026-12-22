"""Actualiza los resultados JASB.
   python actualizar.py          -> solo lo nuevo (y repasa las últimas 3 semanas)
   python actualizar.py --todo   -> revisa toda la temporada
"""
import csv, datetime as dt, json, pathlib, re, sys, time
from urllib.parse import urljoin
import requests, fitz, urllib3
urllib3.disable_warnings()

WEB = "https://fcatletisme.cat"
DESDE = "2026-01-01"      # inicio del histórico
MARGEN = 21               # días que se vuelven a revisar (PDFs tardíos o corregidos)
CARPETA = pathlib.Path("pdfs")
DATOS = pathlib.Path("datos.json")
CSV, HTML = "jasb_bruto.csv", "index.html"
# resultat, resultats, resultado, resultados, en cualquier parte del nombre
ES_RESULTADO = re.compile(r"/wp-content/uploads/(?:[^/]+/)*[^/]*resulta(?:t|do)s?[^/]*\.pdf$", re.I)
ES_JASB = re.compile(r"\bJASB\b|\bJ\.?\s?A\.?\s+Sabadell\b|Joventut Atl[eè]tica Sabadell", re.I)

s = requests.Session()
s.verify = False
s.headers["User-Agent"] = "Mozilla/5.0"

def get(url, **kw):
    r = s.get(url, timeout=120, **kw)
    r.raise_for_status()
    time.sleep(0.4)
    return r

def eventos(desde, hasta):
    p = 1
    while True:
        j = get(f"{WEB}/wp-json/tribe/events/v1/events",
                params={"per_page": 50, "page": p, "start_date": desde,
                        "end_date": f"{hasta} 23:59:59"}).json()
        yield from j.get("events", [])
        if p >= j.get("total_pages", 1):
            return
        p += 1

def cabecera(lineas):
    for i, l in enumerate(lineas):
        t = l.strip()
        if t in ("RESULTADOS", "RESULTADO", "RESULTATS", "RESULTAT", "SUMARIO") and i >= 2:
            return t, lineas[i-2].strip(), lineas[i-1].strip()
    return "", "", ""

def procesar(url):
    CARPETA.mkdir(exist_ok=True)
    # año y mes delante: evita que dos PDFs con el mismo nombre se pisen
    f = CARPETA / "_".join(url.split("/")[-3:])
    f.write_bytes(get(url).content)
    filas = []
    with fitz.open(f) as doc:
        for pn, page in enumerate(doc, 1):
            lineas = page.get_text().splitlines()
            tipo, prueba, ronda = cabecera(lineas)
            for i, l in enumerate(lineas):
                if ES_JASB.search(l):
                    bloque = " ⏎ ".join(x.strip() for x in lineas[max(0, i-2):i+8])
                    filas.append([pn, tipo, prueba, ronda, bloque])
    # Si una prueba tiene SUMARIO, fuera sus filas de RESULTADOS (duplicadas)
    base = lambda r: (r[2], re.sub(r"\s*\d+/\d+$", "", r[3]))
    sumario = {base(r) for r in filas if r[1] == "SUMARIO"}
    return [r for r in filas if r[1] == "SUMARIO" or base(r) not in sumario]

def actualizar(todo):
    datos = json.loads(DATOS.read_text(encoding="utf-8")) if DATOS.exists() else {}
    hoy = dt.date.today()
    reciente = (hoy - dt.timedelta(days=MARGEN)).isoformat()
    desde = DESDE if todo or not datos else max(DESDE, reciente)

    pendientes = {u for u, d in datos.items() if d["filas"] is None}
    for e in eventos(desde, hoy.isoformat()):
        fecha = e["start_date"][:10]
        try:
            html = get(e["url"]).text
        except Exception as ex:
            print("AVISO, evento no leído:", e["url"], ex)
            continue
        for h in re.findall(r'href=["\']([^"\']+)["\']', html):
            url = urljoin(e["url"], h)
            if ES_RESULTADO.search(url) and (url not in datos or fecha >= reciente):
                datos.setdefault(url, {"fecha": fecha, "titulo": e["title"], "filas": None})
                pendientes.add(url)

    for url in sorted(pendientes):
        try:
            datos[url]["filas"] = procesar(url)
            print(f"{url.rsplit('/', 1)[-1]}: {len(datos[url]['filas'])} filas JASB")
        except Exception as ex:
            print("ERROR (se reintentará la próxima vez):", url, ex)

    DATOS.write_text(json.dumps(datos, ensure_ascii=False, indent=1), encoding="utf-8")
    return datos

def exportar(datos):
    filas = [[d["fecha"], d["titulo"], url, *f]
             for url, d in datos.items() for f in (d["filas"] or [])]
    filas.sort(key=lambda r: r[0], reverse=True)
    with open(CSV, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh, delimiter=";")
        w.writerow(["fecha", "control", "pdf", "pagina", "tipo", "prueba", "ronda", "bloque"])
        w.writerows(filas)
    js = json.dumps(filas, ensure_ascii=False).replace("<", "\\u003c")
    pathlib.Path(HTML).write_text(PAGINA.replace("__DATOS__", js)
        .replace("__HOY__", dt.date.today().strftime("%d/%m/%Y")), encoding="utf-8")
    print(f"✅ {len(filas)} filas en {CSV} y {HTML}")

PAGINA = """<!doctype html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Resultados JASB</title>
<style>:root{color-scheme:light dark}body{font-family:system-ui,sans-serif;margin:1rem}
input{font-size:1rem;padding:.5rem;width:100%;box-sizing:border-box}.t{overflow-x:auto}
table{border-collapse:collapse;width:100%;font-size:.9rem}
td,th{border-bottom:1px solid #8884;padding:.4rem;text-align:left;vertical-align:top}</style></head><body>
<h1>Resultados JASB</h1><p>Actualizado el __HOY__</p>
<input id="q" placeholder="Buscar atleta, prueba, control o fecha">
<div class="t"><table><thead><tr><th>Fecha</th><th>Control</th><th>Prueba</th><th>Datos</th><th>PDF</th></tr></thead><tbody></tbody></table></div>
<script>
const D=__DATOS__, tb=document.querySelector("tbody"), q=document.getElementById("q");
const norm=t=>t.normalize("NFD").replace(/\\p{M}/gu,"").toLowerCase();
function pintar(){
  const b=norm(q.value); tb.textContent="";
  for(const r of D){
    if(!norm(r.join(" ")).includes(b)) continue;
    const tr=tb.insertRow();
    const t=document.createElement("textarea");  // decodifica &#8217; y similares
    t.innerHTML=r[1];
    for(const v of [r[0],t.value,r[5]+" "+r[6],r[7].replaceAll(" \u23ce "," · ")]) tr.insertCell().textContent=v;
    const a=document.createElement("a"); a.href=r[2]+"#page="+r[3]; a.textContent="abrir"; tr.insertCell().append(a);
  }
}
q.oninput=pintar; pintar();
</script></body></html>"""

if __name__ == "__main__":
    exportar(actualizar("--todo" in sys.argv))

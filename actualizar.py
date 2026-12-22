"""Actualiza los resultados JASB.
   python actualizar.py          -> solo lo nuevo (y repasa las últimas 3 semanas)
   python actualizar.py --todo   -> revisa toda la temporada
"""
import csv, datetime as dt, json, pathlib, re, sys, time, unicodedata
from urllib.parse import urljoin
import html as html_lib
import requests, pymupdf, urllib3
urllib3.disable_warnings()

WEB = "https://fcatletisme.cat"
DESDE = "2025-11-01"      # inicio del histórico
MARGEN = 21               # días que se vuelven a revisar (PDFs tardíos o corregidos)
CARPETA = pathlib.Path("pdfs")
DATOS = pathlib.Path("datos.json")
CSV, HTML = "jasb_bruto.csv", "index.html"
VERSION = 2              # al cambiarla se vuelven a leer todos los PDF
# resultat, resultats, resultado, resultados, en cualquier parte del nombre
ES_RESULTADO = re.compile(r"/wp-content/uploads/(?:[^/]+/)*[^/]*resulta(?:t|do)s?[^/]*\.pdf$", re.I)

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

# ---------------- lectura de los PDF (por posición de las columnas) ----------------
FECHA = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})$")
MARCA = re.compile(r"^(?:\d{1,2}:){0,2}\d{1,3}\.\d{1,2}$")
VIENTO = re.compile(r"^[+-]\d+\.\d$")

def sin_acentos(t):
    return unicodedata.normalize("NFD", t).encode("ascii", "ignore").decode().lower()

def prueba_de(txt):
    """Nombre unificado de la prueba. None = no cuenta (relevos, cross, ruta)."""
    t = sin_acentos(txt)
    if re.search(r"\dx\d|relev|cros|ruta", t):
        return None
    for patron, nombre in (("tetratl", "Tetratló"), ("pentatl", "Pentatló"), ("hexatl", "Hexatló"),
                           ("heptatl", "Heptatló"), ("octatl", "Octatló"), ("decatl", "Decatló")):
        if patron in t:
            return nombre
    for patron, nombre in ((r"longitud|llargada", "Llargada"), (r"altura|alcada", "Alçada"),
                           (r"pertiga|perxa", "Perxa"), (r"triple", "Triple"),
                           (r"\bpeso\b|\bpes\b", "Pes"), (r"jabalina|javelina", "Javelina"),
                           (r"\bdiscos?\b|\bdisc\b", "Disc"), (r"martillo|martell", "Martell")):
        if re.search(patron, t):
            p = re.search(r"(\d+(?:[.,]\d+)?)\s*(kg|g)\b", t)
            return f"{nombre} {p[1]}{p[2]}" if p else nombre
    if re.search(r"milla|\bmile", t):
        return "Milla"
    d = re.search(r"(\d{1,2}\.\d{3}|\d+)\s*(?:m\b|m(?=[a-z])|metr)", t)
    if not d:
        return None
    nombre = f"{int(d[1].replace('.', ''))} m"
    altura = re.search(r"\((\d[.,]\d+)", t)
    if re.search(r"vallas|tanques", t):
        nombre += " tanques" + (f" ({altura[1].replace('.', ',')})" if altura else "")
    elif "obst" in t:
        nombre += " obstacles"
    elif re.search(r"marcha|marxa", t):
        nombre += " marxa"
    return nombre

def sexo_de(txt):
    t = sin_acentos(txt)
    if re.search(r"mujer|dones|femen|femeni", t):
        return "F"
    if re.search(r"hombre|homes|mascul|\bmsc", t):
        return "M"
    return ""

def cabecera(lineas):
    for i, l in enumerate(lineas):
        if l.strip() in ("RESULTADOS", "RESULTADO", "RESULTATS", "RESULTAT", "SUMARIO") and i >= 2:
            a, b = lineas[i-2].strip(), lineas[i-1].strip()
            return a, b
    # alturas y pértiga no siempre llevan la línea RESULTADOS donde las demás
    return "", ""

SIN_LEER = []   # atletas con números pero sin marca reconocida

def leer_pagina(page):
    """Devuelve las marcas JASB de una página."""
    words = page.get_text("words")
    if not any(w[4] == "JASB" for w in words):
        return []
    lineas = page.get_text().splitlines()
    nombre_prueba, _ = cabecera(lineas)
    if not nombre_prueba:   # plan B: primera línea que parezca una prueba
        nombre_prueba = next((l for l in lineas[4:14] if prueba_de(l) and sexo_de(l)), "")
    prueba = prueba_de(nombre_prueba)
    if not prueba:
        return []
    puntos = any(w[4] == "Puntos" for w in words)
    col = next((w[0] for w in words if w[4] == ("Puntos" if puntos else "Resultado")), None)
    if col is None:
        return []
    dia = next((FECHA.match(w[4]) for w in words
                if w[1] < 100 and 240 < w[0] < 340 and FECHA.match(w[4])), None)
    cab = sin_acentos(" ".join(lineas[:8]))
    pista = "PC" if re.search(r"\(i\)|coberta|cubierta", cab) else "AL"

    # cada atleta empieza en su fecha de nacimiento
    anclas = sorted((w for w in words if FECHA.match(w[4]) and w[1] > 140
                     and (w[0] < 110 if puntos else 200 < w[0] < 330)), key=lambda w: w[1])
    antes = 14 if puntos else 7
    filas = []
    for i, f in enumerate(anclas):
        y0 = f[1] - antes
        y1 = anclas[i+1][1] - antes if i + 1 < len(anclas) else f[1] + 50
        bloque = [w for w in words if y0 <= w[1] < y1]
        if not any(w[4] == "JASB" for w in bloque):
            continue
        y_nombre = f[1] - (10 if puntos else 2)
        atleta = " ".join(w[4] for w in sorted(bloque, key=lambda w: w[0])
                          if abs(w[1] - y_nombre) <= 3.5 and 60 < w[0] < 230
                          and not any(c.isdigit() for c in w[4]))
        if puntos:
            marca = next((w[4] for w in bloque if col - 5 <= w[0] <= col + 35
                          and w[4].isdigit() and len(w[4]) >= 3), None)
        else:
            marca = next((w[4] for w in bloque if col - 2 <= w[0] <= col + 32 and MARCA.match(w[4])), None)
        if not marca and any(MARCA.match(w[4]) and w[0] > 330 for w in bloque):
            SIN_LEER.append((page.number + 1, atleta, [w[4] for w in bloque if w[0] > 330]))
        if not atleta or not marca:
            continue
        viento = ""
        if pista == "AL" and prueba.split()[0] in ("60", "80", "100", "150", "200", "Llargada", "Triple"):
            viento = next((w[4] for w in bloque if w[0] > col + 5 and VIENTO.match(w[4])), "")
        nac = int(f[4][-4:])
        fecha = f"{dia[3]}-{int(dia[2]):02d}-{int(dia[1]):02d}" if dia else ""
        filas.append({"atleta": atleta, "nac": nac, "sexo": sexo_de(nombre_prueba), "prueba": prueba,
                      "pista": pista, "marca": marca, "viento": viento, "fecha": fecha,
                      "lugar": next((l.replace("(i)", "").strip() for l in lineas[:6] if "(i)" in l), ""),
                      "pagina": page.number + 1})
    return filas

def leer_pdf(ruta):
    with pymupdf.open(ruta) as doc:
        filas = [r for page in doc for r in leer_pagina(page)]
    unicas = {(r["atleta"], r["prueba"], r["marca"], r["fecha"]): r for r in filas}
    return list(unicas.values())

def procesar(url):
    CARPETA.mkdir(exist_ok=True)
    f = CARPETA / "_".join(url.split("/")[-3:])
    f.write_bytes(get(url).content)
    return leer_pdf(f)

def actualizar(todo):
    datos = json.loads(DATOS.read_text(encoding="utf-8")) if DATOS.exists() else {}
    if any(d.get("v") != VERSION for d in datos.values()):
        datos = {}                      # formato antiguo: leerlo todo de nuevo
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
                datos.setdefault(url, {"v": VERSION, "fecha": fecha, "titulo": e["title"], "filas": None})
                pendientes.add(url)

    for url in sorted(pendientes):
        try:
            datos[url]["filas"] = procesar(url)
            print(f"{url.rsplit('/', 1)[-1]}: {len(datos[url]['filas'])} marcas JASB")
        except Exception as ex:
            print("ERROR (se reintentará la próxima vez):", url, ex)

    DATOS.write_text(json.dumps(datos, ensure_ascii=False, indent=1), encoding="utf-8")
    return datos

# ---------------- CSV y página ----------------
def exportar(datos):
    filas = []
    for url, d in datos.items():
        for r in d["filas"] or []:
            filas.append({**r, "control": html_lib.unescape(d["titulo"]), "pdf": url,
                          "fecha": r["fecha"] or d["fecha"]})
    # sexo que falta en alguna prueba: el que tenga el atleta en otras
    clave = lambda r: (sin_acentos(r["atleta"]), r["nac"])
    sexos = {clave(r): r["sexo"] for r in filas if r["sexo"]}
    for r in filas:
        r["sexo"] = r["sexo"] or sexos.get(clave(r), "")
    filas.sort(key=lambda r: r["fecha"], reverse=True)
    campos = ["atleta", "nac", "sexo", "prueba", "pista", "marca", "viento", "fecha", "lugar", "control", "pagina", "pdf"]
    with open(CSV, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, campos, delimiter=";")
        w.writeheader()
        w.writerows(filas)
    js = json.dumps([[r[c] for c in campos] for r in filas], ensure_ascii=False).replace("<", "\\u003c")
    pathlib.Path(HTML).write_text(PAGINA.replace("__DATOS__", js)
        .replace("__HOY__", dt.date.today().strftime("%d/%m/%Y")), encoding="utf-8")
    print(f"✅ {len(filas)} marcas en {CSV} y {HTML}")

PAGINA = r"""<!doctype html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Millors marques JA Sabadell</title>
<style>
:root{color-scheme:light dark;--bg:#f3f5f8;--card:#fff;--tx:#14202e;--mut:#5b6877;--bd:#dde3ea;--ac:#0b5fd1;--ac2:#e6f0fd}
@media (prefers-color-scheme:dark){:root{--bg:#10151c;--card:#18202a;--tx:#eaf0f6;--mut:#93a1b1;--bd:#2c3744;--ac:#6aa8ff;--ac2:#1b2e47}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--tx);font:15px/1.45 system-ui,sans-serif}
main{max-width:1100px;margin:0 auto;padding:20px 14px 40px}h1{margin:0;font-size:26px}
.f{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:8px;margin:14px 0 10px}
input,select{width:100%;padding:9px 10px;border:1px solid var(--bd);border-radius:8px;background:var(--card);color:var(--tx);font:inherit}
.s{color:var(--mut);font-size:13px}.w{overflow-x:auto;background:var(--card);border:1px solid var(--bd);border-radius:10px}
table{border-collapse:collapse;width:100%;min-width:700px}
th,td{text-align:left;padding:8px 12px;border-bottom:1px solid var(--bd);vertical-align:top}
th{font-size:13px;color:var(--mut)}.m{font-weight:700;color:var(--ac);white-space:nowrap;font-variant-numeric:tabular-nums}
.t{padding:0 7px;border-radius:99px;background:var(--ac2);color:var(--ac);font-size:12px;font-weight:600}a{color:var(--ac)}
button{display:block;margin:12px auto;padding:9px 18px;border:1px solid var(--bd);border-radius:8px;background:var(--card);color:var(--tx);font:inherit}
</style></head><body><main>
<h1>Millors marques · JA Sabadell</h1><div class="s">Actualizado el __HOY__</div>
<div class="f">
<input id="q" type="search" placeholder="Buscar atleta…">
<select id="sx"><option value="">Todos los sexos</option><option value="M">Masculino</option><option value="F">Femenino</option></select>
<select id="ca"></select><select id="cm"></select><select id="di"></select>
<select id="pi"><option value="">Pista cubierta y aire libre</option><option value="PC">Pista cubierta</option><option value="AL">Aire libre</option></select>
</div>
<p class="s" id="st"></p>
<div class="w"><table><thead><tr><th>Atleta</th><th>Prueba</th><th>Marca</th><th>Categoría</th><th>Fecha</th><th>Control</th></tr></thead><tbody id="tb"></tbody></table></div>
<button id="mo">Mostrar más</button>
<p class="s">Mejor marca de cada atleta por prueba, extraída automáticamente de los PDF de la FCA. Las marcas con viento superior a +2.0 solo se muestran si no hay una legal.</p>
</main><script>
const K="atleta,nac,sexo,prueba,pista,marca,viento,fecha,lugar,control,pagina,pdf".split(",");
const D=__DATOS__.map(a=>Object.fromEntries(K.map((k,i)=>[k,a[i]])));
const $=i=>document.getElementById(i);
const norm=t=>t.normalize("NFD").replace(/\p{M}/gu,"").toLowerCase();
const esc=t=>String(t).replace(/[&<>"]/g,c=>"&#"+c.charCodeAt(0)+";");
const ORD=["Sub8","Sub10","Sub12","Sub14","Sub16","Sub18","Sub20","Sub23","Absoluta","Màster"];
// la temporada cambia el 1 de noviembre
const temporada=f=>+f.slice(0,4)+(+f.slice(5,7)>=11?1:0);
const categoria=a=>a<8?"Sub8":a<10?"Sub10":a<12?"Sub12":a<14?"Sub14":a<16?"Sub16":a<18?"Sub18":a<20?"Sub20":a<23?"Sub23":a<35?"Absoluta":"Màster";
const AHORA=temporada(new Date().toISOString());
const MAYOR=/^(Llargada|Alçada|Perxa|Triple|Pes|Javelina|Disc|Martell|\S+tló)/;
D.forEach(r=>{
  r.n=norm(r.atleta); r.cm=categoria(temporada(r.fecha)-r.nac); r.ca=categoria(AHORA-r.nac);
  r.v=r.marca.split(":").reduce((a,b)=>a*60+parseFloat(b),0);
  r.mayor=MAYOR.test(r.prueba); r.ilegal=parseFloat(r.viento)>2;
});
// sin altura de valla o peso en el nombre, no se mezclan categorías
const grupo=r=>/(tanques|Pes|Javelina|Disc|Martell|tló)/.test(r.prueba)&&!/\d(kg|g\b)|\(/.test(r.prueba)?r.cm:"";
const mejor=(a,b)=>a.ilegal!==b.ilegal?b.ilegal:a.mayor?a.v>b.v:a.v<b.v;
function opciones(id,titulo,valores){
  const s=$(id), antes=s.value;
  s.replaceChildren(new Option(titulo,""),...valores.map(v=>new Option(v,v)));
  s.value=valores.includes(antes)?antes:"";
}
opciones("ca",`Categoría ${AHORA} del atleta`,ORD.filter(c=>D.some(r=>r.ca===c)));
opciones("cm","Categoría al hacer la marca",ORD.filter(c=>D.some(r=>r.cm===c)));
let lim=150;
function pintar(){
  const q=norm($("q").value.trim()), v=i=>$(i).value;
  const base=D.filter(r=>(!q||r.n.includes(q))&&(!v("sx")||r.sexo===v("sx"))&&(!v("ca")||r.ca===v("ca"))
    &&(!v("cm")||r.cm===v("cm"))&&(!v("pi")||r.pista===v("pi")));
  // el desplegable de pruebas solo ofrece las que hay con los demás filtros
  opciones("di","Todas las pruebas",[...new Set(base.map(r=>r.prueba))].sort((a,b)=>a.localeCompare(b,"es",{numeric:true})));
  const m=new Map();
  for(const r of base){
    if(v("di")&&r.prueba!==v("di")) continue;
    const k=[r.n,r.nac,r.prueba,grupo(r)].join("|"), c=m.get(k);
    if(!c||mejor(r,c)) m.set(k,r);
  }
  const L=[...m.values()], rank=!!v("di");
  L.sort(rank?(a,b)=>a.ilegal-b.ilegal||(a.mayor?b.v-a.v:a.v-b.v)
             :(a,b)=>a.n.localeCompare(b.n)||a.prueba.localeCompare(b.prueba,"es",{numeric:true}));
  $("tb").innerHTML=L.slice(0,lim).map((r,i)=>`<tr><td>${rank?i+1+". ":""}${esc(r.atleta)}<div class="s">${r.nac} · ${r.ca}</div></td>
<td>${esc(r.prueba)} <span class="t">${r.pista}</span></td>
<td class="m">${r.marca}${r.viento?`<div class="s">viento ${r.viento}</div>`:""}</td><td>${r.cm}</td>
<td>${r.fecha.split("-").reverse().join("/")}</td>
<td class="s">${esc(r.control)}<br><a href="${encodeURI(r.pdf)}#page=${r.pagina}" target="_blank">ver PDF</a></td></tr>`).join("")
    ||'<tr><td colspan="6">Sin resultados</td></tr>';
  $("st").textContent=`${L.length} marcas de ${new Set(L.map(r=>r.n)).size} atletas`;
  $("mo").hidden=L.length<=lim;
}
["q","sx","ca","cm","di","pi"].forEach(i=>$(i).addEventListener("input",()=>{lim=150;pintar()}));
$("mo").onclick=()=>{lim+=300;pintar()};
pintar();
</script></body></html>"""

if __name__ == "__main__":
    exportar(actualizar("--todo" in sys.argv))

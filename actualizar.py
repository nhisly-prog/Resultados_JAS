"""Actualiza los resultados JASB.
   python actualizar.py          -> solo lo nuevo (y repasa las últimas 3 semanas)
   python actualizar.py --todo   -> revisa toda la temporada
"""
import csv, datetime as dt, json, os, pathlib, re, sys, time, unicodedata
from urllib.parse import urljoin
import html as html_lib
from collections import Counter
import requests, pymupdf, urllib3
urllib3.disable_warnings()

WEB = "https://fcatletisme.cat"
DESDE = "2025-11-01"      # inicio del histórico
MARGEN = 21               # días que se vuelven a revisar (PDFs tardíos o corregidos)
CARPETA = pathlib.Path("pdfs")
DATOS = pathlib.Path("datos.json")
CSV, HTML = "jasb_bruto.csv", "index.html"
VERSION = 4              # al cambiarla se vuelven a leer todos los PDF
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
    if re.search(r"pelota|pilota", t):
        return "Pilota"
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
        x0, x1 = (130, 180) if puntos else (195, 300)
        y_club = f[1] - (10 if puntos else 2) + 4     # por debajo de la línea del nombre
        club = next((w[4] for w in bloque if x0 <= w[0] <= x1 and w[1] > y_club and re.fullmatch(r"[A-Z]{3,6}", w[4])
                     and w[4] not in ("DNS", "DNF", "DSQ", "MMP", "MMT")), "")
        if not club:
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
        if club == "JASB" and not marca and any(MARCA.match(w[4]) and w[0] > 330 for w in bloque):
            SIN_LEER.append((page.number + 1, atleta, [w[4] for w in bloque if w[0] > 330]))
        if not atleta or not marca:
            continue
        viento = ""
        if pista == "AL" and prueba.split()[0] in ("60", "80", "100", "150", "200", "Llargada", "Triple"):
            viento = next((w[4] for w in bloque if w[0] > col + 5 and VIENTO.match(w[4])), "")
        nac = int(f[4][-4:])
        fecha = f"{dia[3]}-{int(dia[2]):02d}-{int(dia[1]):02d}" if dia else ""
        filas.append({"club": club, "atleta": atleta, "nac": nac, "sexo": sexo_de(nombre_prueba), "prueba": prueba,
                      "pista": pista, "marca": marca, "viento": viento, "fecha": fecha,
                      "lugar": next((l.replace("(i)", "").strip() for l in lineas[:6] if "(i)" in l), ""),
                      "pagina": page.number + 1})
    return filas

def leer_pdf(ruta):
    with pymupdf.open(ruta) as doc:
        filas = [r for page in doc for r in leer_pagina(page)]
    unicas = {(r["club"], r["atleta"], r["prueba"], r["marca"], r["fecha"]): r for r in filas}
    return list(unicas.values())

def procesar(url):
    CARPETA.mkdir(exist_ok=True)
    f = CARPETA / "_".join(url.split("/")[-3:])
    f.write_bytes(get(url).content)
    return leer_pdf(f)

def repartir(todas, fecha_control):
    """Marcas JASB completas + marcas de rivales Sub10-Sub16 en formato corto."""
    jasb, rivales = [], []
    for r in todas:
        fecha = r["fecha"] or fecha_control
        if r["club"] == "JASB":
            jasb.append(r)
        elif int(fecha[:4]) + (fecha[5:7] >= "10") - r["nac"] <= 15:
            rivales.append([r[k] for k in ("club", "atleta", "nac", "sexo", "prueba", "pista", "marca")] + [fecha])
    return jasb, rivales

def nombres_en_pdf(ruta, siglas):
    """Nombre del club: el texto que va junto a sus siglas, o en la línea anterior."""
    votos = {}
    with pymupdf.open(ruta) as doc:
        for page in doc:
            L = [l.strip() for l in page.get_text().splitlines()]
            for i, l in enumerate(L):
                m = re.match(r"^(.*?)\s*\b([A-Z]{3,6})(?:\s+\d{1,2}/\d{1,2}/\d{4})?$", l)
                if not m or m[2] not in siglas:
                    continue
                n = m[1] or (L[i-1] if i else "")
                if (len(n) > 3 and n != m[2] and re.search(r"[a-zà-ú]", n)
                        and not re.search(r"\d/|\d\.\d|^Club|Licencia|Nac\.", n)):
                    votos.setdefault(m[2], Counter())[n] += 1
    return {k: v.most_common(1)[0][0] for k, v in votos.items()}

def completar_clubs(datos):
    """Busca los nombres que faltan abriendo el menor número posible de PDF."""
    faltan = {r[0] for d in datos.values() for r in d.get("rivales", [])}
    for d in datos.values():
        faltan -= set(d.get("clubs", {}))
    pendientes = {u: {r[0] for r in d.get("rivales", [])} for u, d in datos.items() if "clubs" not in d}
    for _ in range(40):
        url = max(pendientes, key=lambda u: len(pendientes[u] & faltan), default=None)
        if not url or not pendientes[url] & faltan:
            break
        del pendientes[url]
        try:
            CARPETA.mkdir(exist_ok=True)
            f = CARPETA / "_".join(url.split("/")[-3:])
            if not f.exists():
                f.write_bytes(get(url).content)
            datos[url]["clubs"] = nombres_en_pdf(f, faltan)
            faltan -= set(datos[url]["clubs"])
        except Exception as ex:
            print("AVISO, nombres de club no leídos:", url, ex)
    DATOS.write_text(json.dumps(datos, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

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
            datos[url]["filas"], datos[url]["rivales"] = repartir(procesar(url), datos[url]["fecha"])
            print(f"{url.rsplit('/', 1)[-1]}: {len(datos[url]['filas'])} marcas JASB")
        except Exception as ex:
            print("ERROR (se reintentará la próxima vez):", url, ex)

    DATOS.write_text(json.dumps(datos, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return datos

# ---------------- CSV y página ----------------

def unificar(prueba):
    """Sin peso ni altura de valla en el nombre: dentro de una categoría son siempre iguales."""
    prueba = re.sub(r"^(Pes|Javelina|Disc|Martell) [\d.,]+(?:kg|g)$", r"\1", prueba)
    return re.sub(r" tanques \([^)]*\)", " tanques", prueba)

def peso_no_valido(prueba, nac, fecha):
    """Sub14 lanzando con 2 kg: no se cuenta."""
    edad = int(fecha[:4]) + (fecha[5:7] >= "10") - nac
    return prueba == "Pes 2kg" and edad in (12, 13)

def exportar(datos):
    filas = []
    for url, d in datos.items():
        for r in d["filas"] or []:
            if peso_no_valido(r["prueba"], r["nac"], r["fecha"] or d["fecha"]):
                continue
            filas.append({**r, "prueba": unificar(r["prueba"]), "control": html_lib.unescape(d["titulo"]), "pdf": url,
                          "fecha": r["fecha"] or d["fecha"]})
    # sexo que falta en alguna prueba: el que tenga el atleta en otras
    clave = lambda r: (sin_acentos(r["atleta"]), r["nac"])
    sexos = {clave(r): r["sexo"] for r in filas if r["sexo"]}
    for r in filas:
        r["sexo"] = r["sexo"] or sexos.get(clave(r), "")
    filas.sort(key=lambda r: r["fecha"], reverse=True)
    campos = ["atleta", "nac", "sexo", "prueba", "pista", "marca", "viento", "fecha", "lugar", "control", "pagina", "pdf"]
    with open(CSV, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, campos, delimiter=";", extrasaction="ignore")
        w.writeheader()
        w.writerows(filas)
    js = json.dumps([[r[c] for c in campos] for r in filas], ensure_ascii=False).replace("<", "\\u003c")
    riv = json.dumps([r[:4] + [unificar(r[4])] + r[5:] for d in datos.values() for r in d.get("rivales", [])
                      if not peso_no_valido(r[4], r[2], r[7])],
                     ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    pathlib.Path(HTML).write_text(PAGINA.replace("__DATOS__", js).replace("__RIVALES__", riv).replace("__CLUBS__", json.dumps(
        {k: v for d in datos.values() for k, v in d.get("clubs", {}).items()}, ensure_ascii=False).replace("<", "\\u003c")).replace("__EQUIPOS__", EQUIPOS)
        .replace("__HOY__", dt.date.today().strftime("%d/%m/%Y")), encoding="utf-8")
    print(f"✅ {len(filas)} marcas en {CSV} y {HTML}")

EQUIPOS = r"""<section id="equipos" hidden>
<div class="f">
<select id="et"></select>
<select id="ec"><option>Sub12</option><option selected>Sub14</option><option>Sub16</option></select>
<select id="es"><option value="F">Femenino</option><option value="M">Masculino</option></select>
<select id="ep"><option value="PC">Campeonato en pista cubierta</option><option value="AL">Campeonato al aire libre</option></select>
<select id="eh"><option value="">Marcas válidas (desde el 1 de octubre)</option><option value="1">Todo el histórico</option></select>
<select id="em"><option value="">Marcas de cubierta y aire libre</option><option value="1">Solo de la pista del campeonato</option></select>
</div>
<details><summary>Clubes rivales (<span id="nr"></span>)</summary><div id="riv" class="chk"></div></details>
<details><summary>Atletas disponibles (desmarca las bajas)</summary><div id="atl" class="chk"></div></details>
<p id="res"></p>
<p id="av" role="alert"></p>
<button id="auto" hidden>Volver a la propuesta automática</button>
<div class="w"><table><thead><tr><th>Prueba</th><th>Atleta</th><th>Marca</th><th>Puesto estimado</th><th>Puntos</th></tr></thead><tbody id="eq"></tbody></table></div>
<p class="s">Propuesta calculada sin IA: prueba miles de combinaciones respetando los límites de pruebas y se queda con la de más puntos estimados. Los puntos salen de comparar con la mejor marca de cada rival elegido en los PDF leídos (con los mismos límites de participación). Los relevos se estiman sumando marcas de velocidad y no tienen en cuenta los cambios. No es una clasificación oficial: revisa las bases y las marcas antes de inscribir.</p>
</section>
"""

PAGINA = r"""<!doctype html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Millors marques JA Sabadell</title>
<style>
:root{color-scheme:light dark;--bg:#f3f5f8;--card:#fff;--tx:#14202e;--mut:#5b6877;--bd:#dde3ea;--ac:#0b5fd1;--ac2:#e6f0fd}
@media (prefers-color-scheme:dark){:root{--bg:#10151c;--card:#18202a;--tx:#eaf0f6;--mut:#93a1b1;--bd:#2c3744;--ac:#6aa8ff;--ac2:#1b2e47}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--tx);font:15px/1.45 system-ui,sans-serif}
main{max-width:1100px;margin:0 auto;padding:20px 14px 40px}h1{margin:0;font-size:26px}
.f{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:8px;margin:14px 0 10px}
nav a{display:inline-block;margin:12px 6px 0 0;padding:8px 14px;border:1px solid var(--bd);border-radius:8px;background:var(--card);text-decoration:none}nav a.on{background:var(--ac);color:var(--card)}
input[type=checkbox]{width:auto}input,select{width:100%;padding:9px 10px;border:1px solid var(--bd);border-radius:8px;background:var(--card);color:var(--tx);font:inherit}
.s{color:var(--mut);font-size:13px}.w{overflow-x:auto;background:var(--card);border:1px solid var(--bd);border-radius:10px}
table{border-collapse:collapse;width:100%;min-width:700px}
th,td{text-align:left;padding:8px 12px;border-bottom:1px solid var(--bd);vertical-align:top}
th{font-size:13px;color:var(--mut)}.m{font-weight:700;color:var(--ac);white-space:nowrap;font-variant-numeric:tabular-nums}
#eq select{min-width:250px;margin:2px 0}.chk label{display:inline-block;min-width:230px;margin:3px 8px 3px 0}details{margin:8px 0}
.t{padding:0 7px;border-radius:99px;background:var(--ac2);color:var(--ac);font-size:12px;font-weight:600}a{color:var(--ac)}
button{display:block;margin:12px auto;padding:9px 18px;border:1px solid var(--bd);border-radius:8px;background:var(--card);color:var(--tx);font:inherit}
</style></head><body><main>
<h1>Millors marques · JA Sabadell</h1><div class="s">Actualizado el __HOY__</div>
<nav><a href="#marcas">Marcas</a> <a href="#equipos">Crear equipos de clubs</a></nav>
<section id="marcas">
<div class="f">
<input id="q" type="search" placeholder="Buscar atleta…">
<select id="sx"><option value="">Todos los sexos</option><option value="M">Masculino</option><option value="F">Femenino</option></select>
<select id="te"></select><select id="ca"></select><select id="di"></select>
<select id="pi"><option value="">Pista cubierta y aire libre</option><option value="PC">Pista cubierta</option><option value="AL">Aire libre</option></select>
</div>
<label class="s"><input type="checkbox" id="va" checked> Solo marcas válidas para campeonatos de esa temporada (desde el 1 de octubre anterior). Desmarca para ver el histórico.</label>
<p class="s" id="st"></p>
<div class="w"><table><thead><tr><th>Atleta</th><th>Prueba</th><th>Marca</th><th>Cat. al hacerla</th><th>Fecha</th><th>Control</th></tr></thead><tbody id="tb"></tbody></table></div>
<button id="mo">Mostrar más</button>
<p class="s">Mejor marca de cada atleta por prueba, extraída automáticamente de los PDF de la FCA. Las marcas con viento superior a +2.0 solo se muestran si no hay una legal.</p>
</section>
__EQUIPOS__
</main><script>
const K="atleta,nac,sexo,prueba,pista,marca,viento,fecha,lugar,control,pagina,pdf".split(",");
const D=__DATOS__.map(a=>Object.fromEntries(K.map((k,i)=>[k,a[i]])));
const $=i=>document.getElementById(i);
const norm=t=>t.normalize("NFD").replace(/\p{M}/gu,"").toLowerCase();
const esc=t=>String(t).replace(/[&<>"]/g,c=>"&#"+c.charCodeAt(0)+";");
const ORD=["Sub8","Sub10","Sub12","Sub14","Sub16","Sub18","Sub20","Sub23","Absoluta","Màster"];
// la temporada empieza el 1 de octubre y se llama por los dos años (2026-27)
const temporada=f=>+f.slice(0,4)+(+f.slice(5,7)>=10?1:0);
const nombreT=t=>`${t-1}-${String(t).slice(2)}`;
const categoria=a=>a<8?"Sub8":a<10?"Sub10":a<12?"Sub12":a<14?"Sub14":a<16?"Sub16":a<18?"Sub18":a<20?"Sub20":a<23?"Sub23":a<35?"Absoluta":"Màster";
const AHORA=temporada(new Date().toISOString());
const MAYOR=/^(Llargada|Alçada|Perxa|Triple|Pes|Javelina|Disc|Martell|\S+tló)/;
D.forEach(r=>{
  r.n=norm(r.atleta); r.t=temporada(r.fecha); r.cm=categoria(r.t-r.nac);
  r.v=r.marca.split(":").reduce((a,b)=>a*60+parseFloat(b),0);
  r.mayor=MAYOR.test(r.prueba); r.ilegal=parseFloat(r.viento)>2;
});
// vallas y lanzamientos: no se mezclan categorías (cambian altura y peso)
const grupo=r=>/(tanques|Pes|Javelina|Disc|Martell|tló)/.test(r.prueba)?r.cm:"";
const mejor=(a,b)=>a.ilegal!==b.ilegal?b.ilegal:a.mayor?a.v>b.v:a.v<b.v;
function opciones(id,titulo,valores){
  const s=$(id), antes=s.value;
  s.replaceChildren(new Option(titulo,""),...valores.map(v=>new Option(v,v)));
  s.value=valores.includes(antes)?antes:"";
}
const TEMPS=[...new Set([AHORA,...D.map(r=>r.t)])].sort((a,b)=>b-a);
$("te").replaceChildren(...TEMPS.map(t=>new Option("Temporada "+nombreT(t),t)));
$("te").value=AHORA;
let lim=150;
function pintar(){
  const q=norm($("q").value.trim()), v=i=>$(i).value;
  const T=+v("te"), valid=$("va").checked;
  // válidas: desde el 1 oct anterior; histórico: todo lo hecho hasta el final de esa temporada
  const hasta=D.filter(r=>valid?r.t===T:r.t<=T);
  opciones("ca","Todas las categorías",ORD.filter(c=>D.some(r=>categoria(T-r.nac)===c)));
  const base=hasta.filter(r=>(!q||r.n.includes(q))&&(!v("sx")||r.sexo===v("sx"))
    &&(!v("ca")||categoria(T-r.nac)===v("ca"))&&(!v("pi")||r.pista===v("pi")));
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
  $("tb").innerHTML=L.slice(0,lim).map((r,i)=>`<tr><td>${rank?i+1+". ":""}${esc(r.atleta)}<div class="s">${r.nac} · ${categoria(+v("te")-r.nac)}</div></td>
<td>${esc(r.prueba)} <span class="t">${r.pista}</span></td>
<td class="m">${r.marca}${r.viento?`<div class="s">viento ${r.viento}</div>`:""}</td><td>${r.cm}</td>
<td>${r.fecha.split("-").reverse().join("/")}</td>
<td class="s">${esc(r.control)}<br><a href="${encodeURI(r.pdf)}#page=${r.pagina}" target="_blank">ver PDF</a></td></tr>`).join("")
    ||'<tr><td colspan="6">Sin resultados</td></tr>';
  $("st").textContent=`${L.length} marcas de ${new Set(L.map(r=>r.n)).size} atletas`;
  $("mo").hidden=L.length<=lim;
}
["q","sx","te","ca","di","pi","va"].forEach(i=>$(i).addEventListener("input",()=>{lim=150;pintar()}));
$("mo").onclick=()=>{lim+=300;pintar()};
pintar();
// ---------------- creador de equipos ----------------
const CLUBS=__CLUBS__;
const R=__RIVALES__.map(a=>({club:a[0],atleta:a[1],nac:a[2],sexo:a[3],prueba:a[4],pista:a[5],marca:a[6],fecha:a[7]}));
const TODOS=D.map(r=>({...r,club:"JASB"})).concat(R);
TODOS.forEach(r=>{r.n=norm(r.atleta);r.t=temporada(r.fecha);r.v=r.marca.split(":").reduce((a,b)=>a*60+parseFloat(b),0);r.mayor=MAYOR.test(r.prueba);r.ilegal=parseFloat(r.viento)>2});
const P={
 Sub12:{PC:"60,600,2000,60v,Altura,Pertiga,Longitud,Peso,4x200",AL:"60,600,2000,60v,2000m,Altura,Pertiga,Longitud,Peso,Pelota,4x60"},
 Sub14:{PC:"60,600,1000,2000,60v,2000m,Altura,Pertiga,Longitud,Triple,Peso,4x200",AL:"80,150,600,1000,3000,80v,220v,3000m,Altura,Pertiga,Longitud,Triple,Peso,Disco,Jabalina,4x80"},
 Sub16:{PC:"60,300,600,1000,3000,60v,3000m,Altura,Pertiga,Longitud,Triple,Peso,4x200",AL:"100,300,600,1000,3000,100v,300v,1500o,MARCHA,Altura,Pertiga,Longitud,Triple,Peso,Disco,Martillo,Jabalina,4x100,4x300"}};
const CONC={Altura:"Alçada",Pertiga:"Perxa",Longitud:"Llargada",Triple:"Triple",Peso:"Pes",Disco:"Disc",Jabalina:"Javelina",Martillo:"Martell",Pelota:"Pilota"};
function info(c,sexo){
  if(c==="MARCHA") c=sexo==="M"?"5000m":"3000m";
  let m;
  if(CONC[c]) return {nom:CONC[c],re:new RegExp("^"+CONC[c]+"( \\d|$)"),mayor:true,tec:/Pes|Disc|Javelina|Martell|Pilota/.test(CONC[c])};
  if(m=c.match(/^4x(\d+)$/)) return {nom:`Relevo 4×${m[1]} m`,rel:+m[1]};
  m=c.match(/^(\d+)(v|m|o)?$/);
  const s={v:" tanques",m:" marxa",o:" obstacles"}[m[2]]||"";
  return {nom:`${m[1]} m${s}`,re:new RegExp(`^${m[1]} m${s}${m[2]==="v"?"( \\(|$)":"$"}`),mayor:false,tec:m[2]==="v",
          carrera:true,larga:+m[1]>300||m[2]==="m"||m[2]==="o"};
}
let bajas=new Set(), fuera=null, ultimo="", alineados={}, clave="", actual=[], manual={};
try{manual=JSON.parse(localStorage.getItem("equipos"))||{}}catch(e){}
const guardar=()=>{try{localStorage.setItem("equipos",JSON.stringify(manual))}catch(e){}};
function equipo(){
  const v=i=>$(i).value, T=+v("et"), cat=v("ec"), sexo=v("es"), pista=v("ep");
  const hist=!!v("eh");
  const validas=TODOS.filter(r=>(hist?r.t<=T:r.t===T)&&r.sexo===sexo&&!r.ilegal&&(!v("em")||r.pista===pista));
  const eventos=P[cat][pista].split(",").map(c=>info(c,sexo));
  // mejor marca por club, atleta y prueba (solo hechas en su categoría)
  const mejores=ev=>{const m=new Map();
    for(const r of validas){ if(!ev.re.test(r.prueba)) continue;
      const c=categoria(T-r.nac); if(c!==cat) continue;
      // vallas y lanzamientos: solo marcas hechas en esta categoría (cambian altura y peso)
      if(ev.tec&&categoria(r.t-r.nac)!==cat) continue;
      const k=r.club+"|"+r.n+"|"+r.nac, x=m.get(k);
      if(!x||(ev.mayor?r.v>x.v:r.v<x.v)) m.set(k,{...r,k,c});
    } return [...m.values()].sort((a,b)=>ev.mayor?b.v-a.v:a.v-b.v);};
  // relevos: tiempo estimado por atleta a partir de su velocidad en distancias cercanas
  const relevo=d=>{const usa=d<=80?[60,80,100]:d<=100?[100,80,60,150]:d<=200?[200,150,300,100,60]:[300,200,600,150];
    const m=new Map();
    for(const x of [...usa].reverse()) for(const r of mejores({re:new RegExp(`^${x} m$`),mayor:false}))
      m.set(r.k,{...r,v:r.v*Math.pow(d/x,1.08),de:`${r.marca} en ${x} m`});
    return [...m.values()].sort((a,b)=>a.v-b.v);};
  eventos.forEach(e=>e.lista=e.rel?relevo(e.rel):mejores(e));
  // rivales: por defecto los 8 clubes que más puntos sumarían compitiendo todos contra todos
  const porEvento=eventos.map(e=>{const m=new Map();
    for(const r of e.lista){ if(r.c!==cat) continue; if(!m.has(r.club)) m.set(r.club,[]); m.get(r.club).push(r.v); }
    return [...m].filter(([,l])=>!e.rel||l.length>=4)
      .map(([c,l])=>[c,e.rel?l.slice(0,4).reduce((x,y)=>x+y,0):l[0]])
      .sort((x,y)=>e.mayor?y[1]-x[1]:x[1]-y[1]);});
  const todos=new Set(porEvento.flat().map(x=>x[0])), clubs={};
  porEvento.forEach(l=>l.forEach(([c,v])=>clubs[c]=(clubs[c]||0)+todos.size-l.findIndex(x=>x[1]===v)));
  const huecos=eventos.flatMap((e,i)=>Array(e.rel?4:1).fill(i));
  // mejor alineación de un club respetando los límites de pruebas por atleta
  function alinear(cands,pts,ms,maxIt){
  function valido(sol){
    const uso={}, enRel=new Set();
    for(let h=0;h<sol.length;h++){const a=sol[h]; if(!a) continue; const e=eventos[huecos[h]];
      const u=uso[a.k]||(uso[a.k]={ind:0,rel:0,largas:0,carr:0,c:a.c});
      if(e.rel){const id=huecos[h]+a.k;if(enRel.has(id))return false;enRel.add(id);u.rel++}
      else{u.ind++;if(e.carrera){u.carr++;if(e.larga)u.largas++}}
      const n=u.ind+u.rel;
      if(["Sub8","Sub10","Sub12"].includes(u.c)){ if(n>2||u.ind>1) return false }
      else if(n>2||(pista==="PC"&&u.ind>1)||(u.carr===2&&u.largas>1)) return false;
    } return true;
  }
  function nota(sol){
    let s=0;
    eventos.forEach((e,i)=>{const m=sol.filter((a,h)=>a&&huecos[h]===i);
      if(e.rel){ if(m.length===4){const t=m.reduce((x,a)=>x+a.v,0);s+=pts(e,t)-t/1e6} else s+=m.length/1e4 }
      else if(m.length){const j=cands[i].indexOf(m[0]);s+=pts(e,m[0].v)-j/1000} });
    return s;
  }
  let mejor=huecos.map(()=>null), top=0;
  let semilla=7; const azar=n=>(semilla=(semilla*16807)%2147483647)%n;
  const fin=Date.now()+ms;
  for(let it=0;it<maxIt&&Date.now()<fin;it++){
    let sol=mejor.slice(), val;
    if(it%3===0) sol=huecos.map(()=>null); else for(let q=0;q<4;q++) sol[azar(sol.length)]=null;
    val=nota(sol);
    for(let mejora=true;mejora;){mejora=false;
      const hs=huecos.map((_,h)=>h); for(let i=hs.length-1;i>0;i--){const j=azar(i+1);[hs[i],hs[j]]=[hs[j],hs[i]]}
      for(const h of hs) for(const a of cands[huecos[h]]){
        if(sol[h]===a) continue;
        // poner a este atleta aquí; si no cabe, quitándolo de otra prueba
        const prueba=sol.slice(); prueba[h]=a;
        const opciones=valido(prueba)?[prueba]:prueba.map((b,j)=>j!==h&&b&&b.k===a.k?prueba.map((x,y)=>y===j?null:x):null).filter(x=>x&&valido(x));
        for(const o of opciones){const n=nota(o); if(n>val+1e-9){sol=o;val=n;mejora=true;break}}
      }
    }
    if(val>top){top=val;mejor=sol}
  }
    return mejor;
  }
  const previo=Object.keys(clubs).filter(c=>c!=="JASB").sort((a,b)=>clubs[b]-clubs[a]);
  clave=[T,cat,sexo,pista].join();
  const filtro=clave+v("eh")+v("em"), nuevo=filtro!==ultimo;
  if(nuevo){if(!ultimo.startsWith(clave))bajas=new Set(); ultimo=filtro; alineados={};}
  // puntos de referencia: puesto frente a la mejor marca de todos los clubes
  const ref=(e,x)=>{const l=porEvento[eventos.indexOf(e)];return todos.size-l.filter(y=>e.mayor?y[1]>x:y[1]<x).length};
  // marca (o suma del relevo) de cada prueba en la alineación de un club
  const alineacion=club=>alineados[club]||(alineados[club]=(()=>{
    const sol=alinear(eventos.map(e=>e.lista.filter(r=>r.club===club&&r.c===cat).slice(0,e.rel?12:15)),ref,60,6);
    return eventos.map((e,i)=>{const m=sol.filter((a,h)=>a&&huecos[h]===i);
      return m.length<(e.rel?4:1)?null:e.rel?m.reduce((s,a)=>s+a.v,0):m[0].v});})());
  // se alinean los 20 clubes con más potencial y se ordenan por los puntos que suman entre sí
  const cand=previo.slice(0,20), suma={};
  eventos.forEach((e,i)=>{const l=cand.map(c=>alineacion(c)[i]).filter(x=>x!==null);
    cand.forEach(c=>{const x=alineacion(c)[i];
      suma[c]=(suma[c]||0)+(x===null?0:cand.length-l.filter(y=>e.mayor?y>x:y<x).length)});});
  const orden=cand.sort((a,b)=>suma[b]-suma[a]).concat(previo.slice(20));
  if(nuevo) fuera=new Set(orden.slice(8));
  const rivales=orden.filter(c=>!fuera.has(c)), N=rivales.length+1;
  eventos.forEach((e,i)=>{
    e.riv=rivales.map(c=>alineacion(c)[i]).filter(x=>x!==null);
    let c=e.lista.filter(r=>r.club==="JASB");
    e.todos=c; e.c=c.filter(r=>!bajas.has(r.k)).slice(0,e.rel?12:15);
  });
  const puesto=(e,x)=>1+e.riv.filter(y=>e.mayor?y>x:y<x).length;
  const pts=(e,x)=>N-puesto(e,x)+1;
  const mejor=alinear(eventos.map(e=>e.c),pts,900,300);
  // equipo a mano (si lo hay) o propuesta automática
  const todosCat=new Map();
  D.filter(r=>r.sexo===sexo&&categoria(T-r.nac)===cat).forEach(r=>todosCat.set("JASB|"+r.n+"|"+r.nac,{k:"JASB|"+r.n+"|"+r.nac,n:r.n,atleta:r.atleta,nac:r.nac,c:cat}));
  const lista=[...todosCat.values()].sort((a,b)=>a.n.localeCompare(b.n));
  const elegido=(e,k)=>k?e.todos.find(a=>a.k===k)||(todosCat.has(k)?{...todosCat.get(k),sinMarca:true}:null):null;
  const propio=manual[clave];
  const sol=huecos.map((i,h)=>propio?elegido(eventos[i],propio[h]):mejor[h]);
  actual=sol.map(a=>a?a.k:"");
  const opcion=(a,sel,extra)=>`<option value="${esc(a.k)}" ${a.k===sel?"selected":""}>${esc(a.atleta)}${extra}</option>`;
  const selector=(e,h)=>{const sel=actual[h], con=new Set(e.todos.map(a=>a.k));
    return `<select data-h="${h}" aria-label="${e.nom}"><option value="">— vacío —</option>
<optgroup label="Con marca">${e.todos.map(a=>opcion(a,sel," · "+(e.rel?a.de:a.marca))).join("")}</optgroup>
<optgroup label="Sin marca válida">${lista.filter(a=>!con.has(a.k)).map(a=>opcion(a,sel,"")).join("")}</optgroup></select>`};
  let total=0;
  $("eq").innerHTML=eventos.map((e,i)=>{
    const hs=huecos.map((x,h)=>x===i?h:-1).filter(h=>h>=0), m=hs.map(h=>sol[h]).filter(Boolean);
    let marca="", pos="", p=0;
    if(e.rel){
      if(m.length===4){
        if(m.some(a=>a.sinMarca)){p=1;marca="sin estimación"}
        else{const x=m.reduce((s,a)=>s+a.v,0);p=pts(e,x);marca="≈ "+x.toFixed(2);pos=`${puesto(e,x)}º de ${N}`}
      } else if(m.length) marca="incompleto";
    } else if(m.length){
      if(m[0].sinMarca){p=1;marca="sin marca"}
      else{p=pts(e,m[0].v);marca=`${m[0].marca} <span class="t">${m[0].pista}</span>`;pos=`${puesto(e,m[0].v)}º de ${N}`}
    }
    total+=p;
    return `<tr><td>${e.nom}</td><td>${hs.map(h=>selector(e,h)).join("")}</td><td class="m">${marca}</td><td>${pos}</td><td>${p}</td></tr>`}).join("");
  // avisos de reglamento
  const uso=new Map();
  sol.forEach((a,h)=>{if(!a)return; const e=eventos[huecos[h]];
    const u=uso.get(a.k)||{a,ind:0,rel:[],carr:0,largas:0}; uso.set(a.k,u);
    if(e.rel)u.rel.push(e.nom); else{u.ind++; if(e.carrera){u.carr++; if(e.larga)u.largas++}}});
  const avisos=[];
  for(const u of uso.values()){const n=u.ind+u.rel.length, q=u.a.atleta;
    if(n>2) avisos.push(`${q}: ${n} pruebas (máximo 2)`);
    if(u.ind>1&&(pista==="PC"||["Sub10","Sub12"].includes(cat))) avisos.push(`${q}: solo puede hacer 1 prueba individual`);
    if(u.carr>1&&u.largas>1) avisos.push(`${q}: dos carreras de más de 300 m`);
    if(new Set(u.rel).size<u.rel.length) avisos.push(`${q}: está repetido en el mismo relevo`);
    if(bajas.has(u.a.k)) avisos.push(`${q}: está marcado como baja`);
  }
  $("av").innerHTML=avisos.map(t=>"⚠️ "+esc(t)).join("<br>");
  $("auto").hidden=!propio;
  $("res").textContent=`${propio?"Tu equipo":"Propuesta automática"}: ${total} puntos estimados de ${eventos.length*N} posibles (${N} clubes)`;
  $("nr").textContent=rivales.length;
  const caja=(id,items)=>$(id).innerHTML=items.map(([k,t,on])=>`<label><input type="checkbox" data-k="${esc(k)}" ${on?"checked":""}> ${esc(t)}</label>`).join("");
  caja("riv",orden.map(c=>[c,CLUBS[c]?`${CLUBS[c]} (${c})`:c,!fuera.has(c)]));
  const at=new Map(); eventos.forEach(e=>e.todos.forEach(a=>at.set(a.k,a)));
  caja("atl",[...at.values()].sort((a,b)=>a.n.localeCompare(b.n)).map(a=>[a.k,`${a.atleta} (${a.nac})`,!bajas.has(a.k)]));
}
$("et").replaceChildren(...TEMPS.map(t=>new Option("Temporada "+nombreT(t),t))); $("et").value=AHORA;
["et","ec","es","ep","eh","em"].forEach(i=>$(i).addEventListener("input",equipo));
$("eq").onchange=e=>{const h=e.target.dataset.h; if(h===undefined)return; const x=actual.slice(); x[+h]=e.target.value; manual[clave]=x; guardar(); equipo()};
$("auto").onclick=()=>{delete manual[clave]; guardar(); equipo()};
$("riv").onchange=e=>{const k=e.target.dataset.k; e.target.checked?fuera.delete(k):fuera.add(k); equipo()};
$("atl").onchange=e=>{const k=e.target.dataset.k; e.target.checked?bajas.delete(k):bajas.add(k); equipo()};
function ruta(){const eq=location.hash==="#equipos"; $("equipos").hidden=!eq; $("marcas").hidden=eq;
  document.querySelectorAll("nav a").forEach(a=>a.classList.toggle("on",a.hash===(eq?"#equipos":"#marcas")));
  if(eq) equipo();}
addEventListener("hashchange",ruta); ruta();

</script></body></html>"""

if __name__ == "__main__":
    # al subir un cambio del script solo se regenera la página, sin descargar nada
    solo_pagina = "--pagina" in sys.argv or os.environ.get("GITHUB_EVENT_NAME") == "push"
    datos = json.loads(DATOS.read_text(encoding="utf-8")) if DATOS.exists() else {}
    if not (solo_pagina and datos and all(d.get("v") == VERSION for d in datos.values())):
        datos = actualizar("--todo" in sys.argv)
    completar_clubs(datos)
    exportar(datos)

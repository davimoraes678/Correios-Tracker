"""Rastreio Correios no mapa — backend.

Fontes (variável de ambiente):
  PACOTEVICIO_KEY -> API PacoteVício (pacotevicio.dev), qualquer código
  CORREIOS_TOKEN  -> API oficial dos Correios (só objetos do seu contrato)
  (nenhuma)       -> modo DEMO com dados fictícios
"""
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta

import requests
from flask import Flask, jsonify, request, send_from_directory

BASE = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__, static_folder=os.path.join(BASE, "static"))

CODE_RE = re.compile(r"^[A-Z]{2}\d{9}[A-Z]{2}$")
UA = {"User-Agent": "rastreio-mapa/1.1 (projeto pessoal)"}
GEO_FILE = os.path.join(BASE, "geocache.json")
TRACK_TTL = 30

UF_COORDS = {
    "AC": (-9.97, -67.81), "AL": (-9.67, -35.74), "AP": (0.03, -51.07), "AM": (-3.12, -60.02),
    "BA": (-12.97, -38.50), "CE": (-3.73, -38.52), "DF": (-15.79, -47.88), "ES": (-20.32, -40.34),
    "GO": (-16.68, -49.25), "MA": (-2.53, -44.30), "MT": (-15.60, -56.10), "MS": (-20.44, -54.65),
    "MG": (-19.92, -43.94), "PA": (-1.46, -48.50), "PB": (-7.12, -34.86), "PR": (-25.43, -49.27),
    "PE": (-8.05, -34.88), "PI": (-5.09, -42.80), "RJ": (-22.91, -43.17), "RN": (-5.79, -35.21),
    "RS": (-30.03, -51.23), "RO": (-8.76, -63.90), "RR": (2.82, -60.67), "SC": (-27.59, -48.55),
    "SP": (-23.55, -46.63), "SE": (-10.91, -37.07), "TO": (-10.18, -48.33),
}

_lock = threading.Lock()
_last_geo = 0.0
_track_cache: dict = {}


# ---------- geocodificação (Nominatim + cache em disco) ----------
def _load_geo():
    try:
        with open(GEO_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


_geo = _load_geo()


def _nominatim(q):
    """Devolve [lat, lon, nome] ou None. Resultado (inclusive 'não achou') fica em cache."""
    global _last_geo
    key = q.lower()
    with _lock:
        if key in _geo:
            return _geo[key]
        wait = 1.1 - (time.time() - _last_geo)  # política do Nominatim: 1 req/s
        if wait > 0:
            time.sleep(wait)
        _last_geo = time.time()
    res, ok = None, False
    try:
        r = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": q, "format": "json", "limit": 1, "countrycodes": "br"},
            headers=UA, timeout=8,
        )
        data = r.json()
        ok = r.status_code == 200
        if data:
            res = [float(data[0]["lat"]), float(data[0]["lon"]), data[0].get("display_name", "")]
    except (requests.RequestException, ValueError, KeyError):
        pass
    if ok:  # só guarda se a consulta funcionou (falha de rede não vira "não achou")
        with _lock:
            _geo[key] = res
            try:
                with open(GEO_FILE, "w", encoding="utf-8") as f:
                    json.dump(_geo, f, ensure_ascii=False)
            except OSError:
                pass
    return res


def _norm(t):
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFKD", t or "") if not unicodedata.combining(c)).lower().strip()


def _kind(un):
    u = _norm(un)
    if "tratamento" in u or "ctce" in u or re.search(r"\bcte\b", u):
        return "tratamento"
    if "distribui" in u or "cdd" in u:
        return "cdd"
    if "agencia" in u or "agf" in u:
        return "agencia"
    return ""


def _load_unidades():
    try:
        with open(os.path.join(BASE, "unidades.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


UNIDADES = _load_unidades()


def _tabela(cidade, uf, kind):
    """Tabela própria (unidades.json): a fonte mais confiável, com pontos conferidos."""
    for u in UNIDADES:
        if _norm(u["cidade"]) == _norm(cidade) and u["uf"].upper() == uf and (not kind or u["tipo"] == kind):
            return [u["lat"], u["lon"]]
    return None


def _overpass(cidade, uf, kind):
    """Procura a unidade dos Correios no OpenStreetMap (Overpass) num raio de 20 km da cidade."""
    if not kind:
        return None
    c = _nominatim(f"{cidade}, {uf}, Brasil")
    if not c:
        return None
    key = f"overpass|{_norm(cidade)}|{uf}"
    with _lock:
        els = _geo.get(key)
    if els is None:
        q = ('[out:json][timeout:25];('
             f'nwr["amenity"~"^(post_office|post_depot)$"](around:20000,{c[0]},{c[1]});'
             f'nwr["operator"~"Correios|EBCT",i](around:20000,{c[0]},{c[1]}););out center tags;')
        try:
            r = requests.post("https://overpass-api.de/api/interpreter", data={"data": q}, headers=UA, timeout=30)
            if r.status_code != 200:
                return None
            els = []
            for e in r.json().get("elements", []):
                t = e.get("tags", {})
                pt = (e.get("lat"), e.get("lon")) if "lat" in e else ((e.get("center") or {}).get("lat"), (e.get("center") or {}).get("lon"))
                blob = _norm(" ".join([t.get("name", ""), t.get("operator", ""), t.get("brand", "")]))
                if pt[0] is not None and ("correio" in blob or "ebct" in blob or "ctce" in blob):
                    els.append({"n": _norm(t.get("name", "")), "a": t.get("amenity", ""), "p": [pt[0], pt[1]]})
        except (requests.RequestException, ValueError):
            return None
        with _lock:
            _geo[key] = els
            try:
                with open(GEO_FILE, "w", encoding="utf-8") as f:
                    json.dump(_geo, f, ensure_ascii=False)
            except OSError:
                pass
    pick = {
        "tratamento": lambda e: re.search(r"ctce|\bcte\b|tratamento|triagem", e["n"]),
        "cdd": lambda e: e["a"] == "post_depot" or re.search(r"\bcdd\b|distribui|domicili", e["n"]),
        "agencia": lambda e: e["a"] == "post_office" and not re.search(r"ctce|\bcte\b|\bcdd\b", e["n"]),
    }[kind]
    for e in els:
        if pick(e):
            return e["p"]
    return None


def locate(p):
    """(coord, preciso). Ordem: tabela própria -> OpenStreetMap (Overpass) -> busca por nome -> cidade."""
    if not p:
        return None, False
    cidade, uf, un = p.get("cidade", ""), p.get("uf", ""), (p.get("unidade") or "").lower()
    if cidade:
        kind = _kind(un)
        hit = _tabela(cidade, uf, kind) or _overpass(cidade, uf, kind)
        if hit:
            return hit, True
        if "tratamento" in un:
            qs = [f"Centro de Tratamento de Cartas e Encomendas, {cidade}, {uf}, Brasil",
                  f"Correios Unidade de Tratamento, {cidade}, {uf}, Brasil"]
        else:
            qs = [f"Correios, {cidade}, {uf}, Brasil"]
        for q in qs:
            r = _nominatim(q)
            if r and "correio" in r[2].lower():   # só aceita se for mesmo um lugar dos Correios
                return r[:2], True
        r = _nominatim(f"{cidade}, {uf}, Brasil")
        if r:
            return r[:2], False
    if uf in UF_COORDS:
        return list(UF_COORDS[uf]), False
    return None, False


def _km(a, b):
    from math import asin, cos, radians, sin, sqrt
    la1, lo1, la2, lo2 = map(radians, (a[0], a[1], b[0], b[1]))
    h = sin((la2 - la1) / 2) ** 2 + cos(la1) * cos(la2) * sin((lo2 - lo1) / 2) ** 2
    return 12742 * asin(sqrt(h))


def final_dest(cep):
    """Destino final a partir do CEP (BrasilAPI). As coordenadas da BrasilAPI às vezes caem no
    bairro errado, então todo ponto é conferido contra o bairro/cidade antes de ser aceito."""
    cep = re.sub(r"\D", "", cep or "")
    if len(cep) != 8:
        return None
    try:
        r = requests.get(f"https://brasilapi.com.br/api/cep/v2/{cep}", headers=UA, timeout=8)
        if r.status_code != 200:
            return None
        d = r.json()
    except (requests.RequestException, ValueError):
        return None
    rua, bairro = d.get("street") or "", d.get("neighborhood") or ""
    cidade, uf = d.get("city") or "", d.get("state") or ""
    label = ", ".join(x for x in [rua, bairro, cidade, uf] if x)

    city_pt, _ = locate({"cidade": cidade, "uf": uf})
    bairro_r = _nominatim(f"{bairro}, {cidade}, {uf}, Brasil") if bairro else None
    bairro_pt = bairro_r[:2] if bairro_r and (not city_pt or _km(bairro_r[:2], city_pt) < 30) else None
    ref, raio = (bairro_pt, 5) if bairro_pt else (city_pt, 30)   # ponto aceito só se cair perto disso

    def ok(p):
        return p and (not ref or _km(p, ref) <= raio)

    cands = []
    if rua:
        for q in (f"{rua}, {bairro}, {cidade}, {uf}, Brasil", f"{rua}, {cidade}, {uf}, Brasil"):
            r2 = _nominatim(q)
            if r2:
                cands.append(r2[:2])
    c = (d.get("location") or {}).get("coordinates") or {}
    if c.get("latitude") and c.get("longitude"):
        cands.append([float(c["latitude"]), float(c["longitude"])])
    for p in cands:
        if ok(p):
            return {"label": label, "coord": p, "preciso": True}
    fallback = bairro_pt or city_pt
    return {"label": label, "coord": fallback, "preciso": False} if fallback else None


# ---------- fontes de rastreio ----------
def _place(cidade, uf, unidade=""):
    return {"cidade": (cidade or "").strip(), "uf": (uf or "").strip().upper(),
            "unidade": (unidade or "").strip()}


_CIDADE_UF = re.compile(r"([^/\-]+?)\s*[/\-]\s*([A-Z]{2})\s*$")


def _to_place(v):
    """Aceita dict {city, state, facility} ou texto 'Unidade, Cidade - UF'."""
    if isinstance(v, dict):
        if v.get("city") or v.get("state"):
            return _place(v.get("city"), v.get("state"), v.get("facility"))
        return None
    if isinstance(v, str):
        unidade, _, resto = v.partition(",")
        if not resto:
            unidade, resto = "", v
        m = _CIDADE_UF.search(resto.strip())
        return _place(m.group(1), m.group(2), unidade) if m else None
    return None


def fetch_pacotevicio(code, key):
    r = requests.get(f"https://api.pacotevicio.dev/v1/track/{code}",
                     headers={**UA, "X-API-Key": key}, timeout=15)
    if r.status_code == 404:
        return []
    r.raise_for_status()
    out = []
    for e in reversed(r.json().get("events", [])):   # mais novo primeiro
        out.append({
            "data": e.get("timestamp"),
            "status": e.get("description") or e.get("courier_status_label") or "",
            "local": _to_place(e.get("location")) or _place("", ""),
            "destino": _to_place(e.get("destination")),
        })
    return out


def fetch_correios(code, token):
    r = requests.get(f"https://api.correios.com.br/srorastro/v1/objetos/{code}",
                     params={"resultado": "T"},
                     headers={**UA, "Authorization": f"Bearer {token}"}, timeout=15)
    r.raise_for_status()
    obj = (r.json().get("objetos") or [{}])[0]
    out = []
    for e in obj.get("eventos", []):
        u, ud = e.get("unidade") or {}, e.get("unidadeDestino") or {}
        end, dst = u.get("endereco") or {}, ud.get("endereco") or {}
        out.append({
            "data": e.get("dtHrCriado"), "status": e.get("descricao", ""),
            "local": _place(end.get("cidade"), end.get("uf"), u.get("tipo")),
            "destino": _place(dst.get("cidade"), dst.get("uf"), ud.get("tipo")) if dst.get("cidade") else None,
        })
    return out


def fetch_demo(code):
    now = datetime.now()
    iso = lambda h: (now - timedelta(hours=h)).isoformat(timespec="seconds")
    sjc = _place("São José dos Campos", "SP", "Unidade de Tratamento")
    bh = _place("Belo Horizonte", "MG", "Unidade de Tratamento")
    bp = _place("Bragança Paulista", "SP", "Agência dos Correios")
    return [
        {"data": iso(3), "status": "Objeto em transferência", "local": sjc, "destino": bh},
        {"data": iso(12), "status": "Objeto em transferência", "local": bp, "destino": sjc},
        {"data": iso(30), "status": "Objeto postado", "local": bp, "destino": None},
    ]


def get_events(code):
    pv, token = os.getenv("PACOTEVICIO_KEY"), os.getenv("CORREIOS_TOKEN")
    if pv:
        return "pacotevicio", fetch_pacotevicio(code, pv)
    if token:
        return "correios", fetch_correios(code, token)
    return "demo", fetch_demo(code)


# ---------- rotas ----------
@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/track/<code>")
def track(code):
    code = code.strip().upper()
    if not CODE_RE.match(code):
        return jsonify(erro="Código inválido. Formato esperado: AA123456789BR"), 400
    cep = re.sub(r"\D", "", request.args.get("cep", ""))[:8]

    hit = _track_cache.get((code, cep))
    if hit and time.time() - hit[0] < TRACK_TTL:
        return jsonify(hit[1])

    try:
        fonte, eventos = get_events(code)
    except requests.RequestException as exc:
        return jsonify(erro=f"Falha ao consultar a fonte de rastreio: {exc}"), 502

    for ev in eventos:
        ev["coord"], ev["preciso"] = locate(ev["local"]) if ev["local"]["cidade"] or ev["local"]["uf"] else (None, False)
        if ev.get("destino"):
            ev["destino"]["coord"], ev["destino"]["preciso"] = locate(ev["destino"])

    payload = {
        "codigo": code, "fonte": fonte, "eventos": eventos, "final": final_dest(cep),
        "entregue": any("entregue" in e["status"].lower() for e in eventos),
    }
    _track_cache[(code, cep)] = (time.time(), payload)
    return jsonify(payload)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.getenv("PORT", 5000)), debug=False)

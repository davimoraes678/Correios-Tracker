"""Rastreio Correios no mapa — backend.

Provedores (escolhidos por variável de ambiente):
  PACOTEVICIO_KEY -> API PacoteVício (pacotevicio.dev), funciona para qualquer código
  CORREIOS_TOKEN  -> API oficial dos Correios (só objetos do seu contrato)
  (nenhum)        -> modo DEMO com dados fictícios
"""
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta

import requests
from flask import Flask, jsonify, send_from_directory

BASE = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__, static_folder=os.path.join(BASE, "static"))

CODE_RE = re.compile(r"^[A-Z]{2}\d{9}[A-Z]{2}$")
UA = {"User-Agent": "rastreio-mapa/1.0 (projeto pessoal)"}
GEO_FILE = os.path.join(BASE, "geocache.json")
TRACK_TTL = 30  # segundos de cache por código, para não sobrecarregar a fonte

# Fallback: capital de cada UF, usada se a geocodificação falhar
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


def geocode(cidade, uf):
    global _last_geo
    cidade, uf = (cidade or "").strip().title(), (uf or "").strip().upper()
    if not cidade and uf not in UF_COORDS:
        return None
    key = f"{cidade}|{uf}"
    with _lock:
        if key in _geo:
            return _geo[key]
        wait = 1.1 - (time.time() - _last_geo)  # política do Nominatim: 1 req/s
        if wait > 0:
            time.sleep(wait)
        _last_geo = time.time()
    result = None
    try:
        r = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": f"{cidade}, {uf}, Brasil", "format": "json", "limit": 1, "countrycodes": "br"},
            headers=UA, timeout=8,
        )
        data = r.json()
        if data:
            result = [float(data[0]["lat"]), float(data[0]["lon"])]
    except (requests.RequestException, ValueError, KeyError):
        pass
    if result is None and uf in UF_COORDS:
        result = list(UF_COORDS[uf])  # aproximado; não grava no cache
        return result
    if result:
        with _lock:
            _geo[key] = result
            try:
                with open(GEO_FILE, "w", encoding="utf-8") as f:
                    json.dump(_geo, f, ensure_ascii=False)
            except OSError:
                pass
    return result


# ---------- provedores ----------
def _place(cidade, uf):
    return {"cidade": (cidade or "").strip(), "uf": (uf or "").strip().upper()}


def fetch_correios(code, token):
    r = requests.get(
        f"https://api.correios.com.br/srorastro/v1/objetos/{code}",
        params={"resultado": "T"},
        headers={**UA, "Authorization": f"Bearer {token}"}, timeout=15,
    )
    r.raise_for_status()
    obj = (r.json().get("objetos") or [{}])[0]
    if "eventos" not in obj:
        return []
    out = []
    for e in obj["eventos"]:
        end = (e.get("unidade") or {}).get("endereco") or {}
        dst = (e.get("unidadeDestino") or {}).get("endereco") or {}
        out.append({
            "data": e.get("dtHrCriado"),
            "status": e.get("descricao", ""),
            "local": _place(end.get("cidade"), end.get("uf")),
            "destino": _place(dst.get("cidade"), dst.get("uf")) if dst.get("cidade") else None,
        })
    return out


_CIDADE_UF = re.compile(r"([^/\-]+?)\s*[/\-]\s*([A-Z]{2})\s*$")


def _to_place(v):
    """Aceita dict {city, state} ou texto 'Cidade/UF'; devolve None se vazio."""
    if isinstance(v, dict):
        return _place(v.get("city"), v.get("state")) if v.get("city") or v.get("state") else None
    if isinstance(v, str):
        m = _CIDADE_UF.search(v.strip())
        return _place(m.group(1), m.group(2)) if m else None
    return None


def fetch_pacotevicio(code, key):
    """PacoteVício: GET /v1/track/{codigo}, header X-API-Key. Eventos vêm do mais antigo ao mais novo."""
    r = requests.get(
        f"https://api.pacotevicio.dev/v1/track/{code}",
        headers={**UA, "X-API-Key": key}, timeout=15,
    )
    if r.status_code == 404:
        return []
    r.raise_for_status()
    out = []
    for e in reversed(r.json().get("events", [])):   # devolvemos do mais novo ao mais antigo
        out.append({
            "data": e.get("timestamp"),
            "status": e.get("description") or e.get("courier_status_label") or "",
            "local": _to_place(e.get("location")) or _place("", ""),
            "destino": _to_place(e.get("destination")),
        })
    return out


def fetch_demo(code):
    """Pacote fictício: SP -> Campinas -> em trânsito para Belo Horizonte."""
    now = datetime.now()
    iso = lambda h: (now - timedelta(hours=h)).isoformat(timespec="seconds")
    sp, cp, bh = _place("São Paulo", "SP"), _place("Campinas", "SP"), _place("Belo Horizonte", "MG")
    return [
        {"data": iso(3), "status": "Objeto encaminhado", "local": cp, "destino": bh},
        {"data": iso(12), "status": "Objeto em transferência", "local": sp, "destino": cp},
        {"data": iso(30), "status": "Objeto postado", "local": sp, "destino": None},
    ]


def get_events(code):
    pv = os.getenv("PACOTEVICIO_KEY")
    token = os.getenv("CORREIOS_TOKEN")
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

    hit = _track_cache.get(code)
    if hit and time.time() - hit[0] < TRACK_TTL:
        return jsonify(hit[1])

    try:
        fonte, eventos = get_events(code)
    except requests.RequestException as exc:
        return jsonify(erro=f"Falha ao consultar a fonte de rastreio: {exc}"), 502

    for ev in eventos:
        loc = ev["local"]
        ev["coord"] = geocode(loc["cidade"], loc["uf"]) if loc["cidade"] or loc["uf"] else None
        if ev.get("destino"):
            ev["destino"]["coord"] = geocode(ev["destino"]["cidade"], ev["destino"]["uf"])

    payload = {
        "codigo": code, "fonte": fonte, "eventos": eventos,
        "entregue": any("entregue" in e["status"].lower() for e in eventos),
    }
    _track_cache[code] = (time.time(), payload)
    return jsonify(payload)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.getenv("PORT", 5000)), debug=False)

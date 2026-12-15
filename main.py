import base64
import json
import os
import re
import time
import requests
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from google import genai
from google.genai import types

app = FastAPI(title="Repo2APK Studio")

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
GITHUB_USER = os.environ.get("GITHUB_USER", "")

ai = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None


class BuildRequest(BaseModel):
    repo_url: str
    app_name: str = ""


def gh_headers():
    headers = {"Accept": "application/vnd.github+json"}
    if GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    return headers


@app.get("/", response_class=HTMLResponse)
def serve_ui():
    with open("index.html", "r", encoding="utf-8") as f:
        return f.read()


@app.post("/api/build")
def start_build(req: BuildRequest):
    match = re.search(r"github\.com/([^/]+)/([^/#?]+)", req.repo_url.strip())
    if not match:
        raise HTTPException(status_code=400, detail="URL de GitHub no válida")

    owner, repo = match.group(1), match.group(2).replace(".git", "")
    clean_repo_url = f"https://github.com/{owner}/{repo}.git"
    app_name = req.app_name.strip() or repo.replace("-", " ").replace("_", " ").title()

    # 1. Inspeccionar repositorio en GitHub
    contents_resp = requests.get(
        f"https://api.github.com/repos/{owner}/{repo}/contents", headers=gh_headers()
    )
    if contents_resp.status_code != 200:
        raise HTTPException(status_code=404, detail="No se pudo leer el repositorio (verifica que sea público)")

    files = [item["name"] for item in contents_resp.json() if isinstance(item, dict)]

    readme_resp = requests.get(
        f"https://api.github.com/repos/{owner}/{repo}/readme",
        headers={**gh_headers(), "Accept": "application/vnd.github.raw"},
    )
    readme_text = readme_resp.text[:3500] if readme_resp.status_code == 200 else "Sin README"

    pkg_text = ""
    if "package.json" in files:
        pkg_resp = requests.get(
            f"https://api.github.com/repos/{owner}/{repo}/contents/package.json",
            headers={**gh_headers(), "Accept": "application/vnd.github.raw"},
        )
        if pkg_resp.status_code == 200:
            pkg_text = pkg_resp.text[:2000]

    # 2. Gemini decide si ya es web o fabrica una UI móvil táctil
    prompt = f"""
    Analiza este repositorio de GitHub:
    Nombre: {repo}
    Archivos raíz: {files}
    package.json: {pkg_text}
    README: {readme_text}

    Responde estrictamente en JSON con estas 3 claves:
    - "mode": usa "web" SOLO si el proyecto ya es una aplicación web frontend (React, Vue, Vite, HTML/CSS/JS directo). Usa "ai_ui" si es un script de consola, Python, CLI, bot, API o librería sin interfaz web.
    - "summary": resumen de 1 oración en español sobre qué hace el proyecto.
    - "html": si mode es "web", deja "". Si mode es "ai_ui", genera un archivo index.html completo, moderno, oscuro (#1A1C23) con acentos cyan (#00B4CC) usando <script src="https://cdn.tailwindcss.com"></script>. Debe ser una app móvil interactiva y funcional en JavaScript que simule o ejecute la lógica principal de '{repo}' con botones táctiles, campos de entrada claros y resultados visuales atractivos (máximo 11000 caracteres).
    """

    ai_resp = ai.models.generate_content(
        model="gemini-2.5-flash",
        contents=prompt,
        config=types.GenerateContentConfig(response_mime_type="application/json"),
    )

    try:
        plan = json.loads(ai_resp.text)
    except Exception:
        clean_json = re.sub(r"^```json|```$", "", ai_resp.text.strip(), flags=re.MULTILINE)
        plan = json.loads(clean_json)

    mode = plan.get("mode", "ai_ui")
    html_code = plan.get("html", "")
    html_b64 = base64.b64encode(html_code.encode("utf-8")).decode("utf-8") if html_code else ""

    # 3. Disparar compilación en GitHub Actions (apk-factory)
    build_tag = f"v{int(time.time())}"
    slug = re.sub(r"[^a-z0-9]", "", repo.lower()) or "app"
    package_id = f"com.repo2apk.{slug[:15]}"

    dispatch_resp = requests.post(
        f"https://api.github.com/repos/{GITHUB_USER}/apk-factory/actions/workflows/build-apk.yml/dispatches",
        headers=gh_headers(),
        json={
            "ref": "main",
            "inputs": {
                "build_tag": build_tag,
                "app_name": app_name[:30],
                "package_id": package_id,
                "mode": mode,
                "repo_url": clean_repo_url,
                "html_b64": html_b64[:60000],
            },
        },
    )

    if dispatch_resp.status_code not in (200, 204):
        raise HTTPException(
            status_code=500,
            detail=f"Error al iniciar GitHub Actions ({dispatch_resp.status_code}): {dispatch_resp.text}",
        )

    return {
        "build_tag": build_tag,
        "app_name": app_name,
        "mode": mode,
        "summary": plan.get("summary", "Proyecto analizado correctamente."),
    }


@app.get("/api/status/{build_tag}")
def check_status(build_tag: str):
    rel_resp = requests.get(
        f"https://api.github.com/repos/{GITHUB_USER}/apk-factory/releases/tags/{build_tag}",
        headers=gh_headers(),
    )
    if rel_resp.status_code == 200:
        data = rel_resp.json()
        assets = data.get("assets", [])
        if assets:
            apk = assets[0]
            return {
                "status": "ready",
                "download_url": apk["browser_download_url"],
                "size_mb": round(apk["size"] / (1024 * 1024), 2),
            }
    return {"status": "building"}

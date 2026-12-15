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


class BuildRequest(BaseModel):
    repo_url: str
    app_name: str = ""


def get_config():
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    gh_token = os.environ.get("GITHUB_TOKEN", "").strip()
    gh_user = os.environ.get("GITHUB_USER", "").strip()

    if not gemini_key:
        raise HTTPException(status_code=400, detail="Falta la variable GEMINI_API_KEY en Render.")
    if not gh_token:
        raise HTTPException(status_code=400, detail="Falta la variable GITHUB_TOKEN en Render.")
    if not gh_user:
        raise HTTPException(status_code=400, detail="Falta la variable GITHUB_USER en Render.")

    return gemini_key, gh_token, gh_user


@app.get("/", response_class=HTMLResponse)
def serve_ui():
    with open("index.html", "r", encoding="utf-8") as f:
        return f.read()


@app.post("/api/build")
def start_build(req: BuildRequest):
    gemini_key, gh_token, gh_user = get_config()
    gh_headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {gh_token}",
    }

    match = re.search(r"github\.com/([^/]+)/([^/#?]+)", req.repo_url.strip())
    if not match:
        raise HTTPException(status_code=400, detail="URL de GitHub no válida.")

    owner, repo = match.group(1), match.group(2).replace(".git", "")
    clean_repo_url = f"https://github.com/{owner}/{repo}.git"
    app_name = req.app_name.strip() or repo.replace("-", " ").replace("_", " ").title()

    try:
        # 1. Inspeccionar repositorio en GitHub
        contents_resp = requests.get(
            f"https://api.github.com/repos/{owner}/{repo}/contents",
            headers=gh_headers,
            timeout=15,
        )
        if contents_resp.status_code != 200:
            raise HTTPException(
                status_code=404,
                detail=f"GitHub devolvió {contents_resp.status_code} al leer el repo. Verifica que sea público y que tu GITHUB_TOKEN sea válido.",
            )

        files = [item["name"] for item in contents_resp.json() if isinstance(item, dict)]

        readme_resp = requests.get(
            f"https://api.github.com/repos/{owner}/{repo}/readme",
            headers={**gh_headers, "Accept": "application/vnd.github.raw"},
            timeout=15,
        )
        readme_text = readme_resp.text[:3500] if readme_resp.status_code == 200 else "Sin README"

        pkg_text = ""
        if "package.json" in files:
            pkg_resp = requests.get(
                f"https://api.github.com/repos/{owner}/{repo}/contents/package.json",
                headers={**gh_headers, "Accept": "application/vnd.github.raw"},
                timeout=15,
            )
            if pkg_resp.status_code == 200:
                pkg_text = pkg_resp.text[:2000]

        # 2. Clasificar proyecto con Gemini (JSON corto y seguro)
        ai = genai.Client(api_key=gemini_key)
        classify_prompt = f"""
        Analiza este repositorio de GitHub:
        Nombre: {repo}
        Archivos raíz: {files}
        package.json: {pkg_text}
        README: {readme_text}

        Responde estrictamente en JSON con 2 claves:
        - "mode": "web" SOLO si el proyecto ya tiene interfaz web frontend (HTML, React, Vue, Vite, Astro, Next). Usa "ai_ui" si es consola, Python, CLI, bot o librería sin interfaz web.
        - "summary": resumen de 1 oración en español sobre qué hace el proyecto.
        """

        classify_resp = ai.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=classify_prompt,
            config=types.GenerateContentConfig(response_mime_type="application/json"),
        )
        plan = json.loads(classify_resp.text)
        mode = plan.get("mode", "ai_ui")
        summary = plan.get("summary", "Proyecto analizado correctamente.")

        # 3. Si no es web, pedir HTML puro en una llamada separada
        html_b64 = ""
        if mode != "web":
            ui_prompt = f"""
            Crea un archivo index.html completo, moderno y oscuro (#1A1C23) con acentos cyan (#00B4CC) usando <script src="https://cdn.tailwindcss.com"></script>.
            Debe funcionar como una app móvil táctil interactiva en JavaScript para usar las funciones principales de '{repo}' ({summary}).
            Devuelve ÚNICAMENTE el código HTML puro, sin bloques markdown ni explicaciones.
            """
            ui_resp = ai.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=ui_prompt,
            )
            raw_html = re.sub(r"^```html\s*|```\s*$", "", ui_resp.text.strip(), flags=re.MULTILINE)
            html_b64 = base64.b64encode(raw_html.encode("utf-8")).decode("utf-8")

        # 4. Disparar compilación en GitHub Actions (apk-factory)
        build_tag = f"v{int(time.time())}"
        slug = re.sub(r"[^a-z0-9]", "", repo.lower()) or "app"
        package_id = f"com.repo2apk.{slug[:15]}"

        dispatch_resp = requests.post(
            f"https://api.github.com/repos/{gh_user}/apk-factory/actions/workflows/build-apk.yml/dispatches",
            headers=gh_headers,
            timeout=15,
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
                detail=f"GitHub Actions rechazó el inicio ({dispatch_resp.status_code}): {dispatch_resp.text}",
            )

        return {
            "build_tag": build_tag,
            "app_name": app_name,
            "mode": mode,
            "summary": summary,
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Fallo en el servidor: {str(e)}")


@app.get("/api/status/{build_tag}")
def check_status(build_tag: str):
    _, gh_token, gh_user = get_config()
    gh_headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {gh_token}",
    }
    rel_resp = requests.get(
        f"https://api.github.com/repos/{gh_user}/apk-factory/releases/tags/{build_tag}",
        headers=gh_headers,
        timeout=15,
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

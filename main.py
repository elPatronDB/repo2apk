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

CANDIDATE_MODELS = ["gemini-3.5-flash-lite", "gemini-3.5-flash"]


class PreviewRequest(BaseModel):
    repo_url: str
    app_name: str = ""
    accent_color: str = "#00B4CC"
    force_ai_ui: bool = False


class BuildRequest(BaseModel):
    repo_url: str
    app_name: str = ""
    accent_color: str = "#00B4CC"
    icon_b64: str = ""
    force_ai_ui: bool = False
    mode: str = ""
    web_subdir: str = "."
    summary: str = ""
    html_b64: str = ""


def get_config():
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    gh_token = os.environ.get("GITHUB_TOKEN", "").strip()
    gh_user = os.environ.get("GITHUB_USER", "").strip()

    if not gemini_key or not gh_token or not gh_user:
        raise HTTPException(
            status_code=400,
            detail="Faltan variables de entorno (GEMINI_API_KEY, GITHUB_TOKEN o GITHUB_USER) en Render.",
        )
    return gemini_key, gh_token, gh_user


def call_gemini_resilient(ai: genai.Client, contents: str, config=None) -> str:
    last_error = None
    for model_name in CANDIDATE_MODELS:
        for attempt in range(1, 4):
            try:
                kwargs = {"model": model_name, "contents": contents}
                if config is not None:
                    kwargs["config"] = config
                resp = ai.models.generate_content(**kwargs)
                return resp.text
            except Exception as e:
                last_error = e
                err_msg = str(e)
                # Si el modelo no existe para esta cuenta, pasar al siguiente inmediatamente
                if "404" in err_msg or "NOT_FOUND" in err_msg:
                    break
                # Si hay saturación (503) o límite temporal (429), esperar y reintentar
                if any(code in err_msg for code in ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED")):
                    time.sleep(2 * attempt)
                    continue
                raise
    raise RuntimeError(f"Los modelos de Gemini están saturados en este momento. Detalle: {last_error}")


def fetch_raw_file(owner: str, repo: str, path: str, gh_headers: dict, limit: int = 2500) -> str:
    resp = requests.get(
        f"https://api.github.com/repos/{owner}/{repo}/contents/{path}",
        headers={**gh_headers, "Accept": "application/vnd.github.raw"},
        timeout=12,
    )
    return resp.text[:limit] if resp.status_code == 200 else ""


def generate_repo_ui(
    repo_url: str,
    app_name_input: str,
    accent_color: str,
    force_ai_ui: bool,
    gemini_key: str,
    gh_headers: dict,
):
    match = re.search(r"github\.com/([^/]+)/([^/#?]+)", repo_url.strip())
    if not match:
        raise HTTPException(status_code=400, detail="URL de GitHub no válida.")

    owner, repo = match.group(1), match.group(2).replace(".git", "")
    clean_repo_url = f"https://github.com/{owner}/{repo}.git"
    app_name = app_name_input.strip() or repo.replace("-", " ").replace("_", " ").title()

    tree_resp = requests.get(
        f"https://api.github.com/repos/{owner}/{repo}/git/trees/HEAD?recursive=1",
        headers=gh_headers,
        timeout=15,
    )
    if tree_resp.status_code != 200:
        raise HTTPException(
            status_code=404,
            detail=f"GitHub devolvió {tree_resp.status_code}. Verifica que el repo sea público.",
        )

    tree_paths = [
        item["path"]
        for item in tree_resp.json().get("tree", [])
        if item.get("type") == "blob"
    ][:140]

    readme_text = fetch_raw_file(owner, repo, "README.md", gh_headers, 5500)
    if not readme_text:
        readme_resp = requests.get(
            f"https://api.github.com/repos/{owner}/{repo}/readme",
            headers={**gh_headers, "Accept": "application/vnd.github.raw"},
            timeout=12,
        )
        readme_text = readme_resp.text[:5500] if readme_resp.status_code == 200 else "Sin README"

    tech_specs = []
    for candidate in ["package.json", "Cargo.toml", "pyproject.toml", "requirements.txt"]:
        if candidate in tree_paths:
            content = fetch_raw_file(owner, repo, candidate, gh_headers, 1800)
            if content:
                tech_specs.append(f"--- {candidate} ---\n{content}")

    ai = genai.Client(api_key=gemini_key)
    classify_prompt = f"""
    Eres un arquitecto de software móvil. Analiza este repositorio de GitHub:
    Repositorio: {owner}/{repo}
    Árbol de archivos (muestra): {tree_paths}
    Especificaciones técnicas:
    {chr(10).join(tech_specs)}
    README:
    {readme_text}

    Responde estrictamente en JSON con estas 4 claves:
    - "mode": usa "web" SOLO si existe una aplicación web frontend autocontenida (con index.html o package.json de React/Vue/Vite/Astro/Svelte) que funcione sin compilar binarios pesados en Rust/C++/Python. Si es un motor en Rust, Python, C++, CLI, IoT, IA o monorepo complejo, usa "ai_ui".
    - "web_subdir": ruta de la carpeta donde está ese frontend (ejemplo "." o "ui" o "frontend"). Usa "." si mode es "ai_ui".
    - "summary": resumen técnico de 1 oración en español explicando qué hace realmente el proyecto.
    - "modules": lista de 4 módulos, métricas, algoritmos o comandos reales extraídos de este repositorio específico.
    """

    classify_raw = call_gemini_resilient(
        ai,
        classify_prompt,
        config=types.GenerateContentConfig(response_mime_type="application/json"),
    )
    plan = json.loads(classify_raw)
    mode = "ai_ui" if force_ai_ui else plan.get("mode", "ai_ui")
    web_subdir = "." if mode == "ai_ui" else (plan.get("web_subdir", ".") or ".")
    summary = plan.get("summary", "Proyecto analizado correctamente.")
    modules = plan.get("modules", [])

    ui_prompt = f"""
    Construye un archivo index.html único, completo y autocontenido para una aplicación móvil Android llamada '{app_name}', inspirada en el repositorio '{owner}/{repo}'.
    Descripción técnica: {summary}
    Módulos y capacidades reales del proyecto: {modules}
    Contexto del README: {readme_text[:2500]}

    Requisitos obligatorios de diseño e ingeniería:
    1. Usa <script src="https://cdn.tailwindcss.com"></script> con tema oscuro mate (#1A1C23), tarjetas con borde sutil (border-white/10) y color de acento {accent_color}.
    2. Implementa navegación inferior fija tipo app móvil con 3 pestañas funcionales:
       - Pestaña 1 ("Panel / Monitor"): Visualización interactiva en tiempo real usando HTML5 <canvas> (ej. ondas de señal, mapa de calor, radar, nodos o métricas en vivo) acorde a la naturaleza de '{repo}', con botones de Iniciar/Pausar y controles táctiles reales.
       - Pestaña 2 ("Herramientas"): Controles interactivos, sliders y selectores basados en los parámetros y módulos reales de '{repo}' ({modules}) que calculen, procesen o generen resultados útiles al instante con persistencia en localStorage.
       - Pestaña 3 ("Conexión / Logs"): Un campo para configurar la URL de un servidor real (http:// o ws://) con botón de prueba de conexión fetch/WebSocket para enlazar la app móvil a una instancia real del repo en PC/nube, más una consola de registros en vivo.
    3. Todo el JavaScript debe estar dentro de <script> sin errores de sintaxis ni librerías externas rotas.
    4. Devuelve ÚNICAMENTE el código HTML puro, sin bloques ```html ni texto adicional.
    """

    ui_raw = call_gemini_resilient(ai, ui_prompt)
    raw_html = re.sub(r"^```html\s*|```\s*$", "", ui_raw.strip(), flags=re.MULTILINE)
    html_b64 = base64.b64encode(raw_html.encode("utf-8")).decode("utf-8")

    return {
        "app_name": app_name,
        "clean_repo_url": clean_repo_url,
        "mode": mode,
        "web_subdir": web_subdir,
        "summary": summary,
        "html": raw_html,
        "html_b64": html_b64,
    }


@app.get("/", response_class=HTMLResponse)
def serve_ui():
    with open("index.html", "r", encoding="utf-8") as f:
        return f.read()


@app.post("/api/preview")
def preview_ui(req: PreviewRequest):
    gemini_key, gh_token, _ = get_config()
    gh_headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {gh_token}",
    }
    accent_color = req.accent_color if re.match(r"^#[0-9A-Fa-f]{6}$", req.accent_color) else "#00B4CC"

    try:
        return generate_repo_ui(
            repo_url=req.repo_url,
            app_name_input=req.app_name,
            accent_color=accent_color,
            force_ai_ui=req.force_ai_ui,
            gemini_key=gemini_key,
            gh_headers=gh_headers,
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error al generar vista previa: {str(e)}")


@app.post("/api/build")
def start_build(req: BuildRequest):
    gemini_key, gh_token, gh_user = get_config()
    gh_headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {gh_token}",
    }
    accent_color = req.accent_color if re.match(r"^#[0-9A-Fa-f]{6}$", req.accent_color) else "#00B4CC"

    try:
        if req.html_b64 and req.mode:
            match = re.search(r"github\.com/([^/]+)/([^/#?]+)", req.repo_url.strip())
            if not match:
                raise HTTPException(status_code=400, detail="URL de GitHub no válida.")
            owner, repo = match.group(1), match.group(2).replace(".git", "")
            clean_repo_url = f"[https://github.com/](https://github.com/){owner}/{repo}.git"
            app_name = req.app_name.strip() or repo.replace("-", " ").replace("_", " ").title()
            mode = "ai_ui" if req.force_ai_ui else req.mode
            web_subdir = "." if mode == "ai_ui" else (req.web_subdir or ".")
            summary = req.summary or "Interfaz aprobada desde vista previa."
            html_b64 = req.html_b64
        else:
            generated = generate_repo_ui(
                repo_url=req.repo_url,
                app_name_input=req.app_name,
                accent_color=accent_color,
                force_ai_ui=req.force_ai_ui,
                gemini_key=gemini_key,
                gh_headers=gh_headers,
            )
            app_name = generated["app_name"]
            clean_repo_url = generated["clean_repo_url"]
            mode = generated["mode"]
            web_subdir = generated["web_subdir"]
            summary = generated["summary"]
            html_b64 = generated["html_b64"]

        build_tag = f"v{int(time.time())}"
        pkg_slug = re.sub(r"[^a-z0-9]", "", app_name.lower()) or "app"
        file_slug = re.sub(r"[^a-z0-9]+", "-", app_name.lower()).strip("-") or "app"
        package_id = f"com.repo2apk.{pkg_slug[:15]}"

        manifest_data = {
            "app_name": app_name[:30],
            "package_id": package_id,
            "app_slug": file_slug[:25],
            "mode": mode,
            "web_subdir": web_subdir,
            "repo_url": clean_repo_url,
            "accent_color": accent_color,
            "html_b64": html_b64,
            "icon_b64": req.icon_b64,
        }
        manifest_b64 = base64.b64encode(json.dumps(manifest_data).encode("utf-8")).decode("utf-8")

        put_resp = requests.put(
            f"[https://api.github.com/repos/](https://api.github.com/repos/){gh_user}/apk-factory/contents/builds/{build_tag}.json",
            headers=gh_headers,
            timeout=20,
            json={
                "message": f"Build config {build_tag}",
                "content": manifest_b64,
            },
        )
        if put_resp.status_code not in (200, 201):
            raise HTTPException(
                status_code=500,
                detail=f"No se pudo guardar el manifiesto en GitHub ({put_resp.status_code}): {put_resp.text}",
            )

        dispatch_resp = requests.post(
            f"[https://api.github.com/repos/](https://api.github.com/repos/){gh_user}/apk-factory/actions/workflows/build-apk.yml/dispatches",
            headers=gh_headers,
            timeout=15,
            json={
                "ref": "main",
                "inputs": {"build_tag": build_tag},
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
        f"[https://api.github.com/repos/](https://api.github.com/repos/){gh_user}/apk-factory/releases/tags/{build_tag}",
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
                "file_name": apk["name"],
                "size_mb": round(apk["size"] / (1024 * 1024), 2),
            }
    return {"status": "building"}


@app.get("/api/history")
def get_history():
    try:
        _, gh_token, gh_user = get_config()
        gh_headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {gh_token}",
        }
        rel_resp = requests.get(
            f"[https://api.github.com/repos/](https://api.github.com/repos/){gh_user}/apk-factory/releases?per_page=6",
            headers=gh_headers,
            timeout=15,
        )
        items = []
        if rel_resp.status_code == 200:
            for rel in rel_resp.json():
                assets = rel.get("assets", [])
                if assets:
                    apk = assets[0]
                    items.append({
                        "app_name": rel.get("name") or rel.get("tag_name"),
                        "file_name": apk["name"],
                        "size_mb": round(apk["size"] / (1024 * 1024), 2),
                        "download_url": apk["browser_download_url"],
                        "created_at": rel.get("created_at", "")[:10],
                    })
        return {"builds": items}
    except Exception:
        return {"builds": []}

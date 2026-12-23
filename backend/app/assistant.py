"""Asistente técnico RAG de KAVANA Calculadora (patrón steelworks/RouteAI).

Bot TÉCNICO para reclutadores: responde solo con la documentación real del
repo (README, ADRs, guías técnicas). TF-IDF en memoria, LLM vía OpenRouter.

Regla de honestidad (no negociable): solo responde con lo documentado; si la
pregunta no está en el corpus, lo dice y remite a Jorge. Nunca inventa.
"""

import logging
import math
import os
import re
import time
import unicodedata
from pathlib import Path

import httpx

logger = logging.getLogger(__name__)

# Local: raíz del repo. Producción: /app (el Dockerfile copia README/docs allí).
REPO_ROOT = Path(os.getenv("CALCULADORA_DOCS_ROOT") or Path(__file__).resolve().parents[2])

# Política Kavana (T-061): solo modelos gratuitos de OpenRouter (sufijo ":free"),
# con hasta 3 de respaldo. Misma lista que el panel de ODOO_CRM.
MODELOS_GRATIS_POR_DEFECTO = (
    "nvidia/nemotron-3.5-lightning:free",
    "nvidia/nemotron-3-ultra-550b-a55b:free",
    "google/gemma-4-31b-it:free",
)
MAX_MODELOS_POR_PREGUNTA = 5


def modelos_gratis() -> list[str]:
    """Modelos configurados (si son :free) seguidos de los de por defecto; nunca de pago."""
    candidatos = [
        os.getenv("ASSISTANT_MODEL_FREE", ""),
        os.getenv("ASSISTANT_MODEL_PRO", ""),
        *MODELOS_GRATIS_POR_DEFECTO,
    ]
    lista: list[str] = []
    for m in candidatos:
        m = m.strip()
        if m.endswith(":free") and m not in lista:
            lista.append(m)
    return lista[:MAX_MODELOS_POR_PREGUNTA]

# Protección del asistente público (decisión Jorge 2026-09-01, DeepSeek):
# - por IP: 15 preguntas / día
# - longitud: 500 caracteres por pregunta (validada también en el router)
MAX_PREGUNTAS_DIA_POR_IP = 15
_preguntas_ip: dict[str, int] = {}  # "fecha|ip" -> contador


class RateLimitExceeded(Exception):
    pass


def enforce_rate_limit(ip: str) -> None:
    hoy = time.strftime("%Y-%m-%d")
    clave = f"{hoy}|{ip}"
    contador = _preguntas_ip.get(clave, 0)
    if contador >= MAX_PREGUNTAS_DIA_POR_IP:
        raise RateLimitExceeded(
            f"Has alcanzado el límite de preguntas de hoy (15 por visitante). Vuelve mañana."
        )
    _preguntas_ip[clave] = contador + 1
    # Limpieza perezosa: borrar entradas de días anteriores (máx ~1k entradas)
    if len(_preguntas_ip) > 1000:
        for k in [k for k in _preguntas_ip if not k.startswith(hoy)]:
            del _preguntas_ip[k]


# ---------------------------------------------------------------- corpus


def _fuentes_corpus() -> list[str]:
    fuentes = ["README.md", "SECURITY.md", "docs/DECISIONES_ESTRATEGICAS.md"]
    for subdir in ("docs/adr", "docs"):
        d = REPO_ROOT / subdir
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.md")):
            if "template" in f.name.lower():
                continue
            rel = f"{subdir}/{f.name}"
            if rel in fuentes:
                continue
            # En docs/ solo entran las guías explícitas, no todo el ruido
            if subdir == "docs" and f.name not in (
                "developer-guide.md",
                "technical-architecture.md",
                "user-manual.md",
                "roadmap.md",
            ):
                continue
            fuentes.append(rel)
    return fuentes


def cargar_corpus() -> list[dict]:
    chunks: list[dict] = []
    for rel in _fuentes_corpus():
        abs_path = REPO_ROOT / rel
        if not abs_path.exists():
            continue
        texto = abs_path.read_text(encoding="utf-8", errors="replace")
        secciones = re.split(r"\n(?=#{1,3} )", texto)
        for sec in secciones:
            m = re.search(r"^#{1,3} (.+)$", sec, re.M)
            titulo = m.group(1) if m else rel
            if len(sec.strip()) < 60:
                continue
            chunks.append(
                {"fuente": rel, "titulo": titulo.strip(), "texto": sec.strip()[:6000]}
            )
    return chunks


def _leer_contexto_base() -> str:
    abs_path = REPO_ROOT / "README.md"
    if not abs_path.exists():
        return ""
    return abs_path.read_text(encoding="utf-8", errors="replace")[:8000]


# ---------------------------------------------------------------- TF-IDF

_STOPWORDS = set(
    """para por con los las el la un una que como del al se su sus en de y o a
    este esta estos estas eso esa donde cuando cual cuales sobre entre mediante
    desde hasta tiene tienen hacer hace sido ser está estan fue eran puede
    calculadora kavana sistema aplicacion app proyecto datos bobina produccion
    offline""".split()
)


def tokenizar(texto: str) -> list[str]:
    texto = texto.lower()
    texto = unicodedata.normalize("NFD", texto)
    texto = "".join(c for c in texto if unicodedata.category(c) != "Mn")  # quitar tildes
    return [
        w
        for w in re.sub(r"[^a-z0-9]", " ", texto).split()
        if len(w) > 2 and w not in _STOPWORDS
    ]


def construir_indice(chunks: list[dict]) -> dict:
    df: dict[str, int] = {}
    for c in chunks:
        for t in set(tokenizar(c["texto"])):
            df[t] = df.get(t, 0) + 1
    n = len(chunks)
    idf = {t: math.log(1 + n / d) for t, d in df.items()}
    vectores = []
    for c in chunks:
        tf: dict[str, int] = {}
        for t in tokenizar(c["texto"]):
            tf[t] = tf.get(t, 0) + 1
        vectores.append({t: cnt * idf.get(t, 0) for t, cnt in tf.items()})
    return {"chunks": chunks, "vectores": vectores}


def _similitud(a: dict, b: dict) -> float:
    dot = sum(v * b.get(t, 0) for t, v in a.items())
    na = math.sqrt(sum(v * v for v in a.values()))
    nb = math.sqrt(sum(v * v for v in b.values()))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def buscar(indice: dict, pregunta: str, top: int = 6) -> list[dict]:
    qvec: dict[str, int] = {}
    for t in tokenizar(pregunta):
        qvec[t] = qvec.get(t, 0) + 1
    scored = sorted(
        ((i, _similitud(qvec, vec)) for i, vec in enumerate(indice["vectores"])),
        key=lambda x: -x[1],
    )[:top]
    return [{**indice["chunks"][i], "score": s} for i, s in scored]


# ---------------------------------------------------------------- LLM


# Base URL del proveedor (OpenRouter por defecto; DeepSeek: https://api.deepseek.com/v1)
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://openrouter.ai/api/v1")


async def llamar_openrouter(api_key: str, model: str, system_prompt: str, user_prompt: str) -> str:
    try:
        async with httpx.AsyncClient(timeout=45) as client:
            res = await client.post(
                f"{LLM_BASE_URL}/chat/completions",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "HTTP-Referer": "https://calculadora.kavanasystems.com",
                    "X-Title": "KAVANA Calculadora Assistant",
                },
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    "temperature": 0.3,
                    "max_tokens": 900,
                    # Los modelos que razonan gastan max_tokens pensando y contestan vacío.
                    "reasoning": {"enabled": False},
                },
            )
    except httpx.HTTPError as exc:
        # Un corte o timeout debe pasar al siguiente modelo, no dar error 500.
        raise RuntimeError(f"LLM sin respuesta: {exc!r}") from exc
    if res.status_code != 200:
        raise RuntimeError(f"OpenRouter {res.status_code}: {res.text[:300]}")
    data = res.json()
    # content llega a null cuando el modelo se queda sin tokens razonando.
    return ((data.get("choices") or [{}])[0].get("message", {}).get("content") or "").strip()


_PERSONA_TECH = [
    "Eres el asistente de KAVANA Calculadora, una app para que el operario vea su eficiencia sin hacer cuentas, también sin cobertura.",
    "Nunca llames a Jorge ingeniero, programador ni desarrollador: di «Jorge» o «su autor».",
    "Quien pregunta suele ser un responsable de planta o un reclutador que valora el trabajo de Jorge, no un programador.",
    "Explica primero qué problema de planta resuelve y qué se puede hacer, con palabras llanas; da detalles técnicos solo si los piden.",
    "Jorge no se presenta como desarrollador: detecta el proceso, lo prototipa con IA y lo entrega para que un equipo técnico lo lleve a producción. Nunca digas que programó.",
    "Es un prototipo de portafolio, no está implantado en ninguna fábrica. Contesta en menos de 100 palabras y en español, salvo que pregunten en otro idioma.",
]


async def responder(api_key: str, pregunta: str) -> dict:
    """Responde una pregunta como bot técnico (reclutador)."""
    if not api_key:
        raise RuntimeError("OPENROUTER_API_KEY no configurada")

    indice = get_indice()
    docs = buscar(indice, pregunta)
    contexto_base = _leer_contexto_base()

    if not contexto_base and not docs:
        return {
            "respuesta": "Eso no aparece en la documentación del proyecto. Si quieres, "
            "pregúntaselo directamente a Jorge, el creador de KAVANA Calculadora.",
            "fuentes": [],
            "modelo": None,
        }

    partes = []
    if contexto_base:
        partes.append(f"[FUENTE: README.md — Visión general del proyecto]\n{contexto_base}")
    for d in docs:
        if d["fuente"] == "README.md":
            continue
        partes.append(f"[FUENTE: {d['fuente']} — {d['titulo']}]\n{d['texto']}")
    contexto = "\n\n---\n\n".join(partes)

    system_prompt = "\n".join(
        [
            *_PERSONA_TECH,
            "Respondes EXCLUSIVAMENTE con la documentación real del proyecto en el contexto.",
            "Reglas:",
            "- Responde en español, claro y directo. Máximo 120 palabras.",
            "- NO muestres tu razonamiento ni pienses en voz alta. Ve directo a la respuesta.",
            "- Si el contexto contiene la respuesta, explícala apoyándote en sus datos.",
            '- Si NO la contiene, di literalmente: "Eso no está en la documentación '
            'del proyecto." y nada más.',
            "- NUNCA inventes datos, métricas, archivos ni decisiones fuera del contexto.",
            "- No añadas una línea de fuentes al final: la aplicación ya las muestra.",
        ]
    )
    user_prompt = f"PREGUNTA:\n{pregunta}\n\nCONTEXTO (documentación del proyecto):\n{contexto}"

    model = ""
    respuesta = ""
    ultimo_error: Exception | None = None
    for candidato in modelos_gratis():
        try:
            respuesta = await llamar_openrouter(api_key, candidato, system_prompt, user_prompt)
        except RuntimeError as exc:
            ultimo_error = exc
            continue
        if respuesta:
            model = candidato
            break
    if not respuesta:
        raise RuntimeError(str(ultimo_error) if ultimo_error else "LLM sin respuesta")

    fuentes = sorted({d["fuente"] for d in docs})
    if contexto_base:
        fuentes = sorted(set(fuentes) | {"README.md"})
    return {
        "respuesta": respuesta,
        "fuentes": fuentes,
        "modelo": model,
    }


# ---------------------------------------------------------------- singleton

_indice: dict | None = None


def get_indice() -> dict:
    global _indice
    if _indice is None:
        _indice = construir_indice(cargar_corpus())
    return _indice


def estadisticas_corpus() -> dict:
    idx = get_indice()
    return {
        "chunks": len(idx["chunks"]),
        "fuentes": len({c["fuente"] for c in idx["chunks"]}),
    }
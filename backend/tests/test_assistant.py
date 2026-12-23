"""Tests del asistente técnico RAG de Calculadora (kavana-chatbot-standard)."""

import importlib
import os
import time as _t
from pathlib import Path
from unittest.mock import patch

import pytest

from app import assistant


@pytest.fixture()
def corpus_tmp(monkeypatch):
    """Corpus controlado: README + ADR real + plantilla + guía técnica."""
    tmp = Path("/tmp/calculadora_corpus_test")
    adr = tmp / "docs" / "adr"
    adr.mkdir(parents=True, exist_ok=True)
    (tmp / "README.md").write_text(
        "# Kavana Calculadora\n\nPWA de cálculo de producción industrial offline-first.\n"
        "Vanilla JavaScript modular, sin frameworks ni bundlers.\n"
    )
    (tmp / "SECURITY.md").write_text("# Seguridad\n\nModelo de datos en localStorage por origen.\n")
    (tmp / "docs").mkdir(exist_ok=True)
    (adr / "adr-001-persistencia.md").write_text(
        "## Decisión\n\nSe eligió persistencia offline en localStorage para funcionar sin red.\n"
    )
    (adr / "adr-002-template.md").write_text("## Plantilla\n\nNo debe indexarse.\n")
    (tmp / "docs" / "developer-guide.md").write_text(
        "## Guía de desarrollo\n\nArquitectura modular por dominio: temas, medidas, cálculos.\n"
    )

    monkeypatch.setenv("CALCULADORA_DOCS_ROOT", str(tmp))
    importlib.reload(assistant)
    yield tmp
    monkeypatch.delenv("CALCULADORA_DOCS_ROOT", raising=False)
    importlib.reload(assistant)


def test_corpus_excluye_plantillas(corpus_tmp):
    idx = assistant.construir_indice(assistant.cargar_corpus())
    fuentes = {c["fuente"] for c in idx["chunks"]}
    assert "docs/adr/adr-002-template.md" not in fuentes


def test_corpus_incluye_real(corpus_tmp):
    idx = assistant.construir_indice(assistant.cargar_corpus())
    fuentes = {c["fuente"] for c in idx["chunks"]}
    assert "README.md" in fuentes
    assert "docs/adr/adr-001-persistencia.md" in fuentes
    assert "docs/developer-guide.md" in fuentes


def test_pregunta_fuera_de_corpus(corpus_tmp):
    idx = assistant.construir_indice(assistant.cargar_corpus())
    docs = assistant.buscar(idx, "cuál es el color favorito del fundador")
    assert not docs or docs[0]["score"] < 0.02


def test_rate_limit_ventana():
    assistant._preguntas_ip.clear()
    with pytest.raises(assistant.RateLimitExceeded):
        for _ in range(assistant.MAX_PREGUNTAS_VENTANA + 1):
            assistant.enforce_rate_limit("1.2.3.4")


def test_rate_limit_diario():
    assistant._preguntas_ip.clear()
    assistant._dia_actual = _t.strftime("%Y-%m-%d")
    assistant._preguntas_dia = assistant.MAX_PREGUNTAS_DIA
    with pytest.raises(assistant.RateLimitExceeded):
        assistant.enforce_rate_limit("5.6.7.8")
    assistant._preguntas_dia = 0


def test_modelos_gratis_descarta_los_de_pago(monkeypatch):
    monkeypatch.setenv("ASSISTANT_MODEL_FREE", "deepseek/deepseek-chat")
    monkeypatch.setenv("ASSISTANT_MODEL_PRO", "openai/gpt-4o-mini")
    modelos = assistant.modelos_gratis()
    assert modelos == list(assistant.MODELOS_GRATIS_POR_DEFECTO)
    assert all(m.endswith(":free") for m in modelos)


def test_responder_prueba_el_siguiente_modelo_gratis(monkeypatch):
    import asyncio

    usados = []

    async def _llm(api_key, model, system, user):
        usados.append(model)
        if len(usados) == 1:
            raise RuntimeError("LLM 429")
        return "respuesta"

    monkeypatch.setattr(assistant, "llamar_openrouter", _llm)
    monkeypatch.setattr(assistant, "_leer_contexto_base", lambda: "contexto")
    monkeypatch.setattr(assistant, "buscar", lambda *a, **k: [{"fuente": "README.md", "texto": "x" * 200, "score": 1}])
    r = asyncio.run(assistant.responder("k", "que es esto"))
    assert r["respuesta"] == "respuesta"
    assert len(usados) == 2 and all(m.endswith(":free") for m in usados)


def test_con_modelos_retirados_configurados_queda_un_respaldo_vivo(monkeypatch):
    """T-214: con la lista vieja en el entorno, el chat se quedaba sin respuesta."""
    monkeypatch.setenv("ASSISTANT_MODEL_FREE", "cohere/north-mini-code:free")
    monkeypatch.setenv("ASSISTANT_MODEL_PRO", "poolside/laguna-s-2.1:free")
    modelos = assistant.modelos_gratis()
    assert "nvidia/nemotron-3.5-lightning:free" in modelos
    assert "cohere/north-mini-code:free" not in assistant.MODELOS_GRATIS_POR_DEFECTO


def test_contenido_null_no_revienta(monkeypatch):
    """T-214: content=null daba AttributeError y error 500 sin probar otro modelo."""
    import asyncio

    import app.assistant as modulo

    class Respuesta:
        status_code = 200

        def json(self):
            return {"choices": [{"message": {"content": None}}]}

    async def post(self, *args, **kwargs):
        return Respuesta()

    monkeypatch.setattr(modulo.httpx.AsyncClient, "post", post)
    assert asyncio.run(modulo.llamar_openrouter("k", "m:free", "s", "u")) == ""

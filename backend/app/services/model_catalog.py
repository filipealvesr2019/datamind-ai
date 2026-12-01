"""Catálogo de modelos do Gemini — consulta a API oficial, informa disponibilidade
e gerencia qual modelo está selecionado para o Analista IA.
"""

import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from dotenv import load_dotenv

ENV_PATH = Path(__file__).resolve().parent.parent.parent / ".env"
load_dotenv(dotenv_path=ENV_PATH)

ESTADO_PATH = Path(__file__).resolve().parent.parent.parent / ".modelo_atual.json"
MODELO_PADRAO = (os.getenv("GEMINI_MODEL", "gemini-2.5-flash-lite") or "").strip() or "gemini-2.5-flash-lite"

CACHE_TTL_SEGUNDOS = 180

# Modelos que não atendem ao chat de BI (embeddings, mídia, áudio, etc.)
_PREFIXOS_IGNORADOS = (
    "embedding", "embed", "aqa", "imagen", "veo", "tts", "live",
    "native-audio", "robotics", "computer-use", "deep-research",
    "-image", "nano-banana",
)

_lock = threading.Lock()
_cache: Dict[str, Any] = {"timestamp": 0.0, "modelos": [], "fonte": "local", "aviso": None}


def _nome_curto(nome: str) -> str:
    """Remove o prefixo 'models/' retornado pela API do Gemini."""
    return (nome or "").split("/")[-1].strip()


def _cliente_gemini():
    """Cria o cliente do google-genai, ou None se a chave não estiver configurada."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None
    try:
        from google import genai
    except ImportError:
        return None
    return genai.Client(api_key=api_key)


def _acoes_suportadas(modelo: Any) -> List[str]:
    acoes = getattr(modelo, "supported_actions", None)
    if acoes is None:
        acoes = getattr(modelo, "supported_generation_methods", None)
    return [str(a) for a in (acoes or [])]


def _normalizar_modelo(modelo: Any) -> Optional[Dict[str, Any]]:
    nome = _nome_curto(getattr(modelo, "name", "") or "")
    if not nome or "gemini" not in nome.lower():
        return None
    if any(prefixo in nome.lower() for prefixo in _PREFIXOS_IGNORADOS):
        return None

    acoes = _acoes_suportadas(modelo)
    suporta_chat = "generateContent" in acoes
    return {
        "nome": nome,
        "nome_exibicao": (getattr(modelo, "display_name", "") or nome).strip(),
        "descricao": (getattr(modelo, "description", "") or "").strip(),
        "disponivel": suporta_chat,
        "motivo": None if suporta_chat else "O modelo não suporta geração de conteúdo (generateContent).",
        "limite_entrada": getattr(modelo, "input_token_limit", None),
        "limite_saida": getattr(modelo, "output_token_limit", None),
    }


def _consultar_api() -> Tuple[List[Dict[str, Any]], Optional[str], str]:
    """Retorna (modelos, aviso, fonte) consultando a API oficial do Gemini."""
    cliente = _cliente_gemini()
    if cliente is None:
        return [], "A GEMINI_API_KEY não está configurada; não foi possível consultar a lista de modelos.", "local"

    try:
        modelos: List[Dict[str, Any]] = []
        vistos = set()
        for item in cliente.models.list():
            normalizado = _normalizar_modelo(item)
            if normalizado and normalizado["nome"] not in vistos:
                vistos.add(normalizado["nome"])
                modelos.append(normalizado)
    except Exception as exc:
        return [], f"Não foi possível consultar a API do Gemini: {exc}", "local"

    if not modelos:
        return [], "A API do Gemini não retornou modelos compatíveis com chat.", "local"
    return modelos, None, "gemini"


def _ordenar(modelos: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted(modelos, key=lambda m: (m.get("disponivel") is False, m["nome"]))


def obter_modelo_atual() -> str:
    """Modelo escolhido pelo usuário (ou o padrão definido no .env)."""
    try:
        if ESTADO_PATH.exists():
            dados = json.loads(ESTADO_PATH.read_text(encoding="utf-8"))
            modelo = _nome_curto(str(dados.get("modelo", "")))
            if modelo:
                return modelo
    except Exception:
        pass
    return MODELO_PADRAO


def listar_modelos(forcar: bool = False) -> Dict[str, Any]:
    """Lista os modelos do Gemini com o status de disponibilidade de cada um."""
    global _cache

    with _lock:
        idade = time.time() - float(_cache.get("timestamp") or 0)
        if not forcar and _cache.get("fonte") == "gemini" and idade < CACHE_TTL_SEGUNDOS:
            modelos = list(_cache["modelos"])
            aviso = _cache.get("aviso")
            fonte = "gemini"
        else:
            modelos, aviso, fonte = _consultar_api()
            if fonte == "gemini":
                _cache = {"timestamp": time.time(), "modelos": modelos, "fonte": fonte, "aviso": aviso}
            else:
                _cache = {"timestamp": 0.0, "modelos": [], "fonte": "local", "aviso": aviso}

        atual = obter_modelo_atual()
        if atual not in {m["nome"] for m in modelos}:
            modelos.append({
                "nome": atual,
                "nome_exibicao": atual,
                "descricao": "",
                "disponivel": None if fonte != "gemini" else False,
                "motivo": None if fonte != "gemini" else (
                    "O modelo não foi retornado pela API do Gemini (pode ter sido descontinuado)."
                ),
                "limite_entrada": None,
                "limite_saida": None,
            })

        return {
            "modelo_atual": atual,
            "modelos": _ordenar(modelos),
            "fonte": fonte,
            "aviso": aviso,
            "consultado_em": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }


def obter_disponibilidade_em_cache(modelo: str) -> Tuple[Optional[bool], str]:
    """Consulta apenas o cache local: (True/False/None, motivo). None = não verificado."""
    nome = _nome_curto(modelo)
    with _lock:
        if _cache.get("fonte") != "gemini":
            return None, ""
        for item in _cache.get("modelos") or []:
            if item["nome"] == nome:
                return bool(item["disponivel"]), (item.get("motivo") or "")
    return False, "O modelo não foi retornado pela API do Gemini (pode ter sido descontinuado)."


def definir_modelo_atual(modelo: str) -> Dict[str, Any]:
    """Define o modelo ativo, recusando modelos marcados como indisponíveis pela API."""
    nome = _nome_curto((modelo or "").strip())
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", nome):
        raise ValueError("Nome de modelo inválido.")

    disponivel, motivo = obter_disponibilidade_em_cache(nome)
    if disponivel is None:
        # Catálogo ainda não consultado nesta sessão: confirma na API antes de aceitar.
        listar_modelos(forcar=True)
        disponivel, motivo = obter_disponibilidade_em_cache(nome)

    if disponivel is False:
        detalhe = f" {motivo.strip()}" if motivo and motivo.strip() else ""
        raise ValueError(f"O modelo '{nome}' está indisponível para uso.{detalhe}")

    ESTADO_PATH.parent.mkdir(parents=True, exist_ok=True)
    ESTADO_PATH.write_text(json.dumps({"modelo": nome}, ensure_ascii=False), encoding="utf-8")
    return {"sucesso": True, "modelo_atual": nome}


def mensagem_modelo_indisponivel(modelo: str, motivo: str = "") -> str:
    """Mensagem amigável exibida no chat quando o modelo escolhido não pode ser usado."""
    detalhe = f" {motivo.strip()}" if motivo and motivo.strip() else ""
    return (
        f"O modelo '{_nome_curto(modelo)}' não está disponível para uso na API do Gemini.{detalhe} "
        "Clique no nome do modelo no topo da tela e selecione um modelo marcado como disponível."
    )

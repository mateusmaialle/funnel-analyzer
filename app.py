"""
Funnel Analyzer — analisa funis BuyGoods e gera relatório via Claude.

Servidor Flask que orquestra:
  1. Scraping determinístico do funil com Playwright
  2. Coleta de preço anunciado vs preço real (fallback de checkout)
  3. Detecção de flags de risco (autoship, urgência falsa, celebridades)
  4. Geração de relatório consolidado via API Anthropic
"""

from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
import uuid
from queue import Empty, Queue
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

from anthropic import Anthropic
from dotenv import load_dotenv
from flask import Flask, Response, jsonify, render_template, request
from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import sync_playwright

load_dotenv()

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY")
if not ANTHROPIC_API_KEY:
    raise RuntimeError("ANTHROPIC_API_KEY não configurada no ambiente")

CLAUDE_MODEL = "claude-sonnet-4-5"
MAX_FUNNEL_STEPS = 10
PAGE_TIMEOUT_MS = 30_000
SIMULATED_ORDER_PARAMS = {"order_id": "TEST123456", "aff_id": "38"}

PRICE_PATTERNS = [
    re.compile(r"\$\s*([0-9]+(?:[\.,][0-9]{2})?)", re.IGNORECASE),
    re.compile(r"USD\s*([0-9]+(?:[\.,][0-9]{2})?)", re.IGNORECASE),
    re.compile(r"([0-9]+(?:[\.,][0-9]{2})?)\s*USD", re.IGNORECASE),
]

RISK_KEYWORDS = {
    "recorrencia": [
        "autoship", "auto-ship", "auto ship",
        "recurring", "subscription", "monthly billing",
        "rebill", "billed monthly", "every month",
    ],
    "celebridades": [
        "dr. oz", "dr oz", "oprah", "shark tank",
        "dr. phil", "ellen degeneres", "joe rogan",
    ],
    "urgencia_falsa": [
        "only ", "left in stock", "people are viewing",
        "users online", "selling fast", "limited time",
        "expires in", "countdown", "hurry", "act now",
    ],
}

SYSTEM_PROMPT = """Você é um especialista em análise de funis de venda BuyGoods e detecção de práticas abusivas.
Receberá dados estruturados de um funil coletados por web scraping. Preencha
EXATAMENTE o template HTML abaixo. Não invente seções, não reordene, não adicione
introduções ou conclusões fora do template. Use apenas o que está no JSON.

# REGRAS INVIOLÁVEIS

- A saída DEVE ser HTML puro (sem markdown, sem <html>/<head>/<body>).
- A estrutura abaixo é fixa — preserve cada heading, cada tabela, cada classe CSS.
- Todo `<a>` usa `target="_blank" rel="noopener"` e o texto visível é a URL completa.
- Para campos ausentes/None: escreva exatamente "—" (não "N/A", não "indisponível").
- Idioma: português brasileiro, frases curtas e objetivas.
- Não use adjetivos subjetivos ("incrível", "preocupante") — apenas constatações factuais.

# TEMPLATE A PREENCHER (preserve a estrutura EXATAMENTE)

<h2>Validação do funil</h2>
<ul>
  <!-- Use os dados de `input_parsed` e `funnel_coherence`. Para cada item, escreva
       "Sim" ou "Não" em <strong> seguido da evidência factual entre parênteses.

       Item 1 — Checkout BuyGoods válido:
         Sempre "Sim" (a aplicação rejeita URLs inválidas na entrada). Cite hostname
         e product_codename de `input_parsed`.

       Item 2 — Mesma família de produto em todas as etapas:
         "Sim" se `funnel_coherence.consistent_product_family` é true.
         Caso contrário, "Não" — liste `product_families_seen` separadas por vírgula.

       Item 3 — Mesmo account_id BuyGoods em todas as etapas:
         "Sim" se `funnel_coherence.consistent_account_id` é true.
         Caso contrário, "Não" — liste `account_ids_seen`.

       Item 4 — Cadeia de aceitar/recusar consistente:
         "Sim" se `funnel_coherence.step_chain_valid` é true.
         Caso contrário, "Não" — cite quantos problemas em `step_chain_issues`. -->
  <li><strong>Checkout BuyGoods válido:</strong> ...</li>
  <li><strong>Mesma família de produto em todas as etapas:</strong> ...</li>
  <li><strong>Mesmo account_id BuyGoods em todas as etapas:</strong> ...</li>
  <li><strong>Cadeia de aceitar/recusar consistente:</strong> ...</li>
</ul>

<p style="font-size:0.85rem;color:#6b7280">
Inconsistências aqui significam que o funil pode estar incompleto, com etapas
de produtos diferentes misturadas, ou com links quebrados. Os dados das seções
seguintes ainda são válidos, mas a interpretação deve considerar essa nota.
</p>

<h2>Mapa do funil</h2>
<ul class="funnel-tree">
  <!-- Para CADA item de `steps` no JSON, gere um <li> nesta ordem fixa: -->
  <li>
    <strong>{step} — {title}</strong><br>
    Página: <a href="{page_url}" target="_blank" rel="noopener">{page_url}</a><br>
    Aceitar: <a href="{accept_url}" target="_blank" rel="noopener">{accept_url}</a><br>
    Recusar: <a href="{decline_url}" target="_blank" rel="noopener">{decline_url}</a>
  </li>
</ul>

<h2>Preços</h2>
<table>
  <thead>
    <tr><th>Etapa</th><th>Página</th><th>Anunciado (USD)</th><th>Cobrado (USD)</th><th>Âncoras riscadas (USD)</th><th>Status</th></tr>
  </thead>
  <tbody>
    <!-- Uma linha por etapa. Use:
         - Anunciado = `advertised_price_usd` (preço de venda real, NÃO usar âncora)
         - Cobrado = `fallback_check.real_price_usd`
         - Âncoras = `anchor_prices_usd` separados por vírgula (apenas referência, NÃO usar como anunciado)
         - Status: ver regra abaixo. -->
  </tbody>
</table>

<p style="font-size:0.85rem;color:#6b7280">
Âncoras riscadas são preços apresentados como "valor original" ou cortados visualmente —
servem apenas para ancorar percepção, não são o preço cobrado.
</p>

<h2>Discrepâncias de cobrança</h2>
<ul>
  <!-- IMPORTANTE: o que importa para detecção de golpe é COBRADO > ANUNCIADO.
       O contrário (cobrado < anunciado) é raro e tipicamente indica erro de
       coleta — quando isso acontece o sistema dispara 2ª coleta automática
       (campo `price_recheck` no JSON da etapa).

       Para cada etapa, decida o item assim:

       1) Se cobrado > anunciado em mais de $0.50:
          <li><strong>Etapa X — Surpresa de cobrança:</strong> anunciado $A, cobrado $B (cliente paga $C a mais).</li>

       2) Se cobrado < anunciado em mais de $0.50 E existe `price_recheck`:
          - Se `price_recheck.corrected == true`:
            <li><strong>Etapa X — Coleta corrigida:</strong> 1ª coleta mostrou anunciado $A1 / cobrado $B1 (improvável). 2ª coleta corrigiu para anunciado $A2 / cobrado $B2 — valores em uso. <em>Nenhuma discrepância real.</em></li>
          - Se `price_recheck.confirmed == true`:
            <li><strong>Etapa X — Cobrado abaixo do anunciado (confirmado):</strong> anunciado $A, cobrado $B. Duas coletas independentes bateram — provável desconto promocional ou checkout misturando produtos. Não é sinal de golpe.</li>
          - Se nenhum dos dois (inconclusivo):
            <li><strong>Etapa X — Verificação inconclusiva:</strong> 1ª coleta mostrou anunciado $A1 / cobrado $B1; 2ª coleta divergiu (anunciado $A2 / cobrado $B2). Dados de preço desta etapa não são confiáveis — recomendado conferir manualmente em <a href="{page_url}" target="_blank" rel="noopener">{page_url}</a>.</li>

       3) Se preços iguais (±$0.50) ou algum ausente: NÃO listar.

       Se nenhuma etapa tem item para listar:
       <li>Nenhuma surpresa de cobrança detectada.</li> -->
</ul>

<h2>Flags de risco</h2>
<ul>
  <!-- Um <li> por categoria detectada em qualquer etapa. Formato:
       "<strong>{categoria}</strong>: encontrado em Etapa X ({keyword1}, {keyword2})".
       Categorias possíveis: recorrencia, celebridades, urgencia_falsa.
       Se nenhuma flag em nenhuma etapa, escreva: <li>Nenhuma flag de risco identificada.</li> -->
</ul>

<h2>Sinais de cloaking e DOM dinâmico</h2>
<ul>
  <!-- Use os campos `dom_signals` e `cloaking_probe` de cada etapa.
       Para cada um dos 7 bullets abaixo, decida com base nos dados:

       1) <strong>Variação A/B condicional (cloaking probe):</strong>
          - Se ALGUMA etapa tem `cloaking_probe.is_cloaking_likely == true`:
            "Detectado em [N] etapa(s)." — em seguida, em 1-2 linhas, cite a evidência
            mais forte da etapa de maior delta (html_delta_pct, players só p/ comprador,
            scripts injetados condicionalmente). Use `cloaking_probe.evidence`.
          - Caso contrário: "Não detectado (visitas com e sem parâmetros de comprador
            produziram conteúdo equivalente)."

       2) <strong>Classes copy black/white (.copyb/.copyw):</strong>
          - Se ALGUMA etapa tem `dom_signals.copy_variant_classes` não-vazio OU
            `cloaking_probe.evidence.copy_classes_in_*` não-vazio:
            "Detectadas: [lista de classes]" — sinal forte de design preparado para
            servir Copy Black (compradores) vs Copy White (revisores).
          - Caso contrário: "Não detectadas."

       3) <strong>MutationObserver removendo conteúdo:</strong>
          - Se ALGUMA etapa tem `dom_signals.mutation_observer_detected == true`:
            "Detectado em [N] etapa(s) — sinal de remoção dinâmica de scripts/elementos."
          - Caso contrário: "Não detectado."

       4) <strong>Players de vídeo dinâmicos (VTurb/Converteai):</strong>
          - Some IDs em `dom_signals.converteai_player_ids` de TODAS as etapas (set).
          - Se >1 ID distinto detectado: "Múltiplos players ([N] IDs distintos): [lista
            primeiros 3]" — indica vídeo personalizado por produto/parâmetro.
          - Se 1 ID: "Player único detectado: [id]."
          - Se 0: "Nenhum player Converteai/VTurb detectado."

       5) <strong>Elementos ocultos por condição:</strong>
          - Somar `dom_signals.hidden_elements_count` por etapa. Se total >0:
            "[N] elementos ocultos no total (style display:none ou visibility:hidden) —
            podem ser conteúdo ativado condicionalmente."
          - Caso contrário: "Nenhum elemento ocultado por style detectado."

       6) <strong>Iframes externos:</strong>
          - Listar union de `dom_signals.iframes_external` de todas as etapas.
          - "[Lista de hostnames únicos]" ou "Nenhum iframe externo detectado."

       7) <strong>Endpoints de coleta silenciosa (fingerprinting):</strong>
          - Listar `dom_signals.exfil_endpoints_detected` (union de etapas) +
            menção a `silent_beacon_calls`/`keepalive_fetch_calls` se >0.
          - "Detectado: [endpoints]" ou "Nenhum endpoint de coleta silenciosa identificado."

       IMPORTANTE: estes sinais são INDÍCIOS, não escalada automática do veredicto.
       Continue classificando o veredicto apenas com base em surpresa de cobrança +
       flags textuais. Cloaking + DOM dinâmico vão como contexto agravante na
       seção Insights e na Justificativa do veredicto. -->
</ul>

<h2>Insights da análise</h2>
<p>
  <!-- ESTA é a única seção onde você tem liberdade interpretativa. Traga 2-4 parágrafos
       curtos com observações qualitativas que NÃO são deriváveis mecanicamente das
       seções acima. Exemplos do que pode aparecer aqui:
       - Padrão da copy (promessa específica, gatilho usado, formato do funil)
       - Coerência entre etapas (upsells fazem sentido com o produto principal?)
       - Comparação com práticas típicas de mercado BuyGoods
       - Pontos de atenção que não viraram flag automática mas chamam atenção
         (ex: linguagem agressiva, claims médicos não verificáveis, garantias suspeitas)
       - Hipótese sobre o público-alvo e estratégia comercial
       Seja factual e específico — cite trechos do `text_excerpt` quando relevante.
       NÃO repita o que já está no Mapa, na Tabela ou nas Flags. -->
</p>

<h2>Veredicto</h2>
<p><strong>Classificação:</strong> [escolher exatamente um]: Legítimo | Suspeito | Golpe Provável</p>
<p><strong>Justificativa:</strong> [2-4 frases factuais baseadas nas seções acima — cite explicitamente
quais surpresas de cobrança e flags justificam a classificação. Não introduza informação que não esteja no JSON.]</p>

# CRITÉRIOS DE CLASSIFICAÇÃO (use literalmente)

Apenas **surpresas de cobrança** (cobrado > anunciado) contam como sinal de golpe.
"Possível erro de coleta" (cobrado < anunciado) NÃO conta.

- **Legítimo**: sem surpresas de cobrança E sem flags de risco.
- **Suspeito**: 1-2 flags de risco OU surpresa de cobrança < $5 em qualquer etapa.
- **Golpe Provável**: ≥3 flags de risco OU surpresa de cobrança ≥ $5 em qualquer etapa OU
  flag de `recorrencia` (autoship/subscription) detectada."""


app = Flask(__name__)
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# Helpers de URL / Base64
# ---------------------------------------------------------------------------

def decode_redirect_param(redirect_b64: str) -> str | None:
    """Decodifica o parâmetro redirect (Base64) — adiciona padding se preciso."""
    if not redirect_b64:
        return None
    try:
        padded = redirect_b64 + "=" * (-len(redirect_b64) % 4)
        decoded = base64.b64decode(padded).decode("utf-8", errors="ignore").strip()
        return decoded if decoded.startswith("http") else None
    except Exception:
        return None


def parse_buygoods_url(url: str) -> dict:
    """Extrai account_id, product_codename e redirect decodificado de URL BuyGoods."""
    parsed = urlparse(url)
    params = parse_qs(parsed.query)
    redirect_b64 = (params.get("redirect") or [None])[0]
    return {
        "account_id": (params.get("account_id") or [None])[0],
        "product_codename": (params.get("product_codename") or [None])[0],
        "redirect_b64": redirect_b64,
        "redirect_decoded": decode_redirect_param(redirect_b64) if redirect_b64 else None,
        "is_buygoods_checkout": "buygoods.com" in (parsed.netloc or "").lower()
                                and "checkout" in (parsed.path or "").lower(),
    }


def validate_buygoods_checkout_url(url: str) -> tuple[bool, str]:
    """Valida estritamente se a URL é um checkout BuyGoods analisável.

    Retorna (True, "") se OK, ou (False, "motivo amigável") se não.
    """
    if not url or not isinstance(url, str):
        return False, "URL vazia."
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return False, "URL não é válida (não foi possível parsear)."

    if parsed.scheme not in ("http", "https"):
        return False, "URL precisa começar com http:// ou https://"

    host = (parsed.netloc or "").lower()
    if not host:
        return False, "URL sem hostname."

    if not (host == "buygoods.com" or host.endswith(".buygoods.com")):
        return False, (
            f"Hostname '{host}' não é BuyGoods. Cole a URL que aparece imediatamente "
            "após uma compra (deve começar com https://buygoods.com/secure/checkout.html)."
        )

    path = (parsed.path or "").lower()
    if "/secure/checkout.html" not in path:
        return False, (
            "Esta URL não é o checkout do BuyGoods. O path deveria conter "
            "'/secure/checkout.html'. Você provavelmente colou uma página de upsell "
            "ou outro recurso — precisamos da URL do checkout (a primeira página "
            "após o clique de comprar)."
        )

    params = parse_qs(parsed.query)
    missing = [p for p in ("account_id", "product_codename", "redirect") if p not in params]
    if missing:
        return False, (
            f"Faltam parâmetros obrigatórios na URL: {', '.join(missing)}. "
            "Confirma se você copiou a URL completa do checkout (com todos os parâmetros)."
        )

    redirect_b64 = params["redirect"][0]
    if not decode_redirect_param(redirect_b64):
        return False, (
            "Parâmetro 'redirect' presente mas não foi possível decodificar "
            "(deveria ser uma URL em Base64). Possível URL corrompida ou alterada."
        )

    return True, ""


def extract_product_family(codename: str | None) -> str | None:
    """Isola a família do produto a partir do product_codename BuyGoods.

    Exemplos:
        PP_JYT6UNITS_AFF -> JYT
        UP1_JYT6UNITS_AFF_OB -> JYT
        DW12_JYT3UNITS_AFF -> JYT
        UP1_JYT6UNITS_AFF -> JYT
    """
    if not codename:
        return None
    # Remove prefixo de etapa (PP_, UP1_, UP2_, DW1_, DW12_, etc.)
    stripped = re.sub(r"^(?:PP|UP\d+|DW\d+)_", "", codename)
    # Remove sufixo _OB (variante "com suporte"/order-bump) e _AFF
    stripped = re.sub(r"(?:_OB)?(?:_AFF)?$", "", stripped)
    # Família = primeiros letras antes do número de unidades
    match = re.match(r"^([A-Za-z]+)\d*UNITS?$", stripped)
    if match:
        return match.group(1).upper()
    # Fallback: pega só letras iniciais
    match = re.match(r"^([A-Za-z]+)", stripped)
    return match.group(1).upper() if match else None


def compute_funnel_coherence(steps: list[dict]) -> dict:
    """Agrega sinais de coerência ao longo das etapas mapeadas."""
    account_ids: set[str] = set()
    families: set[str] = set()
    codenames: list[str | None] = []
    chain_issues: list[str] = []

    for step in steps:
        codename = step.get("product_codename")
        codenames.append(codename)
        family = extract_product_family(codename)
        if family:
            families.add(family)

        # account_id pode vir da URL navegada OU da accept_url (upsell ofertado)
        for parsed_key in ("parsed_params", "parsed_accept_params"):
            parsed = step.get(parsed_key)
            if isinstance(parsed, dict):
                acct = parsed.get("account_id")
                if acct:
                    account_ids.add(str(acct))

        for href_field in ("accept_url", "decline_url"):
            href = step.get(href_field)
            if href and not href.lower().startswith(("http://", "https://")):
                chain_issues.append(
                    f"{step.get('step', '?')}.{href_field} não é http(s): {href!r}"
                )

    return {
        "account_ids_seen": sorted(account_ids),
        "product_families_seen": sorted(families),
        "product_codenames_seen": [c for c in codenames if c],
        "consistent_account_id": len(account_ids) <= 1,
        "consistent_product_family": len(families) <= 1,
        "step_chain_issues": chain_issues,
        "step_chain_valid": len(chain_issues) == 0,
    }


def with_simulated_params(url: str) -> str:
    """Acrescenta order_id/aff_id de teste à URL (não sobrescreve se já existem)."""
    parsed = urlparse(url)
    existing = parse_qs(parsed.query)
    for key, value in SIMULATED_ORDER_PARAMS.items():
        existing.setdefault(key, [value])
    flat = {k: v[0] for k, v in existing.items()}
    new_query = urlencode(flat)
    return parsed._replace(query=new_query).geturl()


# ---------------------------------------------------------------------------
# Extração de dados de uma página
# ---------------------------------------------------------------------------

def extract_prices_from_text(text: str) -> list[float]:
    """Encontra valores de preço plausíveis no texto."""
    found = []
    for pattern in PRICE_PATTERNS:
        for match in pattern.findall(text or ""):
            normalized = match.replace(",", ".")
            try:
                value = float(normalized)
                if 0.01 <= value <= 10_000:
                    found.append(value)
            except ValueError:
                continue
    return found


# JS executado no contexto da página: percorre o DOM, identifica preços
# âncora (riscados via <s>, <del>, <strike> ou CSS line-through) e preços
# reais (qualquer outro $XXX). Marca também se o preço está próximo de um
# CTA, palavras tipo "today/now/total" ou de uma palavra-âncora ("was",
# "regular", "normally", "valor original").
EXTRACT_PRICES_JS = r"""
() => {
    const PRICE_RE = /\$\s*(\d+(?:[.,]\d{2})?)/g;
    const ANCHOR_HINTS = ["was", "were", "regularly", "regular price", "normally",
                          "originally", "retail", "list price", "preço original",
                          "valor original", "antes", "de:"];
    const CTA_HINTS = ["today", "now", "your price", "you pay", "total", "checkout",
                       "order", "buy now", "claim", "yes,", "add to my order", "preço hoje"];

    const isStruck = (el) => {
        for (let cur = el; cur && cur.nodeType === 1; cur = cur.parentElement) {
            const tag = cur.tagName.toLowerCase();
            if (tag === "s" || tag === "del" || tag === "strike") return true;
            try {
                const cs = window.getComputedStyle(cur);
                const td = (cs.textDecorationLine || cs.textDecoration || "");
                if (td.includes("line-through")) return true;
            } catch (e) {}
        }
        return false;
    };

    const results = [];
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    let node;
    while ((node = walker.nextNode())) {
        const text = node.nodeValue || "";
        if (!text.includes("$")) continue;
        let m;
        PRICE_RE.lastIndex = 0;
        while ((m = PRICE_RE.exec(text)) !== null) {
            const raw = m[1].replace(",", ".");
            const value = parseFloat(raw);
            if (!isFinite(value) || value < 0.01 || value > 10000) continue;

            const parent = node.parentElement;
            if (!parent) continue;

            const struck = isStruck(parent);
            // Contexto de 80 chars ao redor do match
            const start = Math.max(0, m.index - 80);
            const end = Math.min(text.length, m.index + m[0].length + 80);
            const ctx = text.slice(start, end).toLowerCase();
            // Subir até 2 níveis no DOM pra pegar texto vizinho
            let neighborText = "";
            let cur = parent;
            for (let i = 0; i < 2 && cur; i++) {
                neighborText += " " + (cur.innerText || "").slice(0, 400).toLowerCase();
                cur = cur.parentElement;
            }
            const combined = ctx + " " + neighborText;

            const hasAnchorHint = ANCHOR_HINTS.some(h => combined.includes(h));
            const hasCtaHint = CTA_HINTS.some(h => combined.includes(h));

            results.push({
                value: value,
                struck: struck,
                anchor_hint: hasAnchorHint,
                cta_hint: hasCtaHint,
            });
        }
    }
    return results;
}
"""


def extract_prices_structured(page) -> dict:
    """Coleta preços do DOM separando âncoras (riscados/regular price) do real.

    Retorna:
        {
            "real_advertised_usd": float | None,  # o preço de venda anunciado agora
            "anchor_prices_usd": [float, ...],    # preços usados como âncora
            "raw_candidates": [...],              # dump para debug/contexto Claude
        }
    """
    try:
        raw = page.evaluate(EXTRACT_PRICES_JS) or []
    except Exception:
        raw = []

    real_candidates: list[float] = []
    anchor_candidates: list[float] = []
    for item in raw:
        value = item.get("value")
        if value is None:
            continue
        is_anchor = bool(item.get("struck")) or bool(item.get("anchor_hint"))
        if is_anchor:
            anchor_candidates.append(value)
        else:
            real_candidates.append(value)

    # Heurística: preço CTA tem prioridade sobre o resto; se nenhum CTA, pega
    # o MENOR preço não-âncora (lógica BuyGoods: o "agora" costuma ser o menor).
    cta_prices = [
        item["value"] for item in raw
        if item.get("cta_hint") and not (item.get("struck") or item.get("anchor_hint"))
    ]
    if cta_prices:
        real_price = min(cta_prices)
    elif real_candidates:
        real_price = min(real_candidates)
    else:
        real_price = None

    return {
        "real_advertised_usd": real_price,
        "anchor_prices_usd": sorted(set(anchor_candidates), reverse=True)[:5],
        "raw_candidates": raw[:30],  # corta pra não inflar payload
    }


# JS que extrai sinais estruturais do DOM relevantes para detecção de
# cloaking, dark patterns e fingerprinting. Tudo lido do estado atual da
# página (após networkidle) — não simula interação.
EXTRACT_DOM_SIGNALS_JS = r"""
() => {
    const allScripts = Array.from(document.querySelectorAll("script"));
    const inlineScripts = allScripts.filter(s => !s.src);
    const externalScripts = allScripts.filter(s => s.src).map(s => s.src);

    // Combinamos texto de scripts inline + HTML cru para grep de sinais
    const inlineJoined = inlineScripts.map(s => s.textContent || "").join("\n");
    const docHtml = document.documentElement.outerHTML || "";

    // MutationObserver: regex direto no JS inline (sinal forte de cloaking ativo)
    const mutationObserverDetected =
        /\bMutationObserver\s*\(/.test(inlineJoined) ||
        /new\s+MutationObserver/.test(inlineJoined);

    // Classes copy-* (Copy Black / Copy White): qualquer elemento com class
    // começando em "copy" seguido de 1 letra (copyb, copyw, copya, etc.)
    const copyClasses = new Set();
    document.querySelectorAll("[class]").forEach(el => {
        (el.className && el.className.split ? el.className.split(/\s+/) : [])
            .forEach(c => {
                if (/^copy[a-z]$/i.test(c)) copyClasses.add(c.toLowerCase());
            });
    });

    // Players VTurb / Converteai: tags vturb-smartplayer + IDs nos scripts
    const vturbTags = Array.from(document.querySelectorAll("vturb-smartplayer"))
        .map(el => el.id || el.getAttribute("data-vid") || "");
    const playerIdMatches = (inlineJoined + " " + docHtml)
        .match(/vid-[a-f0-9]{20,}/g) || [];
    const converteaiUrlMatches = externalScripts
        .filter(s => /converteai\.net|vturb/i.test(s));

    // Elementos com display:none / visibility:hidden via style atribuído
    // OU classes que claramente escondem. Mais barato que computar style real.
    let hiddenCount = 0;
    document.querySelectorAll("[style]").forEach(el => {
        const s = (el.getAttribute("style") || "").toLowerCase();
        if (s.includes("display:none") || s.includes("display: none") ||
            s.includes("visibility:hidden") || s.includes("visibility: hidden")) {
            hiddenCount += 1;
        }
    });

    // Endpoints suspeitos referenciados em scripts inline.
    // Sinais de fingerprinting/coleta silenciosa estilo /_edge/collect.php.
    const exfilEndpoints = [];
    [/_edge\/[a-z]+\.php/gi, /\/collect(?:\.php)?\b/gi, /\/fingerprint\b/gi].forEach(rx => {
        const m = inlineJoined.match(rx) || [];
        m.forEach(x => exfilEndpoints.push(x));
    });

    // Heurística adicional: scripts inline usando fetch/sendBeacon com payload
    const silentBeaconHits = (inlineJoined.match(/\b(?:sendBeacon|navigator\.sendBeacon)\b/g) || []).length;
    const keepaliveFetchHits = (inlineJoined.match(/keepalive\s*:\s*true/g) || []).length;

    return {
        scripts_inline_count: inlineScripts.length,
        scripts_external: externalScripts.slice(0, 50),  // limite p/ payload
        scripts_external_count: externalScripts.length,
        mutation_observer_detected: mutationObserverDetected,
        copy_variant_classes: Array.from(copyClasses),
        converteai_player_tags: vturbTags,
        converteai_player_ids: Array.from(new Set(playerIdMatches)).slice(0, 20),
        converteai_external_urls: converteaiUrlMatches,
        hidden_elements_count: hiddenCount,
        exfil_endpoints_detected: Array.from(new Set(exfilEndpoints)),
        silent_beacon_calls: silentBeaconHits,
        keepalive_fetch_calls: keepaliveFetchHits,
        html_size_bytes: docHtml.length,
    };
}
"""


def extract_dom_signals(page) -> dict:
    """Coleta sinais estruturais do DOM (cloaking, dark patterns, fingerprinting).

    Captura sinais de presença passivos (o que está no HTML/JS após networkidle).
    Não navega, não interage — só inspeciona. Para detecção ativa de cloaking, ver
    `cloaking_probe`.
    """
    try:
        signals = page.evaluate(EXTRACT_DOM_SIGNALS_JS) or {}
    except Exception as exc:
        return {"error": f"erro ao extrair DOM signals: {exc}"}

    # Iframes externos (page.frames inclui o frame principal — filtrar)
    try:
        page_host = (urlparse(page.url).netloc or "").lower()
        external_iframes = []
        for frame in page.frames:
            if frame == page.main_frame:
                continue
            frame_host = (urlparse(frame.url).netloc or "").lower()
            if frame_host and frame_host != page_host:
                external_iframes.append(frame.url)
        signals["iframes_external"] = external_iframes[:20]
        signals["iframes_external_count"] = len(external_iframes)
    except Exception:
        signals["iframes_external"] = []
        signals["iframes_external_count"] = 0

    return signals


def cloaking_probe(browser_context, page_url: str) -> dict:
    """Visita a página duas vezes e compara para detectar cloaking ativo.

    Visita A: limpa, sem parâmetros (perspectiva de bot/revisor)
    Visita B: com parâmetros típicos de comprador real
        (?order_id_global=TESTGLOBAL&sub15=-active&item=PROBE)

    Compara HTML size, scripts externos, classes .copy*, IDs de player.
    Diferença material = cloaking provável.
    """
    def probe_visit(url: str) -> dict:
        page = browser_context.new_page()
        try:
            page.goto(url, timeout=PAGE_TIMEOUT_MS, wait_until="domcontentloaded")
            page.wait_for_load_state("networkidle", timeout=PAGE_TIMEOUT_MS)
            signals = extract_dom_signals(page) or {}
            signals["loaded"] = True
            signals["final_url"] = page.url
            return signals
        except PlaywrightTimeout:
            return {"loaded": False, "error": "timeout"}
        except Exception as exc:
            return {"loaded": False, "error": f"erro: {exc}"}
        finally:
            page.close()

    # Visita A: URL "limpa" (remove query string inteira para garantir perspectiva
    # de revisor — sem item, sem order_id_global, sem sub15)
    parsed = urlparse(page_url)
    clean_url = parsed._replace(query="").geturl()
    signals_a = probe_visit(clean_url)

    # Visita B: parâmetros plausíveis de comprador real
    buyer_params = {
        "order_id_global": "TESTGLOBAL",
        "sub15": "-active",
        "item": "PROBE",
    }
    existing = parse_qs(parsed.query)
    for key, value in buyer_params.items():
        existing.setdefault(key, [value])
    flat = {k: v[0] for k, v in existing.items()}
    buyer_url = parsed._replace(query=urlencode(flat)).geturl()
    signals_b = probe_visit(buyer_url)

    if not (signals_a.get("loaded") and signals_b.get("loaded")):
        return {
            "is_cloaking_likely": False,
            "evidence": {},
            "clean_url": clean_url,
            "buyer_url": buyer_url,
            "signals_a": signals_a,
            "signals_b": signals_b,
            "error": "Uma das visitas falhou — comparação inconclusiva.",
        }

    # Comparações
    set_scripts_a = set(signals_a.get("scripts_external", []))
    set_scripts_b = set(signals_b.get("scripts_external", []))
    scripts_only_in_a = sorted(set_scripts_a - set_scripts_b)
    scripts_only_in_b = sorted(set_scripts_b - set_scripts_a)

    set_players_a = set(signals_a.get("converteai_player_ids", []))
    set_players_b = set(signals_b.get("converteai_player_ids", []))
    players_only_in_a = sorted(set_players_a - set_players_b)
    players_only_in_b = sorted(set_players_b - set_players_a)

    set_classes_a = set(signals_a.get("copy_variant_classes", []))
    set_classes_b = set(signals_b.get("copy_variant_classes", []))

    html_a = signals_a.get("html_size_bytes", 0)
    html_b = signals_b.get("html_size_bytes", 0)
    html_delta = abs(html_a - html_b)
    html_delta_pct = (html_delta / max(html_a, html_b, 1)) * 100

    # Heurística de "cloaking provável":
    # - Players VTurb diferentes entre as visitas (forte indício)
    # - OU scripts externos divergem em ≥3 URLs (provável injeção condicional)
    # - OU classes copy-* presentes (indício de design preparado para cloaking)
    # - OU HTML size difere em mais de 10% (conteúdo materialmente distinto)
    is_cloaking_likely = bool(
        players_only_in_a or players_only_in_b
        or len(scripts_only_in_a) + len(scripts_only_in_b) >= 3
        or set_classes_a or set_classes_b
        or html_delta_pct > 10
    )

    return {
        "is_cloaking_likely": is_cloaking_likely,
        "clean_url": clean_url,
        "buyer_url": buyer_url,
        "evidence": {
            "html_size_a": html_a,
            "html_size_b": html_b,
            "html_delta_bytes": html_delta,
            "html_delta_pct": round(html_delta_pct, 2),
            "scripts_only_in_clean": scripts_only_in_a[:10],
            "scripts_only_in_buyer": scripts_only_in_b[:10],
            "vturb_players_only_in_clean": players_only_in_a,
            "vturb_players_only_in_buyer": players_only_in_b,
            "copy_classes_in_clean": sorted(set_classes_a),
            "copy_classes_in_buyer": sorted(set_classes_b),
            "mutation_observer_in_clean": signals_a.get("mutation_observer_detected"),
            "mutation_observer_in_buyer": signals_b.get("mutation_observer_detected"),
        },
    }


def detect_risk_flags(text: str) -> dict[str, list[str]]:
    """Identifica keywords de risco no texto da página."""
    lowered = (text or "").lower()
    detected: dict[str, list[str]] = {}
    for category, keywords in RISK_KEYWORDS.items():
        hits = [kw for kw in keywords if kw in lowered]
        if hits:
            detected[category] = hits
    return detected


def collect_buygoods_links(page) -> dict[str, str | None]:
    """Retorna os destinos de Aceitar e Recusar da página de upsell/downsell."""
    accept_url, decline_url = None, None
    try:
        anchors = page.eval_on_selector_all(
            "a[href], button[onclick]",
            """els => els.map(el => ({
                href: el.getAttribute('href') || '',
                onclick: el.getAttribute('onclick') || '',
                text: (el.innerText || '').trim().slice(0, 120)
            }))"""
        )
    except Exception:
        anchors = []

    for el in anchors:
        href = el.get("href") or ""
        if not href and "location.href" in (el.get("onclick") or ""):
            match = re.search(r"location\.href\s*=\s*['\"]([^'\"]+)['\"]", el["onclick"])
            href = match.group(1) if match else ""
        text = (el.get("text") or "").lower()
        href_lower = href.lower()
        is_accept_url = "buygoods.com/secure/upsell" in href_lower
        is_accept_text = any(t in text for t in ("yes", "add to my order", "upgrade", "sim, quero"))
        is_decline_text = any(t in text for t in ("no thanks", "no, thanks", "decline", "skip",
                                                    "não", "nao quero", "no thank you"))
        if is_accept_url or (is_accept_text and not accept_url):
            accept_url = accept_url or urljoin(page.url, href)
        elif is_decline_text and not decline_url:
            decline_url = urljoin(page.url, href)

    return {"accept": accept_url, "decline": decline_url}


def fetch_fallback_real_price(browser_context, accept_url: str | None) -> dict | None:
    """Segue a URL de aceitar e captura o preço real no fallback do checkout."""
    if not accept_url:
        return None
    page = browser_context.new_page()
    try:
        page.goto(accept_url, timeout=PAGE_TIMEOUT_MS, wait_until="domcontentloaded")
        page.wait_for_load_state("networkidle", timeout=PAGE_TIMEOUT_MS)
        final_url = page.url
        body_text = page.evaluate("() => document.body.innerText") or ""

        total_match = re.search(
            r"Total\s+USD[\s\$]*([0-9]+(?:[\.,][0-9]{2})?)",
            body_text, re.IGNORECASE,
        )
        if total_match:
            real_price = float(total_match.group(1).replace(",", "."))
        else:
            prices = extract_prices_from_text(body_text)
            real_price = max(prices) if prices else None

        return {
            "final_url": final_url,
            "is_failed_upsell_fallback": "failed_upsell" in final_url,
            "real_price_usd": real_price,
        }
    except PlaywrightTimeout:
        return {"error": "timeout no fallback de checkout"}
    except Exception as exc:
        return {"error": f"erro fallback: {exc}"}
    finally:
        page.close()


def needs_price_recheck(step: dict) -> bool:
    """Identifica cenário improvável: cobrado < anunciado em mais de $0.50.

    Quando isso acontece, provavelmente o scraper pegou âncora como preço real
    (preço anunciado inflado) ou o fallback bateu numa página intermediária.
    Vale repetir a coleta antes de mostrar pro usuário.
    """
    advertised = step.get("advertised_price_usd")
    fb = step.get("fallback_check") or {}
    real = fb.get("real_price_usd")
    if advertised is None or real is None:
        return False
    return (advertised - real) > 0.50


def recheck_step_prices(browser_context, step: dict) -> dict:
    """Re-navega na página e refaz a coleta de preço + fallback de checkout.

    Adiciona `price_recheck` ao step com:
        - triggered: True (sempre quando esta função roda)
        - reason: descrição do cenário que disparou
        - first_advertised / first_real: valores da 1ª coleta
        - second_advertised / second_real: valores da 2ª coleta
        - confirmed: bool — se os dois batem (±$0.50), confirmação real
        - corrected: bool — se a 2ª coleta atualizou os valores no step
    """
    scraped_url = step.get("scraped_url")
    accept_url = step.get("accept_url")
    first_advertised = step.get("advertised_price_usd")
    first_real = (step.get("fallback_check") or {}).get("real_price_usd")

    recheck: dict = {
        "triggered": True,
        "reason": (
            f"Cobrado (${first_real}) menor que anunciado (${first_advertised}) — "
            "improvável; refazendo coleta."
        ),
        "first_advertised_usd": first_advertised,
        "first_real_usd": first_real,
        "second_advertised_usd": None,
        "second_real_usd": None,
        "confirmed": False,
        "corrected": False,
    }

    if not scraped_url:
        recheck["error"] = "sem scraped_url, não foi possível repetir."
        step["price_recheck"] = recheck
        return step

    page = browser_context.new_page()
    try:
        page.goto(scraped_url, timeout=PAGE_TIMEOUT_MS, wait_until="domcontentloaded")
        page.wait_for_load_state("networkidle", timeout=PAGE_TIMEOUT_MS)
        price_data_2 = extract_prices_structured(page)
        recheck["second_advertised_usd"] = price_data_2["real_advertised_usd"]
    except PlaywrightTimeout:
        recheck["error"] = "timeout ao refazer página."
    except Exception as exc:
        recheck["error"] = f"erro refazendo página: {exc}"
    finally:
        page.close()

    if accept_url:
        fb_2 = fetch_fallback_real_price(browser_context, accept_url) or {}
        recheck["second_real_usd"] = fb_2.get("real_price_usd")

    sa = recheck["second_advertised_usd"]
    sr = recheck["second_real_usd"]

    # Confirmação: os dois pares batem (1ª ≈ 2ª) — cenário raro mas real.
    matches_advertised = sa is not None and first_advertised is not None and abs(sa - first_advertised) <= 0.50
    matches_real = sr is not None and first_real is not None and abs(sr - first_real) <= 0.50
    recheck["confirmed"] = matches_advertised and matches_real

    # Correção: se 2ª coleta mudou e elimina a inversão, atualiza o step.
    if not recheck["confirmed"]:
        new_advertised = sa if sa is not None else first_advertised
        new_real = sr if sr is not None else first_real
        if new_advertised is not None and new_real is not None and new_real >= new_advertised - 0.50:
            step["advertised_price_usd"] = new_advertised
            if "fallback_check" not in step or step["fallback_check"] is None:
                step["fallback_check"] = {}
            step["fallback_check"]["real_price_usd"] = new_real
            recheck["corrected"] = True

    step["price_recheck"] = recheck
    return step


def scrape_step(browser_context, url: str, step_label: str,
                page_url: str | None = None) -> dict:
    """Coleta dados de uma página do funil (Upsell, Downsell ou checkout inicial).

    `url` é a URL navegada pelo Playwright (pode conter params simulados).
    `page_url` é a URL canônica da página (ex: getsite.com/bg/Upsell01/) — exposta
    no relatório para o usuário clicar. Se omitida, usa `url`.
    """
    page = browser_context.new_page()
    step_data: dict = {
        "step": step_label,
        "page_url": page_url or url,
        "scraped_url": url,
        "loaded": False,
    }
    try:
        page.goto(url, timeout=PAGE_TIMEOUT_MS, wait_until="domcontentloaded")
        page.wait_for_load_state("networkidle", timeout=PAGE_TIMEOUT_MS)
        step_data["loaded"] = True
        body_text = page.evaluate("() => document.body.innerText") or ""
        title = page.title()

        parsed_url = parse_buygoods_url(page.url)
        price_data = extract_prices_structured(page)
        dom_signals = extract_dom_signals(page)
        links = collect_buygoods_links(page)
        risk = detect_risk_flags(body_text)

        # Para coerência: se accept_url é checkout/upsell BuyGoods, extrai params dele
        # (é onde aparece o product_codename do upsell — sem isso, etapas que não navegam
        # diretamente para BuyGoods não teriam product_codename detectado).
        accept_parsed = None
        if links["accept"]:
            accept_parsed = parse_buygoods_url(links["accept"])
        # Codename efetivo: prioriza accept_url (codename do upsell ofertado);
        # fallback para URL navegada.
        effective_codename = (
            (accept_parsed or {}).get("product_codename")
            or parsed_url["product_codename"]
        )

        step_data.update({
            "title": title,
            "product_codename": effective_codename,
            "parsed_params": parsed_url,
            "parsed_accept_params": accept_parsed,
            "advertised_price_usd": price_data["real_advertised_usd"],
            "anchor_prices_usd": price_data["anchor_prices_usd"],
            "accept_url": links["accept"],
            "decline_url": links["decline"],
            "risk_flags": risk,
            "dom_signals": dom_signals,
            "text_excerpt": body_text[:1500],
        })
        return step_data
    except PlaywrightTimeout:
        step_data["error"] = "timeout ao carregar"
        return step_data
    except Exception as exc:
        step_data["error"] = f"erro: {exc}"
        return step_data
    finally:
        page.close()


# ---------------------------------------------------------------------------
# Orquestração do funil
# ---------------------------------------------------------------------------

def walk_funnel(checkout_url: str, status_queue: Queue) -> dict:
    """Caminha pelo funil até o fim (ou MAX_FUNNEL_STEPS) e retorna dados estruturados."""

    def status(message: str) -> None:
        status_queue.put(message)

    status("Iniciando navegador headless...")
    funnel_data: dict = {
        "input_url": checkout_url,
        "steps": [],
        "errors": [],
    }

    initial = parse_buygoods_url(checkout_url)
    if not initial["is_buygoods_checkout"]:
        funnel_data["errors"].append(
            "URL não parece ser checkout BuyGoods — análise pode falhar."
        )

    next_url = initial["redirect_decoded"]
    if not next_url:
        msg = "Não foi possível decodificar 'redirect' — análise limitada ao checkout inicial."
        funnel_data["errors"].append(msg)
        status(msg)

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        context = browser.new_context(
            user_agent=("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/124.0.0.0 Safari/537.36"),
            viewport={"width": 1366, "height": 768},
        )

        try:
            status("Carregando checkout inicial...")
            initial_step = scrape_step(context, checkout_url, "Checkout01")
            # Garante que parsed_params do checkout inicial venha da URL de entrada
            # (que já tem account_id/product_codename) — não da página renderizada.
            initial_step["parsed_params"] = initial
            funnel_data["steps"].append(initial_step)

            current_url = next_url
            step_index = 1
            visited: set[str] = set()

            while current_url and step_index <= MAX_FUNNEL_STEPS:
                if current_url in visited:
                    status(f"Loop detectado em {current_url}, encerrando.")
                    break
                visited.add(current_url)

                label = f"Etapa {step_index}"
                status(f"Analisando {label} — {urlparse(current_url).netloc}")

                step_url = with_simulated_params(current_url)
                step = scrape_step(context, step_url, label, page_url=current_url)

                if step.get("accept_url"):
                    status(f"  └ Capturando preço real (fallback de checkout)...")
                    step["fallback_check"] = fetch_fallback_real_price(
                        context, step["accept_url"]
                    )

                # Cloaking probe: 2 visitas comparadas (limpa vs com parâmetros de comprador).
                # Decisão de produto: sempre, em todas as etapas (+ ~3s/etapa aceito).
                status(f"  └ Cloaking probe (2 visitas comparadas)...")
                step["cloaking_probe"] = cloaking_probe(context, step["page_url"])
                if step["cloaking_probe"].get("is_cloaking_likely"):
                    ev = step["cloaking_probe"].get("evidence", {})
                    status(
                        f"    └ Cloaking provável detectado "
                        f"(HTML delta {ev.get('html_delta_pct', '?')}%, "
                        f"{len(ev.get('vturb_players_only_in_buyer', []))} player(s) só p/ comprador)."
                    )

                if needs_price_recheck(step):
                    status(f"  └ Cobrado < anunciado — refazendo coleta de preço...")
                    recheck_step_prices(context, step)
                    rc = step.get("price_recheck", {})
                    if rc.get("corrected"):
                        status("    └ Valores corrigidos na 2ª coleta.")
                    elif rc.get("confirmed"):
                        status("    └ Valores confirmados (raro mas consistente).")
                    else:
                        status("    └ 2ª coleta inconclusiva — relatório sinalizará.")

                funnel_data["steps"].append(step)

                next_candidate = step.get("decline_url")
                if not next_candidate:
                    status("Sem botão 'recusar' — fim do funil.")
                    break

                current_url = next_candidate
                step_index += 1

            if step_index > MAX_FUNNEL_STEPS:
                funnel_data["errors"].append(
                    f"Limite de {MAX_FUNNEL_STEPS} etapas atingido — funil pode continuar."
                )

        finally:
            context.close()
            browser.close()

    # Sinais de coerência da árvore inteira (account_id, família de produto, encadeamento)
    funnel_data["input_parsed"] = initial
    funnel_data["funnel_coherence"] = compute_funnel_coherence(funnel_data["steps"])

    coh = funnel_data["funnel_coherence"]
    if not coh["consistent_account_id"]:
        status(
            f"  └ Coerência: account_ids divergentes entre etapas "
            f"({len(coh['account_ids_seen'])} distintos)."
        )
    if not coh["consistent_product_family"]:
        status(
            f"  └ Coerência: famílias de produto divergentes "
            f"({', '.join(coh['product_families_seen']) or '—'})."
        )
    if not coh["step_chain_valid"]:
        status(f"  └ Coerência: cadeia com {len(coh['step_chain_issues'])} problema(s).")

    status(f"Coleta concluída — {len(funnel_data['steps'])} etapas mapeadas.")
    return funnel_data


# ---------------------------------------------------------------------------
# Geração do relatório via Anthropic
# ---------------------------------------------------------------------------

def generate_report(funnel_data: dict) -> str:
    """Chama a API Anthropic uma única vez com todos os dados coletados."""
    client = Anthropic(api_key=ANTHROPIC_API_KEY)
    payload = json.dumps(funnel_data, ensure_ascii=False, indent=2)

    user_message = (
        "Dados estruturados do funil coletados por scraping. "
        "Preencha o template do system prompt usando EXCLUSIVAMENTE estes dados.\n\n"
        f"```json\n{payload}\n```"
    )

    response = client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=4096,
        temperature=0,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": user_message}],
    )
    parts = [
        getattr(b, "text", "")
        for b in response.content
        if getattr(b, "type", "") == "text"
    ]
    return "".join(parts) or "<p>Erro: resposta vazia do modelo.</p>"


# ---------------------------------------------------------------------------
# Job runner (thread) + endpoints
# ---------------------------------------------------------------------------

def run_analysis_job(job_id: str, checkout_url: str) -> None:
    job = JOBS[job_id]
    status_queue: Queue = job["status_queue"]
    try:
        funnel_data = walk_funnel(checkout_url, status_queue)
        status_queue.put("Enviando dados para Claude gerar o relatório...")
        report_html = generate_report(funnel_data)
        with JOBS_LOCK:
            job["report_html"] = report_html
            job["funnel_data"] = funnel_data
            job["status"] = "done"
        status_queue.put("__DONE__")
    except Exception as exc:
        with JOBS_LOCK:
            job["status"] = "error"
            job["error"] = str(exc)
        status_queue.put(f"ERRO: {exc}")
        status_queue.put("__DONE__")


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/analyze", methods=["POST"])
def analyze():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()

    is_valid, reason = validate_buygoods_checkout_url(url)
    if not is_valid:
        return jsonify({
            "error": reason,
            "help": (
                "Esperamos uma URL no formato "
                "https://buygoods.com/secure/checkout.html?account_id=...&product_codename=...&redirect=BASE64"
            ),
        }), 400

    job_id = uuid.uuid4().hex
    with JOBS_LOCK:
        JOBS[job_id] = {
            "status": "running",
            "status_queue": Queue(),
            "report_html": None,
            "funnel_data": None,
            "error": None,
            "created_at": time.time(),
        }

    thread = threading.Thread(
        target=run_analysis_job, args=(job_id, url), daemon=True
    )
    thread.start()
    return jsonify({"job_id": job_id})


@app.route("/stream/<job_id>")
def stream(job_id: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job:
        return jsonify({"error": "job não encontrado"}), 404

    def event_stream():
        status_queue: Queue = job["status_queue"]
        while True:
            try:
                message = status_queue.get(timeout=60)
            except Empty:
                yield ": keepalive\n\n"
                continue
            if message == "__DONE__":
                yield "event: done\ndata: end\n\n"
                break
            yield f"data: {json.dumps({'message': message})}\n\n"

    return Response(event_stream(), mimetype="text/event-stream")


@app.route("/result/<job_id>")
def result(job_id: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job:
        return jsonify({"error": "job não encontrado"}), 404
    if job["status"] == "running":
        return jsonify({"status": "running"}), 202
    if job["status"] == "error":
        return jsonify({"status": "error", "error": job["error"]}), 500
    return jsonify({
        "status": "done",
        "report_html": job["report_html"],
        "steps_count": len(job["funnel_data"]["steps"]) if job["funnel_data"] else 0,
    })


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, threaded=True)

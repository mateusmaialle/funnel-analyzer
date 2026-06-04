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
    <tr><th>Etapa</th><th>Página</th><th>Preço anunciado (USD)</th><th>Preço real cobrado (USD)</th><th>Discrepância</th></tr>
  </thead>
  <tbody>
    <!-- Uma linha por etapa. Preço anunciado = MAIOR valor em advertised_prices_usd.
         Preço real = fallback_check.real_price_usd. Discrepância = "Sim" se diferem em mais
         de 0.01, "Não" se iguais, "—" se algum estiver ausente. -->
  </tbody>
</table>

<h2>Alertas de discrepância</h2>
<ul>
  <!-- Um <li> por etapa onde preço anunciado != preço real. Formato:
       "Etapa X: anunciado $Y, cobrado $Z (diferença $W)". Se não houver discrepâncias,
       escreva apenas: <li>Nenhuma discrepância detectada.</li> -->
</ul>

<h2>Flags de risco</h2>
<ul>
  <!-- Um <li> por categoria detectada em qualquer etapa. Formato:
       "<strong>{categoria}</strong>: encontrado em Etapa X ({keyword1}, {keyword2})".
       Categorias possíveis: recorrencia, celebridades, urgencia_falsa.
       Se nenhuma flag em nenhuma etapa, escreva: <li>Nenhuma flag de risco identificada.</li> -->
</ul>

<h2>Veredicto</h2>
<p><strong>Classificação:</strong> [escolher exatamente um]: Legítimo | Suspeito | Golpe Provável</p>
<p><strong>Justificativa:</strong> [2-4 frases factuais baseadas nos dados acima — cite explicitamente
quais discrepâncias e flags justificam a classificação. Não introduza informação que não esteja no JSON.]</p>

# CRITÉRIOS DE CLASSIFICAÇÃO (use literalmente)

- **Legítimo**: sem discrepâncias de preço E sem flags de risco.
- **Suspeito**: 1-2 flags de risco OU discrepância < $5 em qualquer etapa.
- **Golpe Provável**: ≥3 flags de risco OU discrepância ≥ $5 em qualquer etapa OU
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
        prices = extract_prices_from_text(body_text)
        links = collect_buygoods_links(page)
        risk = detect_risk_flags(body_text)

        step_data.update({
            "title": title,
            "product_codename": parsed_url["product_codename"],
            "advertised_prices_usd": sorted(set(prices), reverse=True)[:5],
            "accept_url": links["accept"],
            "decline_url": links["decline"],
            "risk_flags": risk,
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
    if not url or not url.startswith("http"):
        return jsonify({"error": "URL inválida"}), 400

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

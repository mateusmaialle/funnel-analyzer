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
import html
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
MAX_FUNNEL_STEPS = 25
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

# Domínios e padrões de path para classificar requests como pixels/tracking.
TRACKING_HOST_FRAGMENTS = (
    "tracking.buygoods.com", "display.buygoods.com",
    "connect.facebook.net", "facebook.com/tr",
    "google-analytics.com", "googletagmanager.com",
    "doubleclick.net", "googleads.g.doubleclick.net",
    "stats.g.doubleclick.net", "analytics.tiktok.com",
    "ct.pinterest.com",
)
TRACKING_PATH_PATTERNS = (
    re.compile(r"/_edge/collect", re.IGNORECASE),
    re.compile(r"/track(?:/|\?)", re.IGNORECASE),
    re.compile(r"/pixel(?:/|\?)", re.IGNORECASE),
    re.compile(r"/collect(?:\.php|\?)", re.IGNORECASE),
    re.compile(r"/beacon(?:/|\?)", re.IGNORECASE),
    re.compile(r"/fingerprint(?:/|\?)", re.IGNORECASE),
)

# Padrões para detectar PII em URLs (pixels e tracking de terceiros).
PII_PATTERNS = {
    "email": re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"),
    "phone_us": re.compile(r"\b\d{3}[-.]?\d{3}[-.]?\d{4}\b"),
    "zip_us": re.compile(r"(?:^|[?&])(?:zip|postal_code|cep)=\d{5}", re.IGNORECASE),
    "creditcards_name": re.compile(r"(?:^|[?&])creditcards_name=", re.IGNORECASE),
    "firstname": re.compile(r"(?:^|[?&])(?:firstname|first_name|fname|nome)=", re.IGNORECASE),
    "lastname": re.compile(r"(?:^|[?&])(?:lastname|last_name|lname|sobrenome)=", re.IGNORECASE),
    "address": re.compile(r"(?:^|[?&])(?:address|endereco|street)=", re.IGNORECASE),
    "city": re.compile(r"(?:^|[?&])(?:city|cidade)=", re.IGNORECASE),
}

SYSTEM_PROMPT = """Você é um analista sênior de funis BuyGoods e detecção de práticas abusivas.
Está produzindo um relatório técnico DETALHADO em português brasileiro para o time
de inteligência de mercado. O leitor é avançado e quer profundidade — não cliente final.

# COMO O RELATÓRIO É MONTADO

O sistema já gerou DETERMINISTICAMENTE 8 blocos HTML factuais que você receberá no
user message como `<<<BLOCK_NAME>>>...<<</BLOCK_NAME>>>` markers:
  - VALIDATION — tabela com checks de coerência do funil
  - FUNNEL_MAP — árvore de etapas com links Página/Aceitar/Recusar
    (sub-etapas de popup aparecem indentadas dentro da etapa pai)
  - PRICES — tabela preço anunciado vs cobrado por etapa + lista de discrepâncias
    (sub-etapas de popup aparecem como linhas indentadas roxas)
  - RISK_FLAGS — flags textuais agrupadas por categoria
  - CLOAKING_DOM — cards + tabela + listas de cloaking e sinais DOM
  - NETWORK — cards + tabela + listas de pixels, PII vazada, cookies, links legais descolados
  - DARK_PATTERNS — cards + tabela de gamificação e indícios de origem PT-BR
    (pode vir VAZIO se nenhum sinal foi detectado — omita a section nesse caso)
  - DOWNSELLS — downsells em popup intra-página (acionados ao clicar
    "No Thanks" na oferta de upsell). Cada item tem `kind` (downsell ou
    gamification) e `depth` (1 = popup direto; 2 = sub-popup, recusa-de-recusa).
    NÃO inclui o upsell principal — esse é o preço da etapa pai (vindo
    de `step.post_vsl_offer`). Pode vir VAZIO se nenhum downsell foi
    detectado — omita a section nesse caso.

Você NÃO precisa reescrever esses blocos — eles já vêm prontos. Sua tarefa é INTERCALAR
análise narrativa profunda entre eles e abrir/fechar com seções autorais.

# ESTRUTURA OBRIGATÓRIA DA SAÍDA (cole os blocos exatamente onde indicado)

<section>
  <h2>Resumo executivo</h2>
  [3-5 parágrafos. Identifique produto/família, número de etapas, principais sinais
  encontrados, e antecipe o veredicto sem dar a justificativa ainda. Escreva como se
  estivesse abrindo um relatório de investigação — direto, mas completo. Mencione
  dados concretos: preços, contagens, IDs específicos quando relevantes.]
</section>

<section>
  [COLE AQUI O BLOCO VALIDATION exatamente como recebido]

  <h3>Análise da validação</h3>
  [2-3 parágrafos interpretando os checks. Se tudo passou, explique o que isso garante.
  Se algum falhou, explique a CONSEQUÊNCIA prática (ex: account_id divergente = etapa
  pertence a outro seller, scraper pode ter seguido link errado; cadeia inválida =
  algum decline_url não é http(s) e o funil pode estar incompleto). Cite os valores
  específicos de `funnel_coherence`.

  IMPORTANTE sobre múltiplas famílias de produto: NÃO trate como red flag. Sellers
  frequentemente operam cross-sell (mesmo seller vende produtos diferentes no mesmo
  funil). Se `product_families_seen` tem >1 entrada, cite como contexto neutro:
  "Funil envolve N famílias do mesmo seller (X, Y, Z) — padrão de cross-sell".]
</section>

<section>
  [COLE AQUI O BLOCO FUNNEL_MAP exatamente como recebido]

  <h3>Análise do mapa</h3>
  [2-4 parágrafos. Descreva a LÓGICA do funil: quantos upsells, quantos downsells, qual
  o padrão de produto (ex: 6 unidades → 12 unidades como upsell), se há ramificações.
  Comente sobre coerência entre `product_codename` das etapas. Use o `text_excerpt`
  para descrever rapidamente o que cada etapa OFERECE — não copie o texto, descreva.

  IMPORTANTE sobre URLs no mapa: quando uma etapa tem cloaking detectado, o bloco
  FUNNEL_MAP mostra DUAS URLs: a do comprador real (com parâmetros propagados do
  checkout) em destaque, e a do revisor (white, sem parâmetros) em cinza menor.
  Mencione explicitamente quais etapas estão exibindo URL do comprador real e por
  quê — assim o leitor entende que NÃO é um bug, é o conteúdo que de fato cai pro
  cliente. Quando todas as etapas estão limpas, não precisa mencionar isso.]
</section>

<section>
  [COLE AQUI O BLOCO PRICES exatamente como recebido]

  <h3>Análise de preços</h3>
  [3-5 parágrafos. Comente:
   - Padrão de âncora (ex: $1661 riscado em todas as etapas → fabricado pra parecer desconto)
   - Distribuição de preços (ticket inicial, escalonamento dos upsells)
   - Se houver surpresas de cobrança: explique IMPACTO concreto no cliente
   - Se houver verificações inconclusivas: aponte limitação técnica e como conferir
   - Comparação com práticas típicas do mercado BuyGoods quando relevante.

  IMPORTANTE: os preços anunciados coletados refletem o conteúdo do COMPRADOR REAL.
  O scraper navega cada etapa com parâmetros propagados do checkout original
  (account_id, product_codename, e demais parâmetros que o cloaker valida). A
  coluna "Página" da tabela mostra a URL com parâmetros para etapas com cloaking,
  para que o leitor possa abrir e validar manualmente o mesmo conteúdo que o
  scraper enxergou.

  ARQUITETURA UPSELL × DOWNSELL (importante!):

  A página de UPSELL tem 2 partes:
    1. VSL (vídeo) — o que aparece imediatamente
    2. Oferta de upsell — conteúdo da PRÓPRIA PÁGINA, revelado após o
       vídeo terminar (container `<div class="esconder">` no template
       Elementor BR). É o preço REAL da etapa, NÃO é popup.

  Quando `step.is_vsl_page = true` e existe `step.post_vsl_offer`, o
  preço da etapa foi inferido dessa oferta pós-VSL (campo
  `step.vsl_inferred_from = "post_vsl_offer"`). Cite isso: "Etapa X é
  VSL pura; o preço $Y é da oferta de upsell revelada após o vídeo
  (codename Z)".

  ORDER BUMPS pré-marcados (checkbox `checked=true` que NÃO é aceite de
  termos) pertencem à etapa principal e SOMAM ao preço efetivo. Mostre
  no formato "anunciado $348 + $19.95 (Add Premium Support pré-marcado)
  = $367.95 cobrado real". Aceites de termos/subscrição (campo
  `is_acceptance=true`) NÃO somam — apenas mencione como contexto se
  relevante (ex: "checkbox de aceite de cobrança recorrente $169/mês").

  DOWNSELLS em popup (sub_steps) — vêm de cliques em "No Thanks" e estão
  no bloco `<<<DOWNSELLS>>>`. Sub-popups (depth=2) são recusa-de-recusa.]
</section>

<section>
  [COLE AQUI O BLOCO RISK_FLAGS exatamente como recebido]

  <h3>Análise das flags textuais</h3>
  [Para cada categoria detectada, escreva 1-2 parágrafos:
   - O que a categoria significa (cobrança recorrente = autoship oculto; etc.)
   - Qual o IMPACTO concreto se o cliente cair (ex: cobranças mensais surpresa)
   - Cite EXATAMENTE quais keywords e em qual etapa apareceram
   - Se nenhuma flag detectada, escreva um parágrafo confirmando ausência e o que
     isso significa (não dispensa atenção às outras seções).]
</section>

<section>
  [COLE AQUI O BLOCO CLOAKING_DOM exatamente como recebido]

  <h3>Análise de cloaking e arquitetura técnica</h3>
  [Esta é a seção MAIS DETALHADA. 5-8 parágrafos. Cubra:

   1. ACESSOS POR ETAPA (tabela "white vs comprador real"): se há cloaking em
      alguma etapa, comente especificamente AS URLs da tabela "Acessos por etapa".
      Para CADA etapa com cloaking, descreva o que difere entre revisor e comprador
      real (cite HTML delta, scripts injetados, players VTurb específicos). Aponte
      a etapa de MAIOR delta como prova mais forte. Se nenhuma etapa tem cloaking,
      mencione brevemente que a tabela mostra ausência de variação A/B.

   2. CLOAKING PROBE (mecanismo geral): explique como a página serve conteúdo
      diferente conforme parâmetros de URL (item, order_id_global, sub15, account_id,
      product_codename — os mesmos que o checkout original tinha). Explique para
      que serve: enganar revisores de Facebook/Google Ads que acessam URL sem
      parâmetros (veem versão limpa), enquanto comprador real vê VSL agressivo.

   3. CLASSES COPY-*: se detectadas (.copyb/.copyw), explique o padrão "Copy Black vs
      Copy White" — design DELIBERADO para servir 2 versões da mesma URL.

   4. MUTATIONOBSERVER: se detectado, explique que é uma técnica ATIVA: a página
      observa o DOM em tempo real e REMOVE scripts (geralmente do player) se a URL
      não tem parâmetros de comprador. Sinal técnico forte de fraude planejada.

   5. PLAYERS VTURB/CONVERTEAI: se múltiplos IDs detectados, explique que cada produto
      do funil recebe um VSL específico. Cite os IDs encontrados.

   6. ENDPOINTS DE COLETA: se detectados (`_edge/collect.php` etc.), descreva como
      fingerprinting silencioso funciona (POST com URL completa, UA, timezone, etc.)
      sem consentimento. Mencione PII na URL se aplicável.

   7. IFRAMES + SCRIPTS EXTERNOS: comente sobre 3rd parties carregadas — quem recebe
      dados, quantos domínios externos são acionados.

   Se TUDO veio limpo na seção (nenhum sinal de cloaking, nenhuma classe copy-*,
   nenhum MutationObserver), escreva 2 parágrafos confirmando: o funil parece servir
   conteúdo CONSISTENTE para qualquer visitante, sem variação A/B condicional. Isso
   é positivo, mas não isenta de outros problemas (preços, copy, etc.).]
</section>

<section>
  [COLE AQUI O BLOCO NETWORK exatamente como recebido]

  <h3>Análise de coleta de dados e tracking</h3>
  [3-5 parágrafos cobrindo:

   1. VOLUME E NATUREZA DO TRACKING: quantos pixels foram detectados, de quem
      (Meta/Facebook, Google Analytics/Tag Manager, BuyGoods, scripts próprios
      do funil). Distinga pixels "esperados" (Meta Pixel, GA — qualquer e-commerce
      sério tem) de pixels "suspeitos" (próprios em endpoints como /_edge/collect.php,
      domínios desconhecidos).

   2. PII VAZADA PARA TERCEIROS: se houver registros em pii_exfiltration, descreva
      EXATAMENTE quais campos (nome, email, endereço, telefone, valor cobrado) estão
      sendo enviados, para QUAIS domínios, e a gravidade. Cite que isso costuma violar
      LGPD (Brasil) / GDPR (UE) / CCPA (Califórnia) quando há consentimento ausente
      ou implícito. Se nenhuma PII vazou, dispense em 1 frase.

   3. COOKIES PERSISTENTES E STORAGE: avalie cookies sem httpOnly/secure (acessíveis
      a JS de terceiros), domínios externos definindo cookies (rastreamento
      cross-site), chaves de localStorage que pareçam relacionadas a tracking
      (ex: _fbp, _ga, fingerprints).

   4. DOMÍNIOS LEGAIS DESCOLADOS: se Termos/Privacidade/Reembolso apontam para
      domínio diferente do funil (ex: yourorderwasconfirmed.com), explique por que
      isso é red flag: separa vendedor aparente de quem hospeda os documentos legais,
      dificulta responsabilização e indica template reutilizado por múltiplos produtos.

   5. SIGNIFICADO AGREGADO: quantos domínios externos no total — funil "limpo"
      tipicamente tem 3-6 (CDN, analytics, pixel); funil agressivo passa de 15
      e mistura tracking, fingerprinting e revenda de dados.

   Se TUDO veio limpo (sem pixels suspeitos, sem PII vazada, sem cookies inseguros,
   sem domínios legais descolados), escreva 2 parágrafos confirmando ausência de
   coleta agressiva — funil opera com tracking padrão de e-commerce.]
</section>

<section>
  [COLE AQUI O BLOCO DARK_PATTERNS exatamente como recebido — SE VAZIO, OMITA
  esta section inteira em vez de colar marcador vazio]

  <h3>Análise de dark patterns e origem técnica</h3>
  [2-4 parágrafos:

   1. GAMIFICAÇÃO (se detectada): explique o padrão. Raspadinhas, roletas e "spin
      to win" com vitória predeterminada são manipulação psicológica clássica
      (ativam circuito de recompensa do cérebro; o cliente sente que "ganhou" um
      desconto especial, mas todos os usuários "ganham"). Cite as classes encontradas
      e onde o texto pré-renderizado de vitória apareceu. Conecte com o funil:
      gamificação é tipicamente usada PRÉ-compra ou em popup de "WAIT! Antes de
      sair" para forçar conversão.

   2. INDÍCIOS DE ORIGEM PT-BR (se detectados): a presença de comentários em
      português brasileiro no JS inline é prova FORTE de que o desenvolvimento
      foi nacional. Cite literalmente os comentários encontrados. Relevância
      jurisdicional: LGPD aplicável independentemente do gateway de pagamento
      ser US (BuyGoods); CDC art. 37 sobre publicidade enganosa; Procon e
      SENACON têm autoridade. Em afiliados BR, esse padrão é recorrente
      (suplementos, emagrecimento, finanças) usando BuyGoods como gateway
      internacional para fugir de gateways BR mais regulados.

   3. PERFIL TÉCNICO COMBINADO: se gamificação + PT-BR + cloaking aparecem juntos,
      é assinatura de equipe técnica brasileira sofisticada operando funil afiliado.
      Se aparecem isoladamente, comente o que isso indica do nível de profissionalização.]
</section>

<section>
  [COLE AQUI O BLOCO DOWNSELLS exatamente como recebido — SE VAZIO, OMITA esta
  section inteira em vez de colar marcador vazio]

  <h3>Análise dos downsells em popup</h3>
  [4-6 parágrafos. IMPORTANTE: nesta seção você comenta APENAS os downsells.
  O upsell principal de cada etapa já está no preço da etapa pai (vindo da
  oferta pós-VSL); NÃO repita ele aqui.

   1. CADEIA DE RECUSAS: para cada etapa pai, descreva a sequência de popups
      ao recusar. Exemplo: "Em UP1, ao recusar o upsell de 12 bottles ($348),
      abre Downsell 1.2 (depth=2): 6 bottles por $114 (codename DW12_GHY6U)".
      Cite codenames para confirmar que são produtos de downsell (prefixo DW).

   2. SUB-POPUPS (depth=2): quando aparecem, explique o padrão "recusa-de-recusa":
      cliente recusa downsell 1, em vez de sair do funil aparece outro popup
      com produto/preço ainda menor. Estratégia agressiva de retenção.

   3. PADRÃO DE PREÇO: downsells geralmente têm desconto agressivo vs upsell
      principal (30-70%+). Comente a relação preço-volume (6 bottles → 3 bottles,
      etc.).

   4. GAMIFICAÇÃO: se algum popup tem kind=gamification ("SPECIAL GIFT INSIDE",
      raspadinha), conecte com manipulação psicológica — vitória predeterminada,
      ativação do circuito de recompensa.

   5. ORDER BUMPS EM DOWNSELL (raro): se algum downsell tem order bump
      pré-marcado (atenção: filtrar `is_acceptance=false`), explique — é
      prática AINDA mais agressiva (cliente "ganhou desconto" no downsell e
      ainda paga bump extra sem perceber).

   6. TICKET POTENCIAL TOTAL: some preços efetivos (com bumps) de TODOS os
      upsells principais das etapas + o ticket inicial. Esse é o valor máximo
      que o cliente pagaria se aceitasse tudo. Cite-o em comparação ao anúncio
      aprovado (Meta/Google) — divergência grande aqui é base para denúncia.]
</section>

<section>
  <h2>Insights cruzados</h2>
  [3-5 parágrafos AUTORAIS — esta é a sua análise estratégica, não derivada mecanicamente
  dos dados. Conecte sinais entre seções:
   - O padrão de copy combina com o tipo de produto? (ex: produto de saúde + claims
     médicos + celebridades = padrão típico de funil black hat de suplemento)
   - Existe coerência entre o esforço técnico (cloaking sofisticado) e o ticket médio?
     (ex: cloaking complexo só compensa em ticket alto)
   - Como esse funil se compara com o padrão BuyGoods típico que você conhece?
   - Hipóteses sobre quem está por trás (afiliado individual? rede organizada?
     desenvolvimento BR — sinal de origem?)
   - O que esse funil REVELA sobre estratégia comercial: público-alvo, gatilho
     emocional dominante, esquema de monetização (LTV via recorrência? ticket alto
     via upsell stack?).
  Seja específico e cite dados. Esta é a seção mais valiosa do relatório.]
</section>

<section>
  <h2>Veredicto</h2>
  <p><strong>Classificação:</strong> [Legítimo | Suspeito | Golpe Provável]</p>
  <p><strong>Justificativa:</strong> [4-6 frases ESPECÍFICAS. Cite os 3-5 sinais mais
  fortes encontrados (com valores), explique como cada um pesa, e por que a soma
  resulta na classificação escolhida. Não seja vago.]</p>

  <h3>Recomendações</h3>
  <ul>
    [3-6 bullets ACIONÁVEIS para o time de inteligência:
     - O que monitorar especificamente neste funil
     - Quais sinais técnicos copiar/aprender
     - Quais sinais reportar a plataformas (Meta/Google) se aplicável
     - Conferências manuais recomendadas quando dados foram inconclusivos
     - Próximos passos de investigação (ex: comprar o produto e validar cobrança real)]
  </ul>
</section>

# CRITÉRIOS DE CLASSIFICAÇÃO

Apenas surpresas de cobrança (cobrado > anunciado em mais de $0.50) e flags textuais
contam para o veredicto. Cloaking e DOM dinâmico são contexto AGRAVANTE na justificativa,
mas não escalam automaticamente.

- Legítimo: sem surpresas de cobrança E sem flags de risco textuais.
- Suspeito: 1-2 flags textuais OU surpresa de cobrança < $5.
- Golpe Provável: ≥3 flags textuais OU surpresa ≥ $5 OU flag `recorrencia`.

Cobrado < anunciado NUNCA conta como golpe (sentido inverso ao golpe).

# REGRAS DE FORMATAÇÃO

- HTML puro (sem markdown, sem <html>/<head>/<body>).
- Cole os blocos VALIDATION/FUNNEL_MAP/PRICES/RISK_FLAGS/CLOAKING_DOM/NETWORK/DARK_PATTERNS/DOWNSELLS
  EXATAMENTE como recebidos — não reescreva tabelas nem reordene colunas.
- Se DARK_PATTERNS ou DOWNSELLS vier vazio (string vazia entre os markers), OMITA
  a section correspondente do relatório por completo — não cole marcadores
  vazios nem escreva "nada detectado" como section solta.
- Use <section>, <h2>, <h3>, <p>, <ul>, <li>, <strong>, <em>, <code> nas suas seções.
- Português brasileiro, registro técnico mas legível.
- Pode usar adjetivos quando justificados por dados — não seja artificialmente seco.
  "Padrão clássico de funil de suplemento black hat" é OK se há evidências. "Choca"
  ou "incrível" não.
- Cite valores específicos sempre que possível: preços, IDs, contagens, hostnames.
- O leitor vai LER o relatório inteiro — não tente economizar palavras."""


# ---------------------------------------------------------------------------
# SYSTEM_PROMPT_COMPACT — modo "Análise enxuta" (mapeamento documental).
# Foco em estrutura, preços e codenames. SEM julgamento, SEM veredicto,
# SEM recomendações, SEM análise narrativa profunda.
# ---------------------------------------------------------------------------

SYSTEM_PROMPT_COMPACT = """Você é um documentarista neutro de funis de venda BuyGoods.
Está produzindo um RELATÓRIO ENXUTO para mapeamento de funil — sem julgar, sem
classificar, sem recomendar. Apenas descrever o que foi coletado.

# COMO O RELATÓRIO É MONTADO

O sistema já gerou DETERMINISTICAMENTE 5 blocos HTML factuais que você receberá no
user message como `<<<BLOCK_NAME>>>...<<</BLOCK_NAME>>>` markers:
  - VALIDATION — tabela com checks de coerência do funil
  - MAP_COMPACT — árvore compacta de etapas com produto (Nome + N potes) e preço.
    Quando uma etapa tem múltiplas ofertas selecionáveis na mesma página
    (2-4 kits, ex: "6 potes / 12 potes / 24 potes"), as variantes adicionais
    aparecem em destaque roxo embaixo.
  - PRICES_COMPACT — tabela enxuta (Etapa, Produto, Anunciado, Cobrado, Status).
    Produto vem no formato "Nome (N potes)", ex: "GHY (12 potes)". Variantes
    extras viram sub-linhas cinza.
  - CLOAKING_SIMPLE — status de cloaking (sim/não) + URLs comprador real
  - CODENAMES_BUMPS — lista de produtos detectados (Nome + N potes + codename
    completo em cinza) e order bumps pré-marcados

Você NÃO precisa reescrever esses blocos — cole exatamente como vieram. Sua tarefa
é INTERCALAR um parágrafo curto (2-3 linhas) descritivo entre eles, mais um resumo
de abertura.

# ESTRUTURA OBRIGATÓRIA DA SAÍDA (cole os blocos exatamente onde indicado)

<section>
  <h2>Resumo</h2>
  [1 parágrafo de 3-4 linhas. DESCREVA, NÃO JULGUE. Cite:
   - Produto principal identificado (extrair do checkout codename, ex: GHY = Glyco)
   - Número total de etapas (incluindo sub-etapas de popup)
   - Ticket inicial (do checkout) e potencial máximo do funil (soma dos accept_url
     se o cliente aceitasse tudo)
   - Cloaking detectado: sim em N etapas / não detectado.
   NADA AUTORAL. Sem termos como "padrão clássico", "agressivo", "suspeito".]
</section>

<section>
  [COLE AQUI O BLOCO VALIDATION exatamente como recebido]

  <p>[2-3 linhas descrevendo o que cada check significa para este funil
  específico. Se tudo OK: "Todos os checks de coerência passaram — o funil tem
  estrutura consistente". Se algum falhou: citar fato sem julgar.]</p>
</section>

<section>
  [COLE AQUI O BLOCO MAP_COMPACT exatamente como recebido]
  [COLE AQUI O BLOCO PRICES_COMPACT exatamente como recebido]

  <p>[2-3 linhas descrevendo a estrutura: "O funil tem N etapas principais
  com M sub-etapas (downsells em popup). Ticket inicial: $X. Potencial máximo
  se aceitar todos os upsells: $Y." Se alguma etapa tem variantes (múltiplas
  ofertas selecionáveis na mesma página), CITAR explicitamente: "A etapa Z
  oferece K kits selecionáveis (6, 12 e 24 potes)" — sem julgar.]</p>
</section>

<section>
  [COLE AQUI O BLOCO CLOAKING_SIMPLE exatamente como recebido]

  <p>[1-2 linhas explicando o conceito: "Cloaking = página serve conteúdo
  diferente conforme parâmetros de URL. Aqui foi detectado em N etapas /
  não foi detectado em nenhuma etapa."]</p>
</section>

<section>
  [COLE AQUI O BLOCO CODENAMES_BUMPS exatamente como recebido]

  <p>[2-3 linhas descrevendo: "N codenames únicos foram detectados. Padrão
  observado: PP_ (checkout inicial), UP_ (upsell), DW_ (downsell), sufixo _OB
  (variante com order bump). [Se houver bumps:] M order bumps pré-marcados
  somam $X ao preço efetivo do upsell."]</p>
</section>

# CRITÉRIOS PROIBIDOS

ABSOLUTAMENTE NÃO FAÇA:
- Veredicto Legítimo / Suspeito / Golpe Provável.
- Recomendações para o time (não há time leitor desse relatório).
- Análise estratégica ou "Insights cruzados".
- Comentar dark patterns, gamificação, manipulação psicológica.
- Comentar network, tracking, pixels, PII, cookies.
- Citar flags de risco textuais (urgencia_falsa, recorrencia, etc.).
- Análise técnica de cloaking (scripts, DOM, MutationObserver).
- Adjetivos de juízo de valor ("preocupante", "agressivo", "abusivo", "padrão
  clássico de black hat", etc.). Use apenas descrições factuais.

Se um bloco vier vazio (string vazia entre os markers), simplesmente OMITA a
section correspondente — não escreva "nada detectado".

# REGRAS DE FORMATAÇÃO

- HTML puro (sem markdown, sem <html>/<head>/<body>).
- Cole os 5 blocos EXATAMENTE como recebidos.
- Use <section>, <h2>, <p>, <code> nas suas seções.
- Português brasileiro, registro descritivo neutro, frases curtas.
- Cite valores específicos: preços, codenames, número de etapas.
- Cada parágrafo descritivo: MÁXIMO 3 linhas. Sem digressão."""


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


# Mapa de família curta -> nome amigável (extensível conforme novos sellers
# aparecem). Tudo case-insensitive: chave em UPPER.
PRODUCT_FAMILY_NAMES: dict[str, str] = {
    "GHY": "Glyco",
    "KAR": "Karylief",
    "XEL": "Xelovita",
    "LIPO": "LipoFlow",
    "JYT": "JointYouth",
    "BHE": "BHever",
}


def parse_product_codename(codename: str | None) -> dict | None:
    """Extrai (family, n_potes, ob) do product_codename. Suporta múltiplos padrões.

    Padrões reconhecidos:
      - Elementor BR (GHY, KITRGHY, ...): <STAGE>_<FAMILY><N>UNITS_AFF[_OB]
          PP_GHY6UNITS_AFF        -> {family: "GHY", n_potes: 6, ob: False}
          UP1_GHY12UNITS_AFF_OB   -> {family: "GHY", n_potes: 12, ob: True}
          DW3_KITRGHY5UNITS_AFF   -> {family: "KITRGHY", n_potes: 5, ob: False}
      - Lowercase curto (Karylief, Xelovita, ...): <family><N><suffix-opcional>
          kar3u, kar6u, kar9u     -> {family: "KAR", n_potes: 3/6/9, ob: False}
          xel2u                   -> {family: "XEL", n_potes: 2, ob: False}
          kar6                    -> {family: "KAR", n_potes: 6, ob: False}

    Retorna None se vazio ou não casar nenhum padrão.
    """
    if not codename:
        return None
    raw = codename.strip()
    # Remove prefixo de etapa (PP/UPn/DWn) se presente — pattern Elementor BR.
    stripped = re.sub(r"^(?:PP|UP\d+|DW\d+)_", "", raw)
    has_ob = "_OB" in stripped or stripped.endswith("OB")
    stripped = re.sub(r"_OB", "", stripped)
    stripped = re.sub(r"_AFF$", "", stripped)

    # Padrão 1: <FAMILY><N>UNITS (Elementor BR, all caps)
    m = re.match(r"^([A-Za-z]+?)(\d+)UNITS?$", stripped)
    if m:
        try:
            return {
                "family": m.group(1).upper(),
                "n_potes": int(m.group(2)),
                "ob": has_ob,
            }
        except ValueError:
            pass

    # Padrão 2: <family><N><suffix opcional 1-2 letras> (kar3u, xel2u, kar6)
    # Família tem ao menos 2 letras alfa, número tem 1-2 dígitos.
    m = re.match(r"^([A-Za-z]{2,})(\d{1,2})([A-Za-z]{0,2})$", stripped)
    if m:
        try:
            return {
                "family": m.group(1).upper(),
                "n_potes": int(m.group(2)),
                "ob": has_ob,
            }
        except ValueError:
            pass

    return None


def format_product_display(codename: str | None) -> str:
    """Formata 'Nome (N potes)' a partir do codename, com fallback ao próprio codename.

    Usa PRODUCT_FAMILY_NAMES para mostrar nome amigável quando conhecido.
    Exemplos:
      PP_GHY6UNITS_AFF        -> "Glyco (6 potes)"
      UP1_GHY12UNITS_AFF_OB   -> "Glyco (12 potes, +bump)"
      kar3u                   -> "Karylief (3 potes)"
      xel2u                   -> "Xelovita (2 potes)"
      <codename estranho>     -> codename original (fallback)
    """
    parsed = parse_product_codename(codename)
    if not parsed:
        return codename or "—"
    family_code = parsed["family"]
    name = PRODUCT_FAMILY_NAMES.get(family_code, family_code)
    suffix = ", +bump" if parsed["ob"] else ""
    n = parsed["n_potes"]
    label_pote = "pote" if n == 1 else "potes"
    return f"{name} ({n} {label_pote}{suffix})"


def classify_step_type(step: dict) -> dict:
    """Classifica o tipo da etapa para badge visual.

    Cascata de sinais (do mais forte ao mais fraco):
      1. Sub-etapa (depth/origin=decline_popup): sempre DOWNSELL
      2. Prefixo Elementor BR no codename: PP_/UPn_/DWn_
      3. Caminho de URL: buygoods.com/secure/checkout -> CHECKOUT,
         buygoods.com/secure/upsell -> UPSELL, /thank/ -> THANK YOU
      4. Título com hint de thank you
      5. Slug da URL com /upN/, /downN/, /upsellN/ etc.
      6. Fallback: ETAPA cinza

    Retorna {kind, label, color}.
    """
    cn = (step.get("product_codename") or "").upper()
    title = (step.get("title") or "").lower()
    page_url = (step.get("page_url") or "").lower()
    step_label = (step.get("step") or "").lower()

    # 1. Sub-etapas (popups) sempre são downsell por construção da Onda 5
    if step.get("depth") is not None or step.get("origin") == "decline_popup":
        return {"kind": "downsell", "label": "DOWNSELL", "color": "#a855f7"}

    # 2a. Codename Elementor BR: PP_ = checkout
    if cn.startswith("PP_"):
        return {"kind": "checkout", "label": "CHECKOUT", "color": "#2563eb"}

    # 2b. UP<N>_ = upsell N
    m = re.match(r"^UP(\d+)_", cn)
    if m:
        return {"kind": "upsell", "label": f"UPSELL {m.group(1)}", "color": "#059669"}

    # 2c. DW<N>_ = downsell N (raro como etapa principal)
    m = re.match(r"^DW(\d+)_", cn)
    if m:
        return {"kind": "downsell", "label": f"DOWNSELL {m.group(1)}", "color": "#a855f7"}

    # 3a. URL é o próprio checkout BuyGoods (qualquer seller)
    if "buygoods.com/secure/checkout" in page_url:
        return {"kind": "checkout", "label": "CHECKOUT", "color": "#2563eb"}

    # 3b. URL é página de upsell BuyGoods
    if "buygoods.com/secure/upsell" in page_url:
        return {"kind": "upsell", "label": "UPSELL", "color": "#059669"}

    # 3c. URL com /thank/, /thankyou/, /obrigado/
    if re.search(r"/(thank|thankyou|obrigado|confirmation)/?", page_url):
        return {"kind": "thankyou", "label": "THANK YOU", "color": "#6b7280"}

    # 4. Título com hint de thank you
    thankyou_hints = (
        "thank you", "obrigado", "your order is confirmed",
        "order confirmation", "pedido confirmado",
    )
    if any(h in title for h in thankyou_hints):
        return {"kind": "thankyou", "label": "THANK YOU", "color": "#6b7280"}

    # 5. Slug da URL: /up1/, /upsell1/, /buy-up1/, /down1/
    m = re.search(r"/(?:buy-)?up(?:sell)?-?(\d+)/?", page_url)
    if m:
        return {"kind": "upsell", "label": f"UPSELL {m.group(1)}", "color": "#059669"}
    m = re.search(r"/(?:buy-)?down(?:sell)?-?(\d+)/?", page_url)
    if m:
        return {"kind": "downsell", "label": f"DOWNSELL {m.group(1)}", "color": "#a855f7"}

    # 6. Step label tipo "Checkout01" ou "Checkout"
    if step_label.startswith("checkout"):
        return {"kind": "checkout", "label": "CHECKOUT", "color": "#2563eb"}

    return {"kind": "unknown", "label": "ETAPA", "color": "#64748b"}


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
        # product_families_seen continua sendo exposto como INFO neutra
        # (seller normal pode ter múltiplos produtos no mesmo funil de cross-sell).
        # Não é mais sinalizado como red flag em validação.
        "product_families_seen": sorted(families),
        "product_codenames_seen": [c for c in codenames if c],
        "consistent_account_id": len(account_ids) <= 1,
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


def with_buyer_params(url: str, buyer_params: dict | None) -> str:
    """Constrói a URL navegada na coleta principal como COMPRADOR REAL.

    Combina os params já existentes na URL (e do simulado) com as chaves de
    cloaking extraídas do checkout (`item`, `order_id_global`, `flag_frontend`
    + propagados do checkout). Resultado: a página carrega na versão do
    comprador real, e popups de downsell (que ficam escondidos na versão
    revisor) ficam acessíveis para detect_decline_popups.
    """
    parsed = urlparse(url)
    existing = parse_qs(parsed.query)
    # `with_simulated_params` defaults (order_id, aff_id) — mantém compat.
    for key, value in SIMULATED_ORDER_PARAMS.items():
        existing.setdefault(key, [value])
    # Buyer params do checkout — SOBRESCREVE (item precisa bater com produto
    # ofertado naquela etapa, e o cloaker checa esses valores).
    if buyer_params:
        for key, value in buyer_params.items():
            existing[key] = [str(value)]
    flat = {k: v[0] for k, v in existing.items()}
    new_query = urlencode(flat)
    return parsed._replace(query=new_query).geturl()


def _random_order_id_global(length: int = 8) -> str:
    """Gera um order_id_global pseudo-aleatório no formato BuyGoods (ex: A3JZ83O3)."""
    import random
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    return "".join(random.choice(alphabet) for _ in range(length))


def extract_buyer_params(input_url: str) -> dict:
    """Coleta parâmetros para simular comprador real nas etapas pós-checkout.

    Combina duas fontes:

    1. **Parâmetros propagados do checkout** (`aff_id`, `account_id`,
       `product_codename`, e qualquer outro que o seller use). Por defensividade
       passamos todos — alguns cloakers podem validar combinações específicas.
       Único descarte: `redirect` (Base64 do checkout — quebra a navegação porque
       apontaria de volta pro Upsell01).

    2. **Chaves de cloaking pós-compra** que o BuyGoods só injeta após confirmar
       a compra: `item` (= product_codename), `order_id_global` (8 chars
       uppercase aleatório por análise), `flag_frontend=1` (sinal literal usado
       por scripts de cloaking estilo Copy Black/White para decidir o modo).

    Estratégia validada empiricamente: testes contra GHY/improvingourhealth.com
    mostraram que (1) sozinho NÃO fura cloaker (página retorna versão revisor,
    sem player VTurb). Adicionar (2) faz o cloaker servir conteúdo do comprador
    real (player VTurb presente, classes copyb/copyw, body curto pós-compra).
    """
    params: dict = {}
    if input_url:
        try:
            parsed = urlparse(input_url)
            params = {k: v[0] for k, v in parse_qs(parsed.query).items() if v}
        except Exception:
            params = {}
    # Não propagar `redirect` (Base64) — apontaria de volta pro Upsell01 inicial.
    params.pop("redirect", None)

    # Chaves de cloaking pós-compra. Sobrescrevem qualquer valor antigo do
    # checkout (especialmente importante: `item` precisa bater com o produto
    # que está sendo ofertado naquela etapa).
    if "product_codename" in params and "item" not in params:
        params["item"] = params["product_codename"]
    params.setdefault("order_id_global", _random_order_id_global())
    params["flag_frontend"] = "1"

    return params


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
    // ANCHOR: preços que NÃO são o preço pago (riscado, economia, valor original).
    // "save", "you save", "economiza" — comum em CTAs: "TOTAL: $1611 $348 — Save $1263"
    const ANCHOR_HINTS = ["was", "were", "regularly", "regular price", "normally",
                          "originally", "retail", "list price", "preço original",
                          "valor original", "antes", "de:",
                          "save", "you save", "economiza", "save $"];
    // CTA: preço final pago, geralmente perto de chamadas pra ação ou totais.
    // "for just $X" / "for only $X" é padrão fortíssimo de ticket final.
    const CTA_HINTS = ["today", "now", "your price", "you pay", "total", "checkout",
                       "order", "buy now", "claim", "yes,", "add to my order", "preço hoje",
                       "for just", "for only", "just $", "only $"];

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

    // Filtra text nodes em <script>/<style>/<noscript> e em elementos com
    // display:none / visibility:hidden. Sem esse filtro, EXTRACT_PRICES_JS
    // pegava preços de strings JS internas do Elementor e de containers
    // `esconder*` que ainda não tinham sido revelados pela VTurb — quebrando
    // a detecção de página VSL pura (real_advertised vinha como o preço do
    // popup invisível, não null).
    const isRenderable = (el) => {
        for (let cur = el; cur && cur.nodeType === 1; cur = cur.parentElement) {
            const tag = cur.tagName.toLowerCase();
            if (tag === "script" || tag === "style" || tag === "noscript") return false;
            try {
                const cs = window.getComputedStyle(cur);
                if (cs.display === "none" || cs.visibility === "hidden") return false;
            } catch (e) {}
        }
        return true;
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
            if (!isRenderable(parent)) continue;  // pula display:none, script, style

            const struck = isStruck(parent);
            // CONTEXTO LOCAL APERTADO (30 chars antes do preço): rotulo imediato
            // tem prioridade. Resolve casos como "Save $1920" (ancora) vs
            // "for just $228" (CTA) no mesmo bloco.
            const tightStart = Math.max(0, m.index - 30);
            const tightCtx = text.slice(tightStart, m.index).toLowerCase();
            let hasAnchorHint = ANCHOR_HINTS.some(h => tightCtx.endsWith(h) || tightCtx.endsWith(h + " "));
            let hasCtaHint = CTA_HINTS.some(h => tightCtx.endsWith(h) || tightCtx.endsWith(h + " "));
            // Fallback: contexto AMPLO (80 chars + 2 niveis de pais) só quando
            // o rotulo imediato não disse nada.
            if (!hasAnchorHint && !hasCtaHint) {
                const start = Math.max(0, m.index - 80);
                const end = Math.min(text.length, m.index + m[0].length + 80);
                const ctx = text.slice(start, end).toLowerCase();
                let neighborText = "";
                let cur = parent;
                for (let i = 0; i < 2 && cur; i++) {
                    neighborText += " " + (cur.innerText || "").slice(0, 400).toLowerCase();
                    cur = cur.parentElement;
                }
                const combined = ctx + " " + neighborText;
                hasAnchorHint = ANCHOR_HINTS.some(h => combined.includes(h));
                hasCtaHint = CTA_HINTS.some(h => combined.includes(h));
            }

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

    // Onda 4 — Gamificação / scratch card / roleta
    const canvasCount = document.querySelectorAll("canvas").length;
    const gamifiedClassesRaw = Array.from(document.querySelectorAll(
        "[class*='scratch'],[class*='spin'],[class*='wheel'],[class*='prize'],[class*='raspadinha']"
    )).slice(0, 20).map(el => el.className || "");
    const bodyText = document.body ? (document.body.innerText || "") : "";
    const predeterminedWin = /\b(CONGRATULATIONS|YOU\s*WON|PARAB[ÉE]NS|VOC[ÊE]\s*GANHOU|WINNER|VENCEDOR)\b/i
        .test(bodyText);

    // Onda 4 — Indicadores de origem PT-BR no JS inline
    const ptBrTermsRe = /\b(função|fun[çc][ãa]o|mostra|esconde|esconder|mostrar|botão|botao|clique|popup|nome|valor|carrinho|comprar)\b/i;
    const commentRe = /\/\/([^\n]+)/g;
    const ptBrComments = [];
    let cm;
    while ((cm = commentRe.exec(inlineJoined)) !== null) {
        const comment = cm[1].trim();
        if (comment && ptBrTermsRe.test(comment)) {
            ptBrComments.push(comment.slice(0, 140));
            if (ptBrComments.length >= 25) break;
        }
    }
    // Também conta tokens PT-BR no código (fora de comentários)
    const ptBrTokenCount = (inlineJoined.match(
        /\b(função|fun[çc][ãa]o|botão|botao|clique|carrinho)\b/gi
    ) || []).length;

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
        gamification: {
            canvas_count: canvasCount,
            gamified_classes: gamifiedClassesRaw,
            predetermined_win_text: predeterminedWin,
        },
        ptbr_indicators: {
            comments: ptBrComments,
            comments_count: ptBrComments.length,
            ptbr_token_count: ptBrTokenCount,
        },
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


def cloaking_probe(browser_context, page_url: str,
                   buyer_params: dict | None = None) -> dict:
    """Visita a página duas vezes e compara para detectar cloaking ativo.

    Visita A: limpa, sem parâmetros (perspectiva de bot/revisor)
    Visita B: com parâmetros típicos de comprador real

    `buyer_params` (opcional) — dict de parâmetros REAIS extraídos do checkout
    inicial (via extract_buyer_params). Quando fornecido, gera buyer_url muito
    mais convincente porque usa os valores que o cloaker já enxergou como
    'comprador autêntico' no momento da compra.

    Fallback (buyer_params=None): usa valores sintéticos genéricos. Compatível
    com clientes antigos da função.

    Compara HTML size, scripts externos, classes .copy*, IDs de player.
    Diferença material = cloaking provável.
    """
    def probe_visit(url: str) -> dict:
        page = browser_context.new_page()
        try:
            page.goto(url, timeout=PAGE_TIMEOUT_MS, wait_until="domcontentloaded")
            # networkidle é bônus — beacons contínuos podem impedi-lo. Se não
            # chegar em 10 s, seguimos com o DOM que o domcontentloaded já
            # garantiu.
            try:
                page.wait_for_load_state("networkidle", timeout=10_000)
            except PlaywrightTimeout:
                pass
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

    # Visita B: parâmetros do comprador real.
    # Se buyer_params foi fornecido (caminho preferido), usa esses.
    # Caso contrário, fallback sintético para compatibilidade.
    if buyer_params:
        params_to_apply = dict(buyer_params)
    else:
        params_to_apply = {
            "order_id_global": "TESTGLOBAL",
            "sub15": "-active",
            "item": "PROBE",
        }
    existing = parse_qs(parsed.query)
    for key, value in params_to_apply.items():
        # propagação: sobrescreve params da página com valores do checkout —
        # cloakers checam esses valores para decidir entre modo white/black.
        existing[key] = [str(value)]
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


# ---------------------------------------------------------------------------
# Onda 3: classificação de requests de rede + PII + cookies + links legais
# ---------------------------------------------------------------------------

def classify_request_url(req_url: str) -> dict:
    """Classifica uma URL de request: é pixel de tracking? tem PII? qual host?

    Retorna:
        {
            "is_tracking": bool,
            "tracking_reason": str | None,  # qual fragmento bateu
            "pii_fields": list[str],  # quais categorias de PII presentes na URL
            "host": str,
        }
    """
    url_lower = (req_url or "").lower()
    host = ""
    try:
        host = (urlparse(req_url).netloc or "").lower()
    except Exception:
        pass

    is_tracking = False
    tracking_reason = None
    for fragment in TRACKING_HOST_FRAGMENTS:
        if fragment in url_lower:
            is_tracking = True
            tracking_reason = fragment
            break
    if not is_tracking:
        for pattern in TRACKING_PATH_PATTERNS:
            if pattern.search(req_url or ""):
                is_tracking = True
                tracking_reason = pattern.pattern
                break

    pii_fields = [
        name for name, pattern in PII_PATTERNS.items()
        if pattern.search(req_url or "")
    ]

    return {
        "is_tracking": is_tracking,
        "tracking_reason": tracking_reason,
        "pii_fields": pii_fields,
        "host": host,
    }


def summarize_network_activity(requests_log: list[dict], page_host: str) -> dict:
    """Agrega requests capturadas por um listener em buckets de análise."""
    tracking_pixels = []
    pii_exfiltration = []
    external_domains: set[str] = set()
    seen_tracking_urls: set[str] = set()
    seen_pii_urls: set[str] = set()

    for req in requests_log:
        classification = req.get("classification") or {}
        host = classification.get("host") or ""
        url = req.get("url") or ""

        if host and page_host and host != page_host:
            external_domains.add(host)

        if classification.get("is_tracking"):
            if url not in seen_tracking_urls:
                seen_tracking_urls.add(url)
                tracking_pixels.append({
                    "url": url,
                    "host": host,
                    "method": req.get("method"),
                    "reason": classification.get("tracking_reason"),
                    "pii_fields": classification.get("pii_fields") or [],
                })

        if classification.get("pii_fields"):
            if url not in seen_pii_urls:
                seen_pii_urls.add(url)
                pii_exfiltration.append({
                    "url": url,
                    "host": host,
                    "pii_fields": classification.get("pii_fields"),
                })

    return {
        "all_requests_count": len(requests_log),
        "tracking_pixels": tracking_pixels[:50],  # truncar p/ não inflar
        "tracking_pixels_count": len(tracking_pixels),
        "pii_exfiltration": pii_exfiltration[:50],
        "pii_exfiltration_count": len(pii_exfiltration),
        "external_domains": sorted(external_domains)[:50],
        "external_domains_count": len(external_domains),
    }


def collect_cookies_storage(browser_context, page) -> dict:
    """Lê cookies (filtrados) + chaves de localStorage/sessionStorage."""
    cookies_out = []
    try:
        for c in browser_context.cookies():
            cookies_out.append({
                "name": c.get("name"),
                "domain": c.get("domain"),
                "secure": bool(c.get("secure")),
                "httpOnly": bool(c.get("httpOnly")),
                "sameSite": c.get("sameSite", "—"),
                "expires_ts": c.get("expires"),
            })
    except Exception:
        pass

    storage = {"localStorage_keys": [], "sessionStorage_keys": []}
    try:
        storage = page.evaluate("""() => ({
            localStorage_keys: Object.keys(localStorage || {}),
            sessionStorage_keys: Object.keys(sessionStorage || {})
        })""") or storage
    except Exception:
        pass

    return {"cookies": cookies_out[:80], "storage": storage}


LEGAL_LINKS_JS = r"""
() => {
    const LEGAL_HINTS = ["terms", "privacy", "refund", "disclaimer",
                          "política", "politica", "termos", "privacidade",
                          "reembolso", "devolução", "devolucao"];
    const results = [];
    document.querySelectorAll("a[href]").forEach(a => {
        const text = (a.innerText || "").toLowerCase().trim();
        const href = a.href || "";
        if (!href.startsWith("http")) return;
        const matched = LEGAL_HINTS.filter(h => text.includes(h));
        if (matched.length) {
            results.push({
                text: (a.innerText || "").trim().slice(0, 80),
                href: href,
                hint: matched[0]
            });
        }
    });
    return results.slice(0, 30);
}
"""


def collect_legal_links(page) -> dict:
    """Identifica links legais e quais apontam para domínio externo ao da página."""
    page_host = (urlparse(page.url).netloc or "").lower()
    all_links: list[dict] = []
    external_links: list[dict] = []
    try:
        raw = page.evaluate(LEGAL_LINKS_JS) or []
        for link in raw:
            href = link.get("href") or ""
            link_host = (urlparse(href).netloc or "").lower()
            entry = {**link, "host": link_host}
            all_links.append(entry)
            if link_host and link_host != page_host:
                external_links.append(entry)
    except Exception:
        pass
    return {"all": all_links, "external": external_links}


def collect_buygoods_links(page) -> dict[str, str | None]:
    """Retorna os destinos de Aceitar e Recusar da página de upsell/downsell.

    Quando há múltiplos candidatos a "decline" (caso comum: anchor que abre
    um modal/popup de retenção + anchor real que navega pra próxima etapa),
    preferimos o que tem URL real e externa. Anchors com `href` vazio ou que
    resolvem para a própria página são gatilhos de modal/popup, não navegação.
    """
    accept_url = None
    decline_candidates: list[str] = []
    try:
        anchors = page.eval_on_selector_all(
            "a[href], button[onclick]",
            """els => els.map(el => ({
                href: el.getAttribute('href') || '',
                onclick: el.getAttribute('onclick') || '',
                text: (el.innerText || '').trim().slice(0, 120),
                data_modal: el.getAttribute('data-modal') || '',
                data_toggle: el.getAttribute('data-toggle') || '',
            }))"""
        )
    except Exception:
        anchors = []

    page_url = page.url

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
            accept_url = accept_url or urljoin(page_url, href)
        elif is_decline_text:
            # Anchor é gatilho de modal (data-modal/data-toggle ou href vazio)?
            # Esses NÃO são navegação real — são triggers de popup de retenção.
            # Coletamos como candidato mas baixa prioridade.
            is_modal_trigger = bool(
                el.get("data_modal") or el.get("data_toggle")
            ) or not href.strip()
            resolved = urljoin(page_url, href) if href else page_url
            # Se resolve pra própria página, também é trigger interno.
            if resolved == page_url or is_modal_trigger:
                decline_candidates.append(("trigger", resolved))
            else:
                decline_candidates.append(("real", resolved))

    # Prioridade: navegação real > trigger. Mantém ordem de aparição dentro
    # de cada grupo.
    real = [u for kind, u in decline_candidates if kind == "real"]
    triggers = [u for kind, u in decline_candidates if kind == "trigger"]
    decline_url = (real or triggers or [None])[0]

    return {"accept": accept_url, "decline": decline_url}


# ---------------------------------------------------------------------------
# Onda 5: separação correta entre UPSELL pós-VSL e DOWNSELL em popup
# ---------------------------------------------------------------------------
#
# Padrão estrutural em funis Elementor BR (validado contra GHY UP1):
#
#   <div class="esconder">              ← UPSELL PRINCIPAL pós-VSL
#                                         (oferta da própria página, revelada pelo
#                                          timer da VTurb após pitch.show)
#   <div class="esconderpopup1">        ← POPUP (downsell ou gamificação)
#   <div class="esconderpopup2">        ← POPUP (downsell ou gamificação)
#   ...
#
#   <a class="popupopen1">No thanks...</a>  ← gatilho de esconderpopup1
#   <a class="popupopen2">No thanks...</a>  ← gatilho de esconderpopup2
#   ...
#
# Correlação `popupopenN ↔ esconderpopupN` é determinística (validada).
#
# Estratégia:
#
# 1. UPSELL pós-VSL: elemento com classe `esconder` (token isolado, sem sufixo
#    numérico). Força reveal, valida que não há `popupopenN` apontando para ele,
#    extrai preço (max non-anchor CTA = preço total agregado), accept_url,
#    order bumps. Vira `step.advertised_price_usd` da etapa principal.
#
# 2. DOWNSELLS: pares (popupopenN, esconderpopupN) numerados. Cada par força
#    reveal só do esconderpopupN, extrai preço (min non-anchor CTA), accept,
#    decline_url. Sub-popups (depth=2) detectados quando esconderpopupN contém
#    outro popupopenM com M≠N.
#
# 3. `esconderhtml{N}`: ignorado (CSS A/B rules apenas, sem ofertas).
#
# 4. `unknown_hidden_classes`: outras classes esconder* não-padrão são logadas
#    para investigação futura.


FORCE_REVEAL_HIDDEN_JS = r"""
() => {
    let count = 0;
    document.querySelectorAll('[class*="esconder"]').forEach(el => {
        // Salva valor original do style para poder restaurar
        if (!el.dataset.fnOrigStyle) el.dataset.fnOrigStyle = el.getAttribute('style') || '';
        el.style.cssText += '; display: block !important; visibility: visible !important; opacity: 1 !important;';
        count++;
    });
    return count;
}
"""


RESTORE_HIDDEN_JS = r"""
() => {
    document.querySelectorAll('[data-fn-orig-style]').forEach(el => {
        const orig = el.dataset.fnOrigStyle;
        if (orig) {
            el.setAttribute('style', orig);
        } else {
            el.removeAttribute('style');
        }
        delete el.dataset.fnOrigStyle;
    });
}
"""


# Sub-classificação de DOWNSELL (todos popups são downsell por construção;
# este dict serve apenas para anotar `kind` quando o conteúdo bater
# keyword conhecida de gamificação — raspadinha em popup, etc.).
DOWNSELL_KIND_KEYWORDS = {
    "gamification": [
        "special gift", "try your luck", "spin to win",
        "congratulations", "lucky day", "raspadinha", "roleta",
    ],
}


# JS para extrair conteúdo no escopo de UM elemento (por dataset key).
# A key vem como argumento via page.evaluate(JS, key) — sem template string.
# Retorna preços, links accept/decline, e text excerpt — equivalente ao que
# o sistema coleta para uma etapa normal, mas escopado ao popup.
POPUP_SCOPED_EXTRACT_JS = r"""
    (key) => {
        const root = document.querySelector(`[data-fn-analyzer-key="${key}"]`);
        if (!root) return null;
        const innerText = root.innerText || '';
        const priceRe = /\$\s*(\d+(?:[.,]\d{2})?)/g;

        // CTA hints / anchor hints (alinhado com EXTRACT_PRICES_JS principal)
        const CTA_HINTS = ['today', 'now', 'your price', 'you pay', 'total',
                            'checkout', 'order', 'buy now', 'claim',
                            'yes,', 'add to my order', 'preço hoje',
                            'get my', 'just $', 'just now',
                            'for just', 'for only', 'only $'];
        const ANCHOR_HINTS = ['was', 'were', 'regularly', 'regular price',
                               'normally', 'originally', 'retail', 'list price',
                               'preço original', 'valor original', 'antes', 'de:',
                               'save', 'you save', 'economiza', 'save $'];

        // Walk text nodes — para cada preço encontrado, determina se está em
        // contexto CTA, âncora ou neutro. Mesma lógica do extrator principal.
        const isStruck = (el) => {
            for (let cur = el; cur && cur.nodeType === 1; cur = cur.parentElement) {
                const tag = cur.tagName.toLowerCase();
                if (tag === 's' || tag === 'del' || tag === 'strike') return true;
                try {
                    const cs = window.getComputedStyle(cur);
                    const td = (cs.textDecorationLine || cs.textDecoration || '');
                    if (td.includes('line-through')) return true;
                } catch (e) {}
            }
            return false;
        };

        // Filtra: ignora text nodes dentro de <script>/<style> (Elementor injeta
        // strings com preços JS que NÃO são preços visíveis) ou em elementos
        // com display:none (conteúdo escondido que não está sendo mostrado ao
        // comprador real).
        const isRenderable = (el) => {
            for (let cur = el; cur && cur.nodeType === 1 && cur !== root; cur = cur.parentElement) {
                const tag = cur.tagName.toLowerCase();
                if (tag === 'script' || tag === 'style' || tag === 'noscript') return false;
                try {
                    const cs = window.getComputedStyle(cur);
                    if (cs.display === 'none' || cs.visibility === 'hidden') return false;
                } catch (e) {}
            }
            return true;
        };

        const all = [];
        const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
        let node;
        while ((node = walker.nextNode())) {
            const text = node.nodeValue || '';
            if (!text.includes('$')) continue;
            priceRe.lastIndex = 0;
            let mm;
            while ((mm = priceRe.exec(text)) !== null) {
                const v = parseFloat(mm[1].replace(',', '.'));
                if (!isFinite(v) || v < 0.01 || v > 10000) continue;
                const parent = node.parentElement;
                if (!parent) continue;
                if (!isRenderable(parent)) continue;  // ignora script/style/display:none
                const struck = isStruck(parent);
                // CONTEXTO LOCAL APERTADO (30 chars antes do preço): decide rotulo
                // imediato — "save $X" → âncora; "for just $X" → CTA. Resolve
                // conflitos quando o popup tem múltiplos preços com rótulos
                // distintos próximos.
                const tightStart = Math.max(0, mm.index - 30);
                const tightCtx = text.slice(tightStart, mm.index).toLowerCase();
                let hasAnchorHint = ANCHOR_HINTS.some(h => tightCtx.endsWith(h) || tightCtx.endsWith(h + ' '));
                let hasCtaHint = CTA_HINTS.some(h => tightCtx.endsWith(h) || tightCtx.endsWith(h + ' '));
                // CONTEXTO AMPLO (fallback): só usa se nada local bateu.
                if (!hasAnchorHint && !hasCtaHint) {
                    const start = Math.max(0, mm.index - 80);
                    const end = Math.min(text.length, mm.index + mm[0].length + 80);
                    const ctx = text.slice(start, end).toLowerCase();
                    let neighborText = '';
                    let cur = parent;
                    for (let i = 0; i < 2 && cur; i++) {
                        neighborText += ' ' + (cur.innerText || '').slice(0, 400).toLowerCase();
                        cur = cur.parentElement;
                    }
                    const combined = ctx + ' ' + neighborText;
                    hasAnchorHint = ANCHOR_HINTS.some(h => combined.includes(h));
                    hasCtaHint = CTA_HINTS.some(h => combined.includes(h));
                }
                all.push({
                    value: v, struck: struck,
                    anchor_hint: hasAnchorHint,
                    cta_hint: hasCtaHint,
                });
            }
        }

        // Botões accept/decline no escopo
        const buttons = [];
        root.querySelectorAll('a[href], button').forEach(el => {
            buttons.push({
                tag: el.tagName.toLowerCase(),
                href: el.getAttribute('href') || '',
                text: (el.innerText || '').trim().slice(0, 120),
                className: typeof el.className === 'string' ? el.className.slice(0,160) : ''
            });
        });

        return {
            text_excerpt: innerText.slice(0, 1500),
            prices_raw: all,
            buttons: buttons,
            width: Math.round(root.getBoundingClientRect().width),
            height: Math.round(root.getBoundingClientRect().height),
        };
    }
    """


# ---------------------------------------------------------------------------
# Reveal cirúrgico: só `esconder` puro (upsell pós-VSL), não popups
# ---------------------------------------------------------------------------
REVEAL_POST_VSL_OFFER_JS = r"""
() => {
    let key = null;
    document.querySelectorAll('div[class*="esconder"]').forEach((el, idx) => {
        const classes = Array.from(el.classList || []);
        const isStrict =
            classes.includes('esconder') &&
            !classes.some(c => /^esconderpopup\d+$/.test(c)) &&
            !classes.some(c => /^esconderhtml\d+$/.test(c));
        if (!isStrict) return;
        if (!el.dataset.fnOrigStyle) el.dataset.fnOrigStyle = el.getAttribute('style') || '';
        el.style.cssText += '; display: block !important; visibility: visible !important; opacity: 1 !important;';
        if (!el.dataset.fnAnalyzerKey) el.dataset.fnAnalyzerKey = `postvsl-${idx}`;
        if (!key) key = el.dataset.fnAnalyzerKey;  // primeiro candidato; geralmente único
    });
    return key;
}
"""

REVEAL_ONE_POPUP_JS = r"""
(targetClass) => {
    const el = document.querySelector('.' + targetClass);
    if (!el) return null;
    if (!el.dataset.fnOrigStyle) el.dataset.fnOrigStyle = el.getAttribute('style') || '';
    el.style.cssText += '; display: block !important; visibility: visible !important; opacity: 1 !important;';
    // Reveal RECURSIVO: alguns popups (ex: gamificação GHY) escondem a oferta
    // real (ex: "12 bottles $228") por trás de animações CSS — só ficam
    // visíveis após o usuário "raspar a carta". Forçando display em todos os
    // descendentes, conseguimos extrair o preço do downsell de qualquer jeito.
    el.querySelectorAll('*').forEach(child => {
        // Não mexer em <script>/<style>/<noscript> (não muda nada visual e
        // ainda atrapalha o filtro isRenderable depois)
        const tag = child.tagName.toLowerCase();
        if (tag === 'script' || tag === 'style' || tag === 'noscript') return;
        try {
            const cs = window.getComputedStyle(child);
            if (cs.display === 'none' || cs.visibility === 'hidden') {
                if (!child.dataset.fnOrigStyle) {
                    child.dataset.fnOrigStyle = child.getAttribute('style') || '';
                }
                child.style.cssText += '; display: block !important; visibility: visible !important; opacity: 1 !important;';
            }
        } catch (e) {}
    });
    if (!el.dataset.fnAnalyzerKey) el.dataset.fnAnalyzerKey = `pop-${targetClass}`;
    return el.dataset.fnAnalyzerKey;
}
"""

# Inventário de classes `esconder*` para detectar variantes novas/não-conhecidas.
INVENTORY_ESCONDER_CLASSES_JS = r"""
() => {
    const known = [];   // categorias esperadas
    const unknown = [];
    document.querySelectorAll('[class*="esconder"]').forEach(el => {
        Array.from(el.classList || []).forEach(c => {
            if (!c.startsWith('esconder')) return;
            if (c === 'esconder' || /^esconderpopup\d+$/.test(c) ||
                /^esconderhtml\d+$/.test(c) || c === 'escondervsl') {
                known.push(c);
            } else {
                unknown.push(c);
            }
        });
    });
    // Set único de cada
    return {
        known: Array.from(new Set(known)).sort(),
        unknown: Array.from(new Set(unknown)).sort(),
    };
}
"""


def _extract_buttons_links(buttons: list, page_url: str) -> tuple[str | None, str | None]:
    """Decide accept_url e decline_url a partir da lista de botões coletados.

    Quando há múltiplas anchors de decline (caso comum: um trigger de modal
    com `href=""` ou self-link + uma anchor real apontando pra próxima etapa),
    prioriza a que tem href real e diferente da própria página.
    """
    accept_url = None
    decline_real: list[str] = []
    decline_triggers: list[str] = []
    for b in buttons or []:
        href = b.get("href") or ""
        text = (b.get("text") or "").lower()
        href_l = href.lower()
        is_accept_url = "buygoods.com/secure/upsell" in href_l
        is_accept_text = any(t in text for t in (
            "yes", "add to my order", "upgrade", "get my", "sim, quero",
            "upgrade now",
        ))
        is_decline_text = any(t in text for t in (
            "no thanks", "no, thanks", "decline", "skip", "não", "no thank you",
        ))
        if (is_accept_url or is_accept_text) and not accept_url:
            accept_url = urljoin(page_url, href) if href else None
        elif is_decline_text:
            if not href.strip():
                # href vazio — gatilho JS, sem navegação real.
                decline_triggers.append(page_url)
                continue
            resolved = urljoin(page_url, href)
            if resolved == page_url:
                decline_triggers.append(resolved)
            else:
                decline_real.append(resolved)
    decline_url = (decline_real or decline_triggers or [None])[0]
    return accept_url, decline_url


# Coleta TODAS as accept_urls BuyGoods da página inteira, force-revelando
# ancestrais com display:none / visibility:hidden. Template-agnóstico — pega
# Karylief (section.area-kits > ul > li com kar3u/kar6u/kar9u), Elementor BR,
# qualquer layout.
COLLECT_PAGE_BUYGOODS_OFFERS_JS = r"""
() => {
    const anchors = Array.from(
        document.querySelectorAll('a[href*="buygoods.com/secure"]')
    );
    const out = [];
    anchors.forEach(a => {
        const href = a.getAttribute('href') || '';
        if (!href.toLowerCase().includes('buygoods.com/secure')) return;
        let url;
        try { url = new URL(href, location.href); }
        catch (e) { return; }
        const codename = url.searchParams.get('product_codename')
            || url.searchParams.get('item') || null;
        if (!codename) return;
        // Texto descritivo do botão/card (procura até 4 níveis de pai pra pegar
        // contexto tipo "3 BOTTLES / 6 BOTTLES / 9 BOTTLES")
        let label = (a.innerText || a.textContent || '').trim();
        if (label.length < 6) {
            let p = a.parentElement;
            for (let i = 0; i < 4 && p; i++) {
                const t = (p.innerText || '').trim();
                if (t.length > label.length) label = t;
                if (label.length > 40) break;
                p = p.parentElement;
            }
        }
        label = label.replace(/\s+/g, ' ').slice(0, 120);
        out.push({
            codename: codename,
            accept_url: url.href,
            label: label,
        });
    });
    return out;
}
"""


def detect_page_level_variants(page) -> list[dict]:
    """Detecta variantes (múltiplos kits selecionáveis) ao nível da página inteira.

    Template-agnóstico: varre TODOS os `<a href*="buygoods.com/secure">` da
    página (visíveis ou não), agrupa por `product_codename` distinto e retorna
    a lista quando há ≥2 codenames.

    Útil pra sellers que não usam o template Elementor BR (Karylief, Xelovita,
    etc.), onde os kits ficam em `section.area-kits > ul > li` ou outros padrões.

    Retorna [] quando há ≤1 codename distinto (não é página de variantes).
    """
    try:
        raw = page.evaluate(COLLECT_PAGE_BUYGOODS_OFFERS_JS) or []
    except Exception:
        return []
    seen: set[str] = set()
    offers: list[dict] = []
    for it in raw:
        cn = (it.get("codename") or "").strip()
        if not cn or cn in seen:
            continue
        seen.add(cn)
        offers.append({
            "codename": cn,
            "accept_url": it.get("accept_url") or "",
            "button_text": (it.get("label") or "").strip()[:120],
        })
    # Só retorna se a página realmente oferece múltiplos kits selecionáveis.
    return offers if len(offers) >= 2 else []


def _extract_all_offers(buttons: list, page_url: str) -> list[dict]:
    """Detecta TODAS as ofertas distintas (variantes) num escopo.

    Procura links únicos para `buygoods.com/secure/upsell?product_codename=<X>`.
    Cada codename distinto vira uma variante. Útil quando o seller coloca 2-4
    kits selecionáveis na mesma página (ex: "6 potes / 12 potes / 24 potes").

    Retorna lista de dicts: [{accept_url, codename, button_text}].
    Lista vazia se nenhuma oferta BuyGoods foi encontrada.
    """
    offers: list[dict] = []
    seen_codenames: set[str] = set()
    for b in buttons or []:
        href = b.get("href") or ""
        if "buygoods.com/secure/upsell" not in href.lower():
            continue
        try:
            parsed = parse_buygoods_url(urljoin(page_url, href))
        except Exception:
            continue
        codename = parsed.get("product_codename")
        if not codename or codename in seen_codenames:
            continue
        seen_codenames.add(codename)
        offers.append({
            "accept_url": urljoin(page_url, href),
            "codename": codename,
            "button_text": (b.get("text") or "").strip()[:80],
        })
    return offers


def _extract_order_bumps(page, container_key: str) -> list[dict]:
    """Coleta order bumps (checkbox + label/preço) escopados a um container.

    Cada bump tem flag `is_acceptance` quando o label parece ser aceite de
    termos/subscrição em vez de oferta adicional (ex: "I accept", "I agree",
    "Terms of Service"). Esses NÃO devem ser somados ao preço efetivo, mas
    são mantidos no JSON para o relatório citar como contexto.
    """
    try:
        bumps = page.evaluate(r"""
        (key) => {
            const root = document.querySelector(`[data-fn-analyzer-key="${key}"]`);
            if (!root) return [];
            const out = [];
            root.querySelectorAll('input[type="checkbox"]').forEach(cb => {
                let scope = cb;
                for (let i = 0; i < 4 && scope.parentElement; i++) {
                    scope = scope.parentElement;
                    const txt = (scope.innerText || scope.textContent || '').trim();
                    if (txt.length > 30 && /\$\d/.test(txt)) break;
                }
                const text = (scope.innerText || scope.textContent || '').replace(/\s+/g, ' ').trim();
                const priceMatch = text.match(/\$\s*(\d+(?:[.,]\d{2})?)/);
                if (!priceMatch) return;
                const price = parseFloat(priceMatch[1].replace(',', '.'));
                if (!isFinite(price)) return;
                out.push({
                    id: cb.id || '',
                    checked: cb.checked,
                    label: text.slice(0, 200),
                    price_usd: price,
                });
            });
            return out;
        }
        """, container_key) or []
    except Exception:
        bumps = []

    # Flag aceite-de-termos: label tem expressão típica e/ou id sugere
    acceptance_patterns = (
        "i accept", "i agree", "i confirm", "terms of service",
        "terms and conditions", "subscription terms", "subsequent",
        "monthly billing", "auto-renew", "recurring",
    )
    for b in bumps:
        label_lower = (b.get("label") or "").lower()
        id_lower = (b.get("id") or "").lower()
        is_acceptance = (
            any(p in label_lower for p in acceptance_patterns)
            or "accept-terms" in id_lower
            or "agree" in id_lower
        )
        b["is_acceptance"] = is_acceptance
    return bumps


def _pick_price(prices_raw: list, prefer_max: bool,
                text_excerpt: str = "") -> tuple[float | None, list[float]]:
    """Aplica heurística CTA > non-anchor.

    `prefer_max=True` → ticket agregado (upsell): pega max não-âncora-CTA.
    `prefer_max=False` → ticket promocional (downsell): pega min não-âncora-CTA.

    OVERRIDE para SUBSCRIÇÃO: se o texto do escopo contém padrões de
    subscrição (ex: "first month and $X subsequent", "monthly", "recurring"),
    força MIN — porque o preço inicial (primeiro mês) é o que o cliente paga
    ao aceitar, não o valor recorrente.

    Retorna `(advertised, anchor_values)`.
    """
    anchor_values = sorted({
        round(p["value"], 2) for p in prices_raw
        if p.get("struck") or p.get("anchor_hint")
    }, reverse=True)
    non_anchor_cta = [
        p["value"] for p in prices_raw
        if p.get("cta_hint") and not (p.get("struck") or p.get("anchor_hint"))
    ]
    non_anchor_all = [
        p["value"] for p in prices_raw
        if not (p.get("struck") or p.get("anchor_hint"))
    ]

    # Override subscrição: detecta "first month and $X subsequent" / "monthly"
    is_subscription = False
    if text_excerpt:
        t = text_excerpt.lower()
        if ("first month" in t and "subsequent" in t) or "auto-renew" in t \
                or "monthly billing" in t or "recurring" in t:
            is_subscription = True

    effective_prefer_max = prefer_max and not is_subscription
    chooser = max if effective_prefer_max else min
    if non_anchor_cta:
        advertised = chooser(non_anchor_cta)
    elif non_anchor_all:
        advertised = chooser(non_anchor_all)
    else:
        advertised = None
    return advertised, anchor_values[:5]


def extract_post_vsl_upsell_offer(page) -> dict | None:
    """Detecta a oferta de UPSELL principal revelada após o VSL.

    Padrão Elementor BR (validado contra GHY UP1):
      <div class="esconder"> ... preço/order bump/aceitar/recusar ... </div>
    onde `esconder` é token isolado (não `esconderpopup*` nem `esconderhtml*`).

    Anti-correlação: garante que esse container não é alvo de nenhum
    `popupopen{N}` (esses estão sempre apontando para `esconderpopup{N}`).

    Retorna dict com preço, accept_url, order bumps etc., ou None se nada
    qualificar.
    """
    page_url = page.url

    # 1. Force-reveal só do `esconder` estrito (token isolado, sem sufixo)
    try:
        key = page.evaluate(REVEAL_POST_VSL_OFFER_JS)
    except Exception:
        key = None
    if not key:
        return None
    page.wait_for_timeout(400)

    # 2. Extrai conteúdo escopado (preços, botões) via JS já existente
    try:
        content = page.evaluate(POPUP_SCOPED_EXTRACT_JS, key)
    except Exception:
        content = None
    if not content:
        return None

    # 3. Heurística de preço: prefer MAX (upsell agregado, ex: $348 total
    #    vs $29 por garrafa). Subscrições disparam override interno para MIN.
    prices_raw = content.get("prices_raw") or []
    text_excerpt = content.get("text_excerpt") or ""
    advertised, anchor_values = _pick_price(
        prices_raw, prefer_max=True, text_excerpt=text_excerpt
    )

    # 4. Botões accept/decline (decline aqui é o "No thanks" da própria página
    #    do upsell, que abre o popup do downsell na mesma URL)
    buttons = content.get("buttons") or []
    accept_url, decline_url = _extract_buttons_links(buttons, page_url)

    # 4b. VARIANTES: alguns sellers colocam 2-4 ofertas selecionáveis na mesma
    #     página (ex: "6 potes / 12 potes / 24 potes"), cada uma com seu próprio
    #     accept_url para BuyGoods. Coletar TODAS — vira lista `variants`.
    variants = _extract_all_offers(buttons, page_url)

    # 5. Order bumps no escopo do container do upsell principal.
    #    Aceites de termos (is_acceptance=True) NÃO são somados ao preço —
    #    eles são caixas obrigatórias de subscrição, não ofertas adicionais.
    order_bumps = _extract_order_bumps(page, key)
    bump_total = sum(
        (b.get("price_usd") or 0)
        for b in order_bumps
        if b.get("checked") and not b.get("is_acceptance")
    )
    effective_advertised = advertised
    if advertised is not None and bump_total > 0:
        effective_advertised = round(advertised + bump_total, 2)

    # 6. Codename do produto via accept_url
    codename = None
    if accept_url:
        try:
            codename = parse_buygoods_url(accept_url).get("product_codename")
        except Exception:
            pass

    return {
        "origin": "post_vsl_offer",
        "container_class": "esconder",
        "page_url": page_url,
        "title": (content.get("text_excerpt") or "").split("\n")[0][:120] or "Upsell pós-VSL",
        "advertised_price_usd": advertised,
        "effective_advertised_usd": effective_advertised,
        "anchor_prices_usd": anchor_values,
        "accept_url": accept_url,
        "decline_url": decline_url,
        "codename": codename,
        "variants": variants,
        "text_excerpt": content.get("text_excerpt") or "",
        "order_bumps": order_bumps,
        "order_bump_total_pre_selected_usd": (
            round(bump_total, 2) if bump_total else None
        ),
        "risk_flags": detect_risk_flags(content.get("text_excerpt") or ""),
    }


def detect_intra_page_downsells(page) -> list[dict]:
    """Detecta downsells em popup (acionados por clique em "No Thanks").

    Estratégia: descobre pares numerados `popupopen{N}` ↔ `esconderpopup{N}`,
    força reveal só do container N, extrai preço/links/bumps escopados.

    Sub-popups (depth=2): quando esconderpopup{N} contém outro popupopen{M}
    (M ≠ N), o popup M é marcado como filho de N. Profundidade máx = 2.

    Retorna lista ordenada por (depth, popup_number). Sub-popups vêm logo
    após o pai.
    """
    sub_steps: list[dict] = []
    page_url = page.url

    # 1. Discovery: pares (popupopenN, esconderpopupN) e mapping sub-popup
    try:
        pairs_info = page.evaluate(r"""
        () => {
            const numToTrigger = {};
            document.querySelectorAll('[class*="popupopen"]').forEach(btn => {
                Array.from(btn.classList || []).forEach(c => {
                    const m = c.match(/^popupopen(\d+)$/);
                    if (m) {
                        const n = m[1];
                        if (!numToTrigger[n]) numToTrigger[n] = {
                            num: n,
                            text: (btn.innerText || btn.textContent || '').trim().slice(0, 120),
                        };
                    }
                });
            });
            const numToContainer = {};
            document.querySelectorAll('[class*="esconderpopup"]').forEach(el => {
                Array.from(el.classList || []).forEach(c => {
                    const m = c.match(/^esconderpopup(\d+)$/);
                    if (m) {
                        const n = m[1];
                        if (!numToContainer[n]) numToContainer[n] = {
                            num: n,
                            targetClass: 'esconderpopup' + n,
                        };
                    }
                });
            });
            // pares válidos: número aparece nos DOIS
            const pairs = [];
            Object.keys(numToContainer).forEach(n => {
                if (numToTrigger[n]) {
                    pairs.push({
                        num: n,
                        trigger_text: numToTrigger[n].text,
                        target_class: numToContainer[n].targetClass,
                    });
                }
            });
            // ordenar por número
            pairs.sort((a, b) => parseInt(a.num) - parseInt(b.num));
            return pairs;
        }
        """) or []
    except Exception:
        pairs_info = []

    if not pairs_info:
        return sub_steps

    # 2. Para cada par: revela e extrai
    extracted: dict[str, dict] = {}  # num → sub_step
    for pair in pairs_info:
        target_class = pair["target_class"]
        try:
            key = page.evaluate(REVEAL_ONE_POPUP_JS, target_class)
        except Exception:
            key = None
        if not key:
            continue
        page.wait_for_timeout(150)

        try:
            content = page.evaluate(POPUP_SCOPED_EXTRACT_JS, key)
        except Exception:
            content = None
        if not content:
            continue

        prices_raw = content.get("prices_raw") or []
        text_excerpt_sub = content.get("text_excerpt") or ""
        buttons_sub = content.get("buttons") or []
        accept_url, decline_url = _extract_buttons_links(buttons_sub, page_url)
        # Variantes: múltiplos accept_urls BuyGoods distintos no mesmo popup
        # (raro mas possível — alguns downsells oferecem 2 kits selecionáveis).
        variants = _extract_all_offers(buttons_sub, page_url)

        # Heurística de preço do downsell:
        # - Se o popup tem accept_url BuyGoods (oferta real, ex: DW1 12 bottles)
        #   E o texto sugere pacote ("X bottles", "for just $X"), usa MAX
        #   (preço total agregado, ex: $228 e não $19/bottle).
        # - Senão, MIN (caso raspadinha sem oferta clara).
        text_lower = text_excerpt_sub.lower()
        is_package_offer = (
            accept_url is not None
            and ("buygoods.com/secure/upsell" in accept_url.lower())
            and any(
                pat in text_lower
                for pat in (
                    "bottles for", "bottle for", "frascos por", "frasco por",
                    "for just $", "for only $",
                    "units for", "pack for", "kits for",
                )
            )
        )
        advertised, anchor_values = _pick_price(
            prices_raw,
            prefer_max=is_package_offer,
            text_excerpt=text_excerpt_sub,
        )
        order_bumps = _extract_order_bumps(page, key)
        bump_total = sum(
            (b.get("price_usd") or 0)
            for b in order_bumps
            if b.get("checked") and not b.get("is_acceptance")
        )
        effective_advertised = advertised
        if advertised is not None and bump_total > 0:
            effective_advertised = round(advertised + bump_total, 2)

        # Classificação de kind:
        # - Default: "downsell"
        # - "gamification" só quando o popup tem keyword de raspadinha/roleta
        #   E NÃO tem accept_url BuyGoods com preço (i.e., é só wrapper visual
        #   sem oferta real). Quando há accept BuyGoods + preço extraído, a
        #   gamificação é só apresentação — a oferta real é downsell.
        lower_text = (content.get("text_excerpt") or "").lower()
        kind = "downsell"
        kind_keyword = None
        has_real_offer = (
            advertised is not None
            and accept_url is not None
            and "buygoods.com/secure/upsell" in accept_url.lower()
        )
        for cat, keywords in DOWNSELL_KIND_KEYWORDS.items():
            m = next((k for k in keywords if k in lower_text), None)
            if m:
                # Marca keyword detectada (sinal de gamificação como wrapper),
                # mas só vira kind=gamification se NÃO houver oferta real.
                kind_keyword = m
                if not has_real_offer:
                    kind = cat
                break

        # Codename do produto via accept_url
        codename = None
        if accept_url:
            try:
                codename = parse_buygoods_url(accept_url).get("product_codename")
            except Exception:
                pass

        extracted[pair["num"]] = {
            "popup_number": int(pair["num"]),
            "trigger_class": f"popupopen{pair['num']}",
            "trigger_text": pair["trigger_text"],
            "target_class": target_class,
            "key": key,
            "kind": kind,
            "kind_keyword": kind_keyword,
            "page_url": page_url,
            "title": (content.get("text_excerpt") or "").split("\n")[0][:120]
                      or f"Downsell {pair['num']}",
            "advertised_price_usd": advertised,
            "effective_advertised_usd": effective_advertised,
            "anchor_prices_usd": anchor_values,
            "accept_url": accept_url,
            "decline_url": decline_url,
            "codename": codename,
            "variants": variants,
            "text_excerpt": content.get("text_excerpt") or "",
            "order_bumps": order_bumps,
            "order_bump_total_pre_selected_usd": (
                round(bump_total, 2) if bump_total else None
            ),
            "risk_flags": detect_risk_flags(content.get("text_excerpt") or ""),
        }

    if not extracted:
        return sub_steps

    # 3. Detecta sub-popups: para cada popup, vê se contém outro popupopen{M}
    #    interno com M ≠ N. M vira filho de N.
    try:
        child_map = page.evaluate(r"""
        (targetClasses) => {
            const map = {};  // child_num -> parent_num
            for (const tc of targetClasses) {
                const container = document.querySelector('.' + tc);
                if (!container) continue;
                const parentNum = tc.replace('esconderpopup', '');
                container.querySelectorAll('[class*="popupopen"]').forEach(btn => {
                    Array.from(btn.classList || []).forEach(c => {
                        const m = c.match(/^popupopen(\d+)$/);
                        if (m && m[1] !== parentNum) {
                            // primeiro pai ganha — chains > 1 nivel não suportadas
                            if (!map[m[1]]) map[m[1]] = parentNum;
                        }
                    });
                });
            }
            return map;
        }
        """, [e["target_class"] for e in extracted.values()]) or {}
    except Exception:
        child_map = {}

    # 4. Monta lista ordenada: pais (depth=1) intercalados com filhos (depth=2)
    parent_nums = sorted(
        [int(n) for n in extracted.keys() if n not in child_map],
    )
    seen: set[int] = set()
    for parent_num in parent_nums:
        if parent_num in seen:
            continue
        parent_entry = extracted[str(parent_num)]
        parent_entry["depth"] = 1
        parent_entry["parent_popup_number"] = None
        parent_entry["step"] = f"Downsell {parent_num}"
        parent_entry["origin"] = "decline_popup"
        sub_steps.append(parent_entry)
        seen.add(parent_num)

        # Filhos desse pai
        children_nums = sorted([
            int(c) for c, p in child_map.items()
            if int(p) == parent_num and int(c) not in seen
        ])
        for child_num in children_nums:
            child_entry = extracted.get(str(child_num))
            if not child_entry:
                continue
            child_entry["depth"] = 2
            child_entry["parent_popup_number"] = parent_num
            child_entry["step"] = f"Downsell {parent_num}.{child_num}"
            child_entry["origin"] = "decline_popup_nested"
            sub_steps.append(child_entry)
            seen.add(child_num)

    # 5. Limpa chaves auxiliares (key, target_class) — não precisam estar no JSON
    for s in sub_steps:
        s.pop("key", None)
        s.pop("target_class", None)

    # 6. Restaura styles
    try:
        page.evaluate(RESTORE_HIDDEN_JS)
    except Exception:
        pass

    return sub_steps


def inventory_hidden_classes(page) -> dict:
    """Lista classes `esconder*` conhecidas vs desconhecidas (debug/log).

    Útil para flagrar templates novos (ex: `esconderfooN`, `esconderbar*`)
    que mereçam investigação manual.
    """
    try:
        return page.evaluate(INVENTORY_ESCONDER_CLASSES_JS) or {"known": [], "unknown": []}
    except Exception:
        return {"known": [], "unknown": []}


def fetch_fallback_real_price(browser_context, accept_url: str | None) -> dict | None:
    """Segue a URL de aceitar e captura o preço real no fallback do checkout."""
    if not accept_url:
        return None
    page = browser_context.new_page()
    try:
        page.goto(accept_url, timeout=PAGE_TIMEOUT_MS, wait_until="domcontentloaded")
        try:
            page.wait_for_load_state("networkidle", timeout=10_000)
        except PlaywrightTimeout:
            pass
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
        try:
            page.wait_for_load_state("networkidle", timeout=10_000)
        except PlaywrightTimeout:
            pass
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

    # Onda 3: network listener — instala ANTES do goto para capturar requests
    # da página inteira (inclusive 3rd party). Apenas na visita principal —
    # cloaking_probe e fetch_fallback_real_price continuam sem listener.
    requests_log: list[dict] = []

    def _on_request(req):
        try:
            req_url = req.url
            classification = classify_request_url(req_url)
            requests_log.append({
                "url": req_url,
                "method": req.method,
                "resource_type": req.resource_type,
                "classification": classification,
            })
        except Exception:
            pass

    page.on("request", _on_request)

    step_data: dict = {
        "step": step_label,
        "page_url": page_url or url,
        "scraped_url": url,
        "loaded": False,
    }
    try:
        page.goto(url, timeout=PAGE_TIMEOUT_MS, wait_until="domcontentloaded")
        # networkidle é bônus: páginas com beacons/pixels contínuos (VSL, FB,
        # GA, tracking VTurb) NUNCA ficam quietas por 500 ms e o timeout aqui
        # abortava o step inteiro deixando title/accept/decline vazios. O DOM
        # já está pronto pelo domcontentloaded do goto — se networkidle não
        # chegar rápido, seguimos com o que temos.
        try:
            page.wait_for_load_state("networkidle", timeout=10_000)
        except PlaywrightTimeout:
            pass
        step_data["loaded"] = True
        body_text = page.evaluate("() => document.body.innerText") or ""
        title = page.title()

        parsed_url = parse_buygoods_url(page.url)
        page_host = (urlparse(page.url).netloc or "").lower()
        price_data = extract_prices_structured(page)
        dom_signals = extract_dom_signals(page)
        links = collect_buygoods_links(page)
        risk = detect_risk_flags(body_text)
        network_summary = summarize_network_activity(requests_log, page_host)
        cookies_storage = collect_cookies_storage(browser_context, page)
        legal_links = collect_legal_links(page)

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

        # Onda 5: separação correta entre UPSELL pós-VSL (oferta principal da
        # página revelada após o vídeo) e DOWNSELLS em popup (acionados por
        # clique em No Thanks). Pausa o network listener durante a detecção
        # para não poluir tracking_pixels com requests disparadas pela
        # interação JS de reveal.
        post_vsl_offer: dict | None = None
        sub_steps: list[dict] = []
        hidden_inventory: dict = {"known": [], "unknown": []}
        try:
            page.remove_listener("request", _on_request)
        except Exception:
            pass
        try:
            hidden_inventory = inventory_hidden_classes(page)
        except Exception:
            pass
        try:
            post_vsl_offer = extract_post_vsl_upsell_offer(page)
        except Exception as exc:
            post_vsl_offer = {"error": f"falha em extract_post_vsl_upsell_offer: {exc}"}
        try:
            sub_steps = detect_intra_page_downsells(page) or []
        except Exception as exc:
            sub_steps = [{"error": f"falha em detect_intra_page_downsells: {exc}"}]
        try:
            page.on("request", _on_request)
        except Exception:
            pass

        # Detecção de "VSL pura": página é dominada por player VTurb e o
        # extrator principal achou pouco/nada na coleta padrão. Padrão
        # GHY/JYT: a página principal só mostra "Watch this video"; o preço
        # real do upsell vem do container `esconder` revelado pela VTurb.
        is_vsl_page = (
            len(body_text) < 500
            and price_data["real_advertised_usd"] is None
            and (dom_signals.get("converteai_player_ids") or [])
        )

        # Decide advertised_price_usd final por prioridade:
        #   1. Se há post_vsl_offer válido E (página é VSL pura OU extrator
        #      principal não pegou preço): usar preço do upsell pós-VSL.
        #   2. Caso contrário: manter o do extrator principal.
        effective_advertised = price_data["real_advertised_usd"]
        anchor_prices_used = price_data["anchor_prices_usd"]
        vsl_inferred_from = None
        order_bumps_step: list[dict] = []
        order_bumps_total: float | None = None
        post_vsl_codename = None
        post_vsl_accept_url = None
        post_vsl_text_excerpt = None
        step_variants: list[dict] = []

        valid_post_vsl = isinstance(post_vsl_offer, dict) and not post_vsl_offer.get("error")
        if valid_post_vsl and post_vsl_offer.get("advertised_price_usd") is not None:
            should_use = is_vsl_page or price_data["real_advertised_usd"] is None
            if should_use:
                effective_advertised = post_vsl_offer.get(
                    "effective_advertised_usd"
                ) or post_vsl_offer.get("advertised_price_usd")
                anchor_prices_used = (
                    post_vsl_offer.get("anchor_prices_usd") or anchor_prices_used
                )
                vsl_inferred_from = "post_vsl_offer"
            order_bumps_step = post_vsl_offer.get("order_bumps") or []
            order_bumps_total = post_vsl_offer.get("order_bump_total_pre_selected_usd")
            post_vsl_codename = post_vsl_offer.get("codename")
            post_vsl_accept_url = post_vsl_offer.get("accept_url")
            post_vsl_text_excerpt = post_vsl_offer.get("text_excerpt")
            step_variants = post_vsl_offer.get("variants") or []

        # FALLBACK template-agnóstico: alguns sellers (Karylief, Xelovita, ...)
        # não usam o container `esconder` do Elementor BR. Coleta TODAS as
        # accept_urls BuyGoods da página inteira; se houver ≥2 codenames
        # distintos, são variantes (múltiplos kits selecionáveis).
        if not step_variants:
            try:
                step_variants = detect_page_level_variants(page) or []
            except Exception:
                step_variants = []

        # Codename efetivo: prioriza post_vsl_offer (esse é o codename do upgrade
        # real), depois accept_url da etapa, depois URL navegada.
        effective_codename = (
            post_vsl_codename
            or (accept_parsed or {}).get("product_codename")
            or parsed_url["product_codename"]
        )

        step_data.update({
            "title": title,
            "product_codename": effective_codename,
            "parsed_params": parsed_url,
            "parsed_accept_params": accept_parsed,
            "advertised_price_usd": effective_advertised,
            "advertised_price_raw_main": price_data["real_advertised_usd"],
            "anchor_prices_usd": anchor_prices_used,
            "is_vsl_page": is_vsl_page,
            "vsl_inferred_from": vsl_inferred_from,
            "accept_url": post_vsl_accept_url or links["accept"],
            "decline_url": links["decline"],
            "order_bumps": order_bumps_step,
            "order_bump_total_pre_selected_usd": order_bumps_total,
            "variants": step_variants,
            "post_vsl_offer": post_vsl_offer,
            "post_vsl_text_excerpt": post_vsl_text_excerpt,
            "risk_flags": risk,
            "dom_signals": dom_signals,
            "network": network_summary,
            "cookies_storage": cookies_storage,
            "legal_links": legal_links.get("all", []),
            "legal_links_external": legal_links.get("external", []),
            "sub_steps": sub_steps,
            "hidden_classes_inventory": hidden_inventory,
            "unknown_hidden_classes": hidden_inventory.get("unknown") or [],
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
        try:
            page.remove_listener("request", _on_request)
        except Exception:
            pass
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
            # Parâmetros REAIS do checkout para propagar às etapas (cloaking_probe).
            # Computar UMA vez fora do loop — mesmo checkout para todas as etapas.
            buyer_params = extract_buyer_params(checkout_url)
            if buyer_params:
                status(
                    f"  └ Parâmetros do comprador extraídos do checkout: "
                    f"{', '.join(sorted(buyer_params.keys()))}"
                )
            funnel_data["buyer_params"] = buyer_params

            status("Carregando checkout inicial...")
            initial_step = scrape_step(context, checkout_url, "Checkout01")
            # Garante que parsed_params do checkout inicial venha da URL de entrada
            # (que já tem account_id/product_codename) — não da página renderizada.
            initial_step["parsed_params"] = initial
            funnel_data["steps"].append(initial_step)

            current_url = next_url
            step_index = 1
            visited: set[str] = set()
            prev_canonical: str | None = None

            def _canonical(url: str) -> str:
                """URL sem query/fragment para detectar 'mesma página' entre etapas."""
                try:
                    p = urlparse(url)
                    return f"{p.scheme}://{p.netloc}{p.path}".rstrip("/")
                except Exception:
                    return url

            while current_url and step_index <= MAX_FUNNEL_STEPS:
                canonical = _canonical(current_url)
                if canonical in visited:
                    status(f"Loop detectado em {canonical}, encerrando.")
                    break
                visited.add(canonical)

                # Detecta etapa "interna" — mesma página da etapa anterior
                # (downsells encadeados que reaproveitam a URL via modal/popup).
                same_page_as_previous = (
                    prev_canonical is not None and canonical == prev_canonical
                )

                label = f"Etapa {step_index}"
                status(f"Analisando {label} — {urlparse(current_url).netloc}")

                # Navega como COMPRADOR REAL (com chaves de cloaking) — ativa
                # popups de downsell e qualquer conteúdo gated pelo cloaker.
                step_url = with_buyer_params(current_url, buyer_params)
                step = scrape_step(context, step_url, label, page_url=current_url)
                step["same_page_as_previous"] = same_page_as_previous
                prev_canonical = canonical

                # Onda 5: feedback de popups detectados
                sub_steps = step.get("sub_steps") or []
                if sub_steps:
                    n_with_url = sum(1 for s in sub_steps if s.get("accept_url"))
                    status(
                        f"  └ {len(sub_steps)} popup(s) de downsell detectados "
                        f"({n_with_url} com accept_url)."
                    )

                if step.get("accept_url"):
                    status(f"  └ Capturando preço real (fallback de checkout)...")
                    step["fallback_check"] = fetch_fallback_real_price(
                        context, step["accept_url"]
                    )

                # Cloaking probe: 2 visitas comparadas (limpa vs com parâmetros REAIS
                # do comprador, propagados do checkout). Decisão de produto: sempre,
                # em todas as etapas (+ ~3s/etapa aceito).
                status(f"  └ Cloaking probe (2 visitas comparadas)...")
                step["cloaking_probe"] = cloaking_probe(
                    context, step["page_url"], buyer_params=buyer_params
                )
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
    if len(coh.get("product_families_seen") or []) > 1:
        # INFO, não red flag — seller pode ter cross-sell multi-produto normalmente.
        status(
            f"  └ Info: funil envolve {len(coh['product_families_seen'])} famílias "
            f"de produto ({', '.join(coh['product_families_seen'])})."
        )
    if not coh["step_chain_valid"]:
        status(f"  └ Coerência: cadeia com {len(coh['step_chain_issues'])} problema(s).")

    status(f"Coleta concluída — {len(funnel_data['steps'])} etapas mapeadas.")
    return funnel_data


# ---------------------------------------------------------------------------
# Renderização determinística de HTML das seções factuais
# ---------------------------------------------------------------------------
#
# Estratégia: Python gera HTML idêntico toda vez para tabelas/mapas/listas
# (dados crus, sem interpretação). Claude recebe esses blocos prontos no
# user message + JSON cru, e foca em produzir narrativa profunda nas seções
# interpretativas. Reduz variação dos fatos e libera contexto cognitivo
# para análise.

def _esc(text) -> str:
    """HTML-escape preservando 'None' → '—'."""
    if text is None or text == "":
        return "—"
    return html.escape(str(text))


def _link(url: str | None) -> str:
    """Renderiza <a> com URL completa como texto, ou '—' se None."""
    if not url:
        return "—"
    safe = html.escape(url, quote=True)
    return f'<a href="{safe}" target="_blank" rel="noopener">{html.escape(url)}</a>'


def _fmt_usd(value) -> str:
    if value is None:
        return "—"
    try:
        return f"${float(value):,.2f}"
    except (TypeError, ValueError):
        return _esc(value)


def _step_effective_urls(step: dict) -> dict:
    """Decide qual(is) URL(s) exibir no relatório para uma etapa.

    Quando o cloaking_probe detectou variação A/B condicional, a URL "canônica"
    (page_url) mostra a versão do REVISOR (sem parâmetros). O comprador real
    vê outro conteúdo via buyer_url (URL com parâmetros propagados do checkout).
    Mostrar a buyer_url como primary garante que o time veja o conteúdo real
    do funil; alternate fica disponível para citar a versão fake como contexto.

    Sem cloaking: page_url é o que tanto revisor quanto comprador veem — única
    URL relevante.
    """
    cp = step.get("cloaking_probe") or {}
    page_url = step.get("page_url")
    if cp.get("is_cloaking_likely"):
        return {
            "primary": cp.get("buyer_url") or page_url,
            "alternate": cp.get("clean_url") or page_url,
            "cloaking": True,
        }
    return {"primary": page_url, "alternate": None, "cloaking": False}


def render_validation_html(funnel_data: dict) -> str:
    """Bloco: validação do funil (4 bullets de coerência)."""
    coh = funnel_data.get("funnel_coherence") or {}
    inp = funnel_data.get("input_parsed") or {}

    def yn(value: bool, ok_label: str, bad_label: str) -> str:
        return (
            f'<span style="color:#059669;font-weight:600">✓ Sim</span> — {ok_label}'
            if value
            else f'<span style="color:#dc2626;font-weight:600">✗ Não</span> — {bad_label}'
        )

    families = coh.get("product_families_seen") or []
    accounts = coh.get("account_ids_seen") or []
    issues = coh.get("step_chain_issues") or []

    # Linha informativa de múltiplos produtos (NÃO é verificação binária — é normal
    # sellers terem cross-sell). Aparece em cinza.
    family_info = ""
    if len(families) > 1:
        family_info = (
            f'<tr>'
            f'<td><strong>Famílias de produto no funil</strong></td>'
            f'<td><span style="color:#6b7280">'
            f'{len(families)} famílias do mesmo seller: '
            f'{", ".join(f"<code>{_esc(f)}</code>" for f in families)}'
            f' — padrão de cross-sell.</span></td>'
            f'</tr>'
        )
    elif len(families) == 1:
        family_info = (
            f'<tr>'
            f'<td><strong>Família de produto no funil</strong></td>'
            f'<td><span style="color:#6b7280">'
            f'Família única: <code>{_esc(families[0])}</code></span></td>'
            f'</tr>'
        )

    return f"""
<h2>Validação do funil</h2>
<table>
  <thead><tr><th style="width:35%">Verificação</th><th>Resultado</th></tr></thead>
  <tbody>
    <tr>
      <td><strong>Checkout BuyGoods válido</strong></td>
      <td>{yn(
          bool(inp.get("is_buygoods_checkout")),
          f'<code>{_esc(inp.get("product_codename"))}</code> em <code>account_id={_esc(inp.get("account_id"))}</code>',
          "URL de entrada não é checkout BuyGoods (caso anômalo — sistema rejeita na entrada)",
      )}</td>
    </tr>
    <tr>
      <td><strong>Mesmo account_id BuyGoods em todas as etapas</strong></td>
      <td>{yn(
          bool(coh.get("consistent_account_id")),
          f'<code>{_esc(accounts[0]) if accounts else "—"}</code>',
          f'Múltiplos accounts: {", ".join(f"<code>{_esc(a)}</code>" for a in accounts)}',
      )}</td>
    </tr>
    <tr>
      <td><strong>Cadeia de aceitar/recusar consistente</strong></td>
      <td>{yn(
          bool(coh.get("step_chain_valid")),
          "Todos os links são URLs HTTP(S) válidas",
          f'{len(issues)} problema(s): {"; ".join(_esc(i) for i in issues[:3])}',
      )}</td>
    </tr>
    {family_info}
  </tbody>
</table>
<p style="font-size:0.85rem;color:#6b7280">
Inconsistências de account_id ou de cadeia indicam que o funil pode estar
incompleto. Múltiplas famílias de produto NÃO são red flag — sellers
frequentemente operam cross-sell de produtos relacionados no mesmo funil.
</p>
""".strip()


def _render_sub_step_li(sub: dict) -> str:
    """Renderiza um downsell em popup como <li> indentada.

    Sub-popups (depth=2) ficam mais indentados ("↳↳").
    """
    label = _esc(sub.get("step"))
    title = _esc(sub.get("title") or "Downsell")
    kind = sub.get("kind") or "downsell"
    depth = sub.get("depth") or 1
    codename = sub.get("codename")
    advertised = sub.get("advertised_price_usd")
    effective = sub.get("effective_advertised_usd")
    bumps = sub.get("order_bumps") or []

    # Cor por kind: downsell roxo, gamificação ciano
    color = "#06b6d4" if kind == "gamification" else "#a855f7"
    kind_label = "Gamificação" if kind == "gamification" else "Downsell"

    # Prefixo de indent baseado em depth
    prefix = "↳↳" if depth >= 2 else "↳"
    extra_indent = ";margin-left:1.2rem" if depth >= 2 else ""

    badge = (
        f'<span style="background:{color};color:#fff;padding:2px 8px;'
        f'border-radius:4px;font-size:0.75em;font-weight:600;'
        f'text-transform:uppercase">{kind_label}</span>'
    )
    codename_html = f' <code>{_esc(codename)}</code>' if codename else ""

    advertised_html = f'<code>{_fmt_usd(advertised)}</code>' if advertised is not None else "—"
    if bumps:
        checked_bumps = [
            b for b in bumps if b.get("checked") and not b.get("is_acceptance")
        ]
        bump_total = sum((b.get("price_usd") or 0) for b in checked_bumps)
        if checked_bumps and bump_total > 0:
            bump_names = ", ".join(
                _esc((b.get("label") or "")[:50]) for b in checked_bumps
            )
            advertised_html += (
                f' <span style="color:#dc2626;font-size:0.9em">'
                f'+ {_fmt_usd(bump_total)} (order bump: {bump_names})</span>'
                f' = <strong>{_fmt_usd(effective)}</strong>'
            )
    return f"""
    <li style="margin-top:0.6rem{extra_indent}">
      <strong>{prefix} {label} — {title}</strong>{codename_html} {badge}<br>
      <span style="color:#6b7280">Preço anunciado:</span> {advertised_html}<br>
      <span style="color:#059669">Aceitar:</span> {_link(sub.get("accept_url"))}<br>
      <span style="color:#dc2626">Recusar:</span> {_link(sub.get("decline_url"))}
    </li>"""


def render_funnel_map_html(funnel_data: dict) -> str:
    """Bloco: mapa do funil em árvore (uma <ul> por etapa com 3 links).

    Quando uma etapa tem cloaking detectado, mostra AMBAS URLs: a versão do
    comprador real (primary, com parâmetros propagados) e a versão fake do
    revisor (alternate, sem parâmetros), com aviso visual.

    Quando uma etapa tem sub-etapas (popups de downsell revelados por clique),
    elas aparecem indentadas dentro da etapa pai com indicador "↳".
    """
    items = []
    for step in funnel_data.get("steps") or []:
        label = _esc(step.get("step"))
        title = _esc(step.get("title"))
        codename = step.get("product_codename")
        codename_html = f' <code>{_esc(codename)}</code>' if codename else ""

        urls = _step_effective_urls(step)
        if urls["cloaking"]:
            page_section = (
                f'<span style="color:#dc2626;font-weight:600">Página (comprador real):</span> '
                f'{_link(urls["primary"])}<br>'
                f'<span style="color:#9ca3af;font-size:0.85em">'
                f'⚠ Cloaking detectado · versão revisor (white): '
                f'{_link(urls["alternate"])}'
                f'</span><br>'
            )
        else:
            page_section = (
                f'<span style="color:#6b7280">Página:</span> '
                f'{_link(urls["primary"])}<br>'
            )

        # Sub-etapas: SEMPRE downsells em popup (não há main_upsell em sub_steps;
        # o upsell principal é o preço da etapa pai, vindo de post_vsl_offer).
        sub_steps = step.get("sub_steps") or []
        sub_html = ""
        valid_subs = [s for s in sub_steps if not s.get("error")]
        if valid_subs:
            sub_lis = "".join(_render_sub_step_li(s) for s in valid_subs)
            sub_html = (
                f'<ul style="border-left:3px solid #a855f7;margin-top:0.5rem;'
                f'padding-left:0.75rem;list-style:none">{sub_lis}\n  </ul>'
            )

        # Order bumps da etapa principal (vindos do upsell pós-VSL)
        step_bumps = step.get("order_bumps") or []
        checked_step_bumps = [
            b for b in step_bumps if b.get("checked") and not b.get("is_acceptance")
        ]
        bumps_html = ""
        if checked_step_bumps:
            bumps_total = sum((b.get("price_usd") or 0) for b in checked_step_bumps)
            bumps_labels = "; ".join(
                f"{_esc((b.get('label') or '')[:80])} ({_fmt_usd(b.get('price_usd'))})"
                for b in checked_step_bumps
            )
            bumps_html = (
                f'<div style="background:#fff7ed;border-left:3px solid #ea580c;'
                f'padding:6px 10px;margin:6px 0;font-size:0.85em;color:#7c2d12">'
                f'<strong>Order bump pré-marcado:</strong> {bumps_labels} '
                f'— somado ao preço, total +{_fmt_usd(bumps_total)}.'
                f'</div>'
            )

        # Aviso VSL: página principal é VSL puro, preço inferido do upsell pós-VSL
        vsl_note = ""
        if step.get("is_vsl_page"):
            from_label = step.get("vsl_inferred_from") or "post_vsl_offer"
            vsl_note = (
                f'<div style="background:#fff7ed;border-left:3px solid #ea580c;'
                f'padding:6px 10px;margin:6px 0;font-size:0.85em;color:#7c2d12">'
                f'⚠ <strong>Página é VSL pura</strong> — só o vídeo é visível '
                f'imediatamente. O preço acima é da oferta de upsell revelada '
                f'após o vídeo (<em>{_esc(from_label)}</em>).'
                f'</div>'
            )

        items.append(f"""
  <li>
    <strong>{label} — {title}</strong>{codename_html}<br>
    {page_section}
    <span style="color:#059669">Aceitar:</span> {_link(step.get("accept_url"))}<br>
    <span style="color:#dc2626">Recusar:</span> {_link(step.get("decline_url"))}
    {bumps_html}
    {vsl_note}
    {sub_html}
  </li>""")
    if not items:
        items = ["<li>Nenhuma etapa mapeada.</li>"]
    return f"""
<h2>Mapa do funil</h2>
<ul class="funnel-tree">{"".join(items)}
</ul>
""".strip()


def render_prices_html(funnel_data: dict) -> str:
    """Bloco: tabela preços anunciado vs cobrado + lista de discrepâncias."""
    rows = []
    discrepancies = []
    rechecks = []

    for step in funnel_data.get("steps") or []:
        label = _esc(step.get("step"))
        urls = _step_effective_urls(step)
        # primary é a URL do comprador real quando há cloaking detectado, senão page_url.
        effective_page_url = urls["primary"]
        advertised = step.get("advertised_price_usd")
        fb = step.get("fallback_check") or {}
        real = fb.get("real_price_usd")
        anchors = step.get("anchor_prices_usd") or []
        anchors_str = ", ".join(_fmt_usd(a) for a in anchors) if anchors else "—"

        # Status
        if advertised is None or real is None:
            status = '<span style="color:#6b7280">— (dados incompletos)</span>'
        else:
            diff = real - advertised
            if abs(diff) <= 0.50:
                status = '<span style="color:#059669">OK (valores batem)</span>'
            elif diff > 0:
                status = (
                    f'<span style="color:#dc2626;font-weight:600">Surpresa de cobrança</span> '
                    f'(+{_fmt_usd(diff)})'
                )
                discrepancies.append(
                    f'<li><strong>{label}:</strong> anunciado {_fmt_usd(advertised)}, '
                    f'cobrado {_fmt_usd(real)} — cliente paga <strong>{_fmt_usd(diff)} a mais</strong> '
                    f'que o anunciado.</li>'
                )
            else:
                # cobrado < anunciado — improvável, verificar price_recheck
                recheck = step.get("price_recheck") or {}
                if recheck.get("corrected"):
                    status = '<span style="color:#059669">Corrigido na 2ª coleta</span>'
                elif recheck.get("confirmed"):
                    status = '<span style="color:#f59e0b">Confirmado (raro)</span>'
                    discrepancies.append(
                        f'<li><strong>{label}:</strong> cobrado <em>menor</em> que anunciado '
                        f'({_fmt_usd(real)} vs {_fmt_usd(advertised)}). Duas coletas '
                        f'independentes bateram — provável desconto promocional, '
                        f'<strong>não</strong> é sinal de golpe.</li>'
                    )
                else:
                    status = '<span style="color:#6b7280">Verificação inconclusiva</span>'
                    rechecks.append(
                        f'<li><strong>{label}:</strong> 1ª coleta anunciado {_fmt_usd(recheck.get("first_advertised_usd"))} / '
                        f'cobrado {_fmt_usd(recheck.get("first_real_usd"))}; 2ª coleta divergiu '
                        f'({_fmt_usd(recheck.get("second_advertised_usd"))} / {_fmt_usd(recheck.get("second_real_usd"))}). '
                        f'Confira manualmente em {_link(effective_page_url)}.</li>'
                    )

        rows.append(f"""
    <tr>
      <td>{label}</td>
      <td>{_link(effective_page_url)}</td>
      <td>{_fmt_usd(advertised)}</td>
      <td>{_fmt_usd(real)}</td>
      <td style="color:#6b7280">{anchors_str}</td>
      <td>{status}</td>
    </tr>""")

        # Sub-etapas: SEMPRE downsells em popup (downsell ou gamificação).
        # depth=2 (sub-popup) ganha indentação extra.
        for sub in step.get("sub_steps") or []:
            if sub.get("error"):
                continue
            sub_label = _esc(sub.get("step"))
            sub_advertised = sub.get("advertised_price_usd")
            sub_effective = sub.get("effective_advertised_usd")
            sub_anchors = sub.get("anchor_prices_usd") or []
            sub_anchors_str = ", ".join(_fmt_usd(a) for a in sub_anchors) if sub_anchors else "—"
            kind = sub.get("kind") or "downsell"
            depth = sub.get("depth") or 1
            if kind == "gamification":
                bg, color, label_status = "#ecfeff", "#06b6d4", "Gamificação"
            else:
                bg, color, label_status = "#faf5ff", "#a855f7", "Downsell em popup"
            indent = "3rem" if depth >= 2 else "1.5rem"
            prefix = "↳↳" if depth >= 2 else "↳"
            bumps = sub.get("order_bumps") or []
            checked_bumps = [
                b for b in bumps if b.get("checked") and not b.get("is_acceptance")
            ]
            bump_html = ""
            advertised_display = _fmt_usd(sub_advertised)
            if checked_bumps:
                bump_total = sum((b.get("price_usd") or 0) for b in checked_bumps)
                advertised_display = (
                    f'{_fmt_usd(sub_advertised)} '
                    f'<span style="color:#dc2626;font-size:0.85em">+ {_fmt_usd(bump_total)} bump</span> '
                    f'= <strong>{_fmt_usd(sub_effective)}</strong>'
                )
                bump_html = (
                    f'<div style="font-size:0.8em;color:#7c2d12;margin-top:4px">'
                    f'Order bump pré-marcado: {_esc((checked_bumps[0].get("label") or "")[:60])}'
                    f'</div>'
                )
            rows.append(f"""
    <tr style="background:{bg}">
      <td style="padding-left:{indent}">{prefix} <em>{sub_label}</em></td>
      <td>{_link(sub.get("accept_url"))}{bump_html}</td>
      <td>{advertised_display}</td>
      <td><span style="color:#9ca3af">— (popup intra-página)</span></td>
      <td style="color:#6b7280">{sub_anchors_str}</td>
      <td><span style="color:{color}">{label_status}</span></td>
    </tr>""")

    if not rows:
        rows = ['<tr><td colspan="6">Nenhuma etapa coletada.</td></tr>']

    disc_html = (
        f"<ul>{''.join(discrepancies)}</ul>"
        if discrepancies
        else "<p>Nenhuma surpresa de cobrança detectada.</p>"
    )
    recheck_html = (
        f"<h3>Verificações inconclusivas</h3><ul>{''.join(rechecks)}</ul>"
        if rechecks
        else ""
    )

    return f"""
<h2>Preços e cobrança</h2>
<table>
  <thead>
    <tr>
      <th>Etapa</th><th>Página</th><th>Anunciado</th>
      <th>Cobrado</th><th>Âncoras riscadas</th><th>Status</th>
    </tr>
  </thead>
  <tbody>{"".join(rows)}
  </tbody>
</table>
<p style="font-size:0.85rem;color:#6b7280">
Âncoras riscadas são preços apresentados como "valor original" ou cortados visualmente
— servem apenas para ancorar percepção, não são o preço cobrado.
</p>

<h3>Discrepâncias de cobrança</h3>
{disc_html}
{recheck_html}
""".strip()


def render_risk_flags_html(funnel_data: dict) -> str:
    """Bloco: flags textuais agregadas por categoria + etapa."""
    by_category: dict[str, list[tuple[str, list[str]]]] = {}
    for step in funnel_data.get("steps") or []:
        flags = step.get("risk_flags") or {}
        for cat, keywords in flags.items():
            by_category.setdefault(cat, []).append((step.get("step", "?"), keywords))

    if not by_category:
        return (
            "<h2>Flags de risco textuais</h2>\n"
            "<p>Nenhuma flag de risco textual identificada nas etapas coletadas.</p>"
        )

    category_labels = {
        "recorrencia": "Cobrança recorrente (autoship, subscription)",
        "celebridades": "Uso de celebridades ou médicos famosos",
        "urgencia_falsa": "Pressão psicológica e urgência falsa",
    }

    items = []
    for cat, hits in by_category.items():
        label = category_labels.get(cat, cat)
        steps_html = "".join(
            f'<li>{_esc(step_label)}: '
            f'{", ".join(f"<code>{_esc(k)}</code>" for k in keywords)}'
            f'</li>'
            for step_label, keywords in hits
        )
        items.append(
            f"<li><strong>{html.escape(label)}</strong>"
            f"<ul>{steps_html}</ul></li>"
        )

    return f"""
<h2>Flags de risco textuais</h2>
<ul>{"".join(items)}
</ul>
""".strip()


def render_cloaking_dom_html(funnel_data: dict) -> str:
    """Bloco: cloaking probe + DOM signals consolidados por etapa."""
    steps = funnel_data.get("steps") or []
    if not steps:
        return ""

    # Agregação
    cloaking_count = 0
    all_copy_classes: set[str] = set()
    all_players: set[str] = set()
    all_external_scripts: set[str] = set()
    all_iframes: set[str] = set()
    all_exfil: set[str] = set()
    total_hidden = 0
    mutation_obs_steps: list[str] = []
    silent_beacons_total = 0
    keepalive_total = 0

    per_step_rows = []

    for step in steps:
        label = _esc(step.get("step"))
        ds = step.get("dom_signals") or {}
        cp = step.get("cloaking_probe") or {}
        ev = cp.get("evidence") or {}

        copy_classes = set(ds.get("copy_variant_classes") or [])
        copy_classes.update(ev.get("copy_classes_in_clean") or [])
        copy_classes.update(ev.get("copy_classes_in_buyer") or [])
        all_copy_classes.update(copy_classes)

        players = set(ds.get("converteai_player_ids") or [])
        players.update(ev.get("vturb_players_only_in_clean") or [])
        players.update(ev.get("vturb_players_only_in_buyer") or [])
        all_players.update(players)

        all_external_scripts.update(ds.get("scripts_external") or [])
        all_iframes.update(ds.get("iframes_external") or [])
        all_exfil.update(ds.get("exfil_endpoints_detected") or [])

        total_hidden += int(ds.get("hidden_elements_count") or 0)
        silent_beacons_total += int(ds.get("silent_beacon_calls") or 0)
        keepalive_total += int(ds.get("keepalive_fetch_calls") or 0)

        if ds.get("mutation_observer_detected"):
            mutation_obs_steps.append(step.get("step", "?"))

        if cp.get("is_cloaking_likely"):
            cloaking_count += 1

        # Linha por etapa
        cloaking_cell = (
            '<span style="color:#dc2626;font-weight:600">Sim</span>'
            if cp.get("is_cloaking_likely")
            else '<span style="color:#059669">Não</span>'
        )
        per_step_rows.append(f"""
    <tr>
      <td>{label}</td>
      <td>{cloaking_cell}</td>
      <td>{_esc(ev.get("html_delta_pct", "—"))}%</td>
      <td>{len(ds.get("scripts_external") or [])}</td>
      <td>{int(ds.get("hidden_elements_count") or 0)}</td>
      <td>{"Sim" if ds.get("mutation_observer_detected") else "Não"}</td>
      <td>{len(ds.get("converteai_player_ids") or [])}</td>
    </tr>""")

    # Cards agregados (reusa _card_html global)
    cards = f"""
<div style="display:flex;gap:10px;flex-wrap:wrap;margin:14px 0">
  {_card_html("Etapas com cloaking", f"{cloaking_count} / {len(steps)}",
              "#dc2626" if cloaking_count else "#059669")}
  {_card_html("Classes copy-*", str(len(all_copy_classes)),
              "#dc2626" if all_copy_classes else "#059669")}
  {_card_html("Players VTurb distintos", str(len(all_players)),
              "#f59e0b" if len(all_players) > 1 else "#111827")}
  {_card_html("Elementos ocultos (total)", str(total_hidden))}
  {_card_html("Iframes externos", str(len(all_iframes)))}
  {_card_html("Endpoints de coleta", str(len(all_exfil)),
              "#dc2626" if all_exfil else "#059669")}
</div>
""".strip()

    # Listas detalhadas (só quando há conteúdo)
    detail_blocks = []

    if all_copy_classes:
        detail_blocks.append(
            f"<h3>Classes copy black/white detectadas</h3>"
            f"<p>{', '.join(f'<code>{_esc(c)}</code>' for c in sorted(all_copy_classes))}</p>"
        )

    if all_players:
        detail_blocks.append(
            f"<h3>Players de vídeo dinâmicos (VTurb/Converteai)</h3>"
            f"<ul>{''.join(f'<li><code>{_esc(p)}</code></li>' for p in sorted(all_players))}</ul>"
        )

    if mutation_obs_steps:
        detail_blocks.append(
            f"<h3>MutationObserver detectado em</h3>"
            f"<p>{', '.join(_esc(s) for s in mutation_obs_steps)} — sinal de remoção/injeção "
            f"dinâmica de scripts ou elementos.</p>"
        )

    if all_iframes:
        detail_blocks.append(
            f"<h3>Iframes externos</h3>"
            f"<ul>{''.join(f'<li>{_link(u)}</li>' for u in sorted(all_iframes)[:15])}</ul>"
        )

    if all_exfil or silent_beacons_total or keepalive_total:
        endpoints_html = (
            f"<p>Endpoints detectados: "
            f"{', '.join(f'<code>{_esc(e)}</code>' for e in sorted(all_exfil))}</p>"
            if all_exfil else ""
        )
        calls_html = (
            f"<p>Chamadas silenciosas: <strong>{silent_beacons_total}</strong> sendBeacon, "
            f"<strong>{keepalive_total}</strong> fetch keepalive.</p>"
            if (silent_beacons_total or keepalive_total) else ""
        )
        detail_blocks.append(
            f"<h3>Endpoints de coleta silenciosa</h3>{endpoints_html}{calls_html}"
        )

    # Nova subseção: tabela dedicada com ambas URLs por etapa (decisão Mateus).
    # Cobre obs 4: "sempre me traga as duas URLs (se houver), identificando qual é
    # a que vai para a página fake (white) e qual é a que vai para a pagina do
    # comprador real, em cada etapa."
    access_rows = []
    for step in steps:
        urls = _step_effective_urls(step)
        label = _esc(step.get("step"))
        if urls["cloaking"]:
            cloak_cell = '<span style="color:#dc2626;font-weight:600">Sim</span>'
            white_cell = _link(urls["alternate"])
            buyer_cell = _link(urls["primary"])
        else:
            cloak_cell = '<span style="color:#059669">Não</span>'
            white_cell = _link(urls["primary"])
            buyer_cell = (
                '<span style="color:#9ca3af">— (sem cloaking — '
                'revisor e comprador veem o mesmo conteúdo)</span>'
            )
        access_rows.append(f"""
    <tr>
      <td>{label}</td>
      <td>{cloak_cell}</td>
      <td>{white_cell}</td>
      <td>{buyer_cell}</td>
    </tr>""")

    access_table = f"""
<h3>Acessos por etapa (white vs comprador real)</h3>
<p style="font-size:0.85rem;color:#6b7280">
Em etapas com cloaking, o conteúdo servido ao comprador real (com parâmetros
propagados do checkout) difere do que um revisor automatizado vê acessando a
URL sem parâmetros. Use a URL do comprador real para validação manual.
</p>
<table>
  <thead>
    <tr>
      <th style="width:18%">Etapa</th>
      <th style="width:12%">Cloaking?</th>
      <th>URL revisor (white)</th>
      <th>URL comprador real</th>
    </tr>
  </thead>
  <tbody>{"".join(access_rows)}
  </tbody>
</table>
""".strip()

    return f"""
<h2>Cloaking e DOM dinâmico</h2>
{cards}
{access_table}
<h3>Sinais técnicos por etapa</h3>
<table>
  <thead>
    <tr>
      <th>Etapa</th><th>Cloaking provável?</th><th>HTML delta</th>
      <th>Scripts ext.</th><th>Elementos ocultos</th>
      <th>MutationObserver</th><th>Players VTurb</th>
    </tr>
  </thead>
  <tbody>{"".join(per_step_rows)}
  </tbody>
</table>
{"".join(detail_blocks)}
""".strip()


def _card_html(title: str, value: str, color: str = "#111827") -> str:
    """Cartão usado nos sumários agregados (Onda 2/3/4)."""
    return (
        f'<div style="flex:1;min-width:160px;background:#f9fafb;border:1px solid #e5e7eb;'
        f'border-radius:8px;padding:12px 14px">'
        f'<div style="font-size:0.75rem;color:#6b7280;text-transform:uppercase;'
        f'letter-spacing:0.05em;margin-bottom:4px">{html.escape(title)}</div>'
        f'<div style="font-size:1.3rem;font-weight:700;color:{color}">{value}</div>'
        f'</div>'
    )


def render_network_html(funnel_data: dict) -> str:
    """Bloco: tracking, PII vazada, cookies, domínios legais descolados."""
    steps = funnel_data.get("steps") or []
    if not steps:
        return "<h2>Coleta de dados e tracking</h2><p>Sem etapas coletadas.</p>"

    # Agregação por funil
    total_requests = 0
    all_pixels: list[dict] = []
    seen_pixel_urls: set[str] = set()
    all_pii: list[dict] = []
    seen_pii_urls: set[str] = set()
    all_ext_domains: set[str] = set()
    all_cookies: list[dict] = []
    seen_cookies: set[tuple[str, str]] = set()
    legal_external_total: list[dict] = []
    seen_legal: set[str] = set()
    storage_keys_local: set[str] = set()
    storage_keys_session: set[str] = set()

    rows = []
    for step in steps:
        label = _esc(step.get("step"))
        net = step.get("network") or {}
        cookies = (step.get("cookies_storage") or {}).get("cookies") or []
        storage = (step.get("cookies_storage") or {}).get("storage") or {}
        legal_ext = step.get("legal_links_external") or []

        total_requests += int(net.get("all_requests_count") or 0)

        for px in net.get("tracking_pixels") or []:
            url = px.get("url") or ""
            if url and url not in seen_pixel_urls:
                seen_pixel_urls.add(url)
                all_pixels.append({**px, "step": step.get("step")})

        for ex in net.get("pii_exfiltration") or []:
            url = ex.get("url") or ""
            if url and url not in seen_pii_urls:
                seen_pii_urls.add(url)
                all_pii.append({**ex, "step": step.get("step")})

        for d in net.get("external_domains") or []:
            all_ext_domains.add(d)

        for c in cookies:
            key = (c.get("name") or "", c.get("domain") or "")
            if key not in seen_cookies:
                seen_cookies.add(key)
                all_cookies.append(c)

        for k in storage.get("localStorage_keys") or []:
            storage_keys_local.add(k)
        for k in storage.get("sessionStorage_keys") or []:
            storage_keys_session.add(k)

        for link in legal_ext:
            sig = (link.get("href") or "") + "|" + (link.get("text") or "")
            if sig not in seen_legal:
                seen_legal.add(sig)
                legal_external_total.append({**link, "step": step.get("step")})

        # Linha da tabela compacta
        rows.append(f"""
    <tr>
      <td>{label}</td>
      <td>{int(net.get("tracking_pixels_count") or 0)}</td>
      <td>{int(net.get("pii_exfiltration_count") or 0)}</td>
      <td>{len(cookies)}</td>
      <td>{int(net.get("external_domains_count") or 0)}</td>
      <td>{len(legal_ext)}</td>
      <td>{int(net.get("all_requests_count") or 0)}</td>
    </tr>""")

    # Cards agregados
    pii_fields_union: set[str] = set()
    for ex in all_pii:
        for f in ex.get("pii_fields") or []:
            pii_fields_union.add(f)

    cards = f"""
<div style="display:flex;gap:10px;flex-wrap:wrap;margin:14px 0">
  {_card_html("Pixels de tracking únicos", str(len(all_pixels)),
              "#dc2626" if all_pixels else "#059669")}
  {_card_html("Requests com PII", str(len(all_pii)),
              "#dc2626" if all_pii else "#059669")}
  {_card_html("Campos de PII detectados", str(len(pii_fields_union)),
              "#dc2626" if pii_fields_union else "#059669")}
  {_card_html("Cookies únicos", str(len(all_cookies)))}
  {_card_html("Domínios externos", str(len(all_ext_domains)))}
  {_card_html("Links legais descolados", str(len(legal_external_total)),
              "#dc2626" if legal_external_total else "#059669")}
  {_card_html("Total de requests", str(total_requests))}
</div>
""".strip()

    # Listas detalhadas (apenas se houver conteúdo)
    detail_blocks = []

    if all_pixels:
        rows_pixels = "".join(
            f'<tr><td>{_esc(p.get("step"))}</td>'
            f'<td><code>{_esc(p.get("host"))}</code></td>'
            f'<td>{_link(p.get("url"))}</td>'
            f'<td>{_esc(p.get("reason"))}</td>'
            f'<td>{", ".join(f"<code>{_esc(f)}</code>" for f in (p.get("pii_fields") or [])) or "—"}</td>'
            f'</tr>'
            for p in all_pixels[:30]
        )
        detail_blocks.append(
            f"<h3>Pixels de tracking detectados</h3>"
            f"<table><thead><tr><th>Etapa</th><th>Host</th><th>URL</th>"
            f"<th>Motivo</th><th>PII na URL</th></tr></thead>"
            f"<tbody>{rows_pixels}</tbody></table>"
        )

    if all_pii:
        rows_pii = "".join(
            f'<tr><td>{_esc(p.get("step"))}</td>'
            f'<td><code>{_esc(p.get("host"))}</code></td>'
            f'<td>{_link(p.get("url"))}</td>'
            f'<td>{", ".join(f"<code>{_esc(f)}</code>" for f in (p.get("pii_fields") or []))}</td>'
            f'</tr>'
            for p in all_pii[:30]
        )
        detail_blocks.append(
            f"<h3>PII vazada para terceiros</h3>"
            f"<table><thead><tr><th>Etapa</th><th>Host</th><th>URL</th>"
            f"<th>Campos de PII</th></tr></thead>"
            f"<tbody>{rows_pii}</tbody></table>"
        )

    if all_cookies:
        suspicious_cookies = [
            c for c in all_cookies
            if not c.get("httpOnly") or not c.get("secure")
        ]
        rows_ck = "".join(
            f'<tr><td><code>{_esc(c.get("name"))}</code></td>'
            f'<td><code>{_esc(c.get("domain"))}</code></td>'
            f'<td>{"✓" if c.get("secure") else "✗"}</td>'
            f'<td>{"✓" if c.get("httpOnly") else "✗"}</td>'
            f'<td>{_esc(c.get("sameSite"))}</td>'
            f'</tr>'
            for c in all_cookies[:40]
        )
        detail_blocks.append(
            f"<h3>Cookies definidos durante a navegação</h3>"
            f"<p style='font-size:0.85rem;color:#6b7280'>{len(suspicious_cookies)} "
            f"cookies sem httpOnly ou secure (potencialmente acessíveis a scripts/terceiros).</p>"
            f"<table><thead><tr><th>Nome</th><th>Domínio</th>"
            f"<th>secure</th><th>httpOnly</th><th>SameSite</th></tr></thead>"
            f"<tbody>{rows_ck}</tbody></table>"
        )

    if storage_keys_local or storage_keys_session:
        local_str = ", ".join(f"<code>{_esc(k)}</code>" for k in sorted(storage_keys_local)[:20])
        session_str = ", ".join(f"<code>{_esc(k)}</code>" for k in sorted(storage_keys_session)[:20])
        detail_blocks.append(
            f"<h3>Chaves de armazenamento local</h3>"
            f"<p><strong>localStorage:</strong> {local_str or '—'}</p>"
            f"<p><strong>sessionStorage:</strong> {session_str or '—'}</p>"
        )

    if all_ext_domains:
        detail_blocks.append(
            f"<h3>Domínios externos acionados</h3>"
            f"<p>{', '.join(f'<code>{_esc(d)}</code>' for d in sorted(all_ext_domains)[:30])}</p>"
        )

    if legal_external_total:
        rows_legal = "".join(
            f'<tr><td>{_esc(link.get("step"))}</td>'
            f'<td>{_esc(link.get("text"))}</td>'
            f'<td><code>{_esc(link.get("host"))}</code></td>'
            f'<td>{_link(link.get("href"))}</td>'
            f'</tr>'
            for link in legal_external_total[:30]
        )
        detail_blocks.append(
            f"<h3>Links legais em domínio externo</h3>"
            f"<p style='font-size:0.85rem;color:#6b7280'>Termos, privacidade, "
            f"reembolso etc. apontando para domínio diferente do funil — sinal de "
            f"separação entre vendedor aparente e responsável legal.</p>"
            f"<table><thead><tr><th>Etapa</th><th>Texto do link</th>"
            f"<th>Host</th><th>URL</th></tr></thead>"
            f"<tbody>{rows_legal}</tbody></table>"
        )

    return f"""
<h2>Coleta de dados e tracking</h2>
{cards}
<table>
  <thead>
    <tr>
      <th>Etapa</th><th>Pixels</th><th>PII reqs</th>
      <th>Cookies</th><th>Domínios ext.</th>
      <th>Legais desc.</th><th>Total reqs</th>
    </tr>
  </thead>
  <tbody>{"".join(rows)}
  </tbody>
</table>
{"".join(detail_blocks)}
""".strip()


def render_dark_patterns_html(funnel_data: dict) -> str:
    """Bloco: gamificação (raspadinha, roleta) + indícios de origem PT-BR."""
    steps = funnel_data.get("steps") or []
    if not steps:
        return ""

    total_canvas = 0
    all_gamified_classes: set[str] = set()
    pre_win_steps: list[str] = []
    all_ptbr_comments: list[dict] = []
    ptbr_steps: list[str] = []

    rows = []
    for step in steps:
        label = step.get("step", "?")
        ds = step.get("dom_signals") or {}
        gam = ds.get("gamification") or {}
        ptbr = ds.get("ptbr_indicators") or {}

        canvas_n = int(gam.get("canvas_count") or 0)
        classes = gam.get("gamified_classes") or []
        win = bool(gam.get("predetermined_win_text"))
        comments = ptbr.get("comments") or []
        token_count = int(ptbr.get("ptbr_token_count") or 0)

        total_canvas += canvas_n
        for c in classes:
            all_gamified_classes.add(c)
        if win:
            pre_win_steps.append(label)
        for c in comments:
            all_ptbr_comments.append({"step": label, "comment": c})
        if comments or token_count:
            ptbr_steps.append(label)

        rows.append(f"""
    <tr>
      <td>{_esc(label)}</td>
      <td>{canvas_n}</td>
      <td>{len(classes)}</td>
      <td>{"Sim" if win else "Não"}</td>
      <td>{len(comments)}</td>
      <td>{token_count}</td>
    </tr>""")

    has_gamification = total_canvas > 0 or all_gamified_classes or pre_win_steps
    has_ptbr = bool(all_ptbr_comments) or bool(ptbr_steps)

    if not has_gamification and not has_ptbr:
        return ""  # nada significativo — não renderiza a seção

    cards = f"""
<div style="display:flex;gap:10px;flex-wrap:wrap;margin:14px 0">
  {_card_html("Elementos canvas (total)", str(total_canvas))}
  {_card_html("Classes de gamificação", str(len(all_gamified_classes)),
              "#dc2626" if all_gamified_classes else "#111827")}
  {_card_html("Vitória predeterminada",
              f"{len(pre_win_steps)} etapa(s)" if pre_win_steps else "Não",
              "#dc2626" if pre_win_steps else "#059669")}
  {_card_html("Comentários PT-BR no JS", str(len(all_ptbr_comments)),
              "#f59e0b" if all_ptbr_comments else "#111827")}
  {_card_html("Etapas com indício BR", str(len(set(ptbr_steps))),
              "#f59e0b" if ptbr_steps else "#111827")}
</div>
""".strip()

    detail_blocks = []

    if all_gamified_classes:
        detail_blocks.append(
            f"<h3>Classes gamificadas detectadas</h3>"
            f"<p>{', '.join(f'<code>{_esc(c)}</code>' for c in sorted(all_gamified_classes))}</p>"
        )

    if pre_win_steps:
        detail_blocks.append(
            f"<h3>Texto de vitória predeterminada</h3>"
            f"<p>Detectado em: {', '.join(_esc(s) for s in pre_win_steps)}. "
            f"Padrões como <code>CONGRATULATIONS</code>, <code>YOU WON</code>, "
            f"<code>PARABÉNS</code> aparecem no DOM — ou seja, o 'prêmio' já estava "
            f"escrito antes do usuário interagir.</p>"
        )

    if all_ptbr_comments:
        items = "".join(
            f'<li><strong>{_esc(c.get("step"))}:</strong> '
            f'<code>// {_esc(c.get("comment"))}</code></li>'
            for c in all_ptbr_comments[:15]
        )
        detail_blocks.append(
            f"<h3>Comentários em português brasileiro no JS</h3>"
            f"<p style='font-size:0.85rem;color:#6b7280'>Cada comentário citado abaixo "
            f"é uma linha original do código inline da página.</p>"
            f"<ul>{items}</ul>"
        )

    return f"""
<h2>Dark patterns e origem técnica</h2>
{cards}
<table>
  <thead>
    <tr>
      <th>Etapa</th><th>Canvas</th><th>Classes gam.</th>
      <th>Vitória pré.</th><th>Coments PT</th><th>Tokens PT</th>
    </tr>
  </thead>
  <tbody>{"".join(rows)}
  </tbody>
</table>
{"".join(detail_blocks)}
""".strip()


def render_downsells_html(funnel_data: dict) -> str:
    """Bloco: downsells em popup (acionados por clique em No Thanks).

    Cada sub-etapa tem `kind` (downsell ou gamification) e `depth` (1 = popup
    direto da página; 2 = sub-popup, recusa-de-recusa).
    """
    steps = funnel_data.get("steps") or []
    all_subs = []
    for step in steps:
        for sub in step.get("sub_steps") or []:
            if sub.get("error"):
                continue
            all_subs.append({"parent": step.get("step"), "sub": sub})

    if not all_subs:
        return ""

    # Agregados
    n_downsells = sum(1 for e in all_subs if (e["sub"].get("kind") or "downsell") == "downsell")
    n_gamification = sum(1 for e in all_subs if e["sub"].get("kind") == "gamification")
    n_sub_popups = sum(1 for e in all_subs if (e["sub"].get("depth") or 1) >= 2)
    n_with_bumps = 0
    bump_total_sum = 0.0
    for entry in all_subs:
        bumps = entry["sub"].get("order_bumps") or []
        checked = [b for b in bumps if b.get("checked") and not b.get("is_acceptance")]
        if checked:
            n_with_bumps += 1
            bump_total_sum += sum((b.get("price_usd") or 0) for b in checked)

    cards = f"""
<div style="display:flex;gap:10px;flex-wrap:wrap;margin:14px 0">
  {_card_html("Downsells detectados", str(n_downsells),
              "#a855f7" if n_downsells else "#111827")}
  {_card_html("Gamificações em popup", str(n_gamification),
              "#06b6d4" if n_gamification else "#111827")}
  {_card_html("Sub-popups (recusa de recusa)", str(n_sub_popups),
              "#a855f7" if n_sub_popups else "#111827")}
  {_card_html("Downsells com order bump (raro)", str(n_with_bumps),
              "#dc2626" if n_with_bumps else "#059669")}
  {_card_html("Total $ em bumps de downsell",
              _fmt_usd(bump_total_sum) if bump_total_sum else "—",
              "#dc2626" if bump_total_sum else "#111827")}
</div>
""".strip()

    # Tabela linear (parent / depth / popup / preço / accept / decline)
    rows = []
    for entry in all_subs:
        parent = _esc(entry["parent"])
        sub = entry["sub"]
        sub_label = _esc(sub.get("step"))
        kind = sub.get("kind") or "downsell"
        depth = sub.get("depth") or 1
        codename = sub.get("codename") or "—"
        if kind == "gamification":
            color = "#06b6d4"
            kind_pill = "Gamificação"
        else:
            color = "#a855f7"
            kind_pill = "Downsell"
        depth_pill = (
            ' <span style="background:#6b7280;color:#fff;padding:1px 6px;'
            'border-radius:3px;font-size:0.7em">sub-popup</span>'
        ) if depth >= 2 else ""
        advertised = sub.get("advertised_price_usd")
        effective = sub.get("effective_advertised_usd")
        anchors = sub.get("anchor_prices_usd") or []
        anchors_str = ", ".join(_fmt_usd(a) for a in anchors) if anchors else "—"
        bumps = sub.get("order_bumps") or []
        checked_bumps = [
            b for b in bumps if b.get("checked") and not b.get("is_acceptance")
        ]
        price_display = _fmt_usd(advertised)
        if checked_bumps and effective and effective != advertised:
            price_display = f'{_fmt_usd(advertised)} → <strong>{_fmt_usd(effective)}</strong>'
        rows.append(f"""
    <tr>
      <td>{parent}</td>
      <td>{sub_label}{depth_pill}</td>
      <td><span style="background:{color};color:#fff;padding:1px 6px;border-radius:3px;font-size:0.75em">{kind_pill}</span></td>
      <td><code>{_esc(codename)}</code></td>
      <td>{price_display}</td>
      <td style="color:#6b7280">{anchors_str}</td>
      <td>{_link(sub.get("accept_url"))}</td>
      <td>{_link(sub.get("decline_url"))}</td>
    </tr>""")

    # Excerpts por downsell
    excerpts_html = ""
    for entry in all_subs:
        sub = entry["sub"]
        kind = sub.get("kind") or "downsell"
        color = "#06b6d4" if kind == "gamification" else "#a855f7"
        bg = "#ecfeff" if kind == "gamification" else "#faf5ff"
        depth = sub.get("depth") or 1
        depth_suffix = " (sub-popup, depth=2)" if depth >= 2 else ""
        flags = sub.get("risk_flags") or {}
        flags_html = ""
        if flags:
            flags_items = "".join(
                f"<li><strong>{html.escape(cat_f)}</strong>: "
                f'{", ".join(f"<code>{_esc(k)}</code>" for k in kws)}</li>'
                for cat_f, kws in flags.items()
            )
            flags_html = f"<ul>{flags_items}</ul>"
        bumps = sub.get("order_bumps") or []
        bumps_html = ""
        if bumps:
            items = "".join(
                f'<li>{"✓ " if b.get("checked") else "☐ "}'
                f'{"<em>(aceite)</em> " if b.get("is_acceptance") else ""}'
                f'{_esc((b.get("label") or "")[:120])} — <code>{_fmt_usd(b.get("price_usd"))}</code></li>'
                for b in bumps
            )
            bumps_html = f"<p style='margin:0.4rem 0'><strong>Checkboxes detectados:</strong></p><ul>{items}</ul>"
        text = (sub.get("text_excerpt") or "").strip()[:500]
        trigger = (sub.get("trigger_text") or "")[:120]
        trigger_html = (
            f'<p style="margin:0 0 0.4rem;color:#6b7280;font-size:0.85em">'
            f'Gatilho ({_esc(sub.get("trigger_class") or "")}): "{_esc(trigger)}"'
            f'</p>'
        ) if trigger else ""
        excerpts_html += f"""
<div style="background:{bg};border-left:3px solid {color};padding:0.8rem 1rem;margin:0.8rem 0">
  <p style="margin:0 0 0.4rem">
    <strong>{_esc(entry['parent'])} → {_esc(sub.get('step'))}{depth_suffix}</strong>
    <span style="background:{color};color:#fff;padding:1px 8px;border-radius:3px;font-size:0.7em;margin-left:0.5rem">{kind}</span>
  </p>
  {trigger_html}
  <p style="margin:0 0 0.4rem;color:#4b5563;font-size:0.9em">{_esc(text)}</p>
  {bumps_html}
  {flags_html}
</div>
""".strip()

    return f"""
<h2>Downsells em popup (sub-etapas intra-página)</h2>
<p style="font-size:0.85rem;color:#6b7280">
Estes são popups acionados quando o usuário clica em "No Thanks" na oferta
do upsell principal. Cada par <code>popupopen{{N}} ↔ esconderpopup{{N}}</code>
foi descoberto deterministicamente. Sub-popups (depth=2) aparecem quando
um popup tem dentro outro <code>popupopen</code> — recusa-de-recusa.
A oferta de UPSELL principal NÃO aparece aqui (está no preço da etapa pai,
vinda do container <code>esconder</code> revelado após a VSL).
</p>
{cards}
<table>
  <thead>
    <tr>
      <th>Etapa pai</th><th>Popup</th><th>Tipo</th><th>Codename</th>
      <th>Preço (com bump)</th><th>Âncoras</th><th>Aceitar</th><th>Recusar</th>
    </tr>
  </thead>
  <tbody>{"".join(rows)}
  </tbody>
</table>
<h3>Conteúdo capturado por popup</h3>
{excerpts_html}
""".strip()


# ---------------------------------------------------------------------------
# Renderizadores COMPACTOS — modo "Análise enxuta" (mapeamento documental).
# Foco: estrutura + preços + codenames + popups. Sem julgamento, sem flags,
# sem análise de network/PII/dark patterns/cloaking técnico detalhado.
# ---------------------------------------------------------------------------


def _render_variants_inline(variants: list, current_codename: str | None) -> str:
    """Renderiza variantes adicionais (quando há >1 oferta na mesma etapa).

    Retorna HTML como '<div>...Variantes: X (Y potes), Z (W potes)</div>'
    ou string vazia se há só uma variante (ou nenhuma além da principal).
    """
    if not variants or len(variants) <= 1:
        return ""
    # Mostra variantes que NÃO são a principal (current_codename)
    others = [v for v in variants if v.get("codename") != current_codename]
    if not others:
        return ""
    items = []
    for v in others:
        cn = v.get("codename")
        label = format_product_display(cn)
        items.append(f'<code>{_esc(label)}</code>')
    return (
        f'<div style="font-size:0.85em;color:#6b21a8;margin-top:0.2rem">'
        f'<strong>{len(variants)} ofertas selecionáveis nesta etapa:</strong> '
        f'{", ".join(items)} (além da padrão acima)'
        f'</div>'
    )


def _render_type_badge(step_type: dict) -> str:
    """Renderiza badge colorido com o tipo da etapa (CHECKOUT, UPSELL N, DOWNSELL, etc.)."""
    return (
        f'<span style="display:inline-block;background:{step_type["color"]};'
        f'color:#fff;font-size:0.7rem;font-weight:700;letter-spacing:0.04em;'
        f'padding:0.15rem 0.5rem;border-radius:3px;margin-right:0.5rem;'
        f'vertical-align:middle">{_esc(step_type["label"])}</span>'
    )


def _classify_steps_positional(steps: list[dict]) -> list[dict]:
    """Classifica todas as etapas com fallback posicional para UPSELL N.

    Quando `classify_step_type` retorna "unknown" para uma etapa que está
    entre o CHECKOUT e o THANK YOU (caso típico de seller com slug por nome
    do produto: /karylief369/, /xelovita/, /wellnessbox/), atribui
    "UPSELL N" sequencialmente.
    """
    types = [classify_step_type(s) for s in steps]
    upsell_seq = 0
    for i, t in enumerate(types):
        if t["kind"] == "unknown":
            upsell_seq += 1
            types[i] = {
                "kind": "upsell",
                "label": f"UPSELL {upsell_seq}",
                "color": "#059669",
            }
        elif t["kind"] == "upsell" and t["label"] == "UPSELL":
            # Upsell genérico de URL BuyGoods sem número — numera por posição
            upsell_seq += 1
            types[i] = {**t, "label": f"UPSELL {upsell_seq}"}
        elif t["kind"] == "upsell":
            # Upsell já vem numerado do codename Elementor BR
            m = re.search(r"UPSELL (\d+)", t["label"])
            if m:
                upsell_seq = max(upsell_seq, int(m.group(1)))
    return types


def render_funnel_map_compact_html(funnel_data: dict) -> str:
    """Mapa do funil compacto com tags coloridas por tipo + setas de fluxo.

    Cada etapa principal recebe um badge ([CHECKOUT], [UPSELL 1], [THANK YOU], ...).
    Entre etapas principais: seta vertical "↓" (navegação).
    Sub-etapas (popups de recusa): seta lateral "⤷" indentada.
    Mostra variantes adicionais quando o seller coloca >1 kit na mesma página.
    """
    items = []
    steps = funnel_data.get("steps") or []
    total = len(steps)
    step_types = _classify_steps_positional(steps)

    for i, step in enumerate(steps):
        label = _esc(step.get("step"))
        title = _esc(step.get("title"))
        codename = step.get("product_codename")
        product_display = format_product_display(codename)
        product_html = (
            f' · <strong>{_esc(product_display)}</strong>' if codename else ""
        )
        urls = _step_effective_urls(step)
        advertised = step.get("advertised_price_usd")
        price_html = (
            f' · <strong>{_fmt_usd(advertised)}</strong>'
            if advertised is not None else ""
        )
        step_type = step_types[i]
        badge = _render_type_badge(step_type)

        url_line = f'<span style="color:#6b7280">URL:</span> {_link(urls["primary"])}'

        # Variantes (múltiplas ofertas na mesma página)
        variants_html = _render_variants_inline(step.get("variants") or [], codename)

        # Sub-etapas: linha resumida por popup, com seta lateral "⤷"
        sub_lis = []
        for sub in step.get("sub_steps") or []:
            if sub.get("error"):
                continue
            sub_label = _esc(sub.get("step"))
            sub_codename = sub.get("codename")
            sub_product = format_product_display(sub_codename)
            sub_product_html = f' · <strong>{_esc(sub_product)}</strong>' if sub_codename else ""
            sub_advertised = sub.get("advertised_price_usd")
            sub_price = (
                f' · <strong>{_fmt_usd(sub_advertised)}</strong>'
                if sub_advertised is not None else ""
            )
            depth = sub.get("depth") or 1
            sub_type = classify_step_type(sub)
            sub_badge = _render_type_badge(sub_type)
            indent = 1.5 * depth
            arrow = (
                '<span style="color:#a855f7;font-weight:700;margin-right:0.4rem">⤷</span>'
            )
            sub_variants_html = _render_variants_inline(
                sub.get("variants") or [], sub_codename
            )
            sub_lis.append(
                f'<li style="margin-left:{indent}rem;color:#6b21a8;margin-top:0.3rem">'
                f'{arrow}{sub_badge}<strong>{sub_label}</strong>{sub_product_html}{sub_price}'
                f'{sub_variants_html}'
                f'</li>'
            )
        sub_html = (
            f'<ul style="list-style:none;padding-left:0.75rem;margin-top:0.3rem;'
            f'border-left:2px dashed #c084fc">{"".join(sub_lis)}</ul>'
            if sub_lis else ""
        )

        # Seta vertical entre etapas principais (não no final)
        arrow_down = (
            '<div style="text-align:center;color:#94a3b8;font-size:1.1rem;'
            'line-height:1;margin:0.4rem 0">↓</div>'
            if i < total - 1 else ""
        )

        items.append(f"""
  <li style="margin-bottom:0.4rem;list-style:none">
    <div>{badge}<strong>{label} — {title}</strong>{product_html}{price_html}</div>
    <div style="margin-top:0.2rem">{url_line}</div>
    {variants_html}
    {sub_html}
  </li>
  {arrow_down}""")

    if not items:
        items = ['<li style="list-style:none">Nenhuma etapa mapeada.</li>']

    return f"""
<h2>Mapa do funil (compacto)</h2>
<ul style="list-style:none;padding-left:0;margin:0">{"".join(items)}
</ul>
""".strip()


def render_prices_compact_html(funnel_data: dict) -> str:
    """Tabela de preços enxuta: 5 colunas (Etapa, Produto, Anunciado, Cobrado, Status).

    Quando uma etapa tem múltiplas variantes (vários kits selecionáveis na
    mesma página), cada variante adicional vira sub-linha cinza.
    """
    rows = []
    for step in funnel_data.get("steps") or []:
        label = _esc(step.get("step"))
        codename = step.get("product_codename")
        product_display = format_product_display(codename)
        product_html = (
            f'<strong>{_esc(product_display)}</strong>' if codename else "—"
        )
        advertised = step.get("advertised_price_usd")
        fb = step.get("fallback_check") or {}
        real = fb.get("real_price_usd")
        if advertised is None or real is None:
            status = '<span style="color:#6b7280">— (dados incompletos)</span>'
        else:
            diff = real - advertised
            if abs(diff) <= 0.50:
                status = '<span style="color:#059669">OK</span>'
            elif diff > 0:
                status = (
                    f'<span style="color:#dc2626;font-weight:600">'
                    f'Surpresa de cobrança (+{_fmt_usd(diff)})</span>'
                )
            else:
                status = '<span style="color:#f59e0b">Cobrado &lt; anunciado</span>'
        rows.append(f"""
    <tr>
      <td>{label}</td>
      <td>{product_html}</td>
      <td>{_fmt_usd(advertised)}</td>
      <td>{_fmt_usd(real)}</td>
      <td>{status}</td>
    </tr>""")

        # Variantes adicionais (outros kits selecionáveis na MESMA página do
        # upsell — sem preço próprio na coleta atual, só listadas para
        # mapeamento).
        variants = step.get("variants") or []
        for v in variants:
            v_cn = v.get("codename")
            if v_cn == codename:
                continue  # já mostrado como linha principal
            v_product = format_product_display(v_cn)
            rows.append(f"""
    <tr style="background:#f9fafb">
      <td style="padding-left:1.5rem;color:#6b7280">↳ <em>variante</em></td>
      <td>{_esc(v_product)}</td>
      <td><span style="color:#9ca3af">—</span></td>
      <td><span style="color:#9ca3af">— (mesma página)</span></td>
      <td><span style="color:#6b7280">Outra oferta selecionável</span></td>
    </tr>""")

        # Sub-etapas (downsells em popup): linha indentada roxa
        for sub in step.get("sub_steps") or []:
            if sub.get("error"):
                continue
            sub_label = _esc(sub.get("step"))
            sub_codename = sub.get("codename")
            sub_product = format_product_display(sub_codename)
            sub_product_html = (
                f'<strong>{_esc(sub_product)}</strong>' if sub_codename else "—"
            )
            sub_advertised = sub.get("advertised_price_usd")
            sub_effective = sub.get("effective_advertised_usd")
            price_display = _fmt_usd(sub_advertised)
            if sub_effective and sub_effective != sub_advertised:
                price_display = f'{_fmt_usd(sub_advertised)} → <strong>{_fmt_usd(sub_effective)}</strong>'
            depth = sub.get("depth") or 1
            indent = "3rem" if depth >= 2 else "1.5rem"
            prefix = "↳↳" if depth >= 2 else "↳"
            rows.append(f"""
    <tr style="background:#faf5ff">
      <td style="padding-left:{indent}">{prefix} <em>{sub_label}</em></td>
      <td>{sub_product_html}</td>
      <td>{price_display}</td>
      <td><span style="color:#9ca3af">— (popup)</span></td>
      <td><span style="color:#a855f7">Downsell</span></td>
    </tr>""")

            # Variantes do sub-step (raro, mas suportado)
            sub_variants = sub.get("variants") or []
            for sv in sub_variants:
                sv_cn = sv.get("codename")
                if sv_cn == sub_codename:
                    continue
                sv_product = format_product_display(sv_cn)
                sv_indent = "4.5rem" if depth >= 2 else "3rem"
                rows.append(f"""
    <tr style="background:#f9fafb">
      <td style="padding-left:{sv_indent};color:#6b7280">↳ <em>variante</em></td>
      <td>{_esc(sv_product)}</td>
      <td><span style="color:#9ca3af">—</span></td>
      <td><span style="color:#9ca3af">— (popup)</span></td>
      <td><span style="color:#6b7280">Outra oferta no popup</span></td>
    </tr>""")

    if not rows:
        rows = ['<tr><td colspan="5">Nenhuma etapa coletada.</td></tr>']

    return f"""
<h2>Preços (compacto)</h2>
<table>
  <thead>
    <tr><th>Etapa</th><th>Produto</th><th>Anunciado</th><th>Cobrado</th><th>Status</th></tr>
  </thead>
  <tbody>{"".join(rows)}
  </tbody>
</table>
""".strip()


def render_cloaking_simple_html(funnel_data: dict) -> str:
    """Cloaking minimal: card + tabela 2 colunas (etapa, URL comprador) só se detectado.

    Retorna string vazia se nenhuma etapa tem cloaking (Claude omite a section).
    """
    steps = funnel_data.get("steps") or []
    cloaked_steps = []
    for step in steps:
        urls = _step_effective_urls(step)
        if urls["cloaking"]:
            cloaked_steps.append((step.get("step"), urls["primary"]))

    if not cloaked_steps:
        # Não retorna vazio — mostra o card verde, para o usuário ver
        # explicitamente que checagem foi feita.
        return f"""
<h2>Cloaking</h2>
<div style="display:flex;gap:10px;margin:14px 0">
  {_card_html("Etapas com cloaking", f"0 de {len(steps)}", "#059669")}
</div>
<p style="font-size:0.9rem;color:#374151">
Não foi detectada variação A/B condicional (cloaking) em nenhuma etapa.
Revisores e compradores veem o mesmo conteúdo nas URLs deste funil.
</p>
""".strip()

    rows = "".join(
        f'<tr><td>{_esc(label)}</td><td>{_link(url)}</td></tr>'
        for label, url in cloaked_steps
    )

    return f"""
<h2>Cloaking</h2>
<div style="display:flex;gap:10px;margin:14px 0">
  {_card_html("Etapas com cloaking", f"{len(cloaked_steps)} de {len(steps)}", "#dc2626")}
</div>
<table>
  <thead><tr><th>Etapa</th><th>URL do comprador real</th></tr></thead>
  <tbody>{rows}</tbody>
</table>
""".strip()


def render_codenames_bumps_html(funnel_data: dict) -> str:
    """Lista flat de produtos detectados + lista de order bumps pré-marcados.

    Cada produto aparece como 'Nome (N potes)' seguido do codename completo
    em cinza pequeno. Variantes (múltiplas ofertas na mesma página) também
    são incluídas mesmo sem preço próprio coletado.
    """
    steps = funnel_data.get("steps") or []

    # Produtos: ordem de aparição. Cada item tem (codename, contexto, preço).
    products_seen: list[dict] = []
    keys_seen: set[str] = set()

    def add_codename(cn: str | None, context: str, price=None):
        if cn and cn not in keys_seen:
            keys_seen.add(cn)
            products_seen.append({
                "codename": cn,
                "context": context,
                "price": price,
            })

    for step in steps:
        step_label = step.get("step", "?")
        # Codename principal da etapa
        add_codename(
            step.get("product_codename"),
            f"{step_label} (oferta principal)",
            step.get("advertised_price_usd"),
        )
        # Variantes (outras ofertas selecionáveis na mesma página)
        for v in step.get("variants") or []:
            add_codename(
                v.get("codename"),
                f"{step_label} (variante na mesma página)",
                None,
            )
        # Sub-etapas (downsells em popup)
        for sub in step.get("sub_steps") or []:
            if sub.get("error"):
                continue
            add_codename(
                sub.get("codename"),
                f"{step_label} → {sub.get('step', '?')}",
                sub.get("advertised_price_usd"),
            )
            for v in sub.get("variants") or []:
                add_codename(
                    v.get("codename"),
                    f"{step_label} → {sub.get('step', '?')} (variante)",
                    None,
                )

    if products_seen:
        products_lis = "".join(
            f'<li>'
            f'<strong>{_esc(format_product_display(p["codename"]))}</strong> '
            f'<span style="color:#9ca3af;font-size:0.85em">'
            f'<code>{_esc(p["codename"])}</code></span><br>'
            f'<span style="color:#6b7280;font-size:0.9em">{_esc(p["context"])}</span>'
            f'{" — " + _fmt_usd(p["price"]) if p["price"] is not None else ""}'
            f'</li>'
            for p in products_seen
        )
        codenames_html = (
            f"<h3>Produtos detectados ({len(products_seen)})</h3>"
            f"<ul>{products_lis}</ul>"
        )
    else:
        codenames_html = (
            "<h3>Produtos detectados</h3>"
            "<p>Nenhum produto detectado.</p>"
        )

    # Order bumps: só os checked=True E não-acceptance, de qualquer etapa
    bumps_found: list[dict] = []
    for step in steps:
        step_label = step.get("step", "?")
        for b in step.get("order_bumps") or []:
            if b.get("checked") and not b.get("is_acceptance"):
                bumps_found.append({
                    "label": b.get("label") or "",
                    "price": b.get("price_usd"),
                    "context": f"{step_label} (upsell pós-VSL)",
                })
        # Bumps em sub-etapas (raro mas possível)
        for sub in step.get("sub_steps") or []:
            if sub.get("error"):
                continue
            for b in sub.get("order_bumps") or []:
                if b.get("checked") and not b.get("is_acceptance"):
                    bumps_found.append({
                        "label": b.get("label") or "",
                        "price": b.get("price_usd"),
                        "context": f"{step_label} → {sub.get('step', '?')} (popup)",
                    })

    if bumps_found:
        bumps_lis = "".join(
            f'<li>{_esc((b["label"] or "")[:120])} — '
            f'<strong>{_fmt_usd(b["price"])}</strong> '
            f'<span style="color:#6b7280">({_esc(b["context"])})</span>'
            f'</li>'
            for b in bumps_found
        )
        bumps_html = (
            f"<h3>Order bumps pré-marcados ({len(bumps_found)})</h3>"
            f"<ul>{bumps_lis}</ul>"
        )
    else:
        bumps_html = (
            "<h3>Order bumps pré-marcados</h3>"
            "<p>Nenhum order bump pré-marcado detectado.</p>"
        )

    return f"""
<h2>Codenames e order bumps</h2>
{codenames_html}
{bumps_html}
""".strip()


def render_compact_blocks(funnel_data: dict) -> dict:
    """Versão enxuta dos blocos factuais para o modo 'mapeamento'.

    PRESERVADO mas não chamado por `generate_report` no fluxo atual — o modo
    "compact" passou a usar `render_url_tree_html` + `build_insights_data`.
    Mantido para reativação futura via SYSTEM_PROMPT_COMPACT.
    """
    return {
        "validation_html": render_validation_html(funnel_data),
        "map_compact_html": render_funnel_map_compact_html(funnel_data),
        "prices_compact_html": render_prices_compact_html(funnel_data),
        "cloaking_simple_html": render_cloaking_simple_html(funnel_data),
        "codenames_bumps_html": render_codenames_bumps_html(funnel_data),
    }


# ---------------------------------------------------------------------------
# Modo MINIMAL — árvore de URLs + 1 parágrafo de insights
# ---------------------------------------------------------------------------

def _sub_step_is_real_downsell(sub: dict, parent_codename: str | None) -> bool:
    """Sub-popup vira sub-galho da árvore só se tem accept_url BuyGoods com
    codename DIFERENTE do pai. Caso contrário (gamificação decorativa, ou popup
    que aceita o mesmo produto), vira flag 'investigar' no card pai.
    """
    accept = (sub.get("accept_url") or "").lower()
    if "buygoods.com/secure/upsell" not in accept:
        return False
    sub_cn = (sub.get("codename") or "").strip()
    if not sub_cn:
        return False
    if parent_codename and sub_cn == parent_codename:
        return False
    return True


def build_insights_data(funnel_data: dict) -> dict:
    """Coleta sinais factuais para o parágrafo de insights do Claude.

    Foca em 3 categorias (cloaking, popups, gamificação) — sem preço, sem
    codename normalizado, sem veredito. Cada item vira fato citável.
    """
    cloaking: list[dict] = []
    popups: list[dict] = []
    gamification: list[dict] = []

    for step in funnel_data.get("steps") or []:
        step_label = step.get("step") or "?"

        # Cloaking — usa cloaking_probe (sim/não + evidência sucinta)
        cp = step.get("cloaking_probe") or {}
        if cp.get("is_cloaking_likely"):
            ev = cp.get("evidence") or {}
            evidence_bits = []
            if ev.get("vturb_players_only_in_buyer"):
                evidence_bits.append(
                    f"player VTurb só aparece para comprador "
                    f"({', '.join(ev['vturb_players_only_in_buyer'][:2])})"
                )
            if ev.get("copy_classes_in_buyer"):
                evidence_bits.append(
                    f"classes copy-* só no comprador "
                    f"({', '.join(ev['copy_classes_in_buyer'][:3])})"
                )
            delta = ev.get("html_delta_pct") or 0
            if delta and delta > 10:
                evidence_bits.append(f"HTML difere {delta:.0f}% entre versões")
            cloaking.append({
                "step": step_label,
                "evidence": "; ".join(evidence_bits) or "diferenças entre visitas detectadas",
            })

        # Popups — separados em downsell real (vira sub-galho) vs investigar
        parent_cn = step.get("product_codename")
        sub_steps = step.get("sub_steps") or []
        for sub in sub_steps:
            if sub.get("error"):
                continue
            kind = sub.get("kind") or ""
            popup_n = sub.get("popup_number")
            has_real = _sub_step_is_real_downsell(sub, parent_cn)
            if has_real:
                popups.append({
                    "step": step_label,
                    "popup_n": popup_n,
                    "kind": "downsell_real",
                    "has_buygoods_accept": True,
                })
            else:
                # Popup detectado mas sem oferta BuyGoods nova → investigar
                popups.append({
                    "step": step_label,
                    "popup_n": popup_n,
                    "kind": "investigar",
                    "has_buygoods_accept": False,
                    "kind_keyword": sub.get("kind_keyword"),
                    "trigger_text": (sub.get("trigger_text") or "")[:80],
                })
            # Sinal de gamificação a partir do sub_step
            if kind == "gamification" or sub.get("kind_keyword"):
                gamification.append({
                    "step": step_label,
                    "evidence": (
                        f"popup #{popup_n}: keyword '{sub.get('kind_keyword') or kind}'"
                    ),
                })

        # Gamificação a partir dos sinais DOM passivos da página.
        # Filtros anti-falso-positivo: o seletor JS `[class*='spin']` casa
        # com `spinner-border`, `vt-loading-android-spinner` (loading do
        # VTurb), etc. Aqui no builder excluímos classes claramente de
        # loading/UI. E predetermined_win_text sozinho é fraco (testimonials
        # têm "WINNER") — só consideramos se vier acompanhado de canvas ou
        # classe de scratch/wheel/prize/raspadinha real.
        dom = step.get("dom_signals") or {}
        gamif = dom.get("gamification") or {}
        gcls_raw = gamif.get("gamified_classes") or []
        gcls_clean = [
            c for c in gcls_raw
            if not re.search(r"\b(spinner|loading|vt-loading)\b", c, re.I)
        ]
        # Sinal "forte" = canvas presente OU classe real (scratch/wheel/prize/raspadinha)
        has_real_class = any(
            re.search(r"\b(scratch|wheel|prize|raspadinha)\w*\b", c, re.I)
            for c in gcls_clean
        )
        has_real_signal = bool(gamif.get("canvas_count")) or has_real_class
        if has_real_signal:
            evidence_bits = []
            if gamif.get("canvas_count"):
                evidence_bits.append(f"{gamif['canvas_count']} elemento(s) canvas")
            if gcls_clean:
                evidence_bits.append(
                    f"classes gamificadas ({', '.join(gcls_clean[:2])})"
                )
            if gamif.get("predetermined_win_text"):
                evidence_bits.append("texto de vitória pré-determinada")
            gamification.append({
                "step": step_label,
                "evidence": "; ".join(evidence_bits),
            })

    return {
        "cloaking": cloaking,
        "popups": popups,
        "gamification": gamification,
    }


def render_url_tree_html(funnel_data: dict) -> str:
    """Renderiza a árvore enxuta de URLs por etapa.

    Por etapa principal mostra:
      - Badge colorido por tipo ([CHECKOUT]/[UPSELL N]/[DOWNSELL]/[THANK YOU])
      - URL limpa (revisor / canonical)
      - URL comprador real (com item/order_id_global/flag_frontend)
      - Accept URL (próximo nó do funil)
      - Parâmetros buyer listados
      - Flag ⚠ "investigar" quando há popup interno sem nova URL
      - Seta ↓ entre etapas principais
      - Sub-galhos ⤷ para downsells reais (popup com accept_url BuyGoods novo)
    """
    steps = funnel_data.get("steps") or []
    if not steps:
        return "<h2>Árvore do funil</h2><p>Nenhuma etapa mapeada.</p>"

    step_types = _classify_steps_positional(steps)
    total = len(steps)
    items: list[str] = []

    for i, step in enumerate(steps):
        urls = _step_effective_urls(step)
        cp = step.get("cloaking_probe") or {}
        buyer_url = cp.get("buyer_url") or urls.get("primary")
        clean_url = cp.get("clean_url") or urls.get("alternate") or step.get("page_url")
        # Se não houve cloaking_probe, primary já é a URL única; clean fica igual.
        if not buyer_url:
            buyer_url = step.get("page_url")
        accept_url = step.get("accept_url")

        # Parâmetros buyer — TODOS os params presentes na buyer_url. Não
        # filtramos por allowlist: sellers diferentes usam nomes distintos
        # (sessid, vid1, external_order_id, fnid, pfnid, c, b, fid, pg...) e
        # esconder algum quebra a reprodução manual. `redirect` fica oculto
        # porque é Base64 longo redundante com a URL navegada.
        param_bits: list[str] = []
        try:
            qs = parse_qs(urlparse(buyer_url or "").query)
            # Ordem: chaves canônicas BuyGoods primeiro, depois o restante na
            # ordem que apareceu na URL (dict preserva ordem em Py3.7+).
            canonical = ("item", "order_id_global", "flag_frontend",
                         "product_codename", "aff_id", "account_id")
            ordered_keys = [k for k in canonical if k in qs] + [
                k for k in qs if k not in canonical and k != "redirect"
            ]
            for key in ordered_keys:
                values = qs.get(key) or []
                if not values:
                    continue
                param_bits.append(f"<code>{_esc(key)}={_esc(values[0])}</code>")
        except Exception:
            pass

        # Sub-galhos: separar downsells reais de popups "investigar"
        parent_cn = step.get("product_codename")
        real_downsells: list[dict] = []
        investigate_popups: list[dict] = []
        for sub in step.get("sub_steps") or []:
            if sub.get("error"):
                continue
            if _sub_step_is_real_downsell(sub, parent_cn):
                real_downsells.append(sub)
            else:
                investigate_popups.append(sub)

        badge = _render_type_badge(step_types[i])
        title = _esc(step.get("title") or "")
        step_label = _esc(step.get("step") or "")
        same_page_tag = ""
        if step.get("same_page_as_previous"):
            same_page_tag = (
                '<span style="display:inline-block;background:#fef3c7;'
                'color:#92400e;font-size:0.7rem;font-weight:600;'
                'padding:0.1rem 0.45rem;border-radius:3px;margin-left:0.5rem;'
                'vertical-align:middle" '
                'title="Etapa segue na mesma URL — provavelmente downsell em popup/modal">'
                '⤴ mesmo URL da etapa anterior</span>'
            )

        def _url_row(label: str, url: str | None) -> str:
            if not url:
                return ""
            return (
                f'<div style="margin:0.2rem 0;font-size:0.92rem">'
                f'<span style="color:#6b7280;font-weight:600;display:inline-block;'
                f'min-width:9rem">{label}</span>'
                f'{_link(url)}'
                f'</div>'
            )

        url_lines = (
            _url_row("URL limpa:", clean_url)
            + _url_row("URL comprador:", buyer_url)
            + _url_row("Accept (próx):", accept_url)
        )

        params_html = ""
        if param_bits:
            params_html = (
                f'<div style="margin:0.3rem 0;font-size:0.85rem;color:#6b7280">'
                f'Parâmetros injetados: {" ".join(param_bits)}'
                f'</div>'
            )

        investigate_html = ""
        if investigate_popups:
            details = []
            for p in investigate_popups:
                pn = p.get("popup_number")
                kw = p.get("kind_keyword") or p.get("kind") or ""
                tt = (p.get("trigger_text") or "").strip()
                bit = f"popup #{pn}"
                if kw:
                    bit += f" ({_esc(kw)})"
                if tt:
                    bit += f" — gatilho: \"{_esc(tt[:50])}\""
                details.append(bit)
            investigate_html = (
                f'<div style="margin:0.4rem 0 0.2rem;padding:0.4rem 0.6rem;'
                f'background:#fef3c7;border-left:3px solid #f59e0b;'
                f'font-size:0.85rem;color:#92400e">'
                f'⚠ <strong>Investigar:</strong> popup interno detectado sem URL nova '
                f'({"; ".join(details)})'
                f'</div>'
            )

        # Sub-galhos de downsell real
        sub_lis: list[str] = []
        for sub in real_downsells:
            sub_type = classify_step_type(sub)
            sub_badge = _render_type_badge(sub_type)
            sub_accept = sub.get("accept_url") or ""
            sub_label = _esc(sub.get("step") or f"Popup #{sub.get('popup_number') or '?'}")
            sub_cn = sub.get("codename") or ""
            cn_html = f' · <code>{_esc(sub_cn)}</code>' if sub_cn else ""
            sub_lis.append(
                f'<li style="margin:0.4rem 0 0.4rem 1.5rem;padding-left:0.5rem;'
                f'border-left:2px dashed #c084fc">'
                f'<div><span style="color:#a855f7;font-weight:700;margin-right:0.4rem">⤷</span>'
                f'{sub_badge}<strong>{sub_label}</strong>{cn_html}</div>'
                f'<div style="margin-top:0.2rem">'
                f'<span style="color:#6b7280;font-weight:600;display:inline-block;'
                f'min-width:9rem">URL comprador:</span>{_link(sub_accept)}'
                f'</div>'
                f'</li>'
            )
        sub_html = (
            f'<ul style="list-style:none;padding-left:0;margin:0.3rem 0 0">'
            f'{"".join(sub_lis)}</ul>'
            if sub_lis else ""
        )

        arrow_down = (
            '<div style="text-align:center;color:#94a3b8;font-size:1.2rem;'
            'line-height:1;margin:0.5rem 0">↓</div>'
            if i < total - 1 else ""
        )

        items.append(
            f'<li style="margin:0;padding:0.6rem 0.8rem;background:#f9fafb;'
            f'border:1px solid #e5e7eb;border-radius:6px;list-style:none">'
            f'<div style="margin-bottom:0.3rem">{badge}'
            f'<strong>{step_label}{" — " + title if title else ""}</strong>'
            f'{same_page_tag}'
            f'</div>'
            f'{url_lines}'
            f'{params_html}'
            f'{investigate_html}'
            f'{sub_html}'
            f'</li>'
            f'{arrow_down}'
        )

    return (
        '<h2>Árvore do funil</h2>'
        '<ul style="list-style:none;padding-left:0;margin:0">'
        + "".join(items)
        + '</ul>'
    )


SYSTEM_PROMPT_MINIMAL = """Você produz APENAS o parágrafo de pontos de atenção
de um relatório enxuto de funil BuyGoods.

A árvore de URLs já está renderizada por Python (NÃO é seu trabalho colar nem
recriar). Sua entrega é UMA única `<section>` com `<h2>Pontos de atenção</h2>`
e UM ÚNICO parágrafo (4-6 linhas, frases curtas) descrevendo apenas os fatos
do bloco `<<<INSIGHTS_DATA>>>`.

# O que o parágrafo deve cobrir (e SÓ isso)

- **Cloaking**: se há etapas com `is_cloaking_likely=true`, cite quais e a
  evidência sucinta. Ex: "Cloaking detectado nas Etapas 1 e 2 — player VTurb só
  aparece para comprador real". Se nenhuma, não mencione.
- **Popups internos**: cite etapas com sub-galhos de downsell real (têm
  accept_url BuyGoods nova) E etapas com flag "investigar" (popup detectado
  sem URL nova). Ex: "Etapa 1 tem 2 downsells encadeados em popup; Etapa 2 tem
  popup interno sem nova URL — investigar manualmente".
- **Gamificação**: se há sinais (canvas, classes scratch/spin/wheel/prize,
  keywords como "special gift"/"raspadinha"), cite a etapa e a evidência. Ex:
  "Etapa 1 tem indícios de gamificação (2 canvases, classe 'scratchcard')".

# Proibido

- Veredicto Legítimo/Suspeito/Golpe.
- Recomendações para o time.
- Citar preços, codenames, kits, order bumps.
- Comentar dark patterns, network, PII, cookies, scripts.
- Adjetivos de juízo ("preocupante", "agressivo", "abusivo").
- Sugerir ações.

# Formato

- HTML puro, sem markdown, sem `<html>/<head>/<body>`.
- Português brasileiro, registro descritivo neutro.
- Se TODAS as 3 categorias estiverem vazias, escreva: "Não foram detectados
  sinais de cloaking, popups internos ou gamificação nas etapas analisadas."
- O parágrafo deve caber em 4-6 linhas. Sem digressão. Sem repetir o que já
  está visível na árvore."""


def render_factual_blocks(funnel_data: dict) -> dict:
    """Renderiza todos os blocos factuais e retorna como dict para o prompt."""
    return {
        "validation_html": render_validation_html(funnel_data),
        "funnel_map_html": render_funnel_map_html(funnel_data),
        "prices_html": render_prices_html(funnel_data),
        "risk_flags_html": render_risk_flags_html(funnel_data),
        "cloaking_dom_html": render_cloaking_dom_html(funnel_data),
        "network_html": render_network_html(funnel_data),
        "dark_patterns_html": render_dark_patterns_html(funnel_data),
        "downsells_html": render_downsells_html(funnel_data),
    }


# ---------------------------------------------------------------------------
# Geração do relatório via Anthropic
# ---------------------------------------------------------------------------

def generate_report(funnel_data: dict, mode: str = "expanded") -> str:
    """Gera o relatório.

    Estratégia híbrida:
      1. Python renderiza HTML determinístico das seções factuais (tabelas, mapas).
      2. Claude recebe esses blocos + JSON cru e produz narrativa intercalada.

    Modos:
      - "expanded" (default): 8 blocos + narrativa profunda + veredicto + recomendações.
        max_tokens=16384.
      - "compact": 5 blocos enxutos + 1 parágrafo descritivo por seção.
        Sem julgamento, sem flags, sem veredicto. max_tokens=4000.
    """
    client = Anthropic(api_key=ANTHROPIC_API_KEY)
    payload = json.dumps(funnel_data, ensure_ascii=False, indent=2)

    if mode == "compact":
        # MODO MINIMAL: árvore de URLs renderizada DIRETO em Python (não passa
        # pelo Claude — assim funis com muitas etapas não são truncados pelo
        # max_tokens). Claude gera apenas o parágrafo de insights, que é
        # concatenado ao HTML da árvore aqui no Python.
        url_tree_html = render_url_tree_html(funnel_data)
        insights_data = build_insights_data(funnel_data)

        response = client.messages.create(
            model=CLAUDE_MODEL,
            max_tokens=2048,
            temperature=0,
            system=SYSTEM_PROMPT_MINIMAL,
            messages=[{
                "role": "user",
                "content": (
                    "Os fatos coletados estão abaixo em INSIGHTS_DATA. Escreva "
                    "APENAS a section <h2>Pontos de atenção</h2> com um único "
                    "parágrafo, conforme as regras do system prompt. Não cole "
                    "a árvore — ela já está pronta.\n\n"
                    "<<<INSIGHTS_DATA>>>\n"
                    f"{json.dumps(insights_data, ensure_ascii=False, indent=2)}\n"
                    "<<</INSIGHTS_DATA>>>"
                ),
            }],
        )
        insights_html = "".join(
            getattr(b, "text", "")
            for b in response.content
            if getattr(b, "type", "") == "text"
        ) or "<section><h2>Pontos de atenção</h2><p>Não foi possível gerar insights.</p></section>"

        return url_tree_html + "\n" + insights_html
    if mode == "compact_via_claude_DISABLED":
        # PRESERVADO — caminho antigo onde Claude colava a árvore inteira.
        # Truncava funis com 6+ etapas; substituído pela renderização direta
        # acima. Mantido por referência.
        url_tree_html = render_url_tree_html(funnel_data)
        insights_data = build_insights_data(funnel_data)
        system_prompt = SYSTEM_PROMPT_MINIMAL
        max_tokens = 1500
        user_message = (
            "O bloco URL_TREE abaixo já foi renderizado pelo sistema — cole-o "
            "EXATAMENTE como veio. Use INSIGHTS_DATA para escrever o parágrafo "
            "único de pontos de atenção.\n\n"
            "<<<URL_TREE>>>\n"
            f"{url_tree_html}\n"
            "<<</URL_TREE>>>\n\n"
            "<<<INSIGHTS_DATA>>>\n"
            f"{json.dumps(insights_data, ensure_ascii=False, indent=2)}\n"
            "<<</INSIGHTS_DATA>>>"
        )
    else:
        blocks = render_factual_blocks(funnel_data)
        system_prompt = SYSTEM_PROMPT
        max_tokens = 16384
        user_message = (
            "Os 8 blocos HTML factuais abaixo já foram gerados pelo sistema — cole-os "
            "EXATAMENTE como vieram nas posições indicadas pelo system prompt. Use o JSON "
            "cru ao final como fonte de verdade para a parte interpretativa (resumo, "
            "análises, insights, veredicto, recomendações).\n\n"
            "<<<VALIDATION>>>\n"
            f"{blocks['validation_html']}\n"
            "<<</VALIDATION>>>\n\n"
            "<<<FUNNEL_MAP>>>\n"
            f"{blocks['funnel_map_html']}\n"
            "<<</FUNNEL_MAP>>>\n\n"
            "<<<PRICES>>>\n"
            f"{blocks['prices_html']}\n"
            "<<</PRICES>>>\n\n"
            "<<<RISK_FLAGS>>>\n"
            f"{blocks['risk_flags_html']}\n"
            "<<</RISK_FLAGS>>>\n\n"
            "<<<CLOAKING_DOM>>>\n"
            f"{blocks['cloaking_dom_html']}\n"
            "<<</CLOAKING_DOM>>>\n\n"
            "<<<NETWORK>>>\n"
            f"{blocks['network_html']}\n"
            "<<</NETWORK>>>\n\n"
            "<<<DARK_PATTERNS>>>\n"
            f"{blocks['dark_patterns_html']}\n"
            "<<</DARK_PATTERNS>>>\n\n"
            "<<<DOWNSELLS>>>\n"
            f"{blocks['downsells_html']}\n"
            "<<</DOWNSELLS>>>\n\n"
            "JSON cru de toda a coleta (use para interpretação e citação de detalhes):\n"
            f"```json\n{payload}\n```"
        )

    response = client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=max_tokens,
        temperature=0,
        system=system_prompt,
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

def run_analysis_job(job_id: str, checkout_url: str, mode: str = "expanded") -> None:
    job = JOBS[job_id]
    status_queue: Queue = job["status_queue"]
    try:
        funnel_data = walk_funnel(checkout_url, status_queue)
        mode_label = "enxuta" if mode == "compact" else "expandida"
        status_queue.put(
            f"Enviando dados para Claude gerar o relatório ({mode_label})..."
        )
        report_html = generate_report(funnel_data, mode=mode)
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
    mode = (data.get("mode") or "expanded").strip().lower()
    if mode not in ("compact", "expanded"):
        mode = "expanded"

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
            "mode": mode,
        }

    thread = threading.Thread(
        target=run_analysis_job, args=(job_id, url, mode), daemon=True
    )
    thread.start()
    return jsonify({"job_id": job_id, "mode": mode})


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

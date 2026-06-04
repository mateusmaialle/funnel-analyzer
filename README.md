# Funnel Analyzer

Aplicação web que analisa funis de venda BuyGoods a partir de uma URL de checkout,
mapeia todas as etapas (upsells e downsells), compara preço anunciado vs preço real cobrado
e gera um relatório consolidado via API da Anthropic (Claude).

## Stack
- Python + Flask
- Playwright (navegação headless determinística)
- Anthropic API (`claude-sonnet-4-5`) — gera o relatório final em uma única chamada
- BeautifulSoup4
- Deploy: Railway

## Como funciona
1. Usuário cola a URL do checkout BuyGoods.
2. Playwright extrai parâmetros, decodifica o `redirect` Base64 e caminha pelo funil (limite: 10 etapas).
3. Em cada etapa: captura preço anunciado, `product_codename`, links de aceitar/recusar e flags de risco.
4. Para cada upsell, segue o botão "aceitar" → captura o preço real no fallback `failed_upsell=1`.
5. Todos os dados são enviados em UMA chamada para Claude, que gera o relatório em HTML.
6. Frontend recebe o progresso em tempo real via Server-Sent Events.

## Executar localmente

```bash
# 1. Clone e entre na pasta
cd 07-CODIGO/funnel-analyzer

# 2. Crie o virtualenv
python3 -m venv venv
source venv/bin/activate

# 3. Instale dependências
pip install -r requirements.txt
playwright install chromium

# 4. Configure a chave da API
cp .env.example .env
# edite .env e cole sua ANTHROPIC_API_KEY

# 5. Rode
python app.py

# Abra http://localhost:5000
```

## Deploy no Railway

1. Criar conta em [railway.app](https://railway.app).
2. New Project → Deploy from GitHub repo → selecionar este repositório.
3. Em **Variables**, adicionar:
   - `ANTHROPIC_API_KEY` = sua chave da API Anthropic
4. O Railway detecta `Procfile` e `nixpacks.toml` automaticamente.
   - `nixpacks.toml` garante que Chromium + dependências do sistema sejam instalados.
   - Primeiro build demora ~3-5 min (instala Chromium).
5. Após o deploy, acessar a URL pública gerada pelo Railway.

> **Importante:** o Playwright precisa de Chromium nativo. O `Procfile` roda
> `playwright install --with-deps chromium` antes de iniciar o servidor —
> garantindo que mesmo num cold start o navegador esteja disponível.

## Estrutura

```
funnel-analyzer/
├── app.py                    # Flask + scraping + chamada Anthropic
├── templates/
│   └── index.html            # UI (Tailwind via CDN + SSE)
├── requirements.txt
├── Procfile                  # Railway: instala Chromium + roda app.py
├── nixpacks.toml             # build de Chromium no Railway
├── .env.example
├── .gitignore
├── BRIEFING.md               # spec original do projeto
└── README.md
```

## Limitações conhecidas
- Funcionário apenas para funis hospedados em `buygoods.com/secure/`.
- URLs de upsell são acessadas com parâmetros simulados (`order_id=TEST123456`, `aff_id=38`)
  para forçar o fallback de preço real — comportamento de produção pode divergir.
- Limite de 10 etapas para evitar loops infinitos.
- Detecção de flags por keyword matching simples; falsos positivos possíveis para `urgência falsa`.

## Variáveis de ambiente

| Variável            | Obrigatória | Default  | Descrição                      |
|---------------------|-------------|----------|--------------------------------|
| `ANTHROPIC_API_KEY` | sim         | —        | Chave da API Anthropic         |
| `PORT`              | não         | `5000`   | Porta HTTP (Railway sobrescreve) |

# Funnel Analyzer — Briefing de Desenvolvimento

## Objetivo
Criar uma aplicação web que analisa funis de venda do tipo BuyGoods a partir de uma URL de checkout, mapeando todas as etapas (upsells e downsells), comparando preços anunciados vs preços reais cobrados, e gerando um relatório consolidado via API da Anthropic.

---

## Stack
- Python + Flask (servidor web)
- Playwright (navegação headless)
- API da Anthropic — claude-sonnet-4-5 (geração do relatório)
- BeautifulSoup4 (parsing auxiliar)
- Deploy: Railway

---

## Lógica Técnica do Funil BuyGoods

Esta lógica é determinística — use-a como base para o scraping, sem precisar da API do Claude para navegar.

1. O checkout principal fica em `buygoods.com/secure/checkout.html` com os parâmetros: `account_id`, `product_codename`, `redirect` (valor codificado em Base64)

2. Decodificar o parâmetro `redirect` em Base64 revela a URL do Upsell01 (ex: `getsite.com/bg/Upsell01/`)

3. Nas páginas de Upsell e Downsell há sempre dois botões:
   - **Aceitar:** aponta para `buygoods.com/secure/upsell/` com novo `product_codename` e novo `redirect` em Base64
   - **Recusar:** aponta para a próxima etapa do funil (ex: Down01, Upsell02)

4. O botão aceitar é um **one-click upsell** — sem sessão válida, o BuyGoods faz fallback automático para `/secure/checkout.html?failed_upsell=1`, que exibe o preço real que seria cobrado no campo `Total USD`

5. Comparar o preço anunciado na página de upsell/downsell com o `Total USD` do checkout de fallback revela eventuais discrepâncias de preço

6. Flags de risco a detectar no texto das páginas:
   - Menções a: `autoship`, `recurring`, `subscription`, `monthly billing` → indicam cobrança recorrente oculta
   - Uso de nomes de celebridades ou médicos famosos (ex: "Dr. Oz") → indica marketing enganoso
   - Contadores de urgência falsa e número de pessoas online em tempo real → pressão psicológica

7. O funil termina quando não há mais botões apontando para novas etapas do BuyGoods. Limitar a no máximo 10 etapas para evitar loops infinitos.

---

## Fluxo da Aplicação

```
Usuário cola URL de checkout
        ↓
Playwright extrai parâmetros e decodifica redirect (Base64)
        ↓
Para cada etapa do funil (Upsell01, Down01, Upsell02...):
  - Navega para a página
  - Extrai preço anunciado, product_codename, destino aceitar, destino recusar, flags de risco
  - Navega para checkout de fallback do BuyGoods → captura preço real (Total USD)
        ↓
Todos os dados coletados são enviados em UMA única chamada à API do Claude
        ↓
Claude gera o relatório consolidado em português
        ↓
Relatório exibido na interface web formatado em HTML
```

---

## System Prompt para a API do Claude

```
Você é um especialista em análise de funis de venda e detecção de práticas abusivas.
Receberá dados estruturados de um funil de vendas coletados por web scraping.
Sua tarefa é gerar um relatório consolidado em português com:

1. Mapa completo do funil em formato de árvore de decisão
2. Tabela comparando preço anunciado vs preço real cobrado em cada etapa
3. Alertas de discrepância de preço (anunciado diferente do cobrado)
4. Flags de risco identificadas: autoship, cobrança recorrente, urgência falsa,
   uso de celebridades ou médicos fictícios, pressão psicológica
5. Veredicto final: Legítimo / Suspeito / Golpe Provável — com justificativa

Seja direto, objetivo e escreva em português brasileiro.
```

---

## Interface Web

Design simples e funcional, sem dependências externas pesadas. Pode usar Tailwind CSS via CDN.

Elementos obrigatórios:
- Campo de texto para colar a URL de checkout
- Botão "Analisar Funil"
- Área de status em tempo real mostrando o progresso ("Analisando etapa 1 de 3...", etc.)
- Área de resultado exibindo o relatório formatado em HTML
- Tratamento de erro amigável caso a URL seja inválida ou o funil não carregue

---

## Arquivos a Criar

| Arquivo | Descrição |
|---|---|
| `app.py` | Servidor Flask + lógica de scraping + chamada à API |
| `requirements.txt` | Dependências do projeto |
| `Procfile` | Configuração de deploy para o Railway |
| `.env.example` | Modelo de variáveis de ambiente |
| `README.md` | Instruções de deploy e uso |

### requirements.txt
```
flask
anthropic
playwright
beautifulsoup4
python-dotenv
```

### Procfile
```
web: python app.py
```

### .env.example
```
ANTHROPIC_API_KEY=sua_chave_aqui
```

---

## Regras Importantes de Implementação

- A chave da API deve ser lida exclusivamente de variável de ambiente (`ANTHROPIC_API_KEY`), nunca hardcoded no código
- O Playwright deve rodar em modo headless com os flags `--no-sandbox` e `--disable-dev-shm-usage` para funcionar corretamente no Railway
- Simular uma compra real passando parâmetros como `order_id=TEST123456&aff_id=38` nas URLs de upsell/downsell para que as páginas carreguem corretamente
- Tratar erros graciosamente: se uma etapa do funil não carregar, registrar o erro e continuar para a próxima
- Limitar o funil a no máximo 10 etapas para evitar loops infinitos
- Toda a coleta de dados deve ser feita com Playwright de forma determinística — a API do Claude é usada apenas no final, para interpretar e formatar o relatório

---

## Deploy no Railway (passo a passo para incluir no README)

1. Criar conta em railway.app
2. Criar novo projeto e conectar ao repositório GitHub com o código
3. Adicionar variável de ambiente: `ANTHROPIC_API_KEY` = sua chave da API Anthropic
4. O Railway detecta o `Procfile` automaticamente e faz o deploy
5. Acessar a URL gerada pelo Railway e compartilhar com a equipe

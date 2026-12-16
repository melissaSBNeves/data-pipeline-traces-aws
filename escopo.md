## Contexto

O time técnico, formado por SREs e desenvolvedores, precisa entender o desempenho da plataforma de e-commerce: onde estão os gargalos, qual é a velocidade de cada etapa, quais são os pontos críticos e o que pode ser melhorado.

Para isso, a plataforma disponibiliza, por meio de uma API, um arquivo JSON com a extração dos traces.

### O que é um trace

Trace é o registro do caminho completo de uma requisição dentro da aplicação, como a finalização de uma compra. Ele é formado por etapas chamadas spans, que indicam o serviço acionado, o tempo de execução e se houve erro. Com isso, é possível identificar em qual etapa uma operação ficou lenta ou falhou.

## Problema

Hoje não existe uma base unificada. Os dados ficam em uma planilha que não é atualizada, e cada pessoa do time chega a uma conclusão diferente sobre a mesma análise. Além disso, o JSON traz apenas registros brutos, que precisam ser transformados em métricas para apoiar decisões técnicas.

## Objetivo

Construir na AWS uma solução que colete, armazene e transforme os traces em métricas padronizadas, para que SREs e desenvolvedores identifiquem gargalos e priorizem melhorias a partir de uma fonte única.

## Público e responsabilidades

| Quem | Papel |
|---|---|
| SRE | Analisa as métricas e identifica gargalos e pontos críticos |
| Desenvolvedores | Investigam a causa e corrigem os serviços |
| Engenharia de dados | Constrói e mantém o pipeline e responde às falhas de carga |

## Escopo

- Extração automática dos traces pela API.
- Armazenamento dos dados brutos e tratados na AWS.
- Transformação dos traces em métricas.
- Disponibilização das métricas para consulta em SQL.
- Notificação de falhas no processo.

### Fora do escopo

- Análises de vendas, como faturamento, conversão e ticket médio.
- Alertas em tempo real sobre a plataforma, pois os dados são atualizados três vezes ao dia.
- Correção dos problemas encontrados na aplicação.

## Métricas

| Necessidade | Métrica |
|---|---|
| Velocidade | Tempo de resposta mediano (p50), p95 e p99 por operação |
| Gargalos | Participação de cada etapa no tempo total da requisição |
| Pontos críticos | Taxa de erro por serviço e operação |
| Pontos de melhoria | Operações com maior impacto (volume x tempo de resposta) |
| Evolução | Variação das métricas por dia e por horário |

## Requisitos

- **Nuvem:** a solução deve estar disponível na AWS.
- **Baixo custo:** a arquitetura deve priorizar serviços econômicos, de preferência com cobrança por uso.
- **Extração automatizada:** os dados devem ser obtidos pela API, sem intervenção manual.
- **Frequência:** a extração deve ocorrer todos os dias às 5h, 12h e 19h (horário de Brasília).
- **Armazenamento:** os dados brutos devem ser preservados, para permitir o reprocessamento.
- **Transformação:** as métricas devem seguir regras de cálculo únicas e documentadas.
- **Monitoramento:** falhas no processo devem gerar uma notificação para o time de engenharia de dados.
- **Fonte única:** todos devem consultar as mesmas métricas.

## Acordos de SLAs

Metas iniciais, a serem validadas com o time técnico após a medição dos dados reais.

### Pipeline de dados

| Métrica | Meta |
|---|---|
| Atualização | Métricas disponíveis até 6h, 13h e 20h |
| Cumprimento do horário | 98% das cargas do mês |
| Completude | Pelo menos 99% dos traces disponibilizados pela API |
| Duplicidade | Nenhum trace repetido |
| Notificação de falha | Até 15 minutos após esgotadas as novas tentativas |

### Plataforma (metas de referência)

| Métrica | Meta |
|---|---|
| Tempo do checkout | Até 2 segundos em 95% das requisições |
| Taxa de erro | Abaixo de 1% |
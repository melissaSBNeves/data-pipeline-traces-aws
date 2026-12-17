"""
API SIMULADA DE TRACES DE UM E-COMMERCE
=======================================

Devolve traces brutos no formato OTLP/JSON (padrão do OpenTelemetry), com
tráfego, lentidão, erros e defeitos de dados parecidos com os de produção.
Usa somente a biblioteca padrão do Python (3.9 ou superior).

Como rodar no computador:
    python mock_traces_api.py            -> http://localhost:8000

Como rodar na AWS:
    Publique como Lambda (handler: mock_traces_api.lambda_handler) atrás de uma
    Function URL ou de um API Gateway HTTP API. Defina a variável API_KEY.

Rotas:
    GET /health
    GET /v1/traces?start=...&end=...&limit=100&cursor=...
    GET /v1/incidents?date=AAAA-MM-DD    -> gabarito: incidente simulado do dia

Autenticação: cabeçalho "x-api-key".

Os dados são determinísticos: a mesma janela devolve sempre os mesmos traces.
Isso permite testar reprocessamento e deduplicação. Já as falhas DA API (429,
500, 503, JSON cortado) são aleatórias, para que uma nova tentativa funcione.
"""

import base64
import copy
import hmac
import json
import math
import os
import random
import time
from datetime import date, datetime, timedelta, timezone

# ------------------------------------------------------------------------------
# CONFIGURAÇÃO (tudo pode ser alterado por variável de ambiente)
# ------------------------------------------------------------------------------
RUNNING_ON_LAMBDA = "AWS_LAMBDA_FUNCTION_NAME" in os.environ

# No computador a chave padrão é "dev-key". Na AWS não existe chave padrão.
API_KEY = os.getenv("API_KEY") or (None if RUNNING_ON_LAMBDA else "dev-key")

SEED = os.getenv("SEED", "42")                                    # muda o conjunto de dados
TRACES_PER_MINUTE = float(os.getenv("TRACES_PER_MINUTE", "10"))   # média do dia
BAD_DATA_RATE = float(os.getenv("BAD_DATA_RATE", "0.01"))         # traces com defeito
DUPLICATE_RATE = float(os.getenv("DUPLICATE_RATE", "0.005"))      # traces repetidos
API_FAILURE_RATE = float(os.getenv("API_FAILURE_RATE", "0.05"))   # falhas da própria API

MAX_LIMIT = 500                      # traces por página (a Lambda responde até 6 MB)
MAX_WINDOW = timedelta(hours=24)     # maior janela aceita por consulta
BRT = timezone(timedelta(hours=-3))  # horário de Brasília

# Movimento por hora do dia (0h a 23h): vale na madrugada, picos no almoço e à noite
HOURLY_TRAFFIC = [0.45, 0.25, 0.15, 0.10, 0.10, 0.15, 0.30, 0.55, 0.85, 1.10, 1.25, 1.35,
                  1.50, 1.40, 1.25, 1.20, 1.20, 1.25, 1.40, 1.65, 1.95, 2.00, 1.60, 1.00]

# Códigos numéricos definidos pelo OpenTelemetry
INTERNAL, SERVER, CLIENT, PRODUCER = 1, 2, 3, 4
UNSET, ERROR = 0, 2

# Serviços da plataforma e versão em produção
SERVICES = {
    "web-bff": "5.12.0", "auth-service": "2.3.1", "catalog-service": "3.8.2",
    "search-service": "1.9.4", "recommendation-service": "0.14.0",
    "cart-service": "2.7.0", "pricing-service": "2.3.9", "inventory-service": "4.1.5",
    "order-service": "3.4.2", "payment-service": "6.0.3", "shipping-service": "1.6.7",
}

# ------------------------------------------------------------------------------
# INCIDENTES
# Um por dia, em horário variável. Quatro dias seguidos cobrem os quatro tipos.
# ------------------------------------------------------------------------------
INCIDENTS = [
    ("payment_gateway_slow", "payment-service",
     "Gateway de pagamento lento: timeouts de 3 s, novas tentativas e checkout com erro 504"),
    ("inventory_db_pool_exhausted", "inventory-service",
     "Pool de conexões do banco de estoque esgotado: espera longa e erros 503"),
    ("pricing_bad_deploy", "pricing-service",
     "Versão 2.4.0 com defeito: erros 500 até o retorno para a versão 2.3.9"),
    ("redis_down", "catalog-service",
     "Cache Redis fora do ar: consultas vão direto ao banco e o catálogo fica lento"),
]


def incident_for(day):
    """Devolve o incidente simulado de um dia (sempre o mesmo para a mesma data)."""
    rng = random.Random(f"{SEED}:incident:{day.isoformat()}")
    name, service, description = INCIDENTS[day.toordinal() % len(INCIDENTS)]
    start = datetime(day.year, day.month, day.day, rng.randint(9, 21),
                     rng.randrange(60), tzinfo=BRT)
    return {"type": name, "service": service, "description": description,
            "start": start, "end": start + timedelta(minutes=rng.randint(25, 70))}


# ------------------------------------------------------------------------------
# CONSTRUÇÃO DO TRACE
# O tempo "t" é sempre em milissegundos desde o início do trace.
# ------------------------------------------------------------------------------
class TraceBuilder:
    def __init__(self, rng, start_ns, incident):
        self.rng = rng
        self.start_ns = start_ns
        self.incident = incident  # tipo do incidente ativo neste instante, ou None
        self.trace_id = f"{rng.getrandbits(128):032x}"
        self.spans = []

    def ms(self, median, sigma=0.35):
        """Sorteia uma duração: a maioria perto da mediana e algumas bem lentas."""
        return self.rng.lognormvariate(math.log(median), sigma)

    def chance(self, probability):
        return self.rng.random() < probability

    def open(self, service, name, kind, t, parent=None, **attrs):
        span = {"service": service, "name": name, "kind": kind, "start": t, "end": t,
                "id": f"{self.rng.getrandbits(64):016x}",
                "parent": parent["id"] if parent else "",
                "attrs": {k.replace("__", "."): v for k, v in attrs.items()},
                "status": UNSET, "message": "", "events": []}
        self.spans.append(span)
        return span

    @staticmethod
    def close(span, t):
        span["end"] = t
        return t

    @staticmethod
    def fail(span, error_type, message, t=None):
        """Marca o span com erro. Com "t", registra também a exceção ocorrida."""
        span["status"], span["message"] = ERROR, message
        span["attrs"]["error.type"] = error_type
        if t is not None:
            span["events"].append((t, "exception", {
                "exception.type": error_type, "exception.message": message}))

    def db(self, parent, t, table, query, median=6, system="postgresql"):
        """Consulta a um banco de dados."""
        operation = query.split()[0]
        span = self.open(parent["service"], f"{operation} {table}", CLIENT, t, parent,
                         db__system__name=system, db__operation__name=operation,
                         db__collection__name=table, db__query__text=query)
        return self.close(span, t + self.ms(median, 0.5))

    def cache(self, parent, t, key):
        """Leitura no Redis. Devolve (tempo, encontrou?)."""
        span = self.open(parent["service"], "GET", CLIENT, t, parent,
                         db__system__name="redis", db__operation__name="GET",
                         db__query__text=f"GET {key}")
        if self.incident == "redis_down":
            t = self.close(span, t + self.ms(250, 0.2))
            self.fail(span, "ConnectionError", "redis: connection refused", t)
            return t, False
        hit = self.chance(0.88)
        span["attrs"]["cache.hit"] = hit
        return self.close(span, t + self.ms(1.2)), hit

    def call(self, parent, service, method, route, t, handler):
        """
        Chamada HTTP entre serviços: gera o span de quem chama (CLIENT) e o de
        quem atende (SERVER). O handler executa o trabalho e devolve (tempo, HTTP).
        """
        client = self.open(parent["service"], method, CLIENT, t, parent,
                           http__request__method=method, server__address=service)
        server = self.open(service, f"{method} {route}", SERVER, t + self.ms(1.5), client,
                           http__request__method=method, http__route=route)
        t, status = handler(server, server["start"] + self.ms(2))
        self.finish_http(server, t, status)
        t = self.close(client, t + self.ms(1.5))
        client["attrs"]["http.response.status_code"] = status
        # Convenção do OpenTelemetry: para quem chama, 4xx e 5xx são erro
        if status >= 400:
            self.fail(client, str(status), f"HTTP {status}")
        return t, status

    def finish_http(self, server, t, status):
        self.close(server, t)
        server["attrs"]["http.response.status_code"] = status
        # Para quem atende, somente 5xx é erro: 4xx é problema de quem pediu
        if status >= 500 and server["status"] != ERROR:
            self.fail(server, str(status), f"HTTP {status}")

    # --- Serialização no formato OTLP/JSON ------------------------------------

    def to_ns(self, t):
        # No OTLP/JSON, inteiros de 64 bits são enviados como texto
        return str(self.start_ns + int(t * 1_000_000))

    def service_version(self, service):
        if service == "pricing-service" and self.incident == "pricing_bad_deploy":
            return "2.4.0"
        return SERVICES[service]

    def to_otlp(self):
        """Agrupa os spans por serviço, como um coletor OpenTelemetry faz."""
        by_service = {}
        for s in self.spans:
            span = {"traceId": self.trace_id, "spanId": s["id"], "parentSpanId": s["parent"],
                    "name": s["name"], "kind": s["kind"],
                    "startTimeUnixNano": self.to_ns(s["start"]),
                    "endTimeUnixNano": self.to_ns(s["end"]),
                    "attributes": attributes(s["attrs"]),
                    "events": [{"timeUnixNano": self.to_ns(t), "name": name,
                                "attributes": attributes(a)} for t, name, a in s["events"]],
                    "status": {"code": s["status"]}}
            if s["message"]:
                span["status"]["message"] = s["message"]
            by_service.setdefault(s["service"], []).append(span)

        return [{"resource": {"attributes": attributes({
                    "service.name": service,
                    "service.version": self.service_version(service),
                    "deployment.environment.name": "production",
                    "cloud.region": "sa-east-1",
                    "k8s.pod.name": f"{service}-{self.rng.randrange(3)}"})},
                 "scopeSpans": [{"scope": {"name": "ecommerce.instrumentation",
                                           "version": "1.0.0"}, "spans": spans}]}
                for service, spans in by_service.items()]


def attributes(values):
    """Converte um dicionário para a lista de chave/valor usada pelo OTLP."""
    result = []
    for key, value in values.items():
        if isinstance(value, bool):  # precisa vir antes de int: bool também é int
            typed = {"boolValue": value}
        elif isinstance(value, int):
            typed = {"intValue": str(value)}
        elif isinstance(value, float):
            typed = {"doubleValue": value}
        else:
            typed = {"stringValue": value}
        result.append({"key": key, "value": typed})
    return result


# ------------------------------------------------------------------------------
# SERVIÇOS (cada função recebe o span do serviço e devolve tempo e código HTTP)
# ------------------------------------------------------------------------------
def svc_auth(b, span, t):
    t = b.db(span, t, "sessions", "SELECT * FROM sessions WHERE token_hash = $1", 3)
    return t + b.ms(2), 200


def svc_product(b, span, t):
    product = b.rng.randint(1, 5000)
    span["attrs"]["app.product.id"] = product
    t, hit = b.cache(span, t, f"product:{product}")
    if not hit:
        # Sem o cache, o banco recebe mais carga e responde mais devagar
        median = 320 if b.incident == "redis_down" else 18
        t = b.db(span, t, "products", "SELECT * FROM products WHERE id = $1", median)
    return t + b.ms(3), 404 if b.chance(0.015) else 200


def svc_pricing(b, span, t):
    t = b.db(span, t, "prices", "SELECT * FROM prices WHERE product_id = ANY($1)", 5)
    if b.incident == "pricing_bad_deploy" and b.chance(0.35):
        b.fail(span, "TypeError", "unsupported operand type(s): 'NoneType' and 'Decimal'", t)
        return t, 500
    return t + b.ms(6), 200


def svc_recommendation(b, span, t):
    if b.chance(0.04):  # serviço secundário: falha, mas a página continua funcionando
        t += 400
        b.fail(span, "TimeoutError", "model inference timed out after 400ms", t)
        return t, 504
    return t + b.ms(70, 0.5), 200


def svc_inventory(b, span, t):
    pool = b.open("inventory-service", "db.pool.acquire", INTERNAL, t, span,
                  db__client__connection__pool__name="inventory-primary")
    if b.incident == "inventory_db_pool_exhausted":
        wait = b.ms(1200, 0.7)
        if wait > 2000:  # limite de espera por uma conexão
            t = b.close(pool, t + 2000)
            b.fail(pool, "PoolTimeoutError", "timeout waiting for available connection", t)
            return t, 503
        t = b.close(pool, t + wait)
    else:
        t = b.close(pool, t + b.ms(0.5))
    t = b.db(span, t, "stock", "SELECT quantity FROM stock WHERE sku = ANY($1) FOR UPDATE", 12)
    if b.chance(0.02):  # produto esgotado: regra de negócio, não é falha do sistema
        span["attrs"]["app.inventory.result"] = "out_of_stock"
        return t, 409
    t = b.db(span, t, "stock", "UPDATE stock SET quantity = quantity - $1 WHERE sku = $2", 9)
    return t, 200


def svc_payment(b, span, t):
    method = b.rng.choices(["credit_card", "pix", "boleto"], [62, 33, 5])[0]
    span["attrs"]["app.payment.method"] = method
    slow = b.incident == "payment_gateway_slow"
    median = {"credit_card": 600, "pix": 260, "boleto": 200}[method] * (4.5 if slow else 1)

    for attempt in range(3):  # até 3 tentativas, com espera crescente entre elas
        gateway = b.open("payment-service", "POST", CLIENT, t, span,
                         http__request__method="POST",
                         server__address="api.gateway-pagamento.example",
                         http__request__resend_count=attempt)
        duration = b.ms(median, 0.4)
        if duration > 3000:
            t = b.close(gateway, t + 3000)
            b.fail(gateway, "timeout", "gateway did not respond within 3000ms", t)
            t += 200 * 2 ** attempt
            continue
        t = b.close(gateway, t + duration)
        if b.chance(0.004):  # instabilidade rápida do gateway
            gateway["attrs"]["http.response.status_code"] = 502
            b.fail(gateway, "502", "HTTP 502")
            t += 200 * 2 ** attempt
            continue
        gateway["attrs"]["http.response.status_code"] = 200
        # Cartão recusado é resposta válida do banco, e não falha técnica
        declined = method == "credit_card" and b.chance(0.09)
        span["attrs"]["app.payment.status"] = "declined" if declined else "approved"
        t = b.db(span, t, "payments", "INSERT INTO payments VALUES ($1, $2, $3)", 8)
        return t, 200

    span["attrs"]["app.payment.status"] = "error"
    return t, 504


def svc_order(b, span, t):
    if b.chance(0.004):
        t += b.ms(1000, 0.1)
        b.fail(span, "DeadlockDetected", "deadlock detected on relation orders", t)
        return t, 500
    t = b.db(span, t, "orders", "INSERT INTO orders VALUES ($1, $2, $3, $4)", 10)
    event = b.open("order-service", "send order.created", PRODUCER, t, span,
                   messaging__system="kafka", messaging__operation__type="send",
                   messaging__destination__name="order.created")
    return b.close(event, t + b.ms(5)), 201


# ------------------------------------------------------------------------------
# JORNADAS DO CLIENTE (cada uma é a raiz de um trace)
# ------------------------------------------------------------------------------
def bind(b, service_function):
    return lambda span, t: service_function(b, span, t)


def home(b, root, t):
    t, _ = b.call(root, "recommendation-service", "GET", "/recommendations", t,
                  bind(b, svc_recommendation))
    return t, 200  # mesmo se a recomendação falhar, a página abre


def search(b, root, t):
    def handler(span, t):
        t = b.db(span, t, "products", "POST /products/_search", 45, "elasticsearch")
        return t + b.ms(5), 200
    return b.call(root, "search-service", "GET", "/search", t, handler)


def product(b, root, t):
    start = t
    t, status = b.call(root, "catalog-service", "GET", "/products/{id}", t, bind(b, svc_product))
    if status != 200:
        return t, status
    # Preço e recomendação são chamados em paralelo: a página espera o mais lento
    t_price, status = b.call(root, "pricing-service", "POST", "/prices", t, bind(b, svc_pricing))
    t_rec, _ = b.call(root, "recommendation-service", "GET", "/recommendations", start + 1,
                      bind(b, svc_recommendation))
    return max(t_price, t_rec), 502 if status >= 500 else 200


def login(b, root, t):
    def handler(span, t):
        t = b.db(span, t, "users", "SELECT * FROM users WHERE email_hash = $1", 5)
        t += b.ms(90, 0.15)  # verificar a senha é lento de propósito (bcrypt)
        return t, 401 if b.chance(0.08) else 200
    return b.call(root, "auth-service", "POST", "/login", t, handler)


def add_to_cart(b, root, t):
    t, _ = b.call(root, "auth-service", "GET", "/session", t, bind(b, svc_auth))

    def handler(span, t):
        t, status = b.call(span, "pricing-service", "POST", "/prices", t, bind(b, svc_pricing))
        if status >= 500:
            return t, 502
        return b.db(span, t, "carts", "UPDATE carts SET items = $1 WHERE id = $2", 7), 200
    return b.call(root, "cart-service", "POST", "/cart/items", t, handler)


def list_orders(b, root, t):
    t, _ = b.call(root, "auth-service", "GET", "/session", t, bind(b, svc_auth))

    def handler(span, t):
        t = b.db(span, t, "orders", "SELECT * FROM orders WHERE user_id = $1", 14)
        # PROBLEMA PERMANENTE (N+1): uma consulta por pedido, em vez de uma só
        for _ in range(min(40, int(b.ms(9, 0.7)))):
            t = b.db(span, t, "order_items", "SELECT * FROM order_items WHERE order_id = $1", 7)
        return t + b.ms(4), 200
    return b.call(root, "order-service", "GET", "/orders", t, handler)


def checkout(b, root, t):
    root["attrs"]["app.order.value"] = round(b.rng.lognormvariate(5.1, 0.7), 2)
    t, _ = b.call(root, "auth-service", "GET", "/session", t, bind(b, svc_auth))

    t, status = b.call(root, "pricing-service", "POST", "/prices", t, bind(b, svc_pricing))
    if status >= 500:
        return t, 502

    t, status = b.call(root, "inventory-service", "POST", "/reservations", t,
                       bind(b, svc_inventory))
    if status == 409:
        return t, 409
    if status >= 500:
        return t, 503

    def shipping(span, t):
        return b.db(span, t, "rates", "SELECT * FROM rates WHERE zip_prefix = $1", 15), 200
    t, _ = b.call(root, "shipping-service", "POST", "/quotes", t, shipping)

    t, status = b.call(root, "payment-service", "POST", "/payments", t, bind(b, svc_payment))
    if status >= 500:
        return t, 504
    payment = next(s for s in reversed(b.spans) if "app.payment.status" in s["attrs"])
    if payment["attrs"]["app.payment.status"] == "declined":
        return t, 402

    t, status = b.call(root, "order-service", "POST", "/orders", t, bind(b, svc_order))
    return t, 500 if status >= 500 else 201


# (função, método, rota, peso): navegar é muito mais comum do que comprar
JOURNEYS = [(home, "GET", "/", 22), (search, "GET", "/search", 20),
            (product, "GET", "/products/{id}", 33), (login, "POST", "/login", 5),
            (add_to_cart, "POST", "/cart/items", 10), (list_orders, "GET", "/orders", 4),
            (checkout, "POST", "/checkout", 6)]


def build_trace(rng, start_ns, incident):
    b = TraceBuilder(rng, start_ns, incident)
    journey, method, route, _ = rng.choices(JOURNEYS, [j[3] for j in JOURNEYS])[0]
    user = rng.randint(1, 20000)
    root = b.open("web-bff", f"{method} {route}", SERVER, 0.0,
                  http__request__method=method, http__route=route,
                  user_agent__original=rng.choice([
                      "Mozilla/5.0 (Linux; Android 15)", "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0)",
                      "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"]),
                  user__id=f"u-{user:06d}")
    if rng.random() < 0.003:
        # Vazamento de dado pessoal nos atributos, comum na vida real (LGPD).
        # O endereço é fictício: example.com é um domínio reservado para exemplos.
        root["attrs"]["user.email"] = f"cliente{user}@example.com"
    t, status = journey(b, root, b.ms(3))
    b.finish_http(root, t + b.ms(3), status)
    return {"resourceSpans": b.to_otlp()}


# ------------------------------------------------------------------------------
# DEFEITOS NOS DADOS (material para testar a validação e a quarentena)
# ------------------------------------------------------------------------------
def corrupt(rng, trace):
    trace = copy.deepcopy(trace)
    resource = rng.choice(trace["resourceSpans"])
    span = rng.choice(resource["scopeSpans"][0]["spans"])
    defect = rng.choice(["missing_trace_id", "negative_duration", "invalid_timestamp",
                         "missing_service_name", "orphan_span", "wrong_type"])
    if defect == "missing_trace_id":
        del span["traceId"]
    elif defect == "negative_duration":  # relógios dessincronizados entre servidores
        span["endTimeUnixNano"] = str(int(span["startTimeUnixNano"]) - rng.randint(10**6, 10**9))
    elif defect == "invalid_timestamp":
        span["startTimeUnixNano"] = rng.choice(["", "0", "N/A"])
    elif defect == "missing_service_name":
        attrs = resource["resource"]["attributes"]
        resource["resource"]["attributes"] = [a for a in attrs if a["key"] != "service.name"]
    elif defect == "orphan_span":  # o span pai se perdeu no caminho
        span["parentSpanId"] = f"{rng.getrandbits(64):016x}"
    else:
        span["kind"] = "SERVER"  # texto no lugar do número
    return trace


# ------------------------------------------------------------------------------
# GERAÇÃO POR MINUTO
# Cada minuto tem sua própria semente; por isso a resposta é sempre a mesma.
# ------------------------------------------------------------------------------
def traces_in_minute(minute):
    """Devolve [(início em ns, trace)] de um minuto (contado desde 1970)."""
    rng = random.Random(f"{SEED}:{minute}")
    moment = datetime.fromtimestamp(minute * 60, BRT)
    expected = TRACES_PER_MINUTE * HOURLY_TRAFFIC[moment.hour]
    # Variação natural em torno do volume esperado
    count = max(0, round(rng.gauss(expected, math.sqrt(expected))))
    incident = incident_for(moment.date())
    base_ns = minute * 60 * 10**9

    result = []
    for start_ns in sorted(base_ns + rng.randrange(60 * 10**9) for _ in range(count)):
        start = datetime.fromtimestamp(start_ns / 1e9, BRT)
        active = incident["type"] if incident["start"] <= start < incident["end"] else None
        trace = build_trace(random.Random(rng.getrandbits(64)), start_ns, active)
        if rng.random() < BAD_DATA_RATE:
            trace = corrupt(rng, trace)
        result.append((start_ns, trace))
        if rng.random() < DUPLICATE_RATE:  # o coletor reenviou o mesmo trace
            result.append((start_ns, trace))
    return result


def list_traces(start, end, limit, cursor):
    """Lista os traces iniciados em [start, end). O cursor indica onde continuar."""
    start_ns, end_ns = (int(d.timestamp() * 1e6) * 1000 for d in (start, end))
    minute, index = cursor or (start_ns // (60 * 10**9), 0)
    page = []
    while minute * 60 * 10**9 < end_ns:
        traces = traces_in_minute(minute)
        while index < len(traces):
            trace_start, trace = traces[index]
            if start_ns <= trace_start < end_ns:
                if len(page) == limit:  # página cheia e ainda existe mais um trace
                    return page, encode_cursor(minute, index)
                page.append(trace)
            index += 1
        minute, index = minute + 1, 0
    return page, None


def encode_cursor(minute, index):
    return base64.urlsafe_b64encode(f"{minute}:{index}".encode()).decode()


# ------------------------------------------------------------------------------
# CAMADA HTTP
# ------------------------------------------------------------------------------
class BadRequest(Exception):
    pass


def parse_time(params, name):
    value = params.get(name)
    if not value:
        raise BadRequest(f"parameter '{name}' is required (ISO 8601 with time zone)")
    try:
        # Na URL, o "+" do fuso pode chegar como espaço
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00").replace(" ", "+"))
    except ValueError:
        raise BadRequest(f"parameter '{name}' is not a valid ISO 8601 date") from None
    if parsed.tzinfo is None:
        raise BadRequest(f"parameter '{name}' must include a time zone, e.g. -03:00")
    return parsed


def get_traces(params):
    start, end = parse_time(params, "start"), parse_time(params, "end")
    if end <= start:
        raise BadRequest("'end' must be after 'start'")
    if end - start > MAX_WINDOW:
        raise BadRequest("maximum window is 24 hours")
    if end > datetime.now(timezone.utc):
        raise BadRequest("'end' must not be in the future")
    try:
        limit = int(params.get("limit", 100))
    except ValueError:
        raise BadRequest("'limit' must be a number") from None
    if not 1 <= limit <= MAX_LIMIT:
        raise BadRequest(f"'limit' must be between 1 and {MAX_LIMIT}")

    cursor = None
    if params.get("cursor"):
        try:
            minute, index = base64.urlsafe_b64decode(params["cursor"]).decode().split(":")
            cursor = (int(minute), int(index))
        except ValueError:
            raise BadRequest("invalid cursor") from None
        if not (start.timestamp() // 60 <= cursor[0] < end.timestamp() / 60 and cursor[1] >= 0):
            raise BadRequest("cursor does not belong to this window")

    traces, next_cursor = list_traces(start, end, limit, cursor)
    return {"resourceSpans": [r for t in traces for r in t["resourceSpans"]],
            "pagination": {"trace_count": len(traces), "limit": limit,
                           "next_cursor": next_cursor, "has_more": next_cursor is not None}}


def get_incidents(params):
    try:
        day = date.fromisoformat(params.get("date", ""))
    except ValueError:
        raise BadRequest("parameter 'date' is required (YYYY-MM-DD)") from None
    incident = incident_for(day)
    return {"incidents": [{**incident, "start": incident["start"].isoformat(),
                           "end": incident["end"].isoformat()}],
            "permanent_problems": [{"type": "n_plus_one_query", "service": "order-service",
                                    "description": "GET /orders faz uma consulta por pedido"}]}


def response(status, body, **headers):
    return status, {"content-type": "application/json", **headers}, json.dumps(
        body, ensure_ascii=False, separators=(",", ":"))


def api_failure(params):
    """
    Falhas da própria API. São sorteadas, ou forçadas com ?simulate=
    429, 500, 503, slow ou truncated. Use ?simulate=none para não ter falhas.
    """
    forced = params.get("simulate")
    if forced:
        return forced
    if random.random() < API_FAILURE_RATE:
        return random.choices(["429", "500", "503", "slow", "truncated"], [40, 15, 25, 15, 5])[0]
    return None


def handle(method, path, params, headers):
    """Trata uma requisição. É a mesma lógica no computador e na Lambda."""
    if path == "/health":
        return response(200, {"status": "ok"})
    key = {k.lower(): v for k, v in headers.items()}.get("x-api-key", "")
    if not API_KEY or not hmac.compare_digest(key.encode(), API_KEY.encode()):
        return response(401, {"error": "invalid or missing x-api-key"})
    if method != "GET":
        return response(405, {"error": "method not allowed"})

    try:
        if path == "/v1/incidents":
            return response(200, get_incidents(params))
        if path != "/v1/traces":
            return response(404, {"error": "not found"})

        failure = api_failure(params)
        if failure == "429":
            return response(429, {"error": "rate limit exceeded"}, **{"retry-after": "2"})
        if failure == "500":
            return response(500, {"error": "internal server error"})
        if failure == "503":
            return response(503, {"error": "service unavailable"}, **{"retry-after": "5"})
        if failure == "slow":
            time.sleep(5)

        status, out_headers, body = response(200, get_traces(params))
        if failure == "truncated":  # HTTP 200, mas o JSON chega cortado
            body = body[:int(len(body) * 0.7)]
        return status, out_headers, body
    except BadRequest as error:
        return response(400, {"error": str(error)})


def lambda_handler(event, context):
    """Entrada na AWS (Function URL ou API Gateway HTTP API, payload 2.0)."""
    status, headers, body = handle(
        event["requestContext"]["http"]["method"], event.get("rawPath", "/"),
        event.get("queryStringParameters") or {}, event.get("headers") or {})
    return {"statusCode": status, "headers": headers, "body": body}


def main():
    """Entrada no computador: servidor HTTP acessível somente na própria máquina."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qsl, urlsplit

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            status, headers, body = handle("GET", url.path, dict(parse_qsl(url.query)),
                                           dict(self.headers))
            data = body.encode()
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    port = int(os.getenv("PORT", "8000"))
    print(f"API simulada em http://localhost:{port} (Ctrl+C para parar)")
    try:
        ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

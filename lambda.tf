# ==============================================================================
# LAMBDA GERADORA: simula os traces e grava o JSON na camada raw do S3
#
# Coloque este arquivo na MESMA PASTA do main.tf (que cria os buckets) e do
# generate_traces.py (o código da função). Ele reaproveita do main.tf o bucket raw,
# a região, o nome do projeto, o ambiente e as tags.
#
# Este arquivo cria SOMENTE a Lambda e o que ela precisa para funcionar:
# permissões e logs. Agendamento e alertas de falha ficam de fora.
# ==============================================================================


# ------------------------------------------------------------------------------
# VALORES LOCAIS
# ------------------------------------------------------------------------------
locals {
  # Exemplo: ecom-traces-generate-dev
  lambda_name = "${var.project}-generate-${var.environment}"

  # Pasta dentro do bucket raw. A Lambda só tem permissão de gravar nela.
  raw_prefix = "traces"
}


# ------------------------------------------------------------------------------
# PACOTE DO CÓDIGO
# Compacta o arquivo Python em um .zip, formato exigido pela Lambda.
# O provider "archive" é baixado automaticamente pelo terraform init.
# ------------------------------------------------------------------------------
data "archive_file" "generate" {
  type        = "zip"
  source_file = "${path.module}/mock_traces_api.py"
  output_path = "${path.module}/mock_traces_api.zip"
}


# ------------------------------------------------------------------------------
# PERMISSÕES (IAM)
# A função recebe apenas o mínimo necessário para trabalhar.
# ------------------------------------------------------------------------------

# Define QUEM pode usar a role: somente o serviço Lambda
data "aws_iam_policy_document" "lambda_assume" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

# Identidade que a Lambda assume ao ser executada
resource "aws_iam_role" "generate" {
  name               = local.lambda_name
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

# Define O QUE a role pode fazer
data "aws_iam_policy_document" "generate" {
  # Gravar arquivos na pasta de traces do bucket raw (não pode ler nem apagar)
  statement {
    sid       = "WriteRaw"
    effect    = "Allow"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.layer["raw"].arn}/${local.raw_prefix}/*"]
  }

  # Escrever no próprio grupo de logs
  statement {
    sid       = "WriteLogs"
    effect    = "Allow"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.generate.arn}:*"]
  }
}

# Liga as permissões acima à role
resource "aws_iam_role_policy" "generate" {
  name   = "generate-traces"
  role   = aws_iam_role.generate.id
  policy = data.aws_iam_policy_document.generate.json
}


# ------------------------------------------------------------------------------
# LOGS
# Criado aqui para controlar a retenção e evitar custo acumulado.
# ------------------------------------------------------------------------------
resource "aws_cloudwatch_log_group" "generate" {
  # A Lambda procura exatamente este nome: /aws/lambda/<nome da função>
  name              = "/aws/lambda/${local.lambda_name}"
  retention_in_days = var.log_retention_days
}


# ------------------------------------------------------------------------------
# FUNÇÃO LAMBDA
# ------------------------------------------------------------------------------
resource "aws_lambda_function" "generate" {
  function_name = local.lambda_name
  description   = "Simula traces do e-commerce e grava o JSON na camada raw"
  role          = aws_iam_role.generate.arn

  # Pacote com o código. O hash faz o Terraform publicar de novo quando ele muda.
  filename         = data.archive_file.generate.output_path
  source_code_hash = data.archive_file.generate.output_base64sha256

  # Formato: nome_do_arquivo.nome_da_função
  handler = "generate_traces.lambda_handler"
  runtime = "python3.13"

  # arm64 (Graviton) costuma custar menos que x86_64
  architectures = ["arm64"]

  memory_size = var.lambda_memory_mb
  timeout     = var.lambda_timeout_seconds

  # Configurações lidas pelo código Python: onde gravar os arquivos.
  # Também aceita TRACES_PER_MINUTE (volume) e BAD_DATA_RATE (dados com defeito).
  environment {
    variables = {
      RAW_BUCKET = aws_s3_bucket.layer["raw"].id
      RAW_PREFIX = local.raw_prefix
    }
  }

  # Permissões e logs precisam existir antes da primeira execução
  depends_on = [
    aws_iam_role_policy.generate,
    aws_cloudwatch_log_group.generate,
  ]
}


# ------------------------------------------------------------------------------
# SAÍDAS
# ------------------------------------------------------------------------------

# Nome da função, usado para executá-la manualmente
output "generate_lambda_name" {
  description = "Nome da Lambda geradora"
  value       = aws_lambda_function.generate.function_name
}

# ARN da função, necessário para configurar o agendamento depois
output "generate_lambda_arn" {
  description = "ARN da Lambda geradora"
  value       = aws_lambda_function.generate.arn
}

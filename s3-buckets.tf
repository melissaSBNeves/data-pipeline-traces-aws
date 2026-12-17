# ==============================================================================
# DATA LAKE DE TRACES DO E-COMMERCE - CAMADAS NO AMAZON S3
#
# Cria três buckets, um por camada, seguindo o padrão recomendado pela AWS:
#   1. raw       (bruto)     -> JSON original, exatamente como veio da API
#   2. stage     (estágio)   -> dados validados e convertidos para Parquet
#   3. analytics (analytics) -> métricas agregadas, prontas para consulta
#
# Este arquivo cria SOMENTE o S3
# ==============================================================================

# ------------------------------------------------------------------------------
# DADOS E VALORES LOCAIS
# ------------------------------------------------------------------------------

# Consulta o número da conta AWS em uso
data "aws_caller_identity" "current" {}

locals {
  # Camadas do data lake. Cada item desta lista vira um bucket.
  layers = toset(["raw", "stage", "analytics", "quarantine"])

  # Monta o nome de cada bucket. Nomes de bucket são únicos no mundo todo,
  # por isso incluímos a região e o número da conta.
  # Exemplo: ecom-traces-raw-us-east-1-123456789012-dev
  bucket_names = {
    for layer in local.layers :
    layer => "${var.project}-${layer}-${var.aws_region}-${data.aws_caller_identity.current.account_id}-${var.environment}"
  }
}


# ------------------------------------------------------------------------------
# BUCKETS
# O for_each repete o recurso para cada camada: raw, stage e analytics.
# ------------------------------------------------------------------------------
resource "aws_s3_bucket" "layer" {
  for_each = local.layers

  bucket = local.bucket_names[each.key]

  # false = o Terraform se recusa a apagar um bucket que ainda tenha arquivos
  force_destroy = false

  # Identifica a camada de cada bucket
  tags = {
    Layer = each.key
  }
}


# ------------------------------------------------------------------------------
# SEGURANÇA
# Aplicada igualmente às três camadas.
# ------------------------------------------------------------------------------

# Bloqueia qualquer forma de acesso público aos buckets
resource "aws_s3_bucket_public_access_block" "layer" {
  for_each = aws_s3_bucket.layer

  bucket = each.value.id

  block_public_acls       = true # Recusa novas ACLs públicas
  ignore_public_acls      = true # Ignora ACLs públicas que já existam
  block_public_policy     = true # Recusa políticas que tornem o bucket público
  restrict_public_buckets = true # Restringe o acesso se houver política pública
}

# Desativa as ACLs: o acesso passa a ser controlado só por políticas e IAM
resource "aws_s3_bucket_ownership_controls" "layer" {
  for_each = aws_s3_bucket.layer

  bucket = each.value.id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

# Criptografa os arquivos em repouso
resource "aws_s3_bucket_server_side_encryption_configuration" "layer" {
  for_each = aws_s3_bucket.layer

  bucket = each.value.id

  rule {
    apply_server_side_encryption_by_default {
      # AES256 = chave gerenciada pelo S3 (SSE-S3), sem custo adicional
      sse_algorithm = "AES256"
    }
  }
}

# Monta a política que nega qualquer acesso sem criptografia em trânsito
data "aws_iam_policy_document" "https_only" {
  for_each = aws_s3_bucket.layer

  statement {
    sid     = "DenyInsecureTransport"
    effect  = "Deny"
    actions = ["s3:*"]

    # Vale para o bucket e para todos os arquivos dentro dele
    resources = [
      each.value.arn,
      "${each.value.arn}/*",
    ]

    # Vale para qualquer usuário ou serviço
    principals {
      type        = "*"
      identifiers = ["*"]
    }

    # A negação só se aplica quando a conexão NÃO usa HTTPS
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

# Aplica a política acima em cada bucket
resource "aws_s3_bucket_policy" "https_only" {
  for_each = aws_s3_bucket.layer

  bucket = each.value.id
  policy = data.aws_iam_policy_document.https_only[each.key].json

  # Espera o bloqueio público terminar, para evitar conflito entre as operações
  depends_on = [aws_s3_bucket_public_access_block.layer]
}


# ------------------------------------------------------------------------------
# VERSIONAMENTO - SOMENTE NA CAMADA RAW
# Protege o dado original caso seja sobrescrito ou apagado por engano.
# Stage e analytics não usam versionamento, pois podem ser recriados a partir
# do raw. Isso evita pagar por cópias antigas.
# ------------------------------------------------------------------------------
resource "aws_s3_bucket_versioning" "raw" {
  bucket = aws_s3_bucket.layer["raw"].id

  versioning_configuration {
    status = "Enabled"
  }
}


# ------------------------------------------------------------------------------
# CICLO DE VIDA - RAW
# Standard -> (1 ano) -> Standard-IA -> (mais 2 anos) -> Glacier
# Os dados brutos atuais nunca são excluídos por esta regra.
# ------------------------------------------------------------------------------
resource "aws_s3_bucket_lifecycle_configuration" "raw" {
  bucket = aws_s3_bucket.layer["raw"].id

  # O versionamento precisa existir antes da regra que trata versões antigas
  depends_on = [aws_s3_bucket_versioning.raw]

  rule {
    id     = "raw-archive"
    status = "Enabled"

    # Filtro vazio = a regra vale para todos os arquivos do bucket
    filter {}

    # Move para o acesso infrequente: guardar é mais barato, ler é mais caro
    transition {
      days          = var.raw_ia_days
      storage_class = "STANDARD_IA"
    }

    # Arquiva no Glacier Flexible Retrieval. Para ler o arquivo de novo,
    # é preciso restaurá-lo antes, o que pode levar de minutos a horas.
    transition {
      days          = var.raw_glacier_days
      storage_class = "GLACIER"
    }

    # Exclui as versões antigas (a versão atual é mantida)
    noncurrent_version_expiration {
      noncurrent_days = var.raw_noncurrent_days
    }

    # Remove pedaços de uploads que falharam no meio e continuam sendo cobrados
    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }

  # Confere se a ordem dos prazos faz sentido antes de aplicar.
  # O S3 exige pelo menos 30 dias no IA antes de seguir para o Glacier.
  lifecycle {
    precondition {
      condition     = var.raw_ia_days >= 30 && var.raw_glacier_days >= var.raw_ia_days + 30
      error_message = "raw_ia_days deve ser >= 30 e raw_glacier_days deve ser pelo menos 30 dias maior."
    }
  }
}


# ------------------------------------------------------------------------------
# CICLO DE VIDA - STAGE
# Standard -> (90 dias) -> exclusão
# ------------------------------------------------------------------------------
resource "aws_s3_bucket_lifecycle_configuration" "stage" {
  bucket = aws_s3_bucket.layer["stage"].id

  rule {
    id     = "stage-expire"
    status = "Enabled"

    # A regra vale para todos os arquivos do bucket
    filter {}

    # Exclui definitivamente os dados intermediários após o prazo
    expiration {
      days = var.stage_expiration_days
    }

    # Remove uploads incompletos
    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }
}


# ------------------------------------------------------------------------------
# CICLO DE VIDA - ANALYTICS
# Standard -> (1 ano) -> Standard-IA -> (mais 2 anos) -> exclusão
# ------------------------------------------------------------------------------
resource "aws_s3_bucket_lifecycle_configuration" "analytics" {
  bucket = aws_s3_bucket.layer["analytics"].id

  rule {
    id     = "analytics-ia-expire"
    status = "Enabled"

    # A regra vale para todos os arquivos do bucket
    filter {}

    # Move as métricas antigas, pouco consultadas, para o acesso infrequente
    transition {
      days          = var.analytics_ia_days
      storage_class = "STANDARD_IA"
    }

    # Exclui definitivamente as métricas após o prazo
    expiration {
      days = var.analytics_expiration_days
    }

    # Remove uploads incompletos
    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }

  # O IA cobra no mínimo 30 dias, então a exclusão deve vir depois disso
  lifecycle {
    precondition {
      condition     = var.analytics_ia_days >= 30 && var.analytics_expiration_days >= var.analytics_ia_days + 30
      error_message = "analytics_ia_days deve ser >= 30 e analytics_expiration_days deve ser pelo menos 30 dias maior."
    }
  }
}

# ------------------------------------------------------------------------------
# CICLO DE VIDA - QUARANTINE
# Standard -> (30 dias) -> exclusão
# Não passa pelo IA: o prazo é curto e o IA cobra no mínimo 30 dias.
# ------------------------------------------------------------------------------
resource "aws_s3_bucket_lifecycle_configuration" "quarantine" {
  bucket = aws_s3_bucket.layer["quarantine"].id

  rule {
    id     = "quarantine-expire"
    status = "Enabled"

    # A regra vale para todos os arquivos do bucket
    filter {}

    # Exclui definitivamente os dados reprovados após o prazo de investigação
    expiration {
      days = var.quarantine_expiration_days
    }

    # Remove uploads incompletos
    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }
}


# ------------------------------------------------------------------------------
# SAÍDAS
# Valores exibidos após o apply, úteis para configurar Lambda, Glue e Athena.
# ------------------------------------------------------------------------------

# Nome de cada bucket, por camada
output "bucket_names" {
  description = "Nome do bucket de cada camada"
  value       = { for layer, bucket in aws_s3_bucket.layer : layer => bucket.id }
}

# ARN de cada bucket, usado nas permissões do IAM
output "bucket_arns" {
  description = "ARN do bucket de cada camada"
  value       = { for layer, bucket in aws_s3_bucket.layer : layer => bucket.arn }
}
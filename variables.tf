# ------------------------------------------------------------------------------
# VARIÁVEIS
# Valores que podem mudar sem precisar alterar o restante do código.
# ------------------------------------------------------------------------------

# Região onde os buckets serão criados
variable "aws_region" {
  description = "Região da AWS onde os buckets serão criados"
  type        = string
  default     = "us-east-1" # Para manter os dados no Brasil, use "sa-east-1"
}

# Nome do projeto: entra no nome dos buckets e nas tags
variable "project" {
  description = "Nome do projeto (minúsculas, números e hífen)"
  type        = string
  default     = "ecom-traces"

  # O S3 não aceita maiúsculas nem underline. O limite de 20 caracteres evita
  # que o nome final do bucket passe do máximo permitido, que é 63.
  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9-]{1,19}$", var.project))
    error_message = "Use de 2 a 20 caracteres: letras minúsculas, números e hífen."
  }
}

# Ambiente: separa os dados de teste dos dados reais
variable "environment" {
  description = "Ambiente: dev, hml ou prd"
  type        = string
  default     = "dev"

  # Impede a criação de ambientes com nome fora do padrão
  validation {
    condition     = contains(["dev", "hml", "prd"], var.environment)
    error_message = "O ambiente deve ser dev, hml ou prd."
  }
}

# --- Prazos da camada RAW -----------------------------------------------------

# Dias até o dado bruto ir para o armazenamento de acesso infrequente (IA)
variable "raw_ia_days" {
  description = "Dias até mover os dados brutos para o S3 Standard-IA"
  type        = number
  default     = 365 # 1 ano, conforme o exemplo da AWS
}

# Dias até o dado bruto ser arquivado no Glacier.
# A contagem começa na CRIAÇÃO do objeto, e não na entrada no IA:
# 1 ano no Standard + 2 anos no IA = 3 anos = 1095 dias.
variable "raw_glacier_days" {
  description = "Dias, desde a criação, até arquivar os dados brutos no Glacier"
  type        = number
  default     = 1095
}

# Dias para guardar versões antigas de arquivos brutos sobrescritos ou apagados
variable "raw_noncurrent_days" {
  description = "Dias até excluir versões antigas dos arquivos brutos"
  type        = number
  default     = 90
}

# --- Prazo da camada STAGE ----------------------------------------------------

# Dias até excluir os dados intermediários, que podem ser refeitos a partir do raw
variable "stage_expiration_days" {
  description = "Dias até excluir os dados da camada stage"
  type        = number
  default     = 90 # Prazo citado como exemplo pela AWS
}

# --- Prazos da camada ANALYTICS -----------------------------------------------
# A AWS não define prazos para esta camada. Os valores abaixo são uma sugestão.

# Dias até as métricas irem para o armazenamento de acesso infrequente (IA)
variable "analytics_ia_days" {
  description = "Dias até mover as métricas para o S3 Standard-IA"
  type        = number
  default     = 365 # 1 ano
}

# Dias até excluir as métricas
variable "analytics_expiration_days" {
  description = "Dias, desde a criação, até excluir as métricas"
  type        = number
  default     = 1095 # 3 anos
}

# --- Prazo da camada QUARANTINE -----------------------------------------------

# Dias até excluir os dados reprovados. É o tempo que o time tem para investigar
# e corrigir. O arquivo original continua guardado no raw.
variable "quarantine_expiration_days" {
  description = "Dias até excluir os dados em quarentena"
  type        = number
  default     = 30
}

# ------------------------------------------------------------------------------
# LAMBDA
# ------------------------------------------------------------------------------

# Memória da função. Na Lambda, mais memória também significa mais CPU.
variable "lambda_memory_mb" {
  description = "Memória da Lambda, em MB"
  type        = number
  default     = 512
}

# Tempo máximo de execução. Depois de medir o tempo real, reduza este valor:
# um limite alto demais encarece a execução quando algo trava.
variable "lambda_timeout_seconds" {
  description = "Tempo máximo de execução da Lambda, em segundos (limite da AWS: 900)"
  type        = number
  default     = 300
}

# Por quanto tempo guardar os logs. Sem isso, o CloudWatch guarda para sempre.
variable "log_retention_days" {
  description = "Dias de retenção dos logs"
  type        = number
  default     = 14
}

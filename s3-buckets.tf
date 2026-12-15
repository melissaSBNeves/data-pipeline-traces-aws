resource "aws_s3_bucket" "raw-layer" {
  bucket = "raw-layer-traces"

  tags = {
    Name        = "raw-layer-traces"
    Environment = "devloped"
  }
}

# Short-lived requester state, such as deferred Slack runs (docs/architecture.md). Items hold no
# Slack secrets and expire through TTL, so the AWS-owned key is enough.
resource "aws_dynamodb_table" "requester" {
  name         = var.requester_lambda_name
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "pk"

  attribute {
    name = "pk"
    type = "S"
  }

  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }

  tags = var.tags
}

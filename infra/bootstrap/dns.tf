# Optional DNS + ACM. Disabled by default (enable_dns = false) until a real
# domain is provided. When enabled, this creates a new public Route53 hosted
# zone and a DNS-validated ACM certificate for the UI and API hostnames.
locals {
  dns_count = var.enable_dns ? 1 : 0
}

resource "aws_route53_zone" "this" {
  count = local.dns_count

  name          = var.domain_name
  comment       = "Trellis ${var.environment} public hosted zone"
  force_destroy = false

  tags = merge(local.common_tags, { Name = var.domain_name })
}

resource "aws_acm_certificate" "this" {
  count = local.dns_count

  domain_name               = var.ui_hostname
  subject_alternative_names = [var.api_hostname]
  validation_method         = "DNS"

  tags = merge(local.common_tags, { Name = "${local.name_prefix}-cert" })

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_route53_record" "cert_validation" {
  for_each = var.enable_dns ? {
    for dvo in aws_acm_certificate.this[0].domain_validation_options : dvo.domain_name => {
      name   = dvo.resource_record_name
      record = dvo.resource_record_value
      type   = dvo.resource_record_type
    }
  } : {}

  allow_overwrite = true
  name            = each.value.name
  records         = [each.value.record]
  ttl             = 60
  type            = each.value.type
  zone_id         = aws_route53_zone.this[0].zone_id
}

resource "aws_acm_certificate_validation" "this" {
  count = local.dns_count

  certificate_arn         = aws_acm_certificate.this[0].arn
  validation_record_fqdns = [for record in aws_route53_record.cert_validation : record.fqdn]
}

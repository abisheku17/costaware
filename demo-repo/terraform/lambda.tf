# CORRECTLY SIZED: 256 MB for a handler that only parses S3 events and logs.
# CostAware must NOT flag this resource.
data "archive_file" "receipt_indexer" {
  type        = "zip"
  source_file = "${path.module}/../lambda/receipt_indexer.py"
  output_path = "${path.module}/build/receipt_indexer.zip"
}

resource "aws_iam_role" "receipt_indexer" {
  name = "${local.app}-receipt-indexer"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy_attachment" "receipt_indexer_logs" {
  role       = aws_iam_role.receipt_indexer.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_lambda_function" "receipt_indexer" {
  function_name    = "${local.app}-receipt-indexer"
  role             = aws_iam_role.receipt_indexer.arn
  runtime          = "python3.11"
  handler          = "receipt_indexer.handler"
  filename         = data.archive_file.receipt_indexer.output_path
  source_code_hash = data.archive_file.receipt_indexer.output_base64sha256
  memory_size      = 256
  timeout          = 30
}

resource "aws_lambda_permission" "s3_invoke" {
  statement_id  = "AllowS3Invoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.receipt_indexer.function_name
  principal     = "s3.amazonaws.com"
  source_arn    = aws_s3_bucket.receipts.arn
}

resource "aws_s3_bucket_notification" "receipts" {
  bucket = aws_s3_bucket.receipts.id

  lambda_function {
    lambda_function_arn = aws_lambda_function.receipt_indexer.arn
    events              = ["s3:ObjectCreated:*"]
    filter_prefix       = "receipts/"
  }

  depends_on = [aws_lambda_permission.s3_invoke]
}

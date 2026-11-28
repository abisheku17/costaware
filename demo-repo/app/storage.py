"""S3 access for order receipts (reached via the VPC S3 gateway endpoint)."""

from __future__ import annotations

import os

import boto3

S3_BUCKET = os.environ["S3_BUCKET"]

_s3 = boto3.client("s3", region_name="us-east-1")


def put_receipt(order_id: int, body: bytes) -> str:
    key = f"receipts/{order_id}.pdf"
    _s3.put_object(Bucket=S3_BUCKET, Key=key, Body=body, ContentType="application/pdf")
    return key


def receipt_url(key: str, expires_in: int = 900) -> str:
    return _s3.generate_presigned_url(
        "get_object", Params={"Bucket": S3_BUCKET, "Key": key}, ExpiresIn=expires_in
    )

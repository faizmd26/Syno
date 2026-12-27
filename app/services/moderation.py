import os
import re
import unicodedata

from fastapi import HTTPException


def allowed(text: str) -> bool:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    blocked = os.getenv("SYNO_BLOCKED_TERMS", "代开发票,出售银行卡").split(",")
    return (
        "\x00" not in text
        and len(re.findall("https?://", normalized)) <= 10
        and not any(term.strip().casefold() in normalized for term in blocked if term.strip())
    )


def clean(text: str, limit: int, required: bool = True) -> str:
    value = text.strip()
    if (required and not value) or len(text) > limit or not allowed(value):
        raise HTTPException(400, "内容为空、过长或未通过审核")
    return value

import re

_MOBILE_RE = re.compile(r"^[6-9]\d{9}$")

INVALID_PHONE = "Enter a valid 10-digit mobile number"


def normalize_indian_mobile(value: str) -> str:
    """An Indian mobile, with or without +91 / 91 / 0, spaces, dashes or brackets. Returns
    +91XXXXXXXXXX or raises ValueError(INVALID_PHONE). Shared by checkout and artist applications."""
    if isinstance(value, str):
        digits = re.sub(r"[\s\-()]", "", value)
        digits = digits[1:] if digits.startswith("+") else digits
        if digits.isdigit():
            for prefix in ("91", "0"):
                if digits.startswith(prefix) and len(digits) > 10:
                    digits = digits[len(prefix):]
                    break
            if _MOBILE_RE.match(digits):
                return "+91" + digits
    raise ValueError(INVALID_PHONE)

_INTERNATIONAL_RE = re.compile(r"^\+[1-9][0-9]{7,14}$")
INVALID_INTERNATIONAL_PHONE = (
    "Enter the phone number with its country code, for example +44 7700 900123"
)


def normalize_international_phone(value: str) -> str:
    """A number written with its country code ('+' first), spaces, dots, dashes or brackets
    allowed. Returns '+' and 8 to 15 digits, or raises ValueError."""
    if isinstance(value, str):
        digits = re.sub(r"[\s\-().]", "", value)
        if _INTERNATIONAL_RE.match(digits):
            return digits
    raise ValueError(INVALID_INTERNATIONAL_PHONE)

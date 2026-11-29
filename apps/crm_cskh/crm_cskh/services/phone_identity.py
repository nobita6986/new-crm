"""Pure, conservative normalization for the mobile-number format used by P1.

This validates syntax, not carrier allocation or whether a subscriber exists.
Numeric spreadsheet cells must be reviewed; their lost leading zero is never
guessed (P1 §5.4 #4 and §9.2).

The module is intentionally free of any Frappe import so it can be unit-tested
without a site.
"""

import re
import unicodedata

# A Vietnamese mobile subscriber number is 9 digits starting with 3, 5, 7, 8 or 9.
MOBILE_PREFIXES = ("3", "5", "7", "8", "9")
NATIONAL_PREFIX = "0"
COUNTRY_CODE = "84"
CANONICAL_PREFIX = "+84"

MAX_INPUT_LENGTH = 64
MAX_CANONICAL_LENGTH = 16

_SEPARATORS = re.compile(r"[\s().\u00a0\u2007\u202f_-]")
_ALLOWED = re.compile(r"^\+?[0-9]+$")
_SCIENTIFIC = re.compile(r"^[+-]?[0-9]*\.?[0-9]+[eE][+-]?[0-9]+$")
_TWO_NUMBERS = re.compile(r"[0-9]{9,}.*[0-9]{4,}")


class InvalidPhone(ValueError):
	"""Raised when a phone cell cannot be turned into a canonical mobile number."""

	code = "INVALID_PHONE"


def looks_like_scientific_notation(raw) -> bool:
	"""Detect Excel scientific notation, which must never be trusted as a phone."""
	if not isinstance(raw, str):
		return False
	if raw.isascii() and "e" not in raw and "E" not in raw:
		return False
	value = unicodedata.normalize("NFKC", raw).strip()
	if not value or ("e" not in value and "E" not in value):
		return False
	return bool(_SCIENTIFIC.match(value.replace(" ", "")))


def _strip_separators(value: str) -> str:
	return _SEPARATORS.sub("", value)


def normalize_vn_phone(raw) -> str:
	"""Return the canonical E.164 form of a Vietnamese mobile number.

	Accepted inputs (P1 §5.4): `0xxxxxxxxx`, `84xxxxxxxxx`, `+84xxxxxxxxx`, with
	spaces, dots, dashes, parentheses as separators.

	Rejected: landlines, international numbers outside +84, short strings,
	broken spreadsheet scientific notation, unsupported characters, and cells
	that carry more than one number.
	"""
	if not isinstance(raw, str):
		raise InvalidPhone("A phone number must be supplied as a text value.")
	if len(raw) > MAX_INPUT_LENGTH:
		raise InvalidPhone("A phone number must be a short text value.")
	if raw.isascii():
		s = raw.strip()
		s_len = len(s)
		if s_len == 10 and s[0] == NATIONAL_PREFIX and s[1] in MOBILE_PREFIXES and s.isdigit():
			return CANONICAL_PREFIX + s[1:]
		if s_len == 11 and s[0] == "8" and s[1] == "4" and s[2] in MOBILE_PREFIXES and s.isdigit():
			return "+" + s
		if (
			s_len == 12
			and s[0] == "+"
			and s[1] == "8"
			and s[2] == "4"
			and s[3] in MOBILE_PREFIXES
			and s[1:].isdigit()
		):
			return s
	if looks_like_scientific_notation(raw):
		raise InvalidPhone("The phone cell looks like scientific notation and cannot be trusted.")

	value = unicodedata.normalize("NFKC", raw).strip()
	if not value:
		raise InvalidPhone("A phone number is required.")

	# Two numbers in one cell must be split by the operator, never guessed.
	if _TWO_NUMBERS.search(value):
		raise InvalidPhone("The phone cell contains more than one number.")

	stripped = _strip_separators(value)
	if not stripped:
		raise InvalidPhone("A phone number is required.")
	if not _ALLOWED.match(stripped):
		raise InvalidPhone("The phone cell contains unsupported characters.")

	if stripped.startswith("+"):
		if not stripped.startswith(CANONICAL_PREFIX):
			raise InvalidPhone("Only Vietnamese numbers are supported.")
		digits = stripped[len(CANONICAL_PREFIX) :]
	elif stripped.startswith(COUNTRY_CODE):
		digits = stripped[len(COUNTRY_CODE) :]
	elif stripped.startswith(NATIONAL_PREFIX):
		digits = stripped[1:]
	else:
		raise InvalidPhone("The phone number must start with 0, 84 or +84.")

	if len(digits) != 9 or digits[0] not in MOBILE_PREFIXES:
		raise InvalidPhone("The phone number is outside the supported Vietnamese mobile format.")

	canonical = CANONICAL_PREFIX + digits
	if len(canonical) > MAX_CANONICAL_LENGTH:
		raise InvalidPhone("The phone number is outside the supported Vietnamese mobile format.")
	return canonical


_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")
_MULTI_SPLIT_RE = re.compile(r"\s*(?:/|\\|\||;|\n|\r|,|\bhoặc\b|\bor\b)\s*", flags=re.IGNORECASE)
_SPACE_DUAL_PHONE_RE = re.compile(r"^(\+?(?:84|0)?[35789][0-9]{8})\s+(\+?(?:84|0)?[35789][0-9]{8})$")


def to_national_vn_phone(canonical_or_raw: str | None) -> str:
	"""Convert `+84xxxxxxxxx` to `0xxxxxxxxx` for Vietnamese display/export."""
	if not canonical_or_raw:
		return ""
	s = str(canonical_or_raw).strip()
	if s.startswith("+84") and len(s) == 12 and s[3:].isdigit():
		return "0" + s[3:]
	return s


def _normalize_single_marketing_token(raw_token: str, *, accept_missing_zero: bool) -> dict[str, object]:
	cleaned = _ZERO_WIDTH_RE.sub("", unicodedata.normalize("NFKC", raw_token)).strip()
	if not cleaned:
		return {"ok": False, "error_code": "MISSING_PHONE", "error_message": "Thiếu số điện thoại."}
	if looks_like_scientific_notation(cleaned):
		return {
			"ok": False,
			"error_code": "SCIENTIFIC_NOTATION",
			"error_message": "Ô số điện thoại bị biến dạng ký hiệu khoa học Excel (E+); cần định dạng cột dạng chuỗi.",
		}
	# Strip trailing `.0` produced when Excel stores an integer cell as float
	if re.fullmatch(r"[0-9]{9,12}\.0+", cleaned):
		cleaned = cleaned.split(".", 1)[0]

	stripped = _strip_separators(cleaned)
	if not stripped:
		return {"ok": False, "error_code": "MISSING_PHONE", "error_message": "Thiếu số điện thoại."}
	if not _ALLOWED.match(stripped):
		return {
			"ok": False,
			"error_code": "INVALID_CHARACTERS",
			"error_message": "Số điện thoại chứa ký tự không hợp lệ.",
		}

	# Guard against 12-digit CCCD (e.g. 001..., 079...) mistaken for a phone column (NT03)
	if len(stripped) == 12 and stripped.isdigit() and not stripped.startswith("84"):
		return {
			"ok": False,
			"error_code": "LOOKS_LIKE_ID_NUMBER",
			"error_message": "Giá trị 12 chữ số giống mã CCCD/mã định danh, không phải SĐT di động Việt Nam.",
		}

	# Standard +84 / 84 / 0 mobile number
	if stripped.startswith(("0", "84", "+84")):
		try:
			canonical = normalize_vn_phone(cleaned)
			return {
				"ok": True,
				"raw": raw_token,
				"canonical": canonical,
				"national": to_national_vn_phone(canonical),
				"missing_leading_zero": False,
				"requires_confirmation": False,
			}
		except InvalidPhone as exc:
			return {"ok": False, "error_code": "INVALID_PHONE", "error_message": str(exc)}

	# 9-digit mobile number that lost its leading zero in Excel (e.g. 912345678) — Plan §6.3, NT02
	if len(stripped) == 9 and stripped.isdigit() and stripped[0] in MOBILE_PREFIXES:
		suggested_canonical = CANONICAL_PREFIX + stripped
		suggested_national = NATIONAL_PREFIX + stripped
		if accept_missing_zero:
			return {
				"ok": True,
				"raw": raw_token,
				"canonical": suggested_canonical,
				"national": suggested_national,
				"missing_leading_zero": True,
				"requires_confirmation": False,
			}
		return {
			"ok": False,
			"error_code": "MISSING_LEADING_ZERO_UNCONFIRMED",
			"error_message": f"Số '{raw_token}' thiếu số 0 đầu (đề xuất {suggested_national}); cần xác nhận trên màn hình xem trước.",
			"missing_leading_zero": True,
			"requires_confirmation": True,
			"suggested_canonical": suggested_canonical,
			"suggested_national": suggested_national,
		}

	return {
		"ok": False,
		"error_code": "INVALID_PHONE",
		"error_message": "Số điện thoại không đúng độ dài hoặc đầu số di động Việt Nam.",
	}


def parse_marketing_phone_cell(
	raw_value: object,
	*,
	accept_missing_zero: bool = False,
	primary_index: int = 0,
) -> dict[str, object]:
	"""Parse a spreadsheet phone cell preserving raw text, splitting multi-phone cells, and flagging warnings.

	Never concatenates multiple phones into a single string (Plan §6.3, NT02).
	"""
	if raw_value is None or isinstance(raw_value, bool):
		return {
			"ok": False,
			"raw_cell": "",
			"error_code": "MISSING_PHONE",
			"error_message": "Thiếu số điện thoại.",
			"candidates": [],
		}
	if isinstance(raw_value, int):
		raw_str = str(raw_value)
	elif isinstance(raw_value, float):
		if raw_value.is_integer():
			raw_str = str(int(raw_value))
		else:
			raw_str = str(raw_value)
	else:
		raw_str = str(raw_value)

	raw_trimmed = _ZERO_WIDTH_RE.sub("", raw_str).strip()
	if not raw_trimmed:
		return {
			"ok": False,
			"raw_cell": raw_str,
			"error_code": "MISSING_PHONE",
			"error_message": "Thiếu số điện thoại.",
			"candidates": [],
		}

	parts = [p.strip() for p in _MULTI_SPLIT_RE.split(raw_trimmed) if p and p.strip()]
	if len(parts) == 1:
		dual_m = _SPACE_DUAL_PHONE_RE.fullmatch(_SEPARATORS.sub(" ", parts[0]).strip())
		if dual_m:
			parts = [dual_m.group(1), dual_m.group(2)]
		else:
			# Also split `0912345678 - 0987654321` where `-` separates two full numbers
			dash_parts = [dp.strip() for dp in parts[0].split("-") if dp.strip()]
			if len(dash_parts) >= 2 and all(len(re.sub(r"\D", "", dp)) >= 9 for dp in dash_parts):
				parts = dash_parts

	parsed_items = [
		_normalize_single_marketing_token(tok, accept_missing_zero=accept_missing_zero) for tok in parts
	]
	valid_items = [it for it in parsed_items if it.get("ok")]
	invalid_items = [it for it in parsed_items if not it.get("ok")]

	if not valid_items:
		first_err = (
			invalid_items[0]
			if invalid_items
			else {"error_code": "INVALID_PHONE", "error_message": "Số điện thoại không hợp lệ."}
		)
		return {
			"ok": False,
			"raw_cell": raw_str,
			"error_code": first_err.get("error_code", "INVALID_PHONE"),
			"error_message": first_err.get("error_message", "Số điện thoại không hợp lệ."),
			"missing_leading_zero": bool(first_err.get("missing_leading_zero")),
			"requires_confirmation": bool(first_err.get("requires_confirmation")),
			"suggested_canonical": first_err.get("suggested_canonical"),
			"suggested_national": first_err.get("suggested_national"),
			"candidates": parsed_items,
		}

	if primary_index < 0 or primary_index >= len(valid_items):
		primary_index = 0
	primary = valid_items[primary_index]
	secondaries = [it for idx, it in enumerate(valid_items) if idx != primary_index]
	warnings: list[str] = []
	if len(valid_items) > 1:
		warnings.append("MULTI_PHONE_CELL_SPLIT")
	if any(it.get("missing_leading_zero") for it in valid_items):
		warnings.append("MISSING_LEADING_ZERO_APPLIED")
	if invalid_items:
		warnings.append("EXTRA_INVALID_TOKEN_IN_CELL")

	return {
		"ok": True,
		"raw_cell": raw_str,
		"primary_raw": primary["raw"],
		"primary_canonical": primary["canonical"],
		"primary_national": primary["national"],
		"secondary_raw": secondaries[0]["raw"] if secondaries else None,
		"secondary_canonical": secondaries[0]["canonical"] if secondaries else None,
		"secondary_national": secondaries[0]["national"] if secondaries else None,
		"all_valid_phones": [it["canonical"] for it in valid_items],
		"multi_phone_detected": len(valid_items) > 1,
		"missing_leading_zero": any(bool(it.get("missing_leading_zero")) for it in valid_items),
		"warnings": warnings,
		"candidates": parsed_items,
	}

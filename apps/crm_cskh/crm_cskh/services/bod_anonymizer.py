"""Deterministic, non-reversible staff anonymization for `CSKH BOD Viewer` (`0-PII`).

Provides one site-scoped keyed code (`CSKH-XXXXXXXX`, 8 uppercase hex characters)
and display label (`Nhân sự CSKH-XXXXXXXX`) shared 1:1 across:
  * `marketing_reporting.get_cskh_overview` (`per_cskh_rows`, `filter_options.staff`, `filter_echo.staff`)
  * `marketing_reporting.get_placement_cohort_report` (`per_cskh_cohort_rows`, `filter_echo.staff`)
  * `marketing_reporting.get_marketing_drilldown` (`staff` / `staff_row` resolution & echo)
  * `marketing_reporting.export_marketing_excel` (`Tong_Quan_CSKH`, `Cohort_Giu_Chan_7Ngay`, `Danh_Sach_Chi_Tiet`)
  * `reporting.distribution_dashboard` (`crm_cskh.api.dashboard.distribution` -> `per_user`)
  * `read_model.progress_summary` (`crm_cskh.api.workflow.progress_summary` -> `per_user`, `team = None`)
  * `worker_lifecycle.get_daily_acceptance_board` & `export_acceptance_csv` (`per_staff` & CSV)
  * `report_query.get_employee_quality` & `get_filter_options` & `p3_export` (`employee_quality` CSV)

Security invariants:
  * Codes are derived via HMAC-SHA256 keyed by the site secret/encryption key so
    they cannot be inverted offline from guessed staff emails.
  * The same real staff user maps to the EXACT same anonymous code across all
    APIs, filters, and Excel sheets regardless of result-set subset.
  * BOD callers filtering by `staff` / `staff_row` may ONLY pass an anonymous
    code (`^CSKH-[0-9A-F]{8}$`); raw emails or arbitrary strings fail closed
    before touching the DB (preventing identity-linkage / existence oracles).
"""

from __future__ import annotations

import hashlib
import hmac
import re

import frappe

from crm_cskh.services.errors import InvalidRequest

ANON_STAFF_CODE_PREFIX = "CSKH-"
ANON_STAFF_CODE_RE = re.compile(r"^CSKH-[0-9A-F]{8}$")

_FALLBACK_STAFF_TABLES: tuple[tuple[str, str], ...] = (
	("CRM Sales Hierarchy", "user"),
	("CSKH Work Item", "assigned_to"),
	("CSKH Work Item", "owner_at_close"),
	("CSKH Work Item", "closed_by"),
	("CSKH Placement", "owner_at_placement"),
	("CSKH Milestone Event", "credited_owner"),
	("CSKH Contact Attempt", "performed_by"),
	("CSKH Interview Appointment", "owner_user"),
	("CSKH Interview Appointment", "result_owner"),
	("CSKH Joining Appointment", "owner_user"),
	("CRM Task", "assigned_to"),
)


def _alias_secret_bytes() -> bytes:
	conf = getattr(getattr(frappe, "local", None), "conf", None)
	if not isinstance(conf, dict):
		conf = getattr(frappe, "conf", None)
	secret = ""
	if isinstance(conf, dict):
		secret = str(conf.get("encryption_key") or conf.get("secret_key") or "").strip()
	site = str(getattr(getattr(frappe, "local", None), "site", None) or "cskh-default-site").strip()
	material = f"cskh-bod-anon-v1:{site}:{secret or 'site-fallback-key'}"
	return hashlib.sha256(material.encode()).digest()


def is_anonymous_staff_code(value: str | None) -> bool:
	"""Return True iff `value` matches the canonical `CSKH-XXXXXXXX` anonymous staff code."""
	if not value or not isinstance(value, str):
		return False
	return bool(ANON_STAFF_CODE_RE.match(value.strip().upper()))


def normalize_anonymous_staff_code(value: str | None) -> str:
	"""Validate and normalize an anonymous BOD staff code to uppercase `CSKH-XXXXXXXX`."""
	clean = str(value or "").strip().upper()
	if not ANON_STAFF_CODE_RE.match(clean):
		raise InvalidRequest(
			"Vai trò Ban Giám đốc chỉ được lọc theo mã nhân sự ẩn danh hợp lệ (định dạng CSKH-XXXXXXXX)."
		)
	return clean


def anonymize_staff_user(user_id: str | None) -> str:
	"""Deterministically map a real Frappe user ID/email to `CSKH-XXXXXXXX`."""
	raw = str(user_id or "").strip()
	if not raw:
		return ""
	upper = raw.upper()
	if ANON_STAFF_CODE_RE.match(upper):
		return upper
	canonical = raw.lower()
	digest = (
		hmac.new(
			_alias_secret_bytes(),
			f"cskh:bod:staff:v1:{canonical}".encode(),
			hashlib.sha256,
		)
		.hexdigest()[:8]
		.upper()
	)
	return f"{ANON_STAFF_CODE_PREFIX}{digest}"


def anonymous_staff_label(code: str | None) -> str:
	"""Human-readable Vietnamese anonymous staff label paired 1:1 with `code`."""
	clean = str(code or "").strip().upper()
	if not clean:
		return ""
	return f"Nhân sự {clean}"


def anonymize_staff_identity(user_id: str | None) -> tuple[str, str]:
	"""Return `(anonymous_code, anonymous_label)` for `user_id`."""
	code = anonymize_staff_user(user_id)
	return code, anonymous_staff_label(code)


def sanitize_bod_team_field(value: str | None) -> str | None:
	"""Return `None` for blank or email-like hierarchy/team identifiers so BOD never sees raw staff/leader emails."""
	text = str(value or "").strip()
	if not text or "@" in text:
		return None
	return text


def _match_users_from_table(doctype: str, column: str, target_code: str) -> set[str]:
	if not frappe.db.table_exists(doctype):
		return set()
	if column != "name" and not frappe.db.has_column(doctype, column):
		return set()
	rows = (
		frappe.db.sql(
			f"select distinct `{column}` as `u` from `tab{doctype}` "
			f"where `{column}` is not null and `{column}` != ''",
			as_dict=True,
		)
		or []
	)
	matched: set[str] = set()
	for r in rows:
		u = str(r.get("u") or "").strip()
		if u and anonymize_staff_user(u) == target_code:
			matched.add(u)
	return matched


def resolve_bod_staff_users(raw_token: str) -> set[str]:
	"""Resolve an anonymous BOD staff code (`CSKH-XXXXXXXX`) back to matching real user ID(s).

	Raises `InvalidRequest` immediately if `raw_token` is not a valid anonymous code
	(preventing BOD callers from probing raw emails).
	"""
	target = normalize_anonymous_staff_code(raw_token)
	matched = _match_users_from_table("User", "name", target)
	if matched:
		return matched
	for doctype, col in _FALLBACK_STAFF_TABLES:
		matched |= _match_users_from_table(doctype, col, target)
	return matched

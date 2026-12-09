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
ANON_TEAM_CODE_PREFIX = "TEAM-"
ANON_TEAM_CODE_RE = re.compile(r"^TEAM-[0-9A-F]{8}$")
_LEADING_BRACKET_TAG_RE = re.compile(r"^\[[^\]]+\]\s*")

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


def is_anonymous_team_code(value: str | None) -> bool:
	"""Return True iff `value` matches the canonical `TEAM-XXXXXXXX` anonymous team code."""
	if not value or not isinstance(value, str):
		return False
	return bool(ANON_TEAM_CODE_RE.match(value.strip().upper()))


def anonymize_team_id(team_id: str | None) -> str:
	"""Deterministically map a `CRM Sales Hierarchy` node ID to `TEAM-XXXXXXXX` for BOD."""
	raw = str(team_id or "").strip()
	if not raw:
		return ""
	upper = raw.upper()
	if ANON_TEAM_CODE_RE.match(upper):
		return upper
	canonical = raw.lower()
	digest = (
		hmac.new(
			_alias_secret_bytes(),
			f"cskh:bod:team:v1:{canonical}".encode(),
			hashlib.sha256,
		)
		.hexdigest()[:8]
		.upper()
	)
	return f"{ANON_TEAM_CODE_PREFIX}{digest}"


def _expand_blocked_name_tokens(raw_name: str | None, out: set[str]) -> None:
	clean = str(raw_name or "").strip()
	if not clean:
		return
	low = clean.lower()
	out.add(low)
	stripped = _LEADING_BRACKET_TAG_RE.sub("", clean).strip().lower()
	if stripped and stripped != low:
		out.add(stripped)


def bod_hierarchy_user_tokens() -> set[str]:
	"""Return lowercase personal identifiers (`User.name`, `User.full_name`) for hierarchy users.

	Aligned with P3 `report_query._bod_hierarchy_user_names()` so BOD team labels and
	filter values never echo manager/staff emails or personal names (including when Frappe
	auto-populates `CRM Sales Hierarchy.full_name` from `User.full_name`).
	"""
	if not frappe.db.table_exists("CRM Sales Hierarchy"):
		return set()
	h_rows = (
		frappe.db.sql(
			"select distinct `user` from `tabCRM Sales Hierarchy` where coalesce(`user`, '') != ''",
			as_dict=True,
		)
		or []
	)
	uids = sorted({str(r["user"]).strip() for r in h_rows if r.get("user") and str(r["user"]).strip()})
	tokens: set[str] = {u.lower() for u in uids}
	if not uids or not frappe.db.table_exists("User"):
		return tokens
	cols = ["`name`"]
	has_full = frappe.db.has_column("User", "full_name")
	has_first = frappe.db.has_column("User", "first_name")
	has_last = frappe.db.has_column("User", "last_name")
	if has_full:
		cols.append("`full_name`")
	if has_first:
		cols.append("`first_name`")
	if has_last:
		cols.append("`last_name`")
	ph = ", ".join(["%s"] * len(uids))
	u_rows = (
		frappe.db.sql(
			f"select {', '.join(cols)} from `tabUser` where `name` in ({ph})",
			tuple(uids),
			as_dict=True,
		)
		or []
	)
	for r in u_rows:
		_expand_blocked_name_tokens(r.get("name"), tokens)
		if has_full:
			_expand_blocked_name_tokens(r.get("full_name"), tokens)
		if has_first or has_last:
			combined = " ".join(
				p
				for p in (
					str(r.get("first_name") or "").strip() if has_first else "",
					str(r.get("last_name") or "").strip() if has_last else "",
				)
				if p
			)
			_expand_blocked_name_tokens(combined, tokens)
	return tokens


def text_contains_staff_identity(value: str | None, blocked_tokens: set[str]) -> bool:
	"""Return True iff `value` is blank, contains `@`, or equals/contains a staff personal name or email."""
	text = str(value or "").strip()
	if not text or "@" in text:
		return True
	low = text.lower()
	if low in blocked_tokens:
		return True
	return any(len(tok) >= 4 and tok in low for tok in blocked_tokens)


def bod_safe_team_option(
	team_id: str | None,
	raw_label: str | None,
	*,
	blocked_tokens: set[str] | None = None,
) -> tuple[str, str]:
	"""Return `(safe_team_value, safe_team_label)` for BOD `filter_options.teams`.

	* Preserves safe non-PII organizational labels (e.g. `Nhóm Miền Bắc`), matching P3 `_bod_safe_team_label`.
	* If `raw_label` contains any email or hierarchy `User.full_name` (such as Frappe's
	  auto-fetched `CRM Sales Hierarchy.full_name`), falls back to the safe team code.
	* If `team_id` itself contains an email or staff personal name, substitutes a deterministic
	  site-scoped `TEAM-XXXXXXXX` code for BOTH value and label.
	"""
	blocked = blocked_tokens if blocked_tokens is not None else bod_hierarchy_user_tokens()
	clean_id = str(team_id or "").strip()
	if not clean_id:
		return "", ""
	safe_val = anonymize_team_id(clean_id) if text_contains_staff_identity(clean_id, blocked) else clean_id
	clean_lbl = str(raw_label or "").strip()
	if clean_lbl and not text_contains_staff_identity(clean_lbl, blocked):
		return safe_val, clean_lbl
	return safe_val, safe_val


def resolve_bod_team_filter(
	raw_team: str | None,
	*,
	blocked_tokens: set[str] | None = None,
) -> tuple[str | None, str | None]:
	"""Resolve a BOD `team` filter value into `(internal_hierarchy_node, safe_echo_value)`.

	Rejects raw staff emails or personal names (fail closed with `InvalidRequest`), maps
	`TEAM-XXXXXXXX` anonymous codes back to their `CRM Sales Hierarchy` node, and preserves
	direct lookup for already-safe opaque hierarchy node IDs.
	"""
	clean = str(raw_team or "").strip()
	if not clean:
		return None, None
	blocked = blocked_tokens if blocked_tokens is not None else bod_hierarchy_user_tokens()
	if text_contains_staff_identity(clean, blocked):
		raise InvalidRequest("Vai trò Ban Giám đốc chỉ được lọc theo mã đội an toàn hợp lệ.")
	if not frappe.db.table_exists("CRM Sales Hierarchy"):
		return None, clean
	upper = clean.upper()
	if ANON_TEAM_CODE_RE.match(upper):
		rows = (
			frappe.db.sql(
				"select `name` from `tabCRM Sales Hierarchy` where coalesce(`is_group`, 0) = 1 order by `name` asc",
				as_dict=True,
			)
			or []
		)
		for r in rows:
			nid = str(r.get("name") or "").strip()
			if nid and anonymize_team_id(nid) == upper:
				return nid, upper
		return None, upper
	if frappe.db.exists("CRM Sales Hierarchy", clean):
		return clean, clean
	return None, clean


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

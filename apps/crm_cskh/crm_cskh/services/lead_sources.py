"""Canonical Sourcing Channel (`CRM Lead Source`) catalog, normalization, concurrency & RBAC service.

Reuses Frappe CRM's `CRM Lead Source` DocType (`autoname = field:source_name`) with two
`crm_cskh` custom fields:
- `cskh_source_group`: optional mapping onto the 6 canonical Plan §4.4 reporting groups
  (`facebook_ads`, `tiktok_ads`, `ctv_referral`, `resigned_recare`, `self_sourced`, `other`).
- `cskh_normalized_name_key`: unique Unicode-NFC casefolded whitespace-normalized key
  enforcing duplicate prevention even under concurrent submissions.

RBAC & 0-PII Governance:
- `can_manage_catalog` (`System Manager` or `CSKH CRM Admin`): full read + manual creation.
- `Sales Manager` (`team` / unscoped `self`) & `Sales User` (`self`): read & select catalog
  sources within existing operational permissions; cannot create/modify catalog entries.
- `CSKH BOD Viewer` (`bod`): read-only access to safe catalog metadata ONLY (`0 PII`,
  never exposes worker PII, CTV/referrer PII, or internal user emails/identities).
"""

from __future__ import annotations

import json
import re
import unicodedata

import frappe
from frappe.utils import now_datetime

from crm_cskh.api._params import parse_pagination
from crm_cskh.p1_permissions import ROLE_ADMIN, _is_leader, _is_staff, _is_system, _roles, _team_bounds
from crm_cskh.p2_permissions import ROLE_BOD
from crm_cskh.services.errors import DUPLICATE, Conflict, Forbidden, InvalidRequest, rollback_savepoint_safely
from crm_cskh.services.import_service import sanitize_cell
from crm_cskh.v6_models import authorized_v6_write

VALID_SOURCE_GROUPS: tuple[str, ...] = (
	"facebook_ads",
	"tiktok_ads",
	"ctv_referral",
	"resigned_recare",
	"self_sourced",
	"other",
)

SOURCE_GROUP_CATALOG: tuple[dict[str, str], ...] = (
	{
		"code": "facebook_ads",
		"label_vi": "Quảng cáo Facebook",
		"short_label_vi": "Facebook Ads",
	},
	{
		"code": "tiktok_ads",
		"label_vi": "Quảng cáo TikTok",
		"short_label_vi": "TikTok Ads",
	},
	{
		"code": "ctv_referral",
		"label_vi": "Cộng tác viên (CTV)",
		"short_label_vi": "CTV giới thiệu",
	},
	{
		"code": "resigned_recare",
		"label_vi": "Lao động đã nghỉ chăm lại",
		"short_label_vi": "NLĐ cũ chăm lại",
	},
	{
		"code": "self_sourced",
		"label_vi": "CSKH tự khai thác",
		"short_label_vi": "CSKH tự khai thác",
	},
	{
		"code": "other",
		"label_vi": "Nguồn khác",
		"short_label_vi": "Nguồn khác",
	},
)

SOURCE_GROUP_SHORT_LABELS_VI: dict[str, str] = {
	row["code"]: row["short_label_vi"] for row in SOURCE_GROUP_CATALOG
}

DEFAULT_LEAD_SOURCE_GROUP_MAP: dict[str, str] = {
	"facebook ads": "facebook_ads",
	"quang cao facebook": "facebook_ads",
	"tiktok ads": "tiktok_ads",
	"quang cao tiktok": "tiktok_ads",
	"ctv gioi thieu": "ctv_referral",
	"cong tac vien ctv": "ctv_referral",
	"cong tac vien": "ctv_referral",
	"cham soc lai nld da nghi": "resigned_recare",
	"nld cu cham lai": "resigned_recare",
	"lao dong da nghi cham lai": "resigned_recare",
	"cskh tu khai thac": "self_sourced",
	"nguon tu khai thac": "self_sourced",
	"tu khai thac": "self_sourced",
	"nguon khac": "other",
}

MAX_LEAD_SOURCE_NAME_LEN = 140
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WS_RUN_RE = re.compile(r"\s+", re.UNICODE)


def _fold_vn_tokens(val: object) -> str:
	raw = str(val or "").strip()
	if not raw:
		return ""
	nfkd = unicodedata.normalize("NFKD", raw.replace("đ", "d").replace("Đ", "D"))
	ascii_only = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
	cleaned = re.sub(r"[^a-zA-Z0-9\s]", " ", ascii_only).lower()
	return re.sub(r"\s+", " ", cleaned).strip()


def infer_default_source_group(raw_text: str | None) -> str:
	"""Infer a canonical reporting group from a source name using Plan §4.4 rules (`F-MKT-09`)."""
	raw = str(raw_text or "").strip()
	if not raw:
		return "other"
	if raw in VALID_SOURCE_GROUPS:
		return raw
	probe = _fold_vn_tokens(raw)
	if not probe:
		return "other"
	tokens = set(probe.split())
	if "facebook" in probe or "fb" in tokens:
		return "facebook_ads"
	if "tiktok" in probe or "tik tok" in probe:
		return "tiktok_ads"
	if (
		"ctv" in tokens
		or "ctv" in probe
		or "cong tac vien" in probe
		or "gioi thieu" in probe
		or "collaborator" in probe
		or "referral" in probe
	):
		return "ctv_referral"
	if (
		"cham soc lai" in probe
		or "cham lai" in probe
		or "recare" in probe
		or "re care" in probe
		or "da nghi" in probe
		or "nld cu" in probe
		or "lao dong cu" in probe
		or "ung vien cu" in probe
		or "tuyen lai" in probe
	):
		return "resigned_recare"
	if (
		"tu khai thac" in probe
		or "self sourced" in probe
		or probe == "self"
		or "cskh tu tim" in probe
		or "tu tim nguon" in probe
	):
		return "self_sourced"
	return "other"


def is_default_group_source_name(source_name: str | None) -> bool:
	folded = _fold_vn_tokens(source_name)
	return bool(
		folded
		and (folded in DEFAULT_LEAD_SOURCE_GROUP_MAP or str(source_name or "").strip() in VALID_SOURCE_GROUPS)
	)


def normalize_lead_source_name(raw_name: object, *, required: bool = True) -> str:
	"""Normalize and validate a Sourcing Channel name (Unicode NFC, collapse whitespace, strip HTML)."""
	if raw_name is None:
		if required:
			raise InvalidRequest("Tên nguồn khai thác (source_name) là bắt buộc.")
		return ""
	if isinstance(raw_name, (bool, dict, list, tuple, set)):
		raise InvalidRequest("Tên nguồn khai thác (source_name) phải là chuỗi văn bản hợp lệ.")
	raw_str = unicodedata.normalize("NFC", str(raw_name))
	if _CONTROL_CHAR_RE.search(raw_str):
		raise InvalidRequest("Tên nguồn khai thác không được chứa ký tự điều khiển.")
	# Strip HTML/script markup and normalize all Unicode whitespace runs into a single ASCII space
	sanitized = sanitize_cell(raw_str, allow_leading_sign=True)
	collapsed = _WS_RUN_RE.sub(" ", sanitized).strip()
	if not collapsed:
		if required:
			raise InvalidRequest("Tên nguồn khai thác (source_name) là bắt buộc và không được để trống.")
		return ""
	if len(collapsed) > MAX_LEAD_SOURCE_NAME_LEN:
		raise InvalidRequest(f"Tên nguồn khai thác không được vượt quá {MAX_LEAD_SOURCE_NAME_LEN} ký tự.")
	return collapsed


def lead_source_dedup_key(clean_name: str) -> str:
	"""Canonical case-insensitive, whitespace-normalized deduplication key for `CRM Lead Source`."""
	norm = _WS_RUN_RE.sub(" ", unicodedata.normalize("NFC", str(clean_name or ""))).strip()
	return norm.casefold()


def validate_source_group(raw_group: object, *, allow_empty: bool = True) -> str | None:
	"""Strictly validate a canonical reporting `source_group` code."""
	if raw_group is None:
		if allow_empty:
			return None
		raise InvalidRequest("Nhóm nguồn báo cáo (source_group) là bắt buộc.")
	if isinstance(raw_group, (bool, dict, list, tuple, set)):
		raise InvalidRequest("Nhóm nguồn báo cáo (source_group) không hợp lệ.")
	clean = str(raw_group).strip().lower()
	if not clean:
		if allow_empty:
			return None
		raise InvalidRequest("Nhóm nguồn báo cáo (source_group) là bắt buộc.")
	if clean not in VALID_SOURCE_GROUPS:
		raise InvalidRequest(
			f"Nhóm nguồn báo cáo '{clean}' không hợp lệ. Chỉ chấp nhận: {', '.join(VALID_SOURCE_GROUPS)}."
		)
	return clean


def _resolve_lead_source_actor(actor: str | None = None) -> tuple[str, str, bool, bool]:
	"""Return `(user, role_profile, can_manage_catalog, allow_pii)` enforcing RBAC fail-closed."""
	user = actor or frappe.session.user
	if not user or user == "Guest":
		raise Forbidden("Bạn cần đăng nhập để truy cập danh mục Nguồn khai thác.")
	if user != "Administrator" and frappe.db.table_exists("User"):
		enabled = frappe.db.get_value("User", user, "enabled")
		if enabled is not None and not int(enabled):
			raise Forbidden("Tài khoản của bạn đang bị vô hiệu hóa.")
	roles = _roles(user)
	is_admin = _is_system(user) or ROLE_ADMIN in roles
	if is_admin:
		return user, "system", True, True
	if _is_leader(user):
		if _team_bounds(user) is not None:
			return user, "team", False, True
		return user, "self", False, True
	if _is_staff(user):
		return user, "self", False, True
	if ROLE_BOD in roles:
		return user, "bod", False, False
	raise Forbidden("Tài khoản không có quyền truy cập danh mục Nguồn khai thác.")


def _serialize_lead_source_row(row: dict[str, object]) -> dict[str, object]:
	"""Serialize a `CRM Lead Source` DB row into strictly 0-PII safe catalog metadata."""
	src_name = str(row.get("source_name") or row.get("name") or "").strip()
	raw_grp = str(row.get("cskh_source_group") or "").strip().lower()
	eff_grp = raw_grp if raw_grp in VALID_SOURCE_GROUPS else infer_default_source_group(src_name)
	return {
		"name": str(row.get("name") or src_name),
		"source_name": src_name,
		"label": src_name,
		"source_group": eff_grp,
		"source_group_label_vi": SOURCE_GROUP_SHORT_LABELS_VI.get(eff_grp, eff_grp),
		"is_default_group_source": is_default_group_source_name(src_name),
	}


def lookup_lead_source(raw_name: object) -> dict[str, object] | None:
	"""Look up an existing `CRM Lead Source` record by exact name or normalized dedup key.

	Returns `None` gracefully when `tabCRM Lead Source` does not exist or no record matches.
	"""
	if raw_name is None or not hasattr(frappe, "db") or not frappe.db.table_exists("CRM Lead Source"):
		return None
	try:
		clean = normalize_lead_source_name(raw_name, required=False)
	except InvalidRequest:
		return None
	if not clean:
		return None

	has_grp = frappe.db.has_column("CRM Lead Source", "cskh_source_group")
	has_key = frappe.db.has_column("CRM Lead Source", "cskh_normalized_name_key")
	sel_cols = ["`name`", "`source_name`"]
	if has_grp:
		sel_cols.append("`cskh_source_group`")
	if has_key:
		sel_cols.append("`cskh_normalized_name_key`")
	cols_sql = ", ".join(sel_cols)

	dedup_key = lead_source_dedup_key(clean)
	rows = frappe.db.sql(
		f"select {cols_sql} from `tabCRM Lead Source` where `name` = %s or `source_name` = %s limit 1",
		(clean, clean),
		as_dict=True,
	)
	if not rows and has_key:
		rows = frappe.db.sql(
			f"select {cols_sql} from `tabCRM Lead Source` where `cskh_normalized_name_key` = %s limit 1",
			(dedup_key,),
			as_dict=True,
		)
	if not rows:
		# Fallback scan for pre-backfill rows (table is a small reference catalog)
		all_rows = frappe.db.sql(f"select {cols_sql} from `tabCRM Lead Source`", as_dict=True) or []
		for candidate in all_rows:
			cand_name = str(candidate.get("source_name") or candidate.get("name") or "")
			if lead_source_dedup_key(cand_name) == dedup_key:
				rows = [candidate]
				break
	if not rows:
		return None

	r = rows[0]
	src_name = str(r.get("source_name") or r.get("name") or "").strip()
	explicit_grp = str(r.get("cskh_source_group") or "").strip().lower()
	if explicit_grp not in VALID_SOURCE_GROUPS:
		explicit_grp = ""
	eff_grp = explicit_grp or infer_default_source_group(src_name)
	return {
		"name": str(r.get("name") or src_name),
		"source_name": src_name,
		"source_group": eff_grp,
		"explicit_source_group": explicit_grp or None,
		"source_group_label_vi": SOURCE_GROUP_SHORT_LABELS_VI.get(eff_grp, eff_grp),
		"is_default_group_source": is_default_group_source_name(src_name),
	}


def resolve_existing_lead_source_link(raw_name: object) -> str | None:
	"""Return an existing `CRM Lead Source.name` suitable for `CRM Lead.source` Link (never creates rows)."""
	found = lookup_lead_source(raw_name)
	return str(found["name"]) if found else None


def resolve_source_binding(
	*,
	raw_source_group: object = None,
	raw_source_detail: object = None,
	default_group: str = "other",
	fallback_detail_if_empty: str | None = None,
	strict_group: bool = False,
) -> dict[str, object]:
	"""Resolve `(source_group, source_detail, lead_source_link, catalog_matched)` consistently across all write flows.

	Precedence rules (preserving Plan §4.4 default groups + detailed manual source mapping):
	1. Normalize `raw_source_detail` (if provided). If `raw_source_group` is a non-code label/source
	   name and `strict_group=False`, treat it as a candidate detail as well.
	2. Look up the candidate detail in `CRM Lead Source` (exact or normalized key):
	   - When matched, canonical `source_detail = catalog.source_name` and `lead_source_link = catalog.name`.
	   - Its mapped `cskh_source_group` supplies the reporting group when `raw_source_group` is omitted or `'other'`.
	3. When `raw_source_group` is an explicit canonical code (`!= 'other'`), respect it directly.
	4. When no explicit group and no catalog mapping apply, infer via Vietnamese/canonical keywords
	   and finally fall back to `default_group`.
	"""
	if default_group not in VALID_SOURCE_GROUPS:
		default_group = "other"

	raw_grp_str = str(raw_source_group or "").strip()
	explicit_code: str | None = None
	extra_detail_candidate = ""
	if raw_grp_str:
		low_grp = raw_grp_str.lower()
		if low_grp in VALID_SOURCE_GROUPS:
			explicit_code = low_grp
		elif strict_group:
			validate_source_group(raw_grp_str, allow_empty=False)
		else:
			extra_detail_candidate = raw_grp_str

	raw_det_str = str(raw_source_detail or "").strip()
	clean_detail = normalize_lead_source_name(raw_det_str, required=False) if raw_det_str else ""
	if not clean_detail and extra_detail_candidate:
		clean_detail = normalize_lead_source_name(extra_detail_candidate, required=False)

	catalog_rec = lookup_lead_source(clean_detail) if clean_detail else None
	canonical_detail = str(catalog_rec["source_name"]) if catalog_rec else clean_detail
	lead_source_link = str(catalog_rec["name"]) if catalog_rec else None
	catalog_explicit_grp = (
		str(catalog_rec["explicit_source_group"])
		if catalog_rec and catalog_rec.get("explicit_source_group")
		else None
	)

	if explicit_code and explicit_code != "other":
		eff_group = explicit_code
	elif catalog_explicit_grp and catalog_explicit_grp != "other":
		eff_group = catalog_explicit_grp
	elif catalog_explicit_grp == "other" and not explicit_code:
		eff_group = "other"
	else:
		inferred = infer_default_source_group(canonical_detail or extra_detail_candidate)
		if inferred != "other":
			eff_group = inferred
		elif explicit_code == "other":
			eff_group = "other"
		else:
			eff_group = default_group

	final_detail = canonical_detail or (
		fallback_detail_if_empty if fallback_detail_if_empty is not None else eff_group
	)
	if not lead_source_link and final_detail:
		lead_source_link = resolve_existing_lead_source_link(final_detail)

	return {
		"source_group": eff_group,
		"source_group_label_vi": SOURCE_GROUP_SHORT_LABELS_VI.get(eff_group, eff_group),
		"source_detail": final_detail,
		"lead_source_link": lead_source_link,
		"catalog_matched": bool(catalog_rec),
	}


def classify_source_filter_value(raw_value: str | None) -> tuple[str | None, str | None]:
	"""Classify a unified `source` filter token into `('group', group_code)` or `('detail', canonical_name)`.

	- Canonical group codes (`facebook_ads`, ..., `other`) and canonical default-group UI labels
	  (`"Facebook Ads"`, `"NLĐ cũ chăm lại"`, `"Quảng cáo Facebook"`, ...) filter by **reporting group**
	  so all detailed manual sources mapped into that group roll up together.
	- Any specific manual/detailed source name (e.g. `"Hội chợ việc làm VSIP"`, `"Fanpage Bắc Ninh"`)
	  filters by **detailed source** (matching canonical `CRM Lead Source.source_name` when registered).
	"""
	raw = str(raw_value or "").strip()
	if not raw:
		return None, None
	low = raw.lower()
	if low in VALID_SOURCE_GROUPS:
		return "group", low
	folded = _fold_vn_tokens(raw)
	if folded in DEFAULT_LEAD_SOURCE_GROUP_MAP:
		return "group", DEFAULT_LEAD_SOURCE_GROUP_MAP[folded]
	catalog_rec = lookup_lead_source(raw)
	if catalog_rec:
		return "detail", str(catalog_rec["source_name"])
	try:
		clean = normalize_lead_source_name(raw, required=False)
	except InvalidRequest:
		clean = raw
	return "detail", clean or raw


def resolve_canonical_detail_for_filter(raw_detail: str | None) -> str | None:
	raw = str(raw_detail or "").strip()
	if not raw:
		return None
	catalog_rec = lookup_lead_source(raw)
	if catalog_rec:
		return str(catalog_rec["source_name"])
	try:
		return normalize_lead_source_name(raw, required=False) or raw
	except InvalidRequest:
		return raw


def parse_unified_source_filter(
	*,
	source: str | None = None,
	source_group: str | None = None,
	source_detail: str | None = None,
	strict_group: bool = True,
) -> tuple[str | None, str | None]:
	"""Resolve `(source_group, source_detail)` uniformly across listing, assignment, queue, and reporting.

	Guarantees the shared T1A/T1B group-vs-detail contract (`M3-01`):
	- Canonical group codes (`facebook_ads`, ..., `other`) and default group labels
	  (`"Facebook Ads"`, `"Quảng cáo Facebook"`, `"Nguồn khác"`, ...) ALWAYS resolve to
	  `(group_code, None)` even if passed in `source_detail` alongside the matching `source_group`,
	  so detailed manual sources mapped under that reporting group are never excluded.
	- Detailed manual sources (e.g. `"Fanpage Bắc Ninh"`, `"Hội chợ việc làm VSIP"`) resolve to
	  `source_detail = canonical_name`, optionally narrowed by an explicit `source_group`.
	- When `strict_group=False` (reporting backward compatibility), a detailed source name
	  passed inside `source_group` is promoted cleanly to `source_detail` instead of being
	  collapsed to `'other'`.
	"""
	eff_grp: str | None = None
	eff_det: str | None = None

	raw_grp = str(source_group or "").strip()
	raw_det = str(source_detail or "").strip()
	raw_src = str(source or "").strip()

	if raw_grp:
		g_kind, g_val = classify_source_filter_value(raw_grp)
		if g_kind == "group" and g_val:
			eff_grp = g_val
		elif strict_group:
			eff_grp = validate_source_group(raw_grp, allow_empty=True)
		elif g_kind == "detail" and g_val and not raw_det:
			eff_det = g_val

	if raw_det:
		d_kind, d_val = classify_source_filter_value(raw_det)
		if d_kind == "group" and d_val:
			if eff_grp is None:
				eff_grp = d_val
			elif eff_grp != d_val:
				# Explicit contradictory group + default-group detail -> keep exact detail so query returns 0 rows
				eff_det = resolve_canonical_detail_for_filter(raw_det)
		elif d_val:
			eff_det = d_val
		else:
			eff_det = resolve_canonical_detail_for_filter(raw_det)

	if raw_src:
		s_kind, s_val = classify_source_filter_value(raw_src)
		if s_kind == "group" and s_val and not eff_grp:
			eff_grp = s_val
		elif s_kind == "detail" and s_val and not eff_det:
			eff_det = s_val

	return eff_grp, eff_det


def catalog_source_names_for_group(source_group: str | None) -> list[str]:
	"""Return lowercased `CRM Lead Source` names mapped to `source_group` (for un-backfilled fallback matching)."""
	grp = str(source_group or "").strip().lower()
	if grp not in VALID_SOURCE_GROUPS:
		return []
	names: set[str] = set()
	for row in _load_all_lead_source_rows():
		if str(row.get("source_group") or "").strip().lower() == grp:
			sn = str(row.get("source_name") or "").strip().lower()
			if sn:
				names.add(sn)
	return sorted(names)


def _is_duplicate_db_error(exc: BaseException) -> bool:
	if isinstance(exc, frappe.DuplicateEntryError):
		return True
	msg = str(exc).lower()
	if (
		"duplicate entry" in msg
		or "unique constraint failed" in msg
		or "already exists" in msg
		or "1062" in msg
	):
		return True
	args = getattr(exc, "args", ())
	if args and isinstance(args[0], int) and args[0] == 1062:
		return True
	return False


def _load_all_lead_source_rows() -> list[dict[str, object]]:
	if not hasattr(frappe, "db") or not frappe.db.table_exists("CRM Lead Source"):
		return []
	has_grp = frappe.db.has_column("CRM Lead Source", "cskh_source_group")
	sel = "`name`, `source_name`" + (", `cskh_source_group`" if has_grp else "")
	rows = (
		frappe.db.sql(
			f"select {sel} from `tabCRM Lead Source` order by `source_name` asc, `name` asc",
			as_dict=True,
		)
		or []
	)
	serialized = [_serialize_lead_source_row(r) for r in rows if (r.get("source_name") or r.get("name"))]
	# Stable Vietnamese-friendly ordering: default group sources first (in canonical order), then manual A-Z
	group_order = {code: idx for idx, code in enumerate(VALID_SOURCE_GROUPS)}
	serialized.sort(
		key=lambda item: (
			0 if item["is_default_group_source"] else 1,
			group_order.get(str(item["source_group"]), 99),
			str(item["source_name"]).casefold(),
		)
	)
	return serialized


def list_lead_sources_summary(*, actor: str | None = None) -> list[dict[str, object]]:
	"""Return safe, 0-PII catalog summary list of `CRM Lead Source` entries for dropdown hydration."""
	_resolve_lead_source_actor(actor)
	return _load_all_lead_source_rows()


def list_lead_sources(
	*,
	source_group: str | None = None,
	search: str | None = None,
	page: int = 1,
	page_size: int = 100,
	actor: str | None = None,
) -> dict[str, object]:
	"""List `CRM Lead Source` catalog entries with RBAC, 0-PII safety for BOD, and server pagination."""
	_user, role_profile, can_manage_catalog, allow_pii = _resolve_lead_source_actor(actor)
	grp_filter = validate_source_group(source_group, allow_empty=True)
	page_num, limit, offset = parse_pagination(page, page_size, max_page_size=200)
	search_raw = str(search or "").strip()
	search_cf = search_raw.casefold()
	search_folded = _fold_vn_tokens(search_raw)

	all_items = _load_all_lead_source_rows()
	filtered: list[dict[str, object]] = []
	for item in all_items:
		if grp_filter and item["source_group"] != grp_filter:
			continue
		if search_cf:
			name_str = str(item["source_name"])
			if search_cf not in name_str.casefold() and (
				not search_folded or search_folded not in _fold_vn_tokens(name_str)
			):
				continue
		filtered.append(item)

	total = len(filtered)
	paged = filtered[offset : offset + limit]
	return {
		"role_profile": role_profile,
		"can_manage_catalog": bool(can_manage_catalog),
		"allow_pii": bool(allow_pii),
		"pii_redacted": not bool(allow_pii),
		"source_groups": [dict(g) for g in SOURCE_GROUP_CATALOG],
		"items": paged,
		"total": total,
		"page": page_num,
		"page_size": limit,
		"has_more": (offset + len(paged)) < total,
	}


def create_lead_source(
	*,
	source_name: str | None = None,
	source_group: str | None = None,
	actor: str | None = None,
) -> dict[str, object]:
	"""Create a manual `CRM Lead Source` entry gated strictly by `can_manage_catalog` with concurrent duplicate protection."""
	user, _role_profile, can_manage_catalog, _allow_pii = _resolve_lead_source_actor(actor)
	if not can_manage_catalog:
		raise Forbidden(
			"Chỉ Quản trị viên hệ thống hoặc CSKH CRM Admin (can_manage_catalog) mới được thêm Nguồn khai thác mới."
		)

	if not frappe.db.table_exists("CRM Lead Source"):
		raise InvalidRequest("Bảng danh mục CRM Lead Source chưa được khởi tạo trong hệ thống.")

	clean_name = normalize_lead_source_name(source_name, required=True)
	dedup_key = lead_source_dedup_key(clean_name)
	explicit_grp = validate_source_group(source_group, allow_empty=True)
	eff_group = explicit_grp or infer_default_source_group(clean_name)

	existing = lookup_lead_source(clean_name)
	if existing is not None:
		raise Conflict(
			f"Nguồn khai thác '{clean_name}' đã tồn tại (trùng với '{existing['source_name']}').",
			code=DUPLICATE,
			details={
				"source_name": clean_name,
				"existing_source_name": existing["source_name"],
				"existing_source_group": existing["source_group"],
			},
		)

	savepoint = f"sp_lead_src_{frappe.generate_hash(length=8)}"
	frappe.db.savepoint(savepoint)
	try:
		payload: dict[str, object] = {
			"doctype": "CRM Lead Source",
			"source_name": clean_name,
		}
		if frappe.db.has_column("CRM Lead Source", "cskh_source_group"):
			payload["cskh_source_group"] = eff_group
		if frappe.db.has_column("CRM Lead Source", "cskh_normalized_name_key"):
			payload["cskh_normalized_name_key"] = dedup_key

		with authorized_v6_write():
			doc = frappe.get_doc(payload).insert(ignore_permissions=True)

		if frappe.db.table_exists("CSKH Audit Event"):
			with authorized_v6_write():
				frappe.get_doc(
					{
						"doctype": "CSKH Audit Event",
						"entity_type": "CRM Lead Source",
						"entity_name": str(doc.name),
						"event_type": "lead_source_created",
						"actor": user,
						"occurred_at": now_datetime(),
						"reason": f"Thêm nguồn khai thác thủ công ({eff_group})",
						"before_json": "{}",
						"after_json": json.dumps(
							{
								"name": str(doc.name),
								"source_name": clean_name,
								"source_group": eff_group,
							},
							ensure_ascii=False,
						),
					}
				).insert(ignore_permissions=True)
	except Exception as exc:
		rollback_savepoint_safely(savepoint)
		if _is_duplicate_db_error(exc):
			winner = lookup_lead_source(clean_name)
			existing_name = str((winner or {}).get("source_name") or clean_name)
			raise Conflict(
				f"Nguồn khai thác '{clean_name}' đã tồn tại (trùng với '{existing_name}').",
				code=DUPLICATE,
				details={
					"source_name": clean_name,
					"existing_source_name": existing_name,
					"existing_source_group": (winner or {}).get("source_group") or eff_group,
				},
			) from exc
		raise

	item = _serialize_lead_source_row(
		{
			"name": str(doc.name),
			"source_name": clean_name,
			"cskh_source_group": eff_group,
		}
	)
	return {
		"created": True,
		"item": item,
		"name": item["name"],
		"source_name": item["source_name"],
		"label": item["label"],
		"source_group": item["source_group"],
		"source_group_label_vi": item["source_group_label_vi"],
		"is_default_group_source": item["is_default_group_source"],
	}

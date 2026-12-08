"""CRM Marketing multi-format import (.xlsx / .xls / .csv), row-by-row reconciliation & conflict queue.

Implements Plan §4.1, §4.2, §4.4, §5.1, §6.1-§6.5 and Acceptance Criteria NT01-NT07:
- Supports `.xlsx` (`openpyxl` `read_only=True, data_only=True`), `.xls` (`xlrd` BIFF8), and `.csv`
  (charset detection + configurable delimiter/encoding), never executing formulas or macros.
- Supports multi-sheet selection, custom `header_row` (`1..50`), column auto-suggestion (`Họ` + `Tên`
  merge, multi-phone cells, ID-column confusion warning), and mandatory user confirmation when uncertain.
- Preserves raw + normalized phone (`CSKH Worker Phone`), fixed permanent `cskh_worker_code`, immutable
  `cskh_initial_source_group` / `cskh_initial_source_detail`, and per-cycle `cycle_source_group` + `referrer`.
- Routes duplicate phones with different worker identities (`name` / `birth_year` mismatch) into
  `CSKH Phone Conflict` instead of silently merging or overwriting (`NT04`, `NT05`).
- Does NOT auto-open a new CareCycle for resigned/closed workers unless `open_recare_for_resigned=True`
  is explicitly chosen (`NT05`, `NT07`).
- Enforces strict 1-to-1 row accounting:
  `new_created + matched_existing + pending_conflict + error == total_data_rows` (`NT04`),
  with request idempotency, DB row-locking for concurrent imports (`NT06`), resume, controlled rollback,
  and formula-safe `.xlsx` / UTF-8-BOM `.csv` error-row downloads (`NT04`, `NT19`).
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import secrets
import unicodedata
from datetime import datetime

import frappe
from frappe.utils import cint, now_datetime

from crm_cskh.p1_models import ACTIVE_WORK_ITEM_STATES
from crm_cskh.p1_permissions import ROLE_ADMIN, _is_leader, _is_staff, _is_system, _roles, _team_bounds
from crm_cskh.services import identity, lead_sources, ownership
from crm_cskh.services.errors import (
	Conflict,
	DataReconciliationFailed,
	Forbidden,
	InvalidRequest,
	NotFound,
	P1Error,
)
from crm_cskh.services.import_service import sanitize_cell
from crm_cskh.services.phone_identity import parse_marketing_phone_cell, to_national_vn_phone
from crm_cskh.v6_models import authorized_v6_write

MARKETING_MAX_FILE_BYTES = 10 * 1024 * 1024
MARKETING_DEFAULT_MAX_ROWS = 10_000
MARKETING_SUPPORTED_EXTENSIONS = ("xlsx", "xls", "csv")

VALID_SOURCE_GROUPS = (
	"facebook_ads",
	"tiktok_ads",
	"ctv_referral",
	"resigned_recare",
	"self_sourced",
	"other",
)
VALID_ASSIGNMENT_MODES = (
	"unassigned_pool",
	"self_sourced",
	"explicit_user",
	"round_robin",
)

_PHONE_HDR_KEYWORDS = (
	"sdt",
	"sđt",
	"so dien thoai",
	"số điện thoại",
	"dien thoai",
	"điện thoại",
	"mobile",
	"phone",
	"di dong",
	"di động",
)
_SEC_PHONE_KEYWORDS = ("sdt phu", "sđt phụ", "so phu", "số phụ", "zalo", "phone 2", "sdt 2")
_FULLNAME_KEYWORDS = (
	"ho va ten",
	"họ và tên",
	"ho ten",
	"họ tên",
	"full name",
	"fullname",
	"ten nld",
	"tên nlđ",
	"ten ung vien",
	"tên ứng viên",
	"ten khach hang",
)
_LASTNAME_KEYWORDS = ("ho", "họ", "ho dem", "họ đệm", "last name", "lastname")
_FIRSTNAME_KEYWORDS = ("ten", "tên", "first name", "firstname")
_ID_CONFUSION_PHRASES = (
	"can cuoc",
	"căn cước",
	"chung minh",
	"chứng minh",
	"so dinh danh",
	"số định danh",
	"ma dinh danh",
	"mã định danh",
	"ma nv",
	"mã nv",
	"ma nhan vien",
	"mã nhân viên",
	"ma ho so",
	"mã hồ sơ",
	"ma so",
	"mã số",
	"citizen id",
	"national id",
	"identity",
)
_ID_CONFUSION_EXACT_TOKENS = frozenset(("cccd", "cmnd", "id", "mst", "bhxh", "cic"))
_ID_CONFUSION_KEYWORDS = _ID_CONFUSION_PHRASES + tuple(_ID_CONFUSION_EXACT_TOKENS)
_SOURCE_KEYWORDS = ("nguon", "nguồn", "kenh", "kênh", "source", "channel")
_REFERRER_KEYWORDS = (
	"ctv",
	"cong tac vien",
	"cộng tác viên",
	"nguoi gioi thieu",
	"người giới thiệu",
	"referrer",
)
_BIRTH_YEAR_KEYWORDS = ("nam sinh", "năm sinh", "birth year", "namsinh")
_GENDER_KEYWORDS = ("gioi tinh", "giới tính", "gender")
_AREA_KEYWORDS = ("khu vuc", "khu vực", "dia chi", "địa chỉ", "que quan", "quê quán", "noi o", "nơi ở")
_FACTORY_KEYWORDS = ("nha may", "nhà máy", "cong ty", "công ty", "don vi", "đơn vị", "factory")
_IZ_KEYWORDS = ("kcn", "khu cong nghiep", "khu công nghiệp", "industrial")
_NOTE_KEYWORDS = ("ghi chu", "ghi chú", "note", "nhan xet", "nhận xét")

_FORMULA_DANGER_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")


def neutralize_spreadsheet_text(value: object) -> str:
	"""Escape text cells so Excel/LibreOffice never evaluates `=`, `+`, `-`, `@` formulas (NT19)."""
	if value is None:
		return ""
	text = str(value)
	if not text:
		return ""
	stripped_lead = text.lstrip(" ")
	if text[0] in _FORMULA_DANGER_PREFIXES or (stripped_lead and stripped_lead[0] in ("=", "+", "-", "@")):
		return "'" + text
	return text


def _norm_header(val: object) -> str:
	s = unicodedata.normalize("NFKC", str(val or "")).strip().lower()
	s = re.sub(r"[_.\-/]+", " ", s)
	return re.sub(r"\s+", " ", s)


def _norm_person_name_for_match(name: str | None) -> str:
	if not name:
		return ""
	nfkd = unicodedata.normalize("NFKD", str(name).replace("đ", "d").replace("Đ", "D"))
	ascii_only = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
	cleaned = re.sub(r"[^a-zA-Z0-9\s]", " ", ascii_only).lower()
	return re.sub(r"\s+", " ", cleaned).strip()


def _clean_display_name(raw_name: str | None) -> str:
	"""Preserve original spelling while collapsing extra internal whitespace (Plan §6.2)."""
	if not raw_name:
		return ""
	s = sanitize_cell(unicodedata.normalize("NFC", str(raw_name)), allow_leading_sign=False)
	return re.sub(r"\s+", " ", s).strip()


def _fold_vn_for_match(val: object) -> str:
	"""Fold Vietnamese text to lowercase ASCII tokens strictly for matching (never alters display/stored labels)."""
	raw = str(val or "").strip()
	if not raw:
		return ""
	nfkd = unicodedata.normalize("NFKD", raw.replace("đ", "d").replace("Đ", "D"))
	ascii_only = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
	cleaned = re.sub(r"[^a-zA-Z0-9\s]", " ", ascii_only).lower()
	return re.sub(r"\s+", " ", cleaned).strip()


def _match_folded_source_group(probe: str) -> str | None:
	if not probe:
		return None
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
	return None


def normalize_source_group(raw_group: str | None, raw_source_text: str | None = None) -> str:
	"""Map canonical code, registered manual `CRM Lead Source`, or Vietnamese label to `VALID_SOURCE_GROUPS` (`F-MKT-09`)."""
	grp = str(raw_group or "").strip()
	if grp in VALID_SOURCE_GROUPS and grp != "other":
		return grp
	txt = str(raw_source_text or "").strip()
	if txt in VALID_SOURCE_GROUPS and txt != "other":
		return txt
	for candidate in (txt, "" if grp == "other" else grp):
		if not candidate:
			continue
		cat_rec = lead_sources.lookup_lead_source(candidate)
		if cat_rec and cat_rec.get("explicit_source_group"):
			return str(cat_rec["explicit_source_group"])
		matched = _match_folded_source_group(_fold_vn_for_match(candidate))
		if matched:
			return matched
	return "other"


def require_marketing_import_actor(actor: str | None = None) -> tuple[str, str]:
	"""Return `(actor, role_profile)` for Marketing import (`system | team | self`), blocking `BOD`."""
	user = actor or frappe.session.user
	if not user or user == "Guest":
		raise Forbidden("Yêu cầu đăng nhập để thực hiện nhập dữ liệu.")
	roles = _roles(user)
	if _is_system(user) or ROLE_ADMIN in roles:
		return user, "system"
	if "CSKH BOD Viewer" in roles and not (_is_leader(user) or _is_staff(user)):
		raise Forbidden("Tài khoản Ban Giám đốc chỉ có quyền xem báo cáo tổng hợp, không nhập dữ liệu.")
	if _is_leader(user):
		if _team_bounds(user) is not None:
			return user, "team"
		return user, "self"
	if _is_staff(user):
		return user, "self"
	raise Forbidden("Tài khoản không có quyền nhập dữ liệu CRM Marketing.")


def _get_authorized_team_users(actor: str, role_profile: str) -> set[str]:
	if role_profile == "system":
		if frappe.db.table_exists("Has Role"):
			rows = frappe.db.sql(
				"""
				select distinct u.name
				from `tabUser` u
				inner join `tabHas Role` hr on hr.parent = u.name and hr.parenttype = 'User'
				where u.enabled = 1 and hr.role = 'Sales User'
				""",
				as_dict=True,
			)
			return {str(r["name"]) for r in (rows or [])}
		u_rows = frappe.db.get_all("User", filters={"enabled": 1}, fields=["name"])
		return {str(r["name"]) for r in (u_rows or []) if _is_staff(str(r["name"]))}
	if role_profile == "team":
		bounds = _team_bounds(actor)
		if not bounds:
			return {actor} if _is_staff(actor) else set()
		rows = frappe.db.sql(
			"""
			select distinct h.user
			from `tabCRM Sales Hierarchy` h
			inner join `tabUser` u on u.name = h.user
			where h.lft >= %s and h.rgt <= %s and h.user is not null and u.enabled = 1
			""",
			(bounds[0], bounds[1]),
			as_dict=True,
		)
		return {str(r["user"]) for r in (rows or [])}
	return {actor}


def upload_marketing_file(
	file_name: str | None = None, content: str | bytes | None = None, actor: str | None = None
) -> dict[str, object]:
	user, _ = require_marketing_import_actor(actor)
	raw: bytes | None = None
	uploads = getattr(getattr(frappe.local, "request", None), "files", None) or {}
	upload = uploads.get("file") if hasattr(uploads, "get") else None
	if upload is not None:
		raw = upload.stream.read()
		file_name = file_name or getattr(upload, "filename", None)
	elif isinstance(content, bytes):
		raw = content
	elif isinstance(content, str) and content:
		import base64

		try:
			raw = base64.b64decode(content, validate=False)
		except Exception as exc:
			raise InvalidRequest("Không giải mã được nội dung tệp tải lên.") from exc

	if not raw:
		raise InvalidRequest("Vui lòng chọn tệp .xlsx, .xls hoặc .csv để tải lên.")
	if len(raw) > MARKETING_MAX_FILE_BYTES:
		raise P1Error(
			"Dung lượng tệp vượt giới hạn cho phép (10 MB).", code="FILE_TOO_LARGE", http_status=413
		)

	clean_name = str(file_name or "import.xlsx").strip()
	ext = clean_name.rsplit(".", 1)[-1].lower() if "." in clean_name else ""
	if ext not in MARKETING_SUPPORTED_EXTENSIONS:
		raise P1Error(
			"Chỉ hỗ trợ định dạng tệp .xlsx, .xls và .csv.",
			code="UNSUPPORTED_FORMAT",
			http_status=400,
		)

	file_doc = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": clean_name,
			"is_private": 1,
			"folder": "Home/Attachments",
			"content": raw,
		}
	)
	file_doc.insert(ignore_permissions=True)
	# Force owner to Administrator while recording uploader in memory/batch so direct /private/files URL stays guarded
	frappe.db.set_value("File", file_doc.name, "owner", user, update_modified=False)
	return {
		"file_id": file_doc.name,
		"file_name": file_doc.file_name,
		"extension": ext,
		"size": len(raw),
		"is_private": 1,
	}


def _load_private_file_bytes(file_ref: str, actor: str, role_profile: str) -> tuple[object, bytes, str]:
	row = frappe.db.get_value(
		"File",
		file_ref,
		["name", "file_name", "is_private", "owner", "file_url"],
		as_dict=True,
	)
	if not row and file_ref:
		row = frappe.db.get_value(
			"File",
			{"file_name": file_ref, "is_private": 1, "owner": actor},
			["name", "file_name", "is_private", "owner", "file_url"],
			order_by="creation desc",
			as_dict=True,
		)
	if not row:
		if role_profile == "system":
			raise NotFound("Không tìm thấy tệp nhập dữ liệu.")
		raise Forbidden("Bạn không có quyền truy cập tệp nhập này.")
	if not cint(row.get("is_private")):
		raise InvalidRequest("Tệp nhập dữ liệu bắt buộc phải ở chế độ riêng tư (is_private=1).")
	if role_profile == "self" and row.get("owner") not in (actor, "Administrator"):
		raise Forbidden("Bạn chỉ được sử dụng tệp do chính mình tải lên.")
	if role_profile == "team" and row.get("owner") not in (
		{actor, "Administrator"} | _get_authorized_team_users(actor, role_profile)
	):
		raise Forbidden("Tệp nhập không thuộc phạm vi nhóm quản lý.")

	fdoc = frappe.get_doc("File", row["name"])
	content = fdoc.get_content()
	if isinstance(content, str):
		raw = content.encode("utf-8")
	else:
		raw = bytes(content)
	if len(raw) > MARKETING_MAX_FILE_BYTES:
		raise P1Error(
			"Dung lượng tệp vượt giới hạn cho phép (10 MB).", code="FILE_TOO_LARGE", http_status=413
		)
	fname = str(row.get("file_name") or row.get("file_url") or "import.csv")
	ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
	if ext not in MARKETING_SUPPORTED_EXTENSIONS:
		raise P1Error("Định dạng tệp không được hỗ trợ.", code="UNSUPPORTED_FORMAT", http_status=400)
	return row, raw, ext


def _decode_csv_bytes(raw: bytes, explicit_encoding: str | None = None) -> tuple[str, str, bool]:
	if explicit_encoding:
		try:
			return unicodedata.normalize("NFC", raw.decode(explicit_encoding)), explicit_encoding, True
		except UnicodeDecodeError as exc:
			raise InvalidRequest(f"Không đọc được tệp CSV với bảng mã '{explicit_encoding}'.") from exc

	if raw.startswith(b"\xef\xbb\xbf"):
		return unicodedata.normalize("NFC", raw.decode("utf-8-sig")), "utf-8-sig", True
	if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
		return unicodedata.normalize("NFC", raw.decode("utf-16")), "utf-16", True
	try:
		return unicodedata.normalize("NFC", raw.decode("utf-8")), "utf-8", True
	except UnicodeDecodeError:
		pass

	try:
		from charset_normalizer import from_bytes

		best = from_bytes(raw).best()
		if best is not None and best.encoding:
			confident = bool(best.coherence >= 0.8)
			return unicodedata.normalize("NFC", str(best)), best.encoding, confident
	except Exception:
		pass

	return unicodedata.normalize("NFC", raw.decode("cp1258", errors="replace")), "cp1258", False


def _detect_csv_delimiter(sample_text: str, explicit_delimiter: str | None = None) -> tuple[str, bool]:
	if explicit_delimiter:
		delim = "\t" if explicit_delimiter == "\\t" else explicit_delimiter
		if delim not in (",", ";", "\t", "|"):
			raise InvalidRequest("Dấu phân cách CSV chỉ hỗ trợ ',', ';', '\\t' hoặc '|'.")
		return delim, True

	lines = [ln for ln in sample_text.splitlines()[:20] if ln.strip()]
	if not lines:
		return ",", True
	candidates = (",", ";", "\t", "|")
	scores: dict[str, tuple[int, int]] = {}
	for cand in candidates:
		counts = [ln.count(cand) for ln in lines]
		non_zero = sum(1 for c in counts if c > 0)
		consistent = 1 if len(set(counts)) == 1 and counts[0] > 0 else 0
		scores[cand] = (consistent, sum(counts) if non_zero >= max(1, len(lines) // 2) else 0)
	best_delim = max(candidates, key=lambda c: scores[c])
	if scores[best_delim][1] == 0:
		return ",", True
	runner_up = sorted((scores[c][1] for c in candidates if c != best_delim), reverse=True)
	confident = bool(scores[best_delim][0] == 1 or (runner_up and scores[best_delim][1] > runner_up[0] * 2))
	return best_delim, confident


def _extract_tabular_matrix(
	raw: bytes,
	ext: str,
	*,
	sheet_name: str | None = None,
	csv_delimiter: str | None = None,
	csv_encoding: str | None = None,
) -> dict[str, object]:
	"""Read `.xlsx`, `.xls`, or `.csv` into raw cell rows without evaluating formulas or macros."""
	if ext == "xlsx":
		import openpyxl

		wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
		try:
			sheet_names = list(wb.sheetnames)
			if not sheet_names:
				raise InvalidRequest("Tệp Excel (.xlsx) không có sheet nào.")
			chosen = sheet_name or sheet_names[0]
			if chosen not in sheet_names:
				raise InvalidRequest(f"Không tìm thấy sheet '{chosen}' trong tệp Excel.")
			sheets_meta = []
			for sname in sheet_names:
				ws_i = wb[sname]
				sheets_meta.append({"name": sname, "row_count_estimate": int(ws_i.max_row or 0)})
			ws = wb[chosen]
			rows: list[list[object]] = []
			for row_vals in ws.iter_rows(values_only=True):
				rows.append(list(row_vals or ()))
			return {
				"sheets": sheets_meta,
				"selected_sheet": chosen,
				"rows": rows,
				"detected_encoding": "xlsx-xml",
				"detected_delimiter": None,
				"encoding_confident": True,
				"delimiter_confident": True,
			}
		finally:
			wb.close()

	if ext == "xls":
		import xlrd

		book = xlrd.open_workbook(file_contents=raw, on_demand=True)
		try:
			sheet_names = list(book.sheet_names())
			if not sheet_names:
				raise InvalidRequest("Tệp Excel (.xls) không có sheet nào.")
			chosen = sheet_name or sheet_names[0]
			if chosen not in sheet_names:
				raise InvalidRequest(f"Không tìm thấy sheet '{chosen}' trong tệp Excel (.xls).")
			sheets_meta = []
			for sname in sheet_names:
				sh_i = book.sheet_by_name(sname)
				sheets_meta.append({"name": sname, "row_count_estimate": int(sh_i.nrows)})
			sh = book.sheet_by_name(chosen)
			rows = []
			for r_idx in range(sh.nrows):
				row_cells: list[object] = []
				for c_idx in range(sh.ncols):
					cell = sh.cell(r_idx, c_idx)
					if cell.ctype == xlrd.XL_CELL_EMPTY:
						row_cells.append(None)
					elif cell.ctype == xlrd.XL_CELL_NUMBER:
						val = cell.value
						row_cells.append(int(val) if float(val).is_integer() else val)
					elif cell.ctype == xlrd.XL_CELL_DATE:
						dt_tuple = xlrd.xldate_as_tuple(cell.value, book.datemode)
						row_cells.append(f"{dt_tuple[0]:04d}-{dt_tuple[1]:02d}-{dt_tuple[2]:02d}")
					else:
						row_cells.append(str(cell.value))
				rows.append(row_cells)
			return {
				"sheets": sheets_meta,
				"selected_sheet": chosen,
				"rows": rows,
				"detected_encoding": "xls-biff8",
				"detected_delimiter": None,
				"encoding_confident": True,
				"delimiter_confident": True,
			}
		finally:
			book.release_resources()

	# CSV
	text, enc, enc_conf = _decode_csv_bytes(raw, explicit_encoding=csv_encoding)
	delim, delim_conf = _detect_csv_delimiter(text, explicit_delimiter=csv_delimiter)
	reader = csv.reader(io.StringIO(text), delimiter=delim)
	rows = [list(r) for r in reader]
	return {
		"sheets": [{"name": "CSV", "row_count_estimate": len(rows)}],
		"selected_sheet": "CSV",
		"rows": rows,
		"detected_encoding": enc,
		"detected_delimiter": delim,
		"encoding_confident": enc_conf,
		"delimiter_confident": delim_conf,
	}


def _col_idx_to_excel_letter(col_idx: int) -> str:
	"""Convert 0-based column index (`0 -> A`, `25 -> Z`, `26 -> AA`) for positional column mapping."""
	n = int(col_idx) + 1
	chars: list[str] = []
	while n > 0:
		n, rem = divmod(n - 1, 26)
		chars.append(chr(ord("A") + rem))
	return "".join(reversed(chars)) or "A"


def _excel_letter_to_col_idx(token: str) -> int | None:
	s = str(token or "").strip().upper()
	if not (1 <= len(s) <= 3 and s.isascii() and s.isalpha()):
		return None
	val = 0
	for ch in s:
		val = val * 26 + (ord(ch) - ord("A") + 1)
	return val - 1


def _is_id_header_label(norm_hdr: str) -> bool:
	if not norm_hdr:
		return False
	tokens = set(norm_hdr.split())
	if tokens & _ID_CONFUSION_EXACT_TOKENS:
		return True
	return any(phrase in norm_hdr for phrase in _ID_CONFUSION_PHRASES)


def _cell_looks_like_id_value(raw_val: object) -> bool:
	if raw_val is None or isinstance(raw_val, bool):
		return False
	s = unicodedata.normalize("NFKC", str(raw_val)).strip()
	if not s:
		return False
	if re.fullmatch(r"[0-9]{9,12}\.0+", s):
		s = s.split(".", 1)[0]
	stripped = re.sub(r"[\s()._-]", "", s)
	if not stripped.isdigit():
		return False
	# 12-digit Vietnamese CCCD (e.g. 001095012345, 079201009876)
	if len(stripped) == 12 and not stripped.startswith("84"):
		return True
	# 9-digit old CMND starting with 01/02/1/2 (cannot be a 3/5/7/8/9 mobile subscriber)
	if len(stripped) == 9 and stripped[0] in ("0", "1", "2"):
		return True
	return False


def _score_header_row_cells(row_vals: list[object]) -> int:
	norm_cells = [_norm_header(c) for c in row_vals]
	score = 0
	for cell_txt in norm_cells:
		if not cell_txt:
			continue
		if any(k in cell_txt for k in _PHONE_HDR_KEYWORDS):
			score += 5
		if (
			any(k in cell_txt for k in _FULLNAME_KEYWORDS)
			or cell_txt in _LASTNAME_KEYWORDS
			or cell_txt in _FIRSTNAME_KEYWORDS
		):
			score += 4
		if _is_id_header_label(cell_txt):
			score += 3
		if any(k in cell_txt for k in _SOURCE_KEYWORDS + _FACTORY_KEYWORDS + _BIRTH_YEAR_KEYWORDS):
			score += 2
	return score


def _row_has_data_signal(row_vals: list[object]) -> bool:
	for c in row_vals:
		if c is None or str(c).strip() == "":
			continue
		pr = parse_marketing_phone_cell(c, accept_missing_zero=True)
		if pr.get("ok") or pr.get("missing_leading_zero") or pr.get("error_code") == "LOOKS_LIKE_ID_NUMBER":
			return True
		if _cell_looks_like_id_value(c):
			return True
		s = str(c).strip()
		if re.fullmatch(r"19[5-9][0-9]|20[01][0-9]", s):
			return True
	return False


def _build_id_confusion_warnings(
	columns_meta: list[dict[str, object]],
	id_confusion_cols: list[int],
	*,
	mapped_phone_indices: tuple[int | None, ...] = (),
) -> tuple[list[dict[str, object]], str | None]:
	warnings: list[dict[str, object]] = []
	if not id_confusion_cols:
		return warnings, None

	col_by_idx = {int(c["col_index"]): c for c in columns_meta}
	id_col_descriptors = []
	labels_human: list[str] = []
	for idx in id_confusion_cols:
		cmeta = col_by_idx.get(idx) or {
			"col_index": idx,
			"position": idx + 1,
			"column_letter": _col_idx_to_excel_letter(idx),
			"header_label": f"Cột {idx + 1}",
		}
		id_col_descriptors.append(
			{
				"col_index": idx,
				"position": int(cmeta.get("position") or (idx + 1)),
				"column_letter": str(cmeta.get("column_letter") or _col_idx_to_excel_letter(idx)),
				"header_label": str(cmeta.get("header_label") or f"Cột {idx + 1}"),
			}
		)
		labels_human.append(
			f"{cmeta.get('column_letter', _col_idx_to_excel_letter(idx))} ({cmeta.get('header_label', f'Cột {idx + 1}')})"
		)

	risk_msg = (
		f"Cảnh báo: Phát hiện cột {', '.join(labels_human)} có tiêu đề hoặc định dạng giống CCCD/CMND/Mã định danh, "
		"dễ bị chọn nhầm làm Số điện thoại. Vui lòng kiểm tra kỹ cột SĐT trước khi nhập."
	)
	warnings.append(
		{
			"code": "ID_COLUMN_CONFUSION_RISK",
			"severity": "warning",
			"columns": id_col_descriptors,
			"message": risk_msg,
		}
	)

	selected_bad = [idx for idx in mapped_phone_indices if idx is not None and idx in id_confusion_cols]
	if selected_bad:
		bad_labels = [
			f"{_col_idx_to_excel_letter(idx)} ({(col_by_idx.get(idx) or {}).get('header_label', f'Cột {idx + 1}')})"
			for idx in selected_bad
		]
		sel_msg = (
			f"Cảnh báo nghiêm trọng: Cột đang ánh xạ làm Số điện thoại ({', '.join(bad_labels)}) "
			"có dấu hiệu là cột CCCD/CMND/ID chứ không phải SĐT di động!"
		)
		warnings.append(
			{
				"code": "SELECTED_PHONE_COLUMN_IS_ID_SUSPECT",
				"severity": "high",
				"columns": [d for d in id_col_descriptors if d["col_index"] in selected_bad],
				"message": sel_msg,
			}
		)
		return warnings, sel_msg

	return warnings, risk_msg


def _suggest_header_row_and_mapping(
	rows: list[list[object]],
	explicit_header_row: int | None = None,
	*,
	has_header: bool | None = None,
) -> dict[str, object]:
	if not rows:
		return {
			"has_header": False,
			"suggested_header_row": 0,
			"columns": [],
			"suggested_mapping": {},
			"phone_candidate_columns": [],
			"id_confusion_columns": [],
			"warnings": [],
			"id_confusion_warning": None,
			"headerless_suspect": True,
			"requires_user_mapping_confirmation": True,
		}

	if has_header is False or explicit_header_row == 0:
		hdr_idx = -1
	elif explicit_header_row is not None:
		if explicit_header_row < 0 or explicit_header_row > max(1, min(50, len(rows))):
			raise InvalidRequest("Dòng tiêu đề (header_row) nằm ngoài phạm vi hợp lệ (0..50).")
		hdr_idx = explicit_header_row - 1
	else:
		best_idx = 0
		best_score = -1
		for idx in range(min(15, len(rows))):
			score = _score_header_row_cells(rows[idx])
			if score > best_score:
				best_score = score
				best_idx = idx
		# Auto-detect headerless CSV/sheet (`F-MKT-04`): if no row matched any header keyword AND row 0
		# already holds real worker data (phone/ID/birth-year), do NOT consume row 0 as header!
		if has_header is not True and best_score <= 0 and _row_has_data_signal(rows[0]):
			hdr_idx = -1
		elif (
			has_header is not True
			and best_idx < len(rows)
			and any(
				parse_marketing_phone_cell(c, accept_missing_zero=False).get("ok") for c in rows[best_idx]
			)
		):
			hdr_idx = -1
		else:
			hdr_idx = best_idx

	is_headerless_mode = hdr_idx < 0
	if is_headerless_mode:
		sample_data_rows = [r for r in rows[:12] if any(str(c or "").strip() for c in r)]
		max_cols = max([len(r) for r in sample_data_rows] + [0])
		header_cells: list[object] = [f"Cột {i + 1}" for i in range(max_cols)]
	else:
		header_cells = rows[hdr_idx] if hdr_idx < len(rows) else []
		sample_data_rows = [
			r for r in rows[hdr_idx + 1 : hdr_idx + 12] if any(str(c or "").strip() for c in r)
		]
		max_cols = max([len(header_cells)] + [len(r) for r in sample_data_rows] + [0])

	columns_meta: list[dict[str, object]] = []
	suggested: dict[str, int] = {}
	phone_candidates: list[int] = []
	strict_phone_candidates: list[int] = []
	nine_digit_only_cols: list[int] = []
	id_confusion_cols: list[int] = []
	headerless_suspect = is_headerless_mode

	for c_idx in range(max_cols):
		raw_hdr = "" if is_headerless_mode else (header_cells[c_idx] if c_idx < len(header_cells) else "")
		col_letter = _col_idx_to_excel_letter(c_idx)
		hdr_label = str(raw_hdr or "").strip() or f"Cột {c_idx + 1}"
		nh = "" if is_headerless_mode else _norm_header(raw_hdr)
		samples = [
			str(r[c_idx]).strip()
			for r in sample_data_rows
			if c_idx < len(r) and r[c_idx] is not None and str(r[c_idx]).strip()
		][:5]

		if not is_headerless_mode and parse_marketing_phone_cell(raw_hdr, accept_missing_zero=True).get("ok"):
			headerless_suspect = True

		phone_hit_ratio = 0.0
		strict_phone_ratio = 0.0
		id_hit_ratio = 0.0
		name_like_hits = 0
		if samples:
			p_hits = 0
			strict_p_hits = 0
			id_hits = 0
			for sv in samples:
				pr_strict = parse_marketing_phone_cell(sv, accept_missing_zero=False)
				pr_loose = parse_marketing_phone_cell(sv, accept_missing_zero=True)
				if pr_strict.get("ok"):
					strict_p_hits += 1
					p_hits += 1
				elif pr_loose.get("ok"):
					p_hits += 1
				if pr_loose.get("error_code") == "LOOKS_LIKE_ID_NUMBER" or _cell_looks_like_id_value(sv):
					id_hits += 1
				if (
					not pr_loose.get("ok")
					and not _cell_looks_like_id_value(sv)
					and any(ch.isalpha() for ch in sv)
					and " " in sv.strip()
				):
					name_like_hits += 1
			phone_hit_ratio = p_hits / len(samples)
			strict_phone_ratio = strict_p_hits / len(samples)
			id_hit_ratio = id_hits / len(samples)

		is_id_hdr = _is_id_header_label(nh)
		if is_id_hdr or id_hit_ratio >= 0.3:
			id_confusion_cols.append(c_idx)
		elif strict_phone_ratio == 0.0 and phone_hit_ratio >= 0.6:
			nine_digit_only_cols.append(c_idx)

		if any(k in nh for k in _SEC_PHONE_KEYWORDS):
			suggested.setdefault("secondary_phone", c_idx)
		elif (any(k in nh for k in _PHONE_HDR_KEYWORDS) and not is_id_hdr) or (
			phone_hit_ratio >= 0.6 and c_idx not in id_confusion_cols
		):
			phone_candidates.append(c_idx)
			if strict_phone_ratio >= 0.6 or any(k in nh for k in _PHONE_HDR_KEYWORDS):
				strict_phone_candidates.append(c_idx)
			suggested.setdefault("phone", c_idx)
		elif any(k in nh for k in _FULLNAME_KEYWORDS):
			suggested.setdefault("full_name", c_idx)
		elif nh in _LASTNAME_KEYWORDS:
			suggested.setdefault("last_name", c_idx)
		elif nh in _FIRSTNAME_KEYWORDS:
			suggested.setdefault("first_name", c_idx)
		elif any(k in nh for k in _SOURCE_KEYWORDS):
			suggested.setdefault("source", c_idx)
		elif any(k in nh for k in _REFERRER_KEYWORDS):
			suggested.setdefault("referrer_code", c_idx)
		elif any(k in nh for k in _BIRTH_YEAR_KEYWORDS):
			suggested.setdefault("birth_year", c_idx)
		elif any(k in nh for k in _GENDER_KEYWORDS):
			suggested.setdefault("gender", c_idx)
		elif any(k in nh for k in _AREA_KEYWORDS):
			suggested.setdefault("current_area", c_idx)
		elif any(k in nh for k in _FACTORY_KEYWORDS):
			suggested.setdefault("target_factory", c_idx)
		elif any(k in nh for k in _IZ_KEYWORDS):
			suggested.setdefault("target_industrial_zone", c_idx)
		elif any(k in nh for k in _NOTE_KEYWORDS):
			suggested.setdefault("note", c_idx)
		elif is_headerless_mode and samples and (name_like_hits / len(samples)) >= 0.6:
			suggested.setdefault("full_name", c_idx)

		columns_meta.append(
			{
				"col_index": c_idx,
				"position": c_idx + 1,
				"column_letter": col_letter,
				"header_label": hdr_label,
				"sample_values": samples,
				"looks_like_id_column": c_idx in id_confusion_cols,
			}
		)

	# If a sheet has BOTH a strict 10-digit `0...` phone column AND a 9-digit-only numeric column (e.g. old 9-digit CMND),
	# prefer the strict 10-digit phone column and mark the 9-digit-only column as an ID confusion suspect!
	if strict_phone_candidates and nine_digit_only_cols:
		suggested["phone"] = strict_phone_candidates[0]
		for nd_idx in nine_digit_only_cols:
			if nd_idx not in id_confusion_cols:
				id_confusion_cols.append(nd_idx)
			if nd_idx in phone_candidates:
				phone_candidates.remove(nd_idx)
			for cm in columns_meta:
				if cm["col_index"] == nd_idx:
					cm["looks_like_id_column"] = True

	warnings_list, id_warn_msg = _build_id_confusion_warnings(columns_meta, id_confusion_cols)
	if is_headerless_mode:
		warnings_list.append(
			{
				"code": "HEADERLESS_FILE_DETECTED",
				"severity": "info",
				"columns": [],
				"message": (
					"Tệp không có dòng tiêu đề (dòng 1 là dữ liệu thực tế); "
					"hệ thống bảo toàn dòng 1 và ánh xạ theo vị trí Cột 1..N."
				),
			}
		)

	has_name = (
		"full_name" in suggested
		or ("last_name" in suggested and "first_name" in suggested)
		or "first_name" in suggested
	)
	uncertain = (
		"phone" not in suggested
		or not has_name
		or len(phone_candidates) > 1
		or headerless_suspect
		or bool(id_confusion_cols)
	)
	return {
		"has_header": not is_headerless_mode,
		"suggested_header_row": 0 if is_headerless_mode else (hdr_idx + 1),
		"columns": columns_meta,
		"suggested_mapping": suggested,
		"phone_candidate_columns": phone_candidates,
		"id_confusion_columns": id_confusion_cols,
		"warnings": warnings_list,
		"id_confusion_warning": id_warn_msg,
		"headerless_suspect": headerless_suspect,
		"requires_user_mapping_confirmation": uncertain,
	}


def inspect_import_file(
	file_name: str,
	*,
	sheet_name: str | None = None,
	header_row: int | None = None,
	has_header: bool | None = None,
	csv_delimiter: str | None = None,
	csv_encoding: str | None = None,
	actor: str | None = None,
) -> dict[str, object]:
	user, role_profile = require_marketing_import_actor(actor)
	file_row, raw, ext = _load_private_file_bytes(file_name, user, role_profile)
	matrix = _extract_tabular_matrix(
		raw,
		ext,
		sheet_name=sheet_name,
		csv_delimiter=csv_delimiter,
		csv_encoding=csv_encoding,
	)
	suggestion = _suggest_header_row_and_mapping(
		matrix["rows"], explicit_header_row=header_row, has_header=has_header
	)
	requires_confirm = bool(
		suggestion["requires_user_mapping_confirmation"]
		or not matrix["encoding_confident"]
		or not matrix["delimiter_confident"]
	)
	return {
		"file_id": file_row["name"],
		"file_display_name": file_row["file_name"],
		"extension": ext,
		"sheets": matrix["sheets"],
		"selected_sheet": matrix["selected_sheet"],
		"detected_encoding": matrix["detected_encoding"],
		"detected_delimiter": matrix["detected_delimiter"],
		"encoding_confident": matrix["encoding_confident"],
		"delimiter_confident": matrix["delimiter_confident"],
		**suggestion,
		"requires_user_mapping_confirmation": requires_confirm,
	}


def _is_positional_col_spec(val: object) -> bool:
	if isinstance(val, int) and not isinstance(val, bool):
		return True
	if isinstance(val, dict):
		return any(k in val for k in ("col_index", "position", "column_letter"))
	s = str(val or "").strip()
	if not s:
		return False
	if s.isdigit():
		return True
	if re.fullmatch(r"(?i)(?:col|idx|index)[_:\s-]*[0-9]+", s):
		return True
	if re.fullmatch(r"(?i)(?:cột|cot|column|pos|#)[_:\s-]*[0-9]+", s):
		return True
	return _excel_letter_to_col_idx(s) is not None


def _resolve_col_idx(
	mapping: dict[str, object],
	key: str,
	header_cells: list[object],
	*,
	max_cols: int | None = None,
	has_header: bool = True,
) -> int | None:
	if key not in mapping or mapping[key] is None or mapping[key] == "":
		return None
	val = mapping[key]
	upper_bound = max_cols if (max_cols is not None and max_cols > 0) else max(len(header_cells), 256)

	def _checked(idx_val: int) -> int:
		if idx_val < 0 or idx_val >= upper_bound:
			raise InvalidRequest(
				f"Vị trí cột ánh xạ '{key}' ({val!r} -> index {idx_val}) nằm ngoài số cột của tệp (0..{upper_bound - 1})."
			)
		return idx_val

	if isinstance(val, dict):
		if val.get("col_index") is not None and str(val.get("col_index")).strip() != "":
			return _checked(int(val["col_index"]))
		if val.get("position") is not None and str(val.get("position")).strip() != "":
			return _checked(int(val["position"]) - 1)
		if val.get("column_letter"):
			l_idx = _excel_letter_to_col_idx(str(val["column_letter"]))
			if l_idx is not None:
				return _checked(l_idx)
		raise InvalidRequest(f"Đối tượng ánh xạ cột '{key}' không hợp lệ.")

	if isinstance(val, int) and not isinstance(val, bool):
		return _checked(val)

	s = str(val).strip()
	if re.fullmatch(r"-?[0-9]+", s):
		return _checked(int(s))

	# Explicit 0-based prefixes: col_0, idx:0, index_0
	m0 = re.fullmatch(r"(?i)(?:(?:col|idx|index)[_:\s]+([0-9]+)|col([0-9]+))", s)
	if m0:
		num_s = m0.group(1) or m0.group(2)
		return _checked(int(num_s))

	# Explicit 1-based human column labels: "Cột 1", "Cot 1", "Column 1", "Pos 1", "#1"
	m1 = re.fullmatch(r"(?i)(?:cột|cot|column|pos)[_:\s]*([0-9]+)|#([0-9]+)", s)
	if m1:
		pos_num = int(m1.group(1) or m1.group(2))
		if pos_num < 1:
			raise InvalidRequest(f"Số thứ tự cột '{s}' phải bắt đầu từ 1.")
		return _checked(pos_num - 1)

	# Header text match when `has_header=True`
	if has_header:
		target_nh = _norm_header(s)
		for idx, h in enumerate(header_cells):
			if _norm_header(h) == target_nh or str(h or "").strip() == s:
				return _checked(idx)

	# Excel column letters ("A" -> 0, "B" -> 1, ..., "AA" -> 26)
	letter_idx = _excel_letter_to_col_idx(s)
	if letter_idx is not None:
		return _checked(letter_idx)

	# Synthetic fallback match ("Cột 1", "Cột 2") even when has_header=False
	target_nh = _norm_header(s)
	for idx, h in enumerate(header_cells):
		if _norm_header(h) == target_nh or str(h or "").strip() == s:
			return _checked(idx)

	raise InvalidRequest(f"Cột ánh xạ '{key}' ({val!r}) không khớp với dòng tiêu đề hoặc vị trí cột hợp lệ.")


def _cell_at(row: list[object], idx: int | None) -> object:
	if idx is None or idx < 0 or idx >= len(row):
		return None
	return row[idx]


def _validate_assignment_plan(
	*,
	actor: str,
	role_profile: str,
	assignment_mode: str,
	assignment_targets: list[str] | None,
) -> tuple[str, list[str]]:
	mode = str(assignment_mode or "").strip() or (
		"self_sourced" if role_profile == "self" else "unassigned_pool"
	)
	if mode not in VALID_ASSIGNMENT_MODES:
		raise InvalidRequest(f"Chế độ phân công '{mode}' không hợp lệ.")

	if role_profile == "self":
		if mode != "self_sourced":
			raise Forbidden("Nhân viên CSKH chỉ được nhập nguồn tự khai thác cho chính mình.")
		return "self_sourced", [actor]

	allowed_users = _get_authorized_team_users(actor, role_profile)
	if mode == "self_sourced":
		return "self_sourced", [actor]
	if mode == "unassigned_pool":
		return "unassigned_pool", []

	targets = [str(u).strip() for u in (assignment_targets or []) if str(u).strip()]
	if not targets:
		raise InvalidRequest("Cần chọn ít nhất một nhân viên CSKH đang hoạt động để phân công.")
	if mode == "explicit_user" and len(targets) != 1:
		raise InvalidRequest("Chế độ phân công chỉ định yêu cầu đúng 1 nhân viên nhận hồ sơ.")

	dedup_targets: list[str] = []
	for t_user in targets:
		if not frappe.db.get_value("User", t_user, "enabled"):
			raise InvalidRequest(f"Tài khoản nhân viên '{t_user}' không hoạt động hoặc không tồn tại.")
		if role_profile == "team" and t_user not in (allowed_users | {actor}):
			raise Forbidden(f"Nhân viên '{t_user}' nằm ngoài phạm vi nhóm quản lý của bạn.")
		if t_user not in dedup_targets:
			dedup_targets.append(t_user)
	return mode, dedup_targets


def _find_existing_worker_by_phone(canonical_phone: str) -> dict[str, object] | None:
	lead_id = identity.find_by_phone_current(canonical_phone)
	if not lead_id and frappe.db.table_exists("CSKH Worker Phone"):
		wp = frappe.db.get_value(
			"CSKH Worker Phone",
			{"normalized_phone": canonical_phone, "is_active": 1},
			"lead",
		)
		if wp:
			lead_id = str(wp)
	if not lead_id:
		return None
	fields = ["name", "lead_name", "first_name", "mobile_no", "source", "lead_owner"]
	for opt_col in (
		"cskh_is_placeholder_name",
		"cskh_birth_year",
		"cskh_do_not_contact",
		"cskh_worker_code",
		"cskh_initial_source_group",
	):
		if frappe.db.has_column("CRM Lead", opt_col):
			fields.append(opt_col)
	row = frappe.db.get_value("CRM Lead", lead_id, fields, as_dict=True)
	if not row:
		return None
	active_wi = frappe.db.get_value(
		"CSKH Work Item",
		{"lead": lead_id, "status": ["in", list(ACTIVE_WORK_ITEM_STATES)]},
		["name", "status", "assigned_to", "campaign", "worker_stage"],
		as_dict=True,
	)
	row["active_work_item"] = active_wi
	return row


def _check_identity_conflict(
	existing_lead: dict[str, object],
	incoming_name: str,
	incoming_birth_year: int | None,
) -> str | None:
	"""Return `conflict_reason` if same phone belongs to a different person (`§4.1`, `§6.4`)."""
	if cint(existing_lead.get("cskh_is_placeholder_name")):
		return None
	ex_name = str(existing_lead.get("lead_name") or existing_lead.get("first_name") or "").strip()
	ex_norm = _norm_person_name_for_match(ex_name)
	in_norm = _norm_person_name_for_match(incoming_name)
	if ex_norm and in_norm and ex_norm != in_norm:
		return "name_mismatch"
	ex_by = cint(existing_lead.get("cskh_birth_year") or 0)
	if ex_by and incoming_birth_year and ex_by != incoming_birth_year:
		return "birth_year_mismatch"
	return None


def _parse_and_classify_rows(
	*,
	data_rows: list[list[object]],
	header_cells: list[object],
	header_row: int,
	mapping: dict[str, object],
	accept_missing_zero: bool,
	open_recare_for_resigned: bool,
	has_header: bool | None = None,
) -> tuple[list[dict[str, object]], dict[str, int]]:
	eff_has_hdr = (header_row > 0) if has_header is None else bool(has_header)
	max_c = max([len(header_cells)] + [len(r) for r in data_rows[:50]] + [0])

	def _rc(k: str) -> int | None:
		return _resolve_col_idx(mapping, k, header_cells, max_cols=max_c, has_header=eff_has_hdr)

	phone_idx = _rc("phone")
	sec_phone_idx = _rc("secondary_phone")
	full_name_idx = _rc("full_name")
	if full_name_idx is None:
		full_name_idx = _rc("name")
	last_name_idx = _rc("last_name")
	first_name_idx = _rc("first_name")
	source_idx = _rc("source")
	referrer_idx = _rc("referrer_code")
	birth_year_idx = _rc("birth_year")
	gender_idx = _rc("gender")
	area_idx = _rc("current_area")
	factory_idx = _rc("target_factory")
	iz_idx = _rc("target_industrial_zone")
	note_idx = _rc("note")
	primary_phone_choice = cint(mapping.get("primary_phone_index") or 0)

	if phone_idx is None:
		raise InvalidRequest("Bắt buộc phải chọn cột Số điện thoại trước khi xem trước/lưu.")
	if full_name_idx is None and first_name_idx is None and last_name_idx is None:
		raise InvalidRequest("Bắt buộc phải chọn cột Họ tên (hoặc Họ + Tên) trước khi xem trước/lưu.")

	seen_in_file: dict[str, dict[str, object]] = {}
	classified: list[dict[str, object]] = []

	counts = {
		"total_data_rows": 0,
		"new_created": 0,
		"matched_existing": 0,
		"pending_conflict": 0,
		"error": 0,
		"in_file_duplicate_rows": 0,
		"missing_zero_warning_rows": 0,
	}

	for offset, raw_row in enumerate(data_rows, start=1):
		excel_row_num = header_row + offset
		if not any(c is not None and str(c).strip() != "" for c in raw_row):
			continue
		if counts["total_data_rows"] >= MARKETING_DEFAULT_MAX_ROWS:
			raise P1Error(
				f"Số dòng dữ liệu vượt giới hạn tối đa ({MARKETING_DEFAULT_MAX_ROWS} dòng / lần nhập).",
				code="TOO_MANY_ROWS",
				http_status=413,
			)
		counts["total_data_rows"] += 1

		# 1. Extract & merge Name (Plan §6.2: support merging Họ + Tên; missing name is an error, never silent placeholder!)
		if full_name_idx is not None:
			raw_name_str = str(_cell_at(raw_row, full_name_idx) or "").strip()
		else:
			ln_part = str(_cell_at(raw_row, last_name_idx) or "").strip()
			fn_part = str(_cell_at(raw_row, first_name_idx) or "").strip()
			raw_name_str = f"{ln_part} {fn_part}".strip()
		clean_name = _clean_display_name(raw_name_str)

		# 2. Parse primary + secondary phone cells
		raw_phone_cell = _cell_at(raw_row, phone_idx)
		phone_res = parse_marketing_phone_cell(
			raw_phone_cell,
			accept_missing_zero=accept_missing_zero,
			primary_index=primary_phone_choice,
		)
		if phone_res.get("missing_leading_zero"):
			counts["missing_zero_warning_rows"] += 1

		sec_canonical = phone_res.get("secondary_canonical")
		sec_raw = phone_res.get("secondary_raw")
		if sec_phone_idx is not None and _cell_at(raw_row, sec_phone_idx) is not None:
			sec_parsed = parse_marketing_phone_cell(
				_cell_at(raw_row, sec_phone_idx), accept_missing_zero=accept_missing_zero
			)
			if sec_parsed.get("ok"):
				sec_canonical = sec_parsed["primary_canonical"]
				sec_raw = sec_parsed["primary_raw"]

		# 3. Parse optional fields
		raw_by = _cell_at(raw_row, birth_year_idx)
		birth_year: int | None = None
		by_error: str | None = None
		if raw_by is not None and str(raw_by).strip() != "":
			by_txt = str(raw_by).strip()
			if re.fullmatch(r"[0-9]{4}(?:\.0+)?", by_txt):
				by_val = int(by_txt.split(".", 1)[0])
				if 1950 <= by_val <= 2012:
					birth_year = by_val
				else:
					by_error = "Năm sinh nằm ngoài khoảng hợp lệ (1950-2012)."
			else:
				by_error = "Năm sinh không đúng định dạng 4 chữ số."

		row_dict_preserve = {
			str(
				header_cells[i]
				if i < len(header_cells) and str(header_cells[i] or "").strip()
				else f"col_{i + 1}"
			): ("" if raw_row[i] is None else str(raw_row[i]))
			for i in range(min(len(raw_row), max(len(header_cells), len(raw_row))))
		}

		# Validate required name & phone (Plan §6.3: missing name or invalid phone is an explicit error row!)
		if not clean_name or parse_marketing_phone_cell(clean_name, accept_missing_zero=True).get("ok"):
			counts["error"] += 1
			classified.append(
				{
					"row_number": excel_row_num,
					"row_outcome": "error",
					"sub_status": "missing_or_invalid_name",
					"error_code": "MISSING_NAME",
					"error_message": "Thiếu họ tên người lao động (hoặc cột tên đang chứa số điện thoại).",
					"raw_phone": str(raw_phone_cell or ""),
					"normalized_phone": phone_res.get("primary_canonical"),
					"raw_name": raw_name_str,
					"normalized_name": clean_name,
					"raw_row": row_dict_preserve,
					"warnings": [],
				}
			)
			continue

		if not phone_res.get("ok"):
			counts["error"] += 1
			classified.append(
				{
					"row_number": excel_row_num,
					"row_outcome": "error",
					"sub_status": "invalid_phone",
					"error_code": str(phone_res.get("error_code") or "INVALID_PHONE"),
					"error_message": str(phone_res.get("error_message") or "Số điện thoại không hợp lệ."),
					"suggested_national": phone_res.get("suggested_national"),
					"raw_phone": str(raw_phone_cell or ""),
					"normalized_phone": None,
					"raw_name": raw_name_str,
					"normalized_name": clean_name,
					"raw_row": row_dict_preserve,
					"warnings": [],
				}
			)
			continue

		if by_error:
			counts["error"] += 1
			classified.append(
				{
					"row_number": excel_row_num,
					"row_outcome": "error",
					"sub_status": "invalid_birth_year",
					"error_code": "INVALID_BIRTH_YEAR",
					"error_message": by_error,
					"raw_phone": str(phone_res["primary_raw"]),
					"normalized_phone": str(phone_res["primary_canonical"]),
					"raw_name": raw_name_str,
					"normalized_name": clean_name,
					"raw_row": row_dict_preserve,
					"warnings": list(phone_res.get("warnings") or []),
				}
			)
			continue

		canonical_phone = str(phone_res["primary_canonical"])
		extra_fields = {
			"row_source_text": str(_cell_at(raw_row, source_idx) or "").strip(),
			"row_referrer_code": str(_cell_at(raw_row, referrer_idx) or "").strip().upper(),
			"birth_year": birth_year,
			"gender": str(_cell_at(raw_row, gender_idx) or "").strip(),
			"current_area": _clean_display_name(str(_cell_at(raw_row, area_idx) or "")),
			"target_factory": _clean_display_name(str(_cell_at(raw_row, factory_idx) or "")),
			"target_industrial_zone": _clean_display_name(str(_cell_at(raw_row, iz_idx) or "")),
			"note": _clean_display_name(str(_cell_at(raw_row, note_idx) or "")),
		}

		# 4. Check in-batch duplicate
		if canonical_phone in seen_in_file:
			first_seen = seen_in_file[canonical_phone]
			if _norm_person_name_for_match(str(first_seen["normalized_name"])) != _norm_person_name_for_match(
				clean_name
			):
				counts["pending_conflict"] += 1
				classified.append(
					{
						"row_number": excel_row_num,
						"row_outcome": "pending_conflict",
						"sub_status": "in_file_identity_conflict",
						"conflict_reason": "name_mismatch",
						"raw_phone": str(phone_res["primary_raw"]),
						"secondary_raw_phone": sec_raw,
						"normalized_phone": canonical_phone,
						"secondary_normalized_phone": sec_canonical,
						"raw_name": raw_name_str,
						"normalized_name": clean_name,
						"existing_lead": first_seen.get("matched_lead"),
						"extra": extra_fields,
						"raw_row": row_dict_preserve,
						"warnings": list(phone_res.get("warnings") or []),
					}
				)
			else:
				counts["matched_existing"] += 1
				counts["in_file_duplicate_rows"] += 1
				classified.append(
					{
						"row_number": excel_row_num,
						"row_outcome": "matched_existing",
						"sub_status": "duplicate_in_file",
						"raw_phone": str(phone_res["primary_raw"]),
						"secondary_raw_phone": sec_raw,
						"normalized_phone": canonical_phone,
						"secondary_normalized_phone": sec_canonical,
						"raw_name": raw_name_str,
						"normalized_name": clean_name,
						"matched_lead": first_seen.get("matched_lead"),
						"extra": extra_fields,
						"raw_row": row_dict_preserve,
						"warnings": list(phone_res.get("warnings") or []),
					}
				)
			continue

		# 5. Check existing worker in CRM database
		existing = _find_existing_worker_by_phone(canonical_phone)
		if existing:
			conflict_reason = _check_identity_conflict(existing, clean_name, birth_year)
			if conflict_reason:
				counts["pending_conflict"] += 1
				item = {
					"row_number": excel_row_num,
					"row_outcome": "pending_conflict",
					"sub_status": f"db_{conflict_reason}",
					"conflict_reason": conflict_reason,
					"existing_lead": existing["name"],
					"raw_phone": str(phone_res["primary_raw"]),
					"secondary_raw_phone": sec_raw,
					"normalized_phone": canonical_phone,
					"secondary_normalized_phone": sec_canonical,
					"raw_name": raw_name_str,
					"normalized_name": clean_name,
					"extra": extra_fields,
					"raw_row": row_dict_preserve,
					"warnings": list(phone_res.get("warnings") or []),
				}
			else:
				has_active = bool(existing.get("active_work_item"))
				is_dnc = bool(cint(existing.get("cskh_do_not_contact")))
				if is_dnc:
					sub = "matched_dnc_blocked"
				elif has_active:
					sub = "already_active_protected"
				elif open_recare_for_resigned:
					sub = "matched_closed_recare_eligible"
				else:
					sub = "matched_closed_not_reopened"
				counts["matched_existing"] += 1
				item = {
					"row_number": excel_row_num,
					"row_outcome": "matched_existing",
					"sub_status": sub,
					"matched_lead": existing["name"],
					"raw_phone": str(phone_res["primary_raw"]),
					"secondary_raw_phone": sec_raw,
					"normalized_phone": canonical_phone,
					"secondary_normalized_phone": sec_canonical,
					"raw_name": raw_name_str,
					"normalized_name": clean_name,
					"extra": extra_fields,
					"raw_row": row_dict_preserve,
					"warnings": list(phone_res.get("warnings") or []),
				}
				seen_in_file[canonical_phone] = item
			classified.append(item)
			continue

		counts["new_created"] += 1
		new_item = {
			"row_number": excel_row_num,
			"row_outcome": "new_created",
			"sub_status": "new_worker",
			"raw_phone": str(phone_res["primary_raw"]),
			"secondary_raw_phone": sec_raw,
			"normalized_phone": canonical_phone,
			"secondary_normalized_phone": sec_canonical,
			"raw_name": raw_name_str,
			"normalized_name": clean_name,
			"extra": extra_fields,
			"raw_row": row_dict_preserve,
			"warnings": list(phone_res.get("warnings") or []),
		}
		seen_in_file[canonical_phone] = new_item
		classified.append(new_item)

	if (
		counts["new_created"] + counts["matched_existing"] + counts["pending_conflict"] + counts["error"]
		!= counts["total_data_rows"]
	):
		raise DataReconciliationFailed("Đối soát số dòng xem trước không khớp tổng số dòng dữ liệu đã đọc.")

	return classified, counts


def preview_marketing_import(
	*,
	file_name: str,
	mapping: dict[str, object],
	sheet_name: str | None = None,
	header_row: int | None = None,
	has_header: bool | None = None,
	csv_delimiter: str | None = None,
	csv_encoding: str | None = None,
	accept_missing_zero_suggestion: bool = False,
	source_group: str | None = None,
	source_detail: str | None = None,
	lead_source: str | None = None,
	campaign: str | None = None,
	referrer: str | None = None,
	assignment_mode: str | None = None,
	assignment_targets: list[str] | None = None,
	open_recare_for_resigned: bool = False,
	idempotency_key: str | None = None,
	actor: str | None = None,
) -> dict[str, object]:
	user, role_profile = require_marketing_import_actor(actor)
	if not isinstance(mapping, dict) or not mapping:
		raise InvalidRequest("Cấu hình cột ánh xạ (mapping) phải là một đối tượng JSON không rỗng.")
	if header_row is not None and (header_row < 0 or header_row > 50):
		raise InvalidRequest("Dòng tiêu đề (header_row) phải nằm trong khoảng 0..50 (0 = tệp không tiêu đề).")

	eff_mode, eff_targets = _validate_assignment_plan(
		actor=user,
		role_profile=role_profile,
		assignment_mode=assignment_mode or "",
		assignment_targets=assignment_targets,
	)
	batch_src_binding = lead_sources.resolve_source_binding(
		raw_source_group=source_group,
		raw_source_detail=(source_detail or lead_source),
		default_group="self_sourced" if eff_mode == "self_sourced" else "other",
		fallback_detail_if_empty="",
		strict_group=False,
	)
	eff_source_group = str(batch_src_binding["source_group"])
	eff_source_detail = str(batch_src_binding["source_detail"] or "")
	if referrer and not frappe.db.exists("CSKH Referrer", referrer):
		raise InvalidRequest(f"Mã CTV '{referrer}' không tồn tại.")
	clean_campaign = str(campaign or "").strip() or None
	if clean_campaign:
		if not frappe.db.exists("CSKH Campaign", clean_campaign):
			raise InvalidRequest(f"Chiến dịch '{clean_campaign}' không tồn tại.")
		from crm_cskh.p1_models import assert_campaign_allows_new_cycle

		assert_campaign_allows_new_cycle(clean_campaign)

	file_row, raw, ext = _load_private_file_bytes(file_name, user, role_profile)
	checksum = hashlib.sha256(raw).hexdigest()
	matrix = _extract_tabular_matrix(
		raw,
		ext,
		sheet_name=sheet_name,
		csv_delimiter=csv_delimiter,
		csv_encoding=csv_encoding,
	)
	rows = matrix["rows"]
	if not rows:
		raise InvalidRequest("Tệp không có dòng dữ liệu nào.")

	mapping_col_specs = [
		v for k, v in mapping.items() if k != "primary_phone_index" and v is not None and str(v).strip() != ""
	]
	all_positional_mapping = bool(mapping_col_specs) and all(
		_is_positional_col_spec(v) for v in mapping_col_specs
	)

	if has_header is False or header_row == 0:
		eff_header_row = 0
	elif header_row is None:
		auto_sug = _suggest_header_row_and_mapping(rows, explicit_header_row=None, has_header=has_header)
		eff_header_row = int(auto_sug["suggested_header_row"])
	elif (
		header_row == 1
		and has_header is None
		and all_positional_mapping
		and _score_header_row_cells(rows[0]) <= 0
		and _row_has_data_signal(rows[0])
	):
		# Guard against default `header_row=1` eating row 1 on a headerless CSV mapped positionally (`F-MKT-04`)
		eff_header_row = 0
	else:
		eff_header_row = int(header_row)

	eff_has_header = eff_header_row > 0
	if eff_header_row == 0:
		max_c = max((len(r) for r in rows[:50]), default=0)
		header_cells: list[object] = [f"Cột {i + 1}" for i in range(max_c)]
		data_rows = rows
	else:
		if len(rows) < eff_header_row:
			raise InvalidRequest("Tệp không đủ dòng để đọc dòng tiêu đề đã chọn.")
		header_cells = rows[eff_header_row - 1]
		data_rows = rows[eff_header_row:]

	sheet_diag = _suggest_header_row_and_mapping(
		rows, explicit_header_row=eff_header_row, has_header=eff_has_header
	)
	max_cols_for_map = max([len(header_cells)] + [len(r) for r in data_rows[:50]] + [0])
	resolved_phone_idx = _resolve_col_idx(
		mapping, "phone", header_cells, max_cols=max_cols_for_map, has_header=eff_has_header
	)
	resolved_sec_phone_idx = _resolve_col_idx(
		mapping, "secondary_phone", header_cells, max_cols=max_cols_for_map, has_header=eff_has_header
	)

	classified, counts = _parse_and_classify_rows(
		data_rows=data_rows,
		header_cells=header_cells,
		header_row=eff_header_row,
		mapping=mapping,
		accept_missing_zero=bool(accept_missing_zero_suggestion),
		open_recare_for_resigned=bool(open_recare_for_resigned),
		has_header=eff_has_header,
	)

	id_conf_cols = list(sheet_diag.get("id_confusion_columns") or [])
	if resolved_phone_idx is not None and classified:
		id_err_cnt = sum(1 for item in classified if item.get("error_code") == "LOOKS_LIKE_ID_NUMBER")
		if id_err_cnt > 0 and (id_err_cnt / max(1, len(classified))) >= 0.25:
			if resolved_phone_idx not in id_conf_cols:
				id_conf_cols.append(resolved_phone_idx)
	batch_warnings, id_warn_msg = _build_id_confusion_warnings(
		list(sheet_diag.get("columns") or []),
		id_conf_cols,
		mapped_phone_indices=(resolved_phone_idx, resolved_sec_phone_idx),
	)

	cfg_fingerprint = hashlib.sha256(
		json.dumps(
			{
				"checksum": checksum,
				"sheet": matrix["selected_sheet"],
				"header_row": eff_header_row,
				"delim": matrix["detected_delimiter"],
				"enc": matrix["detected_encoding"],
				"mapping": mapping,
				"accept_z": bool(accept_missing_zero_suggestion),
				"src": eff_source_group,
				"src_detail": eff_source_detail,
				"camp": clean_campaign or "",
				"ref": referrer or "",
				"mode": eff_mode,
				"targets": eff_targets,
				"recare": bool(open_recare_for_resigned),
				"actor": user,
			},
			sort_keys=True,
		).encode("utf-8")
	).hexdigest()[:24]
	idem = str(idempotency_key or "").strip() or f"mkt-imp:{checksum[:16]}:{cfg_fingerprint}"

	existing_batch = frappe.db.get_value(
		"CSKH Import Batch",
		{"idempotency_key": idem},
		["name", "checksum", "status", "preview_json"],
		as_dict=True,
	)
	if existing_batch:
		if existing_batch["checksum"] != checksum:
			raise P1Error(
				"Mã xử lý idempotency_key đã được dùng cho một tệp khác.",
				code="IDEMPOTENCY_CONFLICT",
				http_status=409,
			)
		prev_payload = json.loads(existing_batch.get("preview_json") or "{}")
		return {
			"batch_id": existing_batch["name"],
			"status": existing_batch["status"],
			"idempotent_replay": True,
			**prev_payload,
		}

	preview_rows_redacted = []
	for item in classified[:200]:
		row_copy = {k: v for k, v in item.items() if k not in ("raw_row", "extra")}
		row_copy["national_phone"] = to_national_vn_phone(item.get("normalized_phone"))
		# NT18: Do not expose existing worker's full PII to a regular CSKH agent on duplicate/conflict preview
		if role_profile == "self" and item.get("existing_lead"):
			row_copy["existing_lead"] = "PROTECTED"
		preview_rows_redacted.append(row_copy)

	preview_summary = {
		"file_display_name": file_row["file_name"],
		"selected_sheet": matrix["selected_sheet"],
		"has_header": eff_has_header,
		"header_row": eff_header_row,
		"source_group": eff_source_group,
		"source_detail": eff_source_detail or None,
		"campaign": clean_campaign,
		"referrer": referrer,
		"assignment_mode": eff_mode,
		"assignment_targets": eff_targets,
		"open_recare_for_resigned": bool(open_recare_for_resigned),
		"id_confusion_columns": id_conf_cols,
		"id_confusion_warning": id_warn_msg,
		"warnings": batch_warnings,
		"reconciliation": {**counts, "reconciled": True},
		"preview_rows": preview_rows_redacted,
	}

	batch_payload: dict[str, object] = {
		"doctype": "CSKH Import Batch",
		"source_file": file_row["name"],
		"file_display_name": file_row["file_name"],
		"checksum": checksum,
		"idempotency_key": idem,
		"status": "DRY_RUN",
		"sheet_name": matrix["selected_sheet"],
		"header_row": eff_header_row,
		"csv_delimiter": matrix["detected_delimiter"] or "",
		"csv_encoding": matrix["detected_encoding"] or "",
		"source_group": eff_source_group,
		"campaign": clean_campaign,
		"referrer": referrer,
		"assignment_mode": eff_mode,
		"assignment_targets_json": json.dumps(eff_targets),
		"open_recare_for_resigned": 1 if open_recare_for_resigned else 0,
		"accept_missing_zero_suggestion": 1 if accept_missing_zero_suggestion else 0,
		"mapping_json": json.dumps(mapping, ensure_ascii=False),
		"preview_json": json.dumps(preview_summary, ensure_ascii=False),
		"total_rows": counts["total_data_rows"],
		"valid_rows": counts["total_data_rows"] - counts["error"],
		"new_rows": counts["new_created"],
		"duplicate_rows": counts["matched_existing"],
		"matched_existing_rows": counts["matched_existing"],
		"pending_conflict_rows": counts["pending_conflict"],
		"in_file_duplicate_rows": counts["in_file_duplicate_rows"],
		"error_rows": counts["error"],
	}
	if eff_source_detail and frappe.db.has_column("CSKH Import Batch", "source_detail"):
		batch_payload["source_detail"] = eff_source_detail
	batch_doc = frappe.get_doc(batch_payload)
	batch_doc.insert(ignore_permissions=True)
	frappe.db.set_value("CSKH Import Batch", batch_doc.name, "owner", user, update_modified=False)
	return {
		"batch_id": batch_doc.name,
		"status": "DRY_RUN",
		"idempotent_replay": False,
		**preview_summary,
	}


def _validate_optional_campaign(campaign: str | None) -> str | None:
	"""Validate `campaign` ONLY when explicitly provided; allow `None` for campaign-free flows."""
	clean_camp = str(campaign or "").strip() or None
	if not clean_camp:
		return None
	from crm_cskh.p1_models import assert_campaign_allows_new_cycle

	assert_campaign_allows_new_cycle(clean_camp)
	return clean_camp


def _resolve_or_default_campaign(campaign: str | None, eff_mode: str = "") -> str | None:
	"""Backwards-compatible alias that validates optional `campaign` without creating any default campaign."""
	_ = eff_mode
	return _validate_optional_campaign(campaign)


def _ensure_lead_source_link(label: str) -> str | None:
	"""Resolve an existing `CRM Lead Source` link without ever auto-creating catalog rows during operational writes."""
	return lead_sources.resolve_existing_lead_source_link(label)


def _record_worker_phones(
	*,
	lead_id: str,
	primary_raw: str,
	primary_canonical: str,
	secondary_raw: str | None,
	secondary_canonical: str | None,
	actor: str,
	allow_shared: bool = False,
	shared_reason: str | None = None,
) -> None:
	if not frappe.db.table_exists("CSKH Worker Phone"):
		return
	with authorized_v6_write():
		if not frappe.db.exists(
			"CSKH Worker Phone",
			{"lead": lead_id, "normalized_phone": primary_canonical, "phone_role": "primary"},
		):
			frappe.get_doc(
				{
					"doctype": "CSKH Worker Phone",
					"lead": lead_id,
					"raw_phone": primary_raw,
					"normalized_phone": primary_canonical,
					"phone_role": "primary",
					"is_active": 1,
					"allow_shared_identity": 1 if allow_shared else 0,
					"shared_approval_reason": shared_reason or "",
					"recorded_by": actor,
					"recorded_at": now_datetime(),
				}
			).insert(ignore_permissions=True)
		if secondary_canonical and secondary_canonical != primary_canonical:
			if not frappe.db.exists(
				"CSKH Worker Phone", {"lead": lead_id, "normalized_phone": secondary_canonical}
			):
				frappe.get_doc(
					{
						"doctype": "CSKH Worker Phone",
						"lead": lead_id,
						"raw_phone": secondary_raw or secondary_canonical,
						"normalized_phone": secondary_canonical,
						"phone_role": "secondary",
						"is_active": 1,
						"recorded_by": actor,
						"recorded_at": now_datetime(),
					}
				).insert(ignore_permissions=True)


def _open_care_cycle_in_tx(
	*,
	lead_id: str,
	campaign_id: str | None = None,
	source_group: str,
	source_type: str,
	acquisition_channel: str,
	referrer: str | None,
	import_batch: str | None,
	assignee: str | None,
	actor: str,
	reopen_reason_type: str = "new_intake",
	previous_work_item: str | None = None,
	target_factory: str = "",
	target_industrial_zone: str = "",
	request_id: str | None = None,
	distribution_run: str | None = None,
) -> str:
	"""Create a single open CareCycle (`CSKH Work Item` + `CSKH Active Claim`) under `CRM Lead` row lock."""
	from crm_cskh.p1_models import assert_campaign_allows_new_cycle

	clean_camp = str(campaign_id or "").strip() or None
	eff_camp_tw = assert_campaign_allows_new_cycle(clean_camp, allow_empty=True)
	frappe.db.sql("select `name` from `tabCRM Lead` where `name` = %s for update", (lead_id,))
	open_existing = frappe.db.get_value(
		"CSKH Work Item",
		{"lead": lead_id, "status": ["in", list(ACTIVE_WORK_ITEM_STATES)]},
		"name",
	)
	if open_existing or frappe.db.exists("CSKH Active Claim", {"lead": lead_id}):
		raise Conflict("Người lao động này hiện đã có một đợt chăm sóc đang mở.", code="ALREADY_ASSIGNED")

	max_cycle_rows = frappe.db.sql(
		"select coalesce(max(coalesce(`cycle_number`, 1)), 0) as m from `tabCSKH Work Item` where `lead` = %s",
		(lead_id,),
		as_dict=True,
	)
	next_cycle = int((max_cycle_rows[0]["m"] if max_cycle_rows else 0) or 0) + 1
	if previous_work_item is None and next_cycle > 1:
		last_wi = frappe.db.sql(
			"select `name` from `tabCSKH Work Item` where `lead` = %s order by coalesce(`cycle_number`, 1) desc, `creation` desc limit 1",
			(lead_id,),
			as_dict=True,
		)
		if last_wi:
			previous_work_item = str(last_wi[0]["name"])

	now_dt = now_datetime()
	status = "assigned" if assignee else "queued"
	wi_payload: dict[str, object] = {
		"doctype": "CSKH Work Item",
		"campaign": clean_camp,
		"lead": lead_id,
		"status": status,
		"worker_stage": "new_contact",
		"source_type": source_type,
		"acquisition_channel": acquisition_channel,
		"target_factory": target_factory,
		"target_industrial_zone": target_industrial_zone,
		"target_workdays": eff_camp_tw,
		"import_batch": import_batch,
		"assigned_to": assignee,
		"assigned_at": now_dt if assignee else None,
		"cycle_number": next_cycle,
		"active_lead_lock": lead_id,
		"previous_work_item": previous_work_item,
		"reopen_reason_type": reopen_reason_type,
		"cycle_source_group": source_group,
		"referrer": referrer or None,
	}
	if distribution_run and frappe.db.has_column("CSKH Work Item", "allocation_run"):
		wi_payload["allocation_run"] = distribution_run
	wi_doc = frappe.get_doc(wi_payload)
	wi_doc.insert(ignore_permissions=True)
	if actor and frappe.db.has_column("CSKH Work Item", "owner"):
		frappe.db.set_value("CSKH Work Item", wi_doc.name, "owner", actor, update_modified=False)

	# Hold CSKH Active Claim for BOTH assigned and queued cycles so max 1 open cycle per worker holds globally!
	frappe.get_doc(
		{
			"doctype": "CSKH Active Claim",
			"lead": lead_id,
			"campaign": clean_camp,
			"work_item": wi_doc.name,
		}
	).insert(ignore_permissions=True)

	if assignee:
		ownership._sync_lead_owner(lead_id, assignee)
		ownership._cancel_stale_lead_todos(lead_id, keep_user=assignee)
		if not ownership._todo_for(lead_id, assignee):
			ownership._create_todo(lead_id, assignee, f"CSKH assignment ({wi_doc.name})")
		ownership._sync_docshares(lead_id, [assignee])
		ownership._insert_history(
			{
				"doctype": "CSKH Assignment History",
				"work_item": wi_doc.name,
				"action": "assign",
				"from_user": None,
				"to_user": assignee,
				"actor": actor,
				"event_at": now_dt,
				"ownership_start": now_dt,
				"ownership_end": None,
				"reason": (
					ownership.public_history_reason("assign", distribution_run=distribution_run)
					if distribution_run
					else "Phân công đợt chăm sóc mới"
				),
				"private_reason": f"Mở đợt chăm sóc #{next_cycle} ({reopen_reason_type})",
				"event_id": request_id or f"mkt-open:{wi_doc.name}:{secrets.token_hex(6)}",
				"distribution_run": distribution_run,
			}
		)
	if frappe.db.has_column("CRM Lead", "cskh_lifecycle_state"):
		frappe.db.set_value("CRM Lead", lead_id, "cskh_lifecycle_state", "active_care", update_modified=False)
	return str(wi_doc.name)


def confirm_marketing_import(
	batch_id: str,
	*,
	confirm_token: str | None = None,
	resume_only: bool = False,
	actor: str | None = None,
) -> dict[str, object]:
	"""Commit a previewed `CSKH Import Batch` with row-level concurrency locks, idempotency & reconciliation."""
	user, role_profile = require_marketing_import_actor(actor)
	locked = frappe.db.sql(
		"select `name`, `status`, `owner` from `tabCSKH Import Batch` where `name` = %s for update",
		(batch_id,),
		as_dict=True,
	)
	if not locked:
		if role_profile == "system":
			raise NotFound("Không tìm thấy lô nhập dữ liệu.")
		raise Forbidden("Bạn không có quyền xác nhận lô nhập này.")

	batch_doc = frappe.get_doc("CSKH Import Batch", batch_id)
	if role_profile == "self" and batch_doc.owner != user:
		raise Forbidden("Bạn chỉ được xác nhận lô nhập do chính mình tạo.")
	if role_profile == "team" and batch_doc.owner not in (
		{user} | _get_authorized_team_users(user, role_profile)
	):
		raise Forbidden("Lô nhập nằm ngoài phạm vi nhóm quản lý của bạn.")

	# Idempotent replay on double-click or network retry (`NT06`, `§6.4`)
	if batch_doc.status == "COMPLETED" and not resume_only:
		return _build_batch_result_summary(batch_doc.name, idempotent_replay=True)

	if batch_doc.status not in ("DRY_RUN", "CONFIRMED", "QUEUED", "COMPLETED_WITH_ERRORS", "FAILED"):
		raise Conflict(f"Lô nhập đang ở trạng thái '{batch_doc.status}', không thể chạy trùng.")

	_, raw, ext = _load_private_file_bytes(batch_doc.source_file, user, role_profile)
	matrix = _extract_tabular_matrix(
		raw,
		ext,
		sheet_name=batch_doc.sheet_name or None,
		csv_delimiter=batch_doc.csv_delimiter or None,
		csv_encoding=batch_doc.csv_encoding or None,
	)
	prev_meta = json.loads(batch_doc.preview_json or "{}") if getattr(batch_doc, "preview_json", None) else {}
	raw_hdr_row = getattr(batch_doc, "header_row", None)
	if prev_meta.get("has_header") is False or raw_hdr_row == 0 or str(raw_hdr_row) == "0":
		header_row = 0
	else:
		header_row = 1 if raw_hdr_row is None else cint(raw_hdr_row)
	if header_row == 0:
		max_c = max((len(r) for r in matrix["rows"][:50]), default=0)
		header_cells = [f"Cột {i + 1}" for i in range(max_c)]
		data_rows = matrix["rows"]
	else:
		header_cells = matrix["rows"][header_row - 1]
		data_rows = matrix["rows"][header_row:]
	mapping = json.loads(batch_doc.mapping_json or "{}")
	open_recare = bool(cint(batch_doc.open_recare_for_resigned))
	accept_z = bool(cint(batch_doc.accept_missing_zero_suggestion))
	eff_mode, eff_targets = _validate_assignment_plan(
		actor=user,
		role_profile=role_profile,
		assignment_mode=batch_doc.assignment_mode or "unassigned_pool",
		assignment_targets=json.loads(batch_doc.assignment_targets_json or "[]"),
	)
	campaign_id = _validate_optional_campaign(batch_doc.campaign)
	batch_source_detail = str(
		getattr(batch_doc, "source_detail", None) or prev_meta.get("source_detail") or ""
	).strip()
	batch_source_group = normalize_source_group(batch_doc.source_group, batch_source_detail or None)
	source_type = "self_sourced" if eff_mode == "self_sourced" else "company_assigned"

	classified, _ = _parse_and_classify_rows(
		data_rows=data_rows,
		header_cells=header_cells,
		header_row=header_row,
		mapping=mapping,
		accept_missing_zero=accept_z,
		open_recare_for_resigned=open_recare,
		has_header=(header_row > 0),
	)

	# Already-persisted row numbers (enables safe resume after partial failure — §6.5)
	done_rows_raw = frappe.db.sql(
		"select `row_number` from `tabCSKH Import Row` where `import_batch` = %s",
		(batch_doc.name,),
		as_dict=True,
	)
	done_row_nums = {cint(r["row_number"]) for r in (done_rows_raw or [])}

	rr_cursor = 0

	def _pick_assignee() -> str | None:
		nonlocal rr_cursor
		if eff_mode == "unassigned_pool" or not eff_targets:
			return None
		if eff_mode in ("self_sourced", "explicit_user"):
			return eff_targets[0]
		chosen = eff_targets[rr_cursor % len(eff_targets)]
		rr_cursor += 1
		return chosen

	frappe.db.set_value(
		"CSKH Import Batch",
		batch_doc.name,
		{"status": "RUNNING", "attempts": cint(batch_doc.attempts) + 1},
		update_modified=False,
	)

	for item in classified:
		rnum = cint(item["row_number"])
		if rnum in done_row_nums:
			continue

		outcome = str(item["row_outcome"])
		sub_status = str(item.get("sub_status") or "")
		matched_lead: str | None = item.get("matched_lead")
		created_wi: str | None = None
		conflict_id: str | None = None
		err_code = str(item.get("error_code") or "")
		err_msg = str(item.get("error_message") or "")
		extra = dict(item.get("extra") or {})
		row_cell_src = str(extra.get("row_source_text") or "").strip()
		row_binding = lead_sources.resolve_source_binding(
			raw_source_group=batch_doc.source_group,
			raw_source_detail=(row_cell_src or batch_source_detail),
			default_group=batch_source_group,
			fallback_detail_if_empty=batch_source_group,
			strict_group=False,
		)
		row_src_group = str(row_binding["source_group"])
		row_src_txt = str(row_binding["source_detail"] or row_src_group)
		row_lead_src_link = row_binding["lead_source_link"]
		extra["row_source_detail"] = row_src_txt
		row_ref = str(extra.get("row_referrer_code") or batch_doc.referrer or "").strip() or None
		if row_ref and not frappe.db.exists("CSKH Referrer", row_ref):
			row_ref = batch_doc.referrer or None

		if outcome in ("new_created", "matched_existing", "pending_conflict") and item.get(
			"normalized_phone"
		):
			canonical_phone = str(item["normalized_phone"])
			clean_name = str(item["normalized_name"])
			by_val = extra.get("birth_year")

			# Re-check DB under current transaction / row lock to defeat concurrent duplicate race (`NT06`)
			live_existing = _find_existing_worker_by_phone(canonical_phone)
			if live_existing is None and outcome == "new_created":
				lead_src_link = row_lead_src_link or _ensure_lead_source_link(row_src_txt or row_src_group)
				lead_payload: dict[str, object] = {
					"doctype": "CRM Lead",
					"first_name": clean_name,
					"lead_name": clean_name,
					"mobile_no": canonical_phone,
					"source": lead_src_link,
					"cskh_is_placeholder_name": 0,
				}
				if by_val:
					lead_payload["cskh_birth_year"] = by_val
				if extra.get("gender") in ("Nam", "Nữ", "Khác"):
					lead_payload["cskh_gender"] = extra["gender"]
				if extra.get("current_area"):
					lead_payload["cskh_current_area"] = extra["current_area"]
				if item.get("secondary_normalized_phone"):
					lead_payload["cskh_zalo_phone"] = to_national_vn_phone(
						str(item["secondary_normalized_phone"])
					)
				lead_payload["cskh_raw_phone_initial"] = str(item.get("raw_phone") or canonical_phone)
				lead_payload["cskh_initial_source_group"] = row_src_group
				lead_payload["cskh_initial_source_detail"] = row_src_txt or row_src_group
				if row_ref:
					lead_payload["cskh_initial_referrer"] = row_ref

				savepoint_name = f"sp_mkt_imp_{rnum}"
				try:
					frappe.db.savepoint(savepoint_name)
					lead_doc = frappe.get_doc(lead_payload).insert(ignore_permissions=True)
					worker_code = f"WKR-{lead_doc.name}"
					if frappe.db.has_column("CRM Lead", "cskh_worker_code"):
						frappe.db.set_value(
							"CRM Lead", lead_doc.name, "cskh_worker_code", worker_code, update_modified=False
						)
					claimed_lead = identity.claim_canonical_identity(canonical_phone, lead_doc.name)
					if claimed_lead != lead_doc.name:
						# Lost race to concurrent worker -> rollback tentative Lead and handle as existing!
						frappe.db.rollback(save_point=savepoint_name)
						live_existing = _find_existing_worker_by_phone(canonical_phone)
					else:
						matched_lead = str(lead_doc.name)
						_record_worker_phones(
							lead_id=matched_lead,
							primary_raw=str(item.get("raw_phone") or canonical_phone),
							primary_canonical=canonical_phone,
							secondary_raw=item.get("secondary_raw_phone"),
							secondary_canonical=item.get("secondary_normalized_phone"),
							actor=user,
						)
						assignee = _pick_assignee()
						created_wi = _open_care_cycle_in_tx(
							lead_id=matched_lead,
							campaign_id=campaign_id,
							source_group=row_src_group,
							source_type=source_type,
							acquisition_channel=row_src_txt or row_src_group,
							referrer=row_ref,
							import_batch=batch_doc.name,
							assignee=assignee,
							actor=user,
							reopen_reason_type="new_intake",
							target_factory=str(extra.get("target_factory") or ""),
							target_industrial_zone=str(extra.get("target_industrial_zone") or ""),
							request_id=f"imp-open:{batch_doc.name}:{rnum}",
						)
						if not frappe.db.exists(
							"CSKH Import Batch Lead", {"import_batch": batch_doc.name, "lead": matched_lead}
						):
							frappe.get_doc(
								{
									"doctype": "CSKH Import Batch Lead",
									"import_batch": batch_doc.name,
									"lead": matched_lead,
									"outcome": "created",
									"row_number": rnum,
								}
							).insert(ignore_permissions=True)
				except frappe.DuplicateEntryError:
					frappe.db.rollback(save_point=savepoint_name)
					live_existing = _find_existing_worker_by_phone(canonical_phone)

			if live_existing is not None and created_wi is None:
				# Re-evaluate against live DB state (covers concurrent winner or pre-existing worker)
				conflict_reason = _check_identity_conflict(live_existing, clean_name, by_val)
				if conflict_reason or outcome == "pending_conflict":
					outcome = "pending_conflict"
					sub_status = f"db_{conflict_reason or item.get('conflict_reason') or 'name_mismatch'}"
					matched_lead = str(live_existing["name"])
					with authorized_v6_write():
						conf_doc = frappe.get_doc(
							{
								"doctype": "CSKH Phone Conflict",
								"import_batch": batch_doc.name,
								"row_number": rnum,
								"raw_phone": str(item.get("raw_phone") or canonical_phone),
								"normalized_phone": canonical_phone,
								"incoming_name": clean_name,
								"incoming_birth_year": by_val or 0,
								"incoming_payload_json": json.dumps(extra, ensure_ascii=False),
								"existing_lead": matched_lead,
								"conflict_reason": conflict_reason or "name_mismatch",
								"status": "pending",
								"source_group": row_src_group,
								"campaign": campaign_id,
								"referrer": row_ref,
								"requested_by": user,
							}
						).insert(ignore_permissions=True)
						conflict_id = str(conf_doc.name)
				else:
					outcome = "matched_existing"
					matched_lead = str(live_existing["name"])
					_record_worker_phones(
						lead_id=matched_lead,
						primary_raw=str(item.get("raw_phone") or canonical_phone),
						primary_canonical=canonical_phone,
						secondary_raw=item.get("secondary_raw_phone"),
						secondary_canonical=item.get("secondary_normalized_phone"),
						actor=user,
					)
					if cint(live_existing.get("cskh_do_not_contact")):
						sub_status = "matched_dnc_blocked"
					elif live_existing.get("active_work_item"):
						sub_status = "already_active_protected"
					elif open_recare and sub_status != "duplicate_in_file":
						assignee = _pick_assignee()
						try:
							has_explicit_batch_or_row_src = bool(
								batch_doc.source_group or row_cell_src or batch_source_detail
							)
							recare_src_group = (
								row_src_group if has_explicit_batch_or_row_src else "resigned_recare"
							)
							recare_src_detail = (
								row_src_txt if has_explicit_batch_or_row_src else "resigned_recare"
							)
							created_wi = _open_care_cycle_in_tx(
								lead_id=matched_lead,
								campaign_id=campaign_id,
								source_group=recare_src_group,
								source_type=source_type,
								acquisition_channel=recare_src_detail,
								referrer=row_ref,
								import_batch=batch_doc.name,
								assignee=assignee,
								actor=user,
								reopen_reason_type="resigned_recare",
								target_factory=str(extra.get("target_factory") or ""),
								target_industrial_zone=str(extra.get("target_industrial_zone") or ""),
								request_id=f"imp-recare:{batch_doc.name}:{rnum}",
							)
							sub_status = "matched_closed_recare_opened"
						except Conflict:
							sub_status = "already_active_protected"
					elif sub_status != "duplicate_in_file":
						sub_status = "matched_closed_not_reopened"

					if not frappe.db.exists(
						"CSKH Import Batch Lead", {"import_batch": batch_doc.name, "lead": matched_lead}
					):
						frappe.get_doc(
							{
								"doctype": "CSKH Import Batch Lead",
								"import_batch": batch_doc.name,
								"lead": matched_lead,
								"outcome": "reused",
								"row_number": rnum,
							}
						).insert(ignore_permissions=True)

		with authorized_v6_write():
			row_doc = frappe.get_doc(
				{
					"doctype": "CSKH Import Row",
					"import_batch": batch_doc.name,
					"row_number": rnum,
					"row_outcome": outcome,
					"sub_status": sub_status,
					"raw_phone": str(item.get("raw_phone") or ""),
					"secondary_raw_phone": str(item.get("secondary_raw_phone") or ""),
					"normalized_phone": str(item.get("normalized_phone") or ""),
					"secondary_normalized_phone": str(item.get("secondary_normalized_phone") or ""),
					"raw_name": str(item.get("raw_name") or ""),
					"normalized_name": str(item.get("normalized_name") or ""),
					"error_code": err_code,
					"error_message": err_msg,
					"warnings_json": json.dumps(item.get("warnings") or [], ensure_ascii=False),
					"raw_row_json": json.dumps(item.get("raw_row") or {}, ensure_ascii=False),
					"matched_lead": matched_lead,
					"created_work_item": created_wi,
					"conflict_record": conflict_id,
				}
			).insert(ignore_permissions=True)
			if conflict_id:
				frappe.db.set_value(
					"CSKH Phone Conflict", conflict_id, "import_row", row_doc.name, update_modified=False
				)

		frappe.db.set_value("CSKH Import Batch", batch_doc.name, "progress", rnum, update_modified=False)

	summary = _reconcile_and_finalize_batch(batch_doc.name, expected_total=len(classified))
	return summary


def _reconcile_and_finalize_batch(batch_id: str, *, expected_total: int) -> dict[str, object]:
	agg = frappe.db.sql(
		"""
		select
			count(*) as total_persisted,
			coalesce(sum(case when `row_outcome` = 'new_created' then 1 else 0 end), 0) as new_cnt,
			coalesce(sum(case when `row_outcome` = 'matched_existing' then 1 else 0 end), 0) as matched_cnt,
			coalesce(sum(case when `row_outcome` = 'pending_conflict' then 1 else 0 end), 0) as conflict_cnt,
			coalesce(sum(case when `row_outcome` = 'error' then 1 else 0 end), 0) as err_cnt,
			coalesce(sum(case when `sub_status` = 'duplicate_in_file' then 1 else 0 end), 0) as dup_in_file_cnt
		from `tabCSKH Import Row`
		where `import_batch` = %s
		""",
		(batch_id,),
		as_dict=True,
	)[0]
	total_p = cint(agg["total_persisted"])
	new_c = cint(agg["new_cnt"])
	matched_c = cint(agg["matched_cnt"])
	conflict_c = cint(agg["conflict_cnt"])
	err_c = cint(agg["err_cnt"])
	if total_p != expected_total or (new_c + matched_c + conflict_c + err_c) != expected_total:
		raise DataReconciliationFailed(
			f"Đối soát dòng nhập thất bại: {new_c}+{matched_c}+{conflict_c}+{err_c} != {expected_total}."
		)

	final_status = "COMPLETED"
	frappe.db.set_value(
		"CSKH Import Batch",
		batch_id,
		{
			"status": final_status,
			"committed_at": now_datetime(),
			"total_rows": expected_total,
			"valid_rows": expected_total - err_c,
			"new_rows": new_c,
			"created_rows": new_c,
			"duplicate_rows": matched_c,
			"reused_rows": matched_c,
			"matched_existing_rows": matched_c,
			"pending_conflict_rows": conflict_c,
			"in_file_duplicate_rows": cint(agg["dup_in_file_cnt"]),
			"error_rows": err_c,
			"skipped_rows": err_c + conflict_c,
		},
		update_modified=False,
	)
	return _build_batch_result_summary(batch_id, idempotent_replay=False)


def _build_batch_result_summary(batch_id: str, *, idempotent_replay: bool) -> dict[str, object]:
	b = frappe.get_doc("CSKH Import Batch", batch_id)
	total_r = cint(b.total_rows)
	new_r = cint(b.created_rows or b.new_rows)
	mat_r = cint(getattr(b, "matched_existing_rows", 0) or b.reused_rows or b.duplicate_rows)
	conf_r = cint(getattr(b, "pending_conflict_rows", 0))
	err_r = cint(b.error_rows)
	wi_stats = frappe.db.sql(
		"""
		select
			coalesce(sum(case when `assigned_to` is not null then 1 else 0 end), 0) as assigned_cnt,
			coalesce(sum(case when `status` = 'queued' then 1 else 0 end), 0) as queued_cnt
		from `tabCSKH Work Item`
		where `import_batch` = %s
		""",
		(batch_id,),
		as_dict=True,
	)
	w_row = wi_stats[0] if wi_stats else {"assigned_cnt": 0, "queued_cnt": 0}
	prev_meta = json.loads(b.preview_json or "{}") if getattr(b, "preview_json", None) else {}
	src_detail = getattr(b, "source_detail", None) or prev_meta.get("source_detail") or None
	return {
		"batch_id": batch_id,
		"status": b.status,
		"idempotent_replay": idempotent_replay,
		"file_display_name": getattr(b, "file_display_name", None),
		"source_group": getattr(b, "source_group", None),
		"source_detail": src_detail,
		"campaign": getattr(b, "campaign", None),
		"assignment_mode": getattr(b, "assignment_mode", None),
		"reconciliation": {
			"total_data_rows": total_r,
			"new_created": new_r,
			"matched_existing": mat_r,
			"pending_conflict": conf_r,
			"error": err_r,
			"in_file_duplicate_rows": cint(getattr(b, "in_file_duplicate_rows", 0)),
			"reconciled": (new_r + mat_r + conf_r + err_r) == total_r,
		},
		"assigned_work_items_count": cint(w_row["assigned_cnt"]),
		"queued_unassigned_count": cint(w_row["queued_cnt"]),
		"conflicts_queued_count": conf_r,
	}


def get_import_batch_detail(
	batch_id: str,
	*,
	row_outcome: str | None = None,
	page: int = 1,
	page_size: int = 50,
	actor: str | None = None,
) -> dict[str, object]:
	user, role_profile = require_marketing_import_actor(actor)
	if not frappe.db.exists("CSKH Import Batch", batch_id):
		if role_profile == "system":
			raise NotFound("Không tìm thấy lô nhập.")
		raise Forbidden("Bạn không có quyền xem lô nhập này.")
	b = frappe.get_doc("CSKH Import Batch", batch_id)
	if role_profile == "self" and b.owner != user:
		raise Forbidden("Bạn chỉ được xem lô nhập của chính mình.")
	if role_profile == "team" and b.owner not in ({user} | _get_authorized_team_users(user, role_profile)):
		raise Forbidden("Lô nhập nằm ngoài phạm vi nhóm quản lý của bạn.")

	where = ["`import_batch` = %s"]
	params: list[object] = [batch_id]
	if row_outcome:
		if row_outcome not in ("new_created", "matched_existing", "pending_conflict", "error"):
			raise InvalidRequest("Bộ lọc row_outcome không hợp lệ.")
		where.append("`row_outcome` = %s")
		params.append(row_outcome)

	where_sql = " and ".join(where)
	total = cint(
		frappe.db.sql(
			f"select count(*) as c from `tabCSKH Import Row` where {where_sql}", tuple(params), as_dict=True
		)[0]["c"]
	)
	offset = max(0, (max(1, page) - 1) * page_size)
	rows = frappe.db.sql(
		f"""
		select `row_number`, `row_outcome`, `sub_status`, `raw_phone`, `normalized_phone`,
		       `raw_name`, `normalized_name`, `error_code`, `error_message`, `matched_lead`,
		       `created_work_item`, `conflict_record`
		from `tabCSKH Import Row`
		where {where_sql}
		order by `row_number` asc
		limit %s offset %s
		""",
		(*params, page_size, offset),
		as_dict=True,
	)
	for r in rows:
		r["national_phone"] = to_national_vn_phone(r.get("normalized_phone"))
		if (
			role_profile == "self"
			and r.get("row_outcome") in ("matched_existing", "pending_conflict")
			and not r.get("created_work_item")
		):
			r["matched_lead"] = "PROTECTED"

	return {
		**_build_batch_result_summary(batch_id, idempotent_replay=False),
		"rows": rows,
		"page": page,
		"page_size": page_size,
		"total_filtered_rows": total,
	}


def list_marketing_import_batches(
	*,
	status: str | None = None,
	page: int = 1,
	page_size: int = 20,
	actor: str | None = None,
) -> dict[str, object]:
	user, role_profile = require_marketing_import_actor(actor)
	if not frappe.db.table_exists("CSKH Import Batch"):
		return {"items": [], "total": 0, "page": page, "page_size": page_size}
	where = ["1=1"]
	params: list[object] = []
	if status:
		where.append("`status` = %s")
		params.append(status)
	if role_profile == "self":
		where.append("`owner` = %s")
		params.append(user)
	elif role_profile == "team":
		allowed = sorted(_get_authorized_team_users(user, role_profile) | {user})
		placeholders = ", ".join(["%s"] * len(allowed))
		where.append(f"`owner` in ({placeholders})")
		params.extend(allowed)
	where_sql = " and ".join(where)
	total = cint(
		frappe.db.sql(
			f"select count(*) as c from `tabCSKH Import Batch` where {where_sql}",
			tuple(params),
			as_dict=True,
		)[0]["c"]
	)
	offset = max(0, (max(1, page) - 1) * page_size)
	src_detail_sel = "`source_detail`, " if frappe.db.has_column("CSKH Import Batch", "source_detail") else ""
	rows = frappe.db.sql(
		f"""
		select `name`, `file_display_name`, `source_file`, `status`, `sheet_name`, `header_row`,
		       `source_group`, {src_detail_sel}`campaign`, `referrer`, `assignment_mode`, `total_rows`, `valid_rows`,
		       `new_rows`, `created_rows`, `duplicate_rows`, `reused_rows`, `matched_existing_rows`,
		       `pending_conflict_rows`, `in_file_duplicate_rows`, `error_rows`, `owner`, `creation`, `committed_at`
		from `tabCSKH Import Batch`
		where {where_sql}
		order by `creation` desc
		limit %s offset %s
		""",
		(*params, page_size, offset),
		as_dict=True,
	)
	return {"items": rows, "total": total, "page": page, "page_size": page_size}


def _iter_import_error_row_batches(batch_id: str, chunk_size: int = 500):
	"""Stream `CSKH Import Row` error rows via keyset cursor (`row_number > %s`) without full-table memory load."""
	last_row_num = -1
	while True:
		chunk = frappe.db.sql(
			"""
			select `row_number`, `error_code`, `error_message`, `raw_row_json`
			from `tabCSKH Import Row`
			where `import_batch` = %s
			  and `row_outcome` = 'error'
			  and `row_number` > %s
			order by `row_number` asc
			limit %s
			""",
			(batch_id, last_row_num, chunk_size),
			as_dict=True,
		)
		if not chunk:
			break
		yield chunk
		last_row_num = cint(chunk[-1]["row_number"])
		if len(chunk) < chunk_size:
			break


def build_import_error_export(
	batch_id: str,
	*,
	export_format: str = "xlsx",
	actor: str | None = None,
) -> dict[str, object]:
	"""Generate `.xlsx` or UTF-8-BOM `.csv` in DB batches containing original columns + error details (`§6.5`, `NT04`)."""
	user, role_profile = require_marketing_import_actor(actor)
	detail = get_import_batch_detail(batch_id, row_outcome="error", page=1, page_size=1, actor=user)
	fmt = str(export_format or "xlsx").lower()
	if fmt not in ("xlsx", "csv"):
		raise InvalidRequest("Định dạng tải dòng lỗi chỉ hỗ trợ 'xlsx' hoặc 'csv'.")

	first_chunk_rows = frappe.db.sql(
		"""
		select `raw_row_json`
		from `tabCSKH Import Row`
		where `import_batch` = %s and `row_outcome` = 'error'
		order by `row_number` asc
		limit 50
		""",
		(batch_id,),
		as_dict=True,
	)
	orig_headers: list[str] = []
	for er0 in first_chunk_rows or []:
		d0 = json.loads(er0.get("raw_row_json") or "{}")
		for k in d0.keys():
			if k not in orig_headers:
				orig_headers.append(k)

	headers = ["Dòng Excel", *orig_headers, "Mã lỗi", "Hướng dẫn sửa"]
	exported_count = 0

	if fmt == "csv":
		buf = io.StringIO()
		writer = csv.writer(buf)
		writer.writerow([neutralize_spreadsheet_text(h) for h in headers])
		for chunk in _iter_import_error_row_batches(batch_id, chunk_size=500):
			for er in chunk:
				raw_d = json.loads(er.get("raw_row_json") or "{}")
				writer.writerow(
					[
						int(er["row_number"]),
						*[neutralize_spreadsheet_text(raw_d.get(h, "")) for h in orig_headers],
						neutralize_spreadsheet_text(er.get("error_code") or ""),
						neutralize_spreadsheet_text(er.get("error_message") or ""),
					]
				)
				exported_count += 1
		payload_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
		ext = "csv"
		mime = "text/csv; charset=utf-8"
	else:
		import openpyxl
		from openpyxl.cell import WriteOnlyCell

		wb = openpyxl.Workbook(write_only=True)
		ws = wb.create_sheet(title="Dong_Loi")
		hdr_cells = []
		for h in headers:
			c = WriteOnlyCell(ws, value=neutralize_spreadsheet_text(h))
			c.data_type = "s"
			hdr_cells.append(c)
		ws.append(hdr_cells)
		for chunk in _iter_import_error_row_batches(batch_id, chunk_size=500):
			for er in chunk:
				raw_d = json.loads(er.get("raw_row_json") or "{}")
				row_cells = [WriteOnlyCell(ws, value=int(er["row_number"]))]
				for h in orig_headers:
					c = WriteOnlyCell(ws, value=neutralize_spreadsheet_text(raw_d.get(h, "")))
					c.data_type = "s"
					row_cells.append(c)
				for tail_val in (er.get("error_code") or "", er.get("error_message") or ""):
					c = WriteOnlyCell(ws, value=neutralize_spreadsheet_text(tail_val))
					c.data_type = "s"
					row_cells.append(c)
				ws.append(row_cells)
				exported_count += 1
		bio = io.BytesIO()
		wb.save(bio)
		payload_bytes = bio.getvalue()
		ext = "xlsx"
		mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

	# Record export audit row in CSKH Export Job (`§3.4`, `NT19`)
	from crm_cskh.p3_models import authorized_export_write

	now_dt = now_datetime()
	with authorized_export_write():
		file_doc = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": f"import-errors-{batch_id}.{ext}",
				"is_private": 1,
				"folder": "Home/Attachments",
				"content": payload_bytes,
			}
		).insert(ignore_permissions=True)
		frappe.db.set_value("File", file_doc.name, "owner", "Administrator", update_modified=False)

		today_str = now_dt.strftime("%Y-%m-%d")
		job_doc = frappe.get_doc(
			{
				"doctype": "CSKH Export Job",
				"report_type": "marketing_import_errors",
				"period_type": "custom",
				"period_key": today_str,
				"from_date": today_str,
				"to_date": today_str,
				"scope_type": "employee"
				if role_profile == "self"
				else ("team" if role_profile == "team" else "company"),
				"scope_id": user,
				"export_format": ext,
				"includes_pii": 1,
				"requested_by": user,
				"status": "completed",
				"row_count": exported_count,
				"requested_at": now_dt,
				"completed_at": now_dt,
				"expires_at": frappe.utils.add_to_date(now_dt, hours=1),
				"file_doc": file_doc.name,
				"file_url": file_doc.get("file_url") or f"/private/files/import-errors-{batch_id}.{ext}",
				"filter_payload_json": json.dumps({"batch_id": batch_id}, ensure_ascii=False),
			}
		).insert(ignore_permissions=True)

	return {
		"job_id": job_doc.name,
		"batch_id": batch_id,
		"export_format": ext,
		"mime_type": mime,
		"row_count": exported_count,
		"file_name": f"import-errors-{batch_id}.{ext}",
		"content": payload_bytes,
		"content_bytes": payload_bytes,
		"summary_total_errors": detail["reconciliation"]["error"],
	}


def rollback_untouched_batch_records(
	batch_id: str, *, reason: str, actor: str | None = None
) -> dict[str, object]:
	"""Manager-only controlled rollback of newly created cycles/workers that have zero downstream activity (`§6.5`)."""
	user, role_profile = require_marketing_import_actor(actor)
	if role_profile not in ("system", "team"):
		raise Forbidden(
			"Chỉ Quản lý hoặc Quản trị viên mới được hủy các bản ghi mới chưa phát sinh nghiệp vụ của lô nhập."
		)
	clean_reason = str(reason or "").strip()
	if len(clean_reason) < 5:
		raise P1Error(
			"Bắt buộc nhập lý do hủy lô nhập (tối thiểu 5 ký tự).", code="NOTE_REQUIRED", http_status=422
		)

	b = frappe.get_doc("CSKH Import Batch", batch_id)
	if role_profile == "team" and b.owner not in ({user} | _get_authorized_team_users(user, role_profile)):
		raise Forbidden("Lô nhập nằm ngoài phạm vi nhóm quản lý của bạn.")

	wi_rows = frappe.db.sql(
		"""
		select `name`, `lead`, `attempt_count`, `status`, `assigned_to`
		from `tabCSKH Work Item`
		where `import_batch` = %s
		for update
		""",
		(batch_id,),
		as_dict=True,
	)
	revoked_cycles: list[str] = []
	skipped_touched_cycles: list[str] = []

	for wi in wi_rows or []:
		wi_name = str(wi["name"])
		has_downstream = (
			cint(wi.get("attempt_count")) > 0
			or frappe.db.exists("CSKH Interview Appointment", {"work_item": wi_name})
			or frappe.db.exists("CSKH Joining Appointment", {"work_item": wi_name})
			or frappe.db.exists("CSKH Placement", {"work_item": wi_name})
		)
		if has_downstream or wi.get("status") not in ACTIVE_WORK_ITEM_STATES:
			skipped_touched_cycles.append(wi_name)
			continue

		frappe.db.set_value(
			"CSKH Work Item",
			wi_name,
			{
				"status": "revoked",
				"assigned_to": None,
				"active_lead_lock": None,
				"completion_reason": f"Hủy lô nhập {batch_id}: {clean_reason}",
			},
			update_modified=False,
		)
		frappe.db.sql("delete from `tabCSKH Active Claim` where `work_item` = %s", (wi_name,))
		if wi.get("assigned_to"):
			ownership._sync_lead_owner(wi["lead"], None)
			ownership._cancel_stale_lead_todos(wi["lead"], keep_user=None)
			ownership._sync_docshares(wi["lead"], [])
		revoked_cycles.append(wi_name)

	with authorized_v6_write():
		frappe.get_doc(
			{
				"doctype": "CSKH Audit Event",
				"entity_type": "CSKH Import Batch",
				"entity_name": batch_id,
				"event_type": "import_batch_untouched_rollback",
				"actor": user,
				"occurred_at": now_datetime(),
				"reason": clean_reason,
				"before_json": json.dumps({"total_cycles": len(wi_rows or [])}),
				"after_json": json.dumps(
					{"revoked_cycles": revoked_cycles, "preserved_touched_cycles": skipped_touched_cycles}
				),
			}
		).insert(ignore_permissions=True)

	return {
		"batch_id": batch_id,
		"revoked_untouched_cycles_count": len(revoked_cycles),
		"preserved_touched_cycles_count": len(skipped_touched_cycles),
		"revoked_cycles": revoked_cycles,
		"preserved_touched_cycles": skipped_touched_cycles,
	}


def list_phone_conflicts(
	*,
	status: str = "pending",
	import_batch: str | None = None,
	page: int = 1,
	page_size: int = 20,
	actor: str | None = None,
) -> dict[str, object]:
	user, role_profile = require_marketing_import_actor(actor)
	if role_profile not in ("system", "team"):
		raise Forbidden("Chỉ Quản lý hoặc Quản trị viên mới được xử lý hàng chờ xung đột số điện thoại.")

	where = ["1=1"]
	params: list[object] = []
	if status and status != "all":
		where.append("pc.`status` = %s")
		params.append(status)
	if import_batch:
		where.append("pc.`import_batch` = %s")
		params.append(import_batch)
	if role_profile == "team":
		allowed = sorted(_get_authorized_team_users(user, role_profile) | {user})
		placeholders = ", ".join(["%s"] * len(allowed))
		where.append(f"pc.`requested_by` in ({placeholders})")
		params.extend(allowed)

	where_sql = " and ".join(where)
	total = cint(
		frappe.db.sql(
			f"select count(*) as c from `tabCSKH Phone Conflict` pc where {where_sql}",
			tuple(params),
			as_dict=True,
		)[0]["c"]
	)
	offset = max(0, (max(1, page) - 1) * page_size)
	rows = frappe.db.sql(
		f"""
		select pc.`name`, pc.`import_batch`, pc.`row_number`, pc.`raw_phone`, pc.`normalized_phone`,
		       pc.`incoming_name`, pc.`incoming_birth_year`, pc.`existing_lead`, pc.`conflict_reason`,
		       pc.`status`, pc.`source_group`, pc.`campaign`, pc.`requested_by`, pc.`resolved_by`,
		       pc.`resolved_at`, pc.`resolution_reason`, l.`lead_name` as existing_lead_name,
		       l.`cskh_birth_year` as existing_birth_year
		from `tabCSKH Phone Conflict` pc
		left join `tabCRM Lead` l on l.`name` = pc.`existing_lead`
		where {where_sql}
		order by pc.`creation` desc
		limit %s offset %s
		""",
		(*params, page_size, offset),
		as_dict=True,
	)
	for r in rows:
		r["national_phone"] = to_national_vn_phone(r.get("normalized_phone"))
	return {"items": rows, "total": total, "page": page, "page_size": page_size}


def resolve_phone_conflict(
	conflict_id: str,
	*,
	resolution_action: str,
	reason: str,
	open_cycle: bool = False,
	assigned_to: str | None = None,
	actor: str | None = None,
) -> dict[str, object]:
	"""Resolve a same-phone different-identity conflict (`link_existing | create_shared_phone_worker | reject`, §6.4)."""
	user, role_profile = require_marketing_import_actor(actor)
	if role_profile not in ("system", "team"):
		raise Forbidden("Chỉ Quản lý hoặc Quản trị viên mới được duyệt xử lý xung đột số điện thoại.")
	clean_reason = str(reason or "").strip()
	if len(clean_reason) < 5:
		raise P1Error(
			"Bắt buộc ghi rõ lý do xử lý xung đột SĐT (tối thiểu 5 ký tự).",
			code="NOTE_REQUIRED",
			http_status=422,
		)
	if resolution_action not in ("link_existing", "create_shared_phone_worker", "reject"):
		raise InvalidRequest("Hành động xử lý xung đột không hợp lệ.")

	locked = frappe.db.sql(
		"select `name`, `status`, `requested_by` from `tabCSKH Phone Conflict` where `name` = %s for update",
		(conflict_id,),
		as_dict=True,
	)
	if not locked:
		raise NotFound("Không tìm thấy bản ghi xung đột SĐT.")
	if role_profile == "team" and locked[0].get("requested_by") not in (
		_get_authorized_team_users(user, role_profile) | {user}
	):
		raise Forbidden("Bản ghi xung đột nằm ngoài phạm vi nhóm quản lý của bạn.")
	if locked[0]["status"] != "pending":
		raise Conflict("Xung đột SĐT này đã được xử lý trước đó.")

	conf = frappe.get_doc("CSKH Phone Conflict", conflict_id)
	resolved_lead: str | None = None
	resolved_wi: str | None = None
	new_status = "rejected"

	if assigned_to:
		_, valid_targets = _validate_assignment_plan(
			actor=user,
			role_profile=role_profile,
			assignment_mode="explicit_user",
			assignment_targets=[assigned_to],
		)
		assigned_to = valid_targets[0]

	extra = json.loads(conf.incoming_payload_json or "{}")
	conf_binding = lead_sources.resolve_source_binding(
		raw_source_group=conf.source_group or "other",
		raw_source_detail=(extra.get("row_source_detail") or extra.get("row_source_text")),
		default_group=conf.source_group or "other",
		fallback_detail_if_empty=conf.source_group or "other",
		strict_group=False,
	)
	conf_src_group = str(conf_binding["source_group"])
	conf_src_detail = str(conf_binding["source_detail"] or conf_src_group)

	if resolution_action == "link_existing":
		new_status = "linked_existing"
		resolved_lead = conf.existing_lead
		if open_cycle:
			camp_id = _validate_optional_campaign(conf.campaign)
			resolved_wi = _open_care_cycle_in_tx(
				lead_id=resolved_lead,
				campaign_id=camp_id,
				source_group=conf_src_group,
				source_type="company_assigned",
				acquisition_channel=conf_src_detail,
				referrer=conf.referrer,
				import_batch=conf.import_batch,
				assignee=assigned_to,
				actor=user,
				reopen_reason_type="resigned_recare",
			)
	elif resolution_action == "create_shared_phone_worker":
		# Manager-authorized shared-phone identity creation (e.g. spouses/siblings sharing one phone — Plan §4.1, §6.4)
		new_status = "created_shared_phone_worker"
		lead_src_link = conf_binding["lead_source_link"] or _ensure_lead_source_link(conf_src_detail)
		new_lead = frappe.get_doc(
			{
				"doctype": "CRM Lead",
				"first_name": conf.incoming_name,
				"lead_name": conf.incoming_name,
				"mobile_no": conf.normalized_phone,
				"source": lead_src_link,
				"cskh_is_placeholder_name": 0,
				"cskh_birth_year": cint(conf.incoming_birth_year) or None,
				"cskh_raw_phone_initial": conf.raw_phone,
				"cskh_initial_source_group": conf_src_group,
				"cskh_initial_source_detail": conf_src_detail,
				"cskh_initial_referrer": conf.referrer or None,
			}
		).insert(ignore_permissions=True)
		resolved_lead = str(new_lead.name)
		if frappe.db.has_column("CRM Lead", "cskh_worker_code"):
			frappe.db.set_value(
				"CRM Lead", resolved_lead, "cskh_worker_code", f"WKR-{resolved_lead}", update_modified=False
			)
		_record_worker_phones(
			lead_id=resolved_lead,
			primary_raw=conf.raw_phone,
			primary_canonical=conf.normalized_phone,
			secondary_raw=None,
			secondary_canonical=None,
			actor=user,
			allow_shared=True,
			shared_reason=clean_reason,
		)
		if open_cycle or assigned_to:
			camp_id = _validate_optional_campaign(conf.campaign)
			resolved_wi = _open_care_cycle_in_tx(
				lead_id=resolved_lead,
				campaign_id=camp_id,
				source_group=conf_src_group,
				source_type="company_assigned",
				acquisition_channel=conf_src_detail,
				referrer=conf.referrer,
				import_batch=conf.import_batch,
				assignee=assigned_to,
				actor=user,
				reopen_reason_type="new_intake",
				target_factory=str(extra.get("target_factory") or ""),
				target_industrial_zone=str(extra.get("target_industrial_zone") or ""),
			)

	now_dt = now_datetime()
	with authorized_v6_write():
		frappe.db.set_value(
			"CSKH Phone Conflict",
			conflict_id,
			{
				"status": new_status,
				"resolved_by": user,
				"resolved_at": now_dt,
				"resolution_reason": clean_reason,
				"resolved_lead": resolved_lead,
				"resolved_work_item": resolved_wi,
			},
			update_modified=False,
		)
		frappe.get_doc(
			{
				"doctype": "CSKH Audit Event",
				"entity_type": "CSKH Phone Conflict",
				"entity_name": conflict_id,
				"lead": resolved_lead or conf.existing_lead,
				"work_item": resolved_wi,
				"event_type": "conflict_resolved",
				"actor": user,
				"occurred_at": now_dt,
				"reason": clean_reason,
				"before_json": json.dumps({"status": "pending", "existing_lead": conf.existing_lead}),
				"after_json": json.dumps(
					{"status": new_status, "resolved_lead": resolved_lead, "resolved_work_item": resolved_wi}
				),
			}
		).insert(ignore_permissions=True)

	return {
		"conflict_id": conflict_id,
		"status": new_status,
		"resolved_lead": resolved_lead,
		"resolved_work_item": resolved_wi,
	}

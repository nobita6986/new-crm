"""Deterministic barrier-synchronized regression suite for `F-P3-SF-01` (epoch/rev/gen TOCTOU race).

Proves with zero `sleep` / timing heuristics that `(clear_rev, site_epoch_rev, gen_val, epochs)` is
captured atomically inside a single `_EPOCH_LOCK` critical section across:
  1. `_get_current_epochs` when a sibling thread bumps a domain epoch right after `_sync_site_epochs`
     releases `_EPOCH_LOCK` (preventing a torn `(NEW_site_rev, OLD_epochs)` tuple from poisoning
     `frappe.local._cskh_req_epochs` and serving stale singleflight values).
  2. `_force_fresh_domains_epoch_tuple` when a sibling thread observes a Redis `FLUSHALL` generation
     rotation + domain bump right after `_sync_site_epochs` releases `_EPOCH_LOCK` (preventing a
     chimeric `(NEW_gen << 32) + OLD_epoch` return value and poisoned thread-local cache).
  3. `_get_current_epochs` when a sibling thread executes `clear_all_local_caches()` + domain bump
     at the lock-exit boundary (preventing `(NEW_clear_rev, NEW_site_rev, OLD_epochs)` poisoning).
  4. Mid-Redis-I/O `FLUSHALL` generation advance and `clear_all_local_caches()` fallback non-resurrection.
"""

from __future__ import annotations

import contextlib
import os
import sys
import threading
import types
import unittest
from unittest import mock

_APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _APP_ROOT not in sys.path:
	sys.path.insert(0, _APP_ROOT)


class _FallbackFlagsDict(dict):
	"""`frappe._dict`-compatible mapping returning `None` on missing attribute lookup (never `AttributeError`)."""

	def __getattr__(self, name: str):
		return self.get(name)

	def __setattr__(self, name: str, value: object) -> None:
		self[name] = value

	def __delattr__(self, name: str) -> None:
		self.pop(name, None)


try:
	import frappe  # type: ignore
except ImportError:
	frappe = types.ModuleType("frappe")  # type: ignore[assignment]
	sys.modules["frappe"] = frappe

if not hasattr(frappe, "local"):
	frappe.local = threading.local()  # type: ignore[attr-defined]
if not hasattr(frappe, "flags"):
	frappe.flags = _FallbackFlagsDict(in_test=True, cskh_force_runtime_cache=True)  # type: ignore[attr-defined]

from crm_cskh.services import runtime_cache

_MISSING = object()
_TRACKED_LOCAL_ATTRS = (
	"site",
	"flags",
	"_cskh_req_epochs",
	"_cskh_pending_epoch_bumps",
	"_cskh_orm_hook_depth",
)


def _make_frappe_compatible_flags(**overrides: object):
	dict_cls = getattr(frappe, "_dict", _FallbackFlagsDict)
	flags_obj = dict_cls()
	flags_obj.update(overrides)
	return flags_obj


@contextlib.contextmanager
def isolated_frappe_local_and_cache_state(
	*,
	site: str | None = "test.localhost",
	clear_global_caches: bool = True,
):
	"""Isolate and deterministically restore `frappe.local.site`, `flags`, and request cache snapshots (`F-P3-SF-FLAGS-01`).

	Restores exact original `frappe.local.flags` object identity and dictionary contents even when an
	assertion fails or a test overwrites `frappe.local.flags` / `frappe.local.site` / `_cskh_req_epochs`.
	"""
	local_obj = getattr(frappe, "local", None)
	saved_local: dict[str, tuple[bool, object]] = {}
	orig_flags_items: dict[object, object] | None = None

	if local_obj is not None:
		for attr in _TRACKED_LOCAL_ATTRS:
			try:
				val = getattr(local_obj, attr)
				saved_local[attr] = (True, val)
			except AttributeError:
				saved_local[attr] = (False, _MISSING)
		if saved_local["flags"][0] and isinstance(saved_local["flags"][1], dict):
			orig_flags_items = dict(saved_local["flags"][1])

	orig_site_val = saved_local.get("site", (False, _MISSING))[1] if local_obj is not None else _MISSING

	try:
		if local_obj is not None:
			if site is not None:
				local_obj.site = site
			base_flags = dict(orig_flags_items) if orig_flags_items is not None else {}
			base_flags["in_test"] = True
			base_flags["cskh_force_runtime_cache"] = True
			local_obj.flags = _make_frappe_compatible_flags(**base_flags)
			local_obj._cskh_req_epochs = None
			local_obj._cskh_pending_epoch_bumps = None
			local_obj._cskh_orm_hook_depth = 0
		yield
	finally:
		if clear_global_caches:
			runtime_cache.clear_all_local_caches()
			if site is not None and site != orig_site_val:
				with runtime_cache._EPOCH_LOCK:
					runtime_cache._SITE_EPOCHS.pop(site, None)
					runtime_cache._SITE_GENS.pop(site, None)
					runtime_cache._SITE_EPOCH_REV.pop(site, None)
		if local_obj is not None:
			for attr in _TRACKED_LOCAL_ATTRS:
				had_attr, orig_val = saved_local.get(attr, (False, _MISSING))
				if had_attr:
					if attr == "flags" and orig_flags_items is not None and isinstance(orig_val, dict):
						orig_val.clear()
						orig_val.update(orig_flags_items)
					setattr(local_obj, attr, orig_val)
				else:
					try:
						delattr(local_obj, attr)
					except AttributeError:
						pass


class _HookedRLock:
	"""Transparent `RLock` proxy firing a deterministic barrier on the N-th top-level exit of `target_tid`."""

	def __init__(
		self,
		real_lock,
		*,
		target_tid_box: list[int],
		trigger_on_exit_num: int,
		on_exit_released,
	) -> None:
		self._real = real_lock
		self._target_tid_box = target_tid_box
		self._trigger_on_exit_num = trigger_on_exit_num
		self._on_exit_released = on_exit_released
		self._depth_by_tid: dict[int, int] = {}
		self._exit_count = 0
		self._fired = False

	def acquire(self, blocking: bool = True, timeout: float = -1):
		ok = self._real.acquire(blocking, timeout) if timeout != -1 else self._real.acquire(blocking)
		if ok:
			tid = threading.get_ident()
			self._depth_by_tid[tid] = self._depth_by_tid.get(tid, 0) + 1
		return ok

	def release(self) -> None:
		tid = threading.get_ident()
		depth = self._depth_by_tid.get(tid, 1) - 1
		if depth <= 0:
			self._depth_by_tid.pop(tid, None)
		else:
			self._depth_by_tid[tid] = depth
		self._real.release()
		if depth <= 0 and not self._fired and self._target_tid_box and tid == self._target_tid_box[0]:
			self._exit_count += 1
			if self._exit_count == self._trigger_on_exit_num:
				self._fired = True
				self._on_exit_released()

	def __enter__(self):
		self.acquire()
		return self

	def __exit__(self, exc_type, exc_val, exc_tb):
		self.release()
		return False


class _InMemoryEpochCacheBackend:
	"""Thread-safe dict-value cache backend matching `frappe.cache()` contract when Redis client is absent."""

	def __init__(self) -> None:
		self._lock = threading.Lock()
		self._kv: dict[str, object] = {}

	def make_key(self, key: str) -> str:
		return f"test_site|{key}"

	def get_value(self, key: str):
		with self._lock:
			val = self._kv.get(key)
			return dict(val) if isinstance(val, dict) else val

	def set_value(self, key: str, val: object) -> None:
		with self._lock:
			self._kv[key] = dict(val) if isinstance(val, dict) else val

	def flushall_simulate(self) -> None:
		with self._lock:
			self._kv.clear()


class _FakeRedisHashBackend:
	"""Thread-safe `redis.Redis`-compatible hash/string stub testing the production `hgetall`/`hincrby` branch."""

	def __init__(self) -> None:
		self._lock = threading.Lock()
		self._hashes: dict[str, dict[bytes, bytes]] = {}
		self._strings: dict[str, bytes] = {}
		self.on_hgetall_hook = None

	def make_key(self, key: str) -> str:
		return f"test_site|{key}"

	def flushall_simulate(self) -> None:
		with self._lock:
			self._hashes.clear()
			self._strings.clear()

	@staticmethod
	def hget(self_obj, rkey: str, field: str):
		with self_obj._lock:
			return self_obj._hashes.get(rkey, {}).get(field.encode("utf-8"))

	@staticmethod
	def hsetnx(self_obj, rkey: str, field: str, val: str) -> int:
		fb = field.encode("utf-8")
		vb = str(val).encode("utf-8")
		with self_obj._lock:
			h = self_obj._hashes.setdefault(rkey, {})
			if fb in h:
				return 0
			h[fb] = vb
			return 1

	@staticmethod
	def hgetall(self_obj, rkey: str) -> dict[bytes, bytes]:
		with self_obj._lock:
			snap = dict(self_obj._hashes.get(rkey, {}))
		if self_obj.on_hgetall_hook is not None:
			self_obj.on_hgetall_hook()
		return snap

	@staticmethod
	def hincrby(self_obj, rkey: str, field: str, amount: int) -> int:
		fb = field.encode("utf-8")
		with self_obj._lock:
			h = self_obj._hashes.setdefault(rkey, {})
			cur = int(h.get(fb, b"0").decode("utf-8"))
			nxt = cur + int(amount)
			h[fb] = str(nxt).encode("utf-8")
			return nxt

	@staticmethod
	def get(self_obj, rkey: str):
		with self_obj._lock:
			return self_obj._strings.get(rkey)

	@staticmethod
	def set(self_obj, rkey: str, val, px: int | None = None, nx: bool = False):
		vb = val if isinstance(val, bytes) else str(val).encode("utf-8")
		with self_obj._lock:
			if nx and rkey in self_obj._strings:
				return None
			self_obj._strings[rkey] = vb
			return True

	@staticmethod
	def exists(self_obj, rkey: str) -> int:
		with self_obj._lock:
			return 1 if rkey in self_obj._strings else 0

	@staticmethod
	def delete(self_obj, rkey: str) -> int:
		with self_obj._lock:
			existed = int(rkey in self_obj._strings or rkey in self_obj._hashes)
			self_obj._strings.pop(rkey, None)
			self_obj._hashes.pop(rkey, None)
			return existed

	@staticmethod
	def eval(self_obj, _script: str, _numkeys: int, rkey: str, expected_tok: str) -> int:
		eb = expected_tok.encode("utf-8")
		with self_obj._lock:
			if self_obj._strings.get(rkey) == eb:
				del self_obj._strings[rkey]
				return 1
			return 0


def run_deterministic_toctou_barrier_assertions(
	tc: unittest.TestCase,
	*,
	init_sibling_thread=None,
	cleanup_sibling_thread=None,
	flush_epoch_backend=None,
) -> None:
	"""Execute all deterministic `F-P3-SF-01` TOCTOU barrier checks against `runtime_cache`.

	Works identically against live Frappe + Redis (`TestP3G18DrilldownOptimization`) and against the
	standalone `_InMemoryEpochCacheBackend` unit harness, restoring `frappe.local` state even on failure.
	"""
	with isolated_frappe_local_and_cache_state(site=None, clear_global_caches=False):
		_run_deterministic_toctou_barrier_assertions_body(
			tc,
			init_sibling_thread=init_sibling_thread,
			cleanup_sibling_thread=cleanup_sibling_thread,
			flush_epoch_backend=flush_epoch_backend,
		)


def _run_deterministic_toctou_barrier_assertions_body(
	tc: unittest.TestCase,
	*,
	init_sibling_thread=None,
	cleanup_sibling_thread=None,
	flush_epoch_backend=None,
) -> None:
	domain = runtime_cache.DOMAIN_DIRTY_SCOPE
	real_epoch_lock = runtime_cache._EPOCH_LOCK

	# ------------------------------------------------------------------
	# Case 1: Sibling `bump_cache_domain` right after `_sync_site_epochs` releases `_EPOCH_LOCK`
	# ------------------------------------------------------------------
	runtime_cache.clear_all_local_caches()
	scope_1 = ("f_p3_sf_01_case1", os.urandom(6).hex())
	v_init = runtime_cache.get_coalesced_drilldown_count(
		scope_1, lambda: 11111, lock_ttl_ms=3000, wait_timeout_ms=2000
	)
	tc.assertEqual(v_init, 11111)

	# Force fresh request entry on Thread A so `_get_current_epochs` runs `_sync_site_epochs(..., force=True)`
	if getattr(frappe, "local", None) is not None:
		frappe.local._cskh_req_epochs = None

	lock_released_1 = threading.Event()
	resume_a_1 = threading.Event()
	sib_err_1: list[BaseException] = []
	tid_box_1 = [threading.get_ident()]

	def _pause_a_1() -> None:
		lock_released_1.set()
		tc.assertTrue(resume_a_1.wait(timeout=5.0), "Timed out waiting for sibling bump in Case 1")

	def _sibling_1() -> None:
		try:
			if init_sibling_thread is not None:
				init_sibling_thread()
			tc.assertTrue(lock_released_1.wait(timeout=5.0), "Timed out waiting for Thread A lock exit")
			runtime_cache.bump_cache_domain(domain)
			warmed = runtime_cache.get_coalesced_drilldown_count(
				scope_1, lambda: 55555, lock_ttl_ms=3000, wait_timeout_ms=2000
			)
			tc.assertEqual(warmed, 55555)
		except BaseException as exc:
			sib_err_1.append(exc)
		finally:
			resume_a_1.set()
			if cleanup_sibling_thread is not None:
				cleanup_sibling_thread()

	hook_1 = _HookedRLock(
		real_epoch_lock,
		target_tid_box=tid_box_1,
		trigger_on_exit_num=2,
		on_exit_released=_pause_a_1,
	)
	t_sib_1 = threading.Thread(target=_sibling_1)
	t_sib_1.start()
	with mock.patch.object(runtime_cache, "_EPOCH_LOCK", hook_1):
		_ = runtime_cache.get_domain_epoch(domain)
	t_sib_1.join(timeout=5.0)
	if sib_err_1:
		raise sib_err_1[0]
	tc.assertTrue(hook_1._fired, "Case 1 barrier must fire deterministically")

	# Thread A's `_cskh_req_epochs` MUST NOT have paired sibling's new `site_rev` with Thread A's old `epochs`!
	v_after_1 = runtime_cache.get_coalesced_drilldown_count(
		scope_1, lambda: 99999, lock_ttl_ms=3000, wait_timeout_ms=2000
	)
	tc.assertEqual(v_after_1, 55555)

	# ------------------------------------------------------------------
	# Case 2: Sibling `FLUSHALL` generation rotation + bump at `_force_fresh_domains_epoch_tuple` boundary
	# ------------------------------------------------------------------
	if flush_epoch_backend is not None:
		runtime_cache.clear_all_local_caches()
		pre_ep_2 = runtime_cache.get_domain_epoch(domain)
		pre_gen_2 = pre_ep_2 >> 32
		pre_low_2 = pre_ep_2 & 0xFFFFFFFF

		lock_released_2 = threading.Event()
		resume_a_2 = threading.Event()
		sib_ep_2: list[int] = []
		sib_err_2: list[BaseException] = []
		tid_box_2 = [threading.get_ident()]

		def _pause_a_2() -> None:
			lock_released_2.set()
			tc.assertTrue(resume_a_2.wait(timeout=5.0), "Timed out waiting for sibling flush in Case 2")

		def _sibling_2() -> None:
			try:
				if init_sibling_thread is not None:
					init_sibling_thread()
				tc.assertTrue(lock_released_2.wait(timeout=5.0))
				flush_epoch_backend()
				# Ensure bump advances low counter past `pre_low_2 + 1` so chimeric `(G2, pre_low_2)` is distinct
				for _ in range(int(pre_low_2) + 2):
					runtime_cache.bump_cache_domain(domain)
				sib_ep_2.append(runtime_cache.get_domain_epoch(domain))
			except BaseException as exc:
				sib_err_2.append(exc)
			finally:
				resume_a_2.set()
				if cleanup_sibling_thread is not None:
					cleanup_sibling_thread()

		hook_2 = _HookedRLock(
			real_epoch_lock,
			target_tid_box=tid_box_2,
			trigger_on_exit_num=2,
			on_exit_released=_pause_a_2,
		)
		site_name = runtime_cache._current_site()
		t_sib_2 = threading.Thread(target=_sibling_2)
		t_sib_2.start()
		with mock.patch.object(runtime_cache, "_EPOCH_LOCK", hook_2):
			tup_2 = runtime_cache._force_fresh_domains_epoch_tuple(site_name, (domain,))
		t_sib_2.join(timeout=5.0)
		if sib_err_2:
			raise sib_err_2[0]
		tc.assertTrue(hook_2._fired, "Case 2 barrier must fire deterministically")
		post_sib_ep = sib_ep_2[0]
		post_gen_2 = post_sib_2_gen = post_sib_ep >> 32
		tc.assertNotEqual(post_sib_2_gen, pre_gen_2)

		# Returned tuple MUST be self-consistent `(pre_gen_2 << 32) + pre_low_2`, NEVER chimeric `(post_gen_2 << 32) + pre_low_2`!
		chimeric_ep = (post_gen_2 << 32) + pre_low_2
		tc.assertNotEqual(tup_2[0], chimeric_ep)
		tc.assertEqual(tup_2[0], pre_ep_2)

		# And Thread A's very next read MUST observe sibling's new `(post_gen_2, new_low)` epoch!
		tc.assertEqual(runtime_cache.get_domain_epoch(domain), post_sib_ep)

	# ------------------------------------------------------------------
	# Case 3: Sibling `clear_all_local_caches()` + bump at `_get_current_epochs` lock-exit boundary
	# ------------------------------------------------------------------
	runtime_cache.clear_all_local_caches()
	_ = runtime_cache.get_domain_epoch(domain)
	if getattr(frappe, "local", None) is not None:
		frappe.local._cskh_req_epochs = None

	lock_released_3 = threading.Event()
	resume_a_3 = threading.Event()
	sib_ep_3: list[int] = []
	sib_err_3: list[BaseException] = []
	tid_box_3 = [threading.get_ident()]

	def _pause_a_3() -> None:
		lock_released_3.set()
		tc.assertTrue(resume_a_3.wait(timeout=5.0))

	def _sibling_3() -> None:
		try:
			if init_sibling_thread is not None:
				init_sibling_thread()
			tc.assertTrue(lock_released_3.wait(timeout=5.0))
			runtime_cache.clear_all_local_caches()
			runtime_cache.bump_cache_domain(domain)
			sib_ep_3.append(runtime_cache.get_domain_epoch(domain))
		except BaseException as exc:
			sib_err_3.append(exc)
		finally:
			resume_a_3.set()
			if cleanup_sibling_thread is not None:
				cleanup_sibling_thread()

	hook_3 = _HookedRLock(
		real_epoch_lock,
		target_tid_box=tid_box_3,
		trigger_on_exit_num=2,
		on_exit_released=_pause_a_3,
	)
	t_sib_3 = threading.Thread(target=_sibling_3)
	t_sib_3.start()
	with mock.patch.object(runtime_cache, "_EPOCH_LOCK", hook_3):
		_ = runtime_cache.get_domain_epoch(domain)
	t_sib_3.join(timeout=5.0)
	if sib_err_3:
		raise sib_err_3[0]
	tc.assertTrue(hook_3._fired, "Case 3 barrier must fire deterministically")
	tc.assertEqual(runtime_cache.get_domain_epoch(domain), sib_ep_3[0])

	# ------------------------------------------------------------------
	# Case 4: `_sync_site_epochs_snapshot` fallback (`redis_ok=False`) when a sibling thread rotated
	# `_SITE_GENS[site]` (`G1 -> G2`) WITHOUT incrementing `_GLOBAL_CLEAR_REV`:
	# Fallback MUST discard `cached[1]` from superseded `G1` and return ONLY `G2`'s epochs!
	# ------------------------------------------------------------------
	if flush_epoch_backend is not None:
		runtime_cache.clear_all_local_caches()
		for _ in range(5):
			runtime_cache.bump_cache_domain(domain)
		g1_ep = runtime_cache.get_domain_epoch(domain)
		g1_gen = g1_ep >> 32
		g1_low = g1_ep & 0xFFFFFFFF
		tc.assertGreaterEqual(g1_low, 5)
		clear_rev_before = runtime_cache._GLOBAL_CLEAR_REV

		if getattr(frappe, "local", None) is not None:
			frappe.local._cskh_req_epochs = None

		orig_resolve = runtime_cache._resolve_redis_wrapper
		tid_a = threading.get_ident()
		entered_fail_io = threading.Event()
		sib_gen_rotated = threading.Event()
		sib_g2_box: list[int] = []
		sib_err_4: list[BaseException] = []

		def _selective_failing_resolve():
			if threading.get_ident() == tid_a and not entered_fail_io.is_set():
				entered_fail_io.set()
				tc.assertTrue(
					sib_gen_rotated.wait(timeout=5.0),
					"Timed out waiting for sibling generation rotation in Case 4",
				)
				raise ConnectionError("Simulated Redis read failure on Thread A after G1->G2 rotation")
			return orig_resolve()

		def _sibling_4() -> None:
			try:
				if init_sibling_thread is not None:
					init_sibling_thread()
				tc.assertTrue(entered_fail_io.wait(timeout=5.0))
				# Flush Redis epoch hash WITHOUT calling `clear_all_local_caches()` (`_GLOBAL_CLEAR_REV` unchanged!)
				flush_epoch_backend()
				runtime_cache.bump_cache_domain(domain)
				sib_g2_box.append(runtime_cache.get_domain_epoch(domain))
			except BaseException as exc:
				sib_err_4.append(exc)
			finally:
				sib_gen_rotated.set()
				if cleanup_sibling_thread is not None:
					cleanup_sibling_thread()

		t_sib_4 = threading.Thread(target=_sibling_4)
		t_sib_4.start()
		with mock.patch.object(
			runtime_cache, "_resolve_redis_wrapper", side_effect=_selective_failing_resolve
		):
			fallback_ep = runtime_cache.get_domain_epoch(domain)
		t_sib_4.join(timeout=5.0)
		if sib_err_4:
			raise sib_err_4[0]

		tc.assertEqual(runtime_cache._GLOBAL_CLEAR_REV, clear_rev_before)
		g2_ep = sib_g2_box[0]
		tc.assertNotEqual(g2_ep >> 32, g1_gen)
		tc.assertEqual(g2_ep & 0xFFFFFFFF, 1)
		tc.assertEqual(
			fallback_ep,
			g2_ep,
			f"Fallback leaked G1 cached epoch (low={fallback_ep & 0xFFFFFFFF}) into new generation G2 (expected low=1)",
		)
		tc.assertEqual(runtime_cache.get_domain_epoch(domain), g2_ep)


class TestRuntimeCacheEpochToctouUnit(unittest.TestCase):
	"""Standalone offline unit harness verifying `F-P3-SF-01` & `F-P3-SF-FLAGS-01` invariants without Docker."""

	def test_epoch_rev_gen_atomic_snapshot_eliminates_toctou_races(self) -> None:
		backend = _InMemoryEpochCacheBackend()

		def _init_sib() -> None:
			frappe.local.site = "test.localhost"
			frappe.local.flags = _make_frappe_compatible_flags(in_test=True, cskh_force_runtime_cache=True)

		def _cleanup_sib() -> None:
			for attr in _TRACKED_LOCAL_ATTRS:
				try:
					delattr(frappe.local, attr)
				except AttributeError:
					pass

		with (
			isolated_frappe_local_and_cache_state(site="test.localhost"),
			mock.patch.object(runtime_cache, "is_runtime_db_cache_active", return_value=True),
			mock.patch.object(runtime_cache, "_current_site", return_value="test.localhost"),
			mock.patch.object(runtime_cache, "_resolve_redis_wrapper", return_value=backend),
		):
			run_deterministic_toctou_barrier_assertions(
				self,
				init_sibling_thread=_init_sib,
				cleanup_sibling_thread=_cleanup_sib,
				flush_epoch_backend=backend.flushall_simulate,
			)

			# Case 5: Failed Redis read after `clear_all_local_caches()` MUST NOT resurrect pre-clear epochs
			runtime_cache.clear_all_local_caches()
			runtime_cache.bump_cache_domain(runtime_cache.DOMAIN_DIRTY_SCOPE)
			backend.flushall_simulate()

			entered_io = threading.Event()
			resume_io = threading.Event()

			def _failing_redis():
				if threading.current_thread() is threading.main_thread() and not entered_io.is_set():
					entered_io.set()
					self.assertTrue(resume_io.wait(timeout=5.0))
					raise ConnectionError("Simulated transient Redis outage")
				return None

			def _clear_during_outage():
				self.assertTrue(entered_io.wait(timeout=5.0))
				runtime_cache.clear_all_local_caches()
				resume_io.set()

			t_clr = threading.Thread(target=_clear_during_outage)
			t_clr.start()
			with mock.patch.object(runtime_cache, "_resolve_redis_wrapper", side_effect=_failing_redis):
				frappe.local._cskh_req_epochs = None
				ep_after_outage = runtime_cache.get_domain_epoch(runtime_cache.DOMAIN_DIRTY_SCOPE)
			t_clr.join(timeout=5.0)
			self.assertEqual(ep_after_outage & 0xFFFFFFFF, 0)

	def test_redis_hash_backend_toctou_and_mid_hgetall_generation_rotation(self) -> None:
		"""Verify the production `redis.Redis` (`hgetall`/`hincrby`) codepath & mid-`hgetall` `FLUSHALL` guard."""
		fake_redis_mod = types.SimpleNamespace(Redis=_FakeRedisHashBackend)
		redis_backend = _FakeRedisHashBackend()

		def _init_sib() -> None:
			frappe.local.site = "test.localhost"
			frappe.local.flags = _make_frappe_compatible_flags(in_test=True, cskh_force_runtime_cache=True)

		def _cleanup_sib() -> None:
			for attr in _TRACKED_LOCAL_ATTRS:
				try:
					delattr(frappe.local, attr)
				except AttributeError:
					pass

		with (
			isolated_frappe_local_and_cache_state(site="test.localhost"),
			mock.patch.object(runtime_cache, "_redis_mod", fake_redis_mod),
			mock.patch.object(runtime_cache, "is_runtime_db_cache_active", return_value=True),
			mock.patch.object(runtime_cache, "_current_site", return_value="test.localhost"),
			mock.patch.object(runtime_cache, "_resolve_redis_wrapper", return_value=redis_backend),
		):
			run_deterministic_toctou_barrier_assertions(
				self,
				init_sibling_thread=_init_sib,
				cleanup_sibling_thread=_cleanup_sib,
				flush_epoch_backend=redis_backend.flushall_simulate,
			)

			# Mid-`hgetall` `FLUSHALL` rotation: Thread A reads pre-flush `G1` from `hgetall`, then pauses
			# while Sibling Thread B flushes Redis and establishes `G2` + bump; Thread A MUST NOT overwrite `G2`!
			runtime_cache.clear_all_local_caches()
			runtime_cache.bump_cache_domain(runtime_cache.DOMAIN_DIRTY_SCOPE)
			g1_ep = runtime_cache.get_domain_epoch(runtime_cache.DOMAIN_DIRTY_SCOPE)
			g1 = g1_ep >> 32

			mid_hgetall_evt = threading.Event()
			resume_hgetall_evt = threading.Event()
			sib_g2_ep: list[int] = []

			def _hook_once():
				if threading.current_thread() is threading.main_thread() and not mid_hgetall_evt.is_set():
					redis_backend.on_hgetall_hook = None
					mid_hgetall_evt.set()
					self.assertTrue(resume_hgetall_evt.wait(timeout=5.0))

			def _sibling_rotate_gen():
				_init_sib()
				try:
					self.assertTrue(mid_hgetall_evt.wait(timeout=5.0))
					redis_backend.flushall_simulate()
					runtime_cache.bump_cache_domain(runtime_cache.DOMAIN_DIRTY_SCOPE)
					sib_g2_ep.append(runtime_cache.get_domain_epoch(runtime_cache.DOMAIN_DIRTY_SCOPE))
				finally:
					resume_hgetall_evt.set()
					_cleanup_sib()

			redis_backend.on_hgetall_hook = _hook_once
			frappe.local._cskh_req_epochs = None
			t_rot = threading.Thread(target=_sibling_rotate_gen)
			t_rot.start()
			ep_a = runtime_cache.get_domain_epoch(runtime_cache.DOMAIN_DIRTY_SCOPE)
			t_rot.join(timeout=5.0)

			g2_ep = sib_g2_ep[0]
			self.assertNotEqual(g2_ep >> 32, g1)
			self.assertEqual(ep_a, g2_ep)
			self.assertEqual(runtime_cache.get_domain_epoch(runtime_cache.DOMAIN_DIRTY_SCOPE), g2_ep)

	def test_f_p3_sf_flags_01_restores_site_flags_and_request_snapshot_even_on_assertion_failure(
		self,
	) -> None:
		"""F-P3-SF-FLAGS-01: prove `frappe.local.site`, `flags` object identity, and request snapshots are restored even on failure."""
		with isolated_frappe_local_and_cache_state(site=None):
			orig_flags = _make_frappe_compatible_flags(in_test=True, custom_marker="sentinel")
			sentinel_epochs = ("p3-test.localhost", 2, 5, 1, {"dirty_scope": 9})
			sentinel_bumps = {"dirty_scope"}
			frappe.local.site = "p3-test.localhost"
			frappe.local.flags = orig_flags
			frappe.local._cskh_req_epochs = sentinel_epochs
			frappe.local._cskh_pending_epoch_bumps = sentinel_bumps
			frappe.local._cskh_orm_hook_depth = 3

			# 1. Both unit methods preserve exact `orig_flags` identity, contents, site & snapshots
			self.test_epoch_rev_gen_atomic_snapshot_eliminates_toctou_races()
			self.test_redis_hash_backend_toctou_and_mid_hgetall_generation_rotation()

			self.assertIs(frappe.local.flags, orig_flags)
			self.assertEqual(dict(frappe.local.flags), {"in_test": True, "custom_marker": "sentinel"})
			self.assertIsNone(frappe.local.flags.in_migrate)
			self.assertIsNone(frappe.local.flags.current_date)
			self.assertEqual(frappe.local.site, "p3-test.localhost")
			self.assertEqual(frappe.local._cskh_req_epochs, sentinel_epochs)
			self.assertEqual(frappe.local._cskh_pending_epoch_bumps, sentinel_bumps)
			self.assertEqual(frappe.local._cskh_orm_hook_depth, 3)

			# 2. Forced `AssertionError` mid-barrier inside `run_deterministic_toctou_barrier_assertions` STILL restores state!
			class _FailingTestCase(unittest.TestCase):
				def assertEqual(self, first, second, msg=None):
					raise AssertionError("simulated mid-barrier assertion failure")

			fail_tc = _FailingTestCase("runTest")
			backend_fail = _InMemoryEpochCacheBackend()
			with self.assertRaisesRegex(AssertionError, "simulated mid-barrier assertion failure"):
				with (
					mock.patch.object(runtime_cache, "is_runtime_db_cache_active", return_value=True),
					mock.patch.object(runtime_cache, "_current_site", return_value="test.localhost"),
					mock.patch.object(runtime_cache, "_resolve_redis_wrapper", return_value=backend_fail),
				):
					run_deterministic_toctou_barrier_assertions(fail_tc)

			self.assertIs(frappe.local.flags, orig_flags)
			self.assertEqual(dict(frappe.local.flags), {"in_test": True, "custom_marker": "sentinel"})
			self.assertIsNone(frappe.local.flags.in_migrate)
			self.assertIsNone(frappe.local.flags.current_date)
			self.assertEqual(frappe.local.site, "p3-test.localhost")
			self.assertEqual(frappe.local._cskh_req_epochs, sentinel_epochs)
			self.assertEqual(frappe.local._cskh_pending_epoch_bumps, sentinel_bumps)
			self.assertEqual(frappe.local._cskh_orm_hook_depth, 3)

			# 3. Forced `AssertionError` after corrupting `site`, `flags`, and `_cskh_req_epochs` STILL restores everything!
			with self.assertRaisesRegex(AssertionError, "simulated assertion failure"):
				with isolated_frappe_local_and_cache_state(site="test.localhost"):
					frappe.local.site = "corrupted.localhost"
					frappe.local.flags = types.SimpleNamespace(broken=True)
					frappe.local._cskh_req_epochs = ("corrupted", 99, 99, 99, {})
					frappe.local._cskh_pending_epoch_bumps = {"corrupted"}
					frappe.local._cskh_orm_hook_depth = 99
					raise AssertionError("simulated assertion failure")

			self.assertIs(frappe.local.flags, orig_flags)
			self.assertEqual(dict(frappe.local.flags), {"in_test": True, "custom_marker": "sentinel"})
			self.assertIsNone(frappe.local.flags.in_migrate)
			self.assertIsNone(frappe.local.flags.current_date)
			self.assertEqual(frappe.local.site, "p3-test.localhost")
			self.assertEqual(frappe.local._cskh_req_epochs, sentinel_epochs)
			self.assertEqual(frappe.local._cskh_pending_epoch_bumps, sentinel_bumps)
			self.assertEqual(frappe.local._cskh_orm_hook_depth, 3)
			self.assertNotIn("test.localhost", runtime_cache._SITE_EPOCHS)


if __name__ == "__main__":
	unittest.main()

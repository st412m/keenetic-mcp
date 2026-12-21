"""DHCP readers, occupancy and guarded writes, using only fake RCI data."""

import copy
import json
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tools_config as config
import tools_network as network


def ip(last):
    return "192.0.2.%d" % last


def mac(last):
    return "02:00:00:00:00:%02x" % last


def pool(begin=10, end=19):
    return {"range": {"begin": ip(begin), "end": ip(end), "size": end - begin + 1},
            "lease": 25200, "bind": {"interface": "Bridge0"}, "enable": True}


def binding(last, device=None, expires=300, **extra):
    return dict(ip=ip(last), mac=mac(last if device is None else device),
                expires=expires, hostname="test-client", **extra)


def reservation(last, device=None):
    return {"ip": ip(last), "mac": mac(last if device is None else device)}


class FakeRCI(unittest.TestCase):
    def setUp(self):
        self.trees = {
            "ip/dhcp/pool": {"main": pool(), "guest": {"lease": 25200, "enable": True}},
            "show/ip/dhcp/pool": {
                "main": {"network": "192.0.2.1/24", "state": "running", "used": 2},
                "guest": {"network": "0.0.0.0/0", "state": "down", "used": 0,
                          "lease": {"default": "yes", "lease": "25200"}}},
            "show/ip/dhcp/bindings": {"lease": []},
            "ip/dhcp/host": [],
            "show/ip/hotspot": {"host": []},
        }
        self.reads, self.posts = [], []
        self.write_mode = "success"
        for target in ("tools_config._rci_get", "core._rci_get"):
            patcher = mock.patch(target, self.get)
            patcher.start()
            self.addCleanup(patcher.stop)
        for target in ("tools_config.rci", "core.rci", "helpers.rci", "tools_network.rci"):
            patcher = mock.patch(target, self.post)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch("tools_config._save_config", return_value={"ok": True, "verified": True})
        self.save = patcher.start()
        self.addCleanup(patcher.stop)

    def get(self, path, **kwargs):
        self.reads.append(path)
        answer = self.trees[path]
        if isinstance(answer, Exception):
            raise answer
        return json.dumps(answer)

    def post(self, payload, **kwargs):
        if payload == {"show": {"ip": {"hotspot": {}}}}:
            self.reads.append("show/ip/hotspot")
            return {"show": {"ip": {"hotspot": copy.deepcopy(self.trees["show/ip/hotspot"])}}}
        self.posts.append(copy.deepcopy(payload))
        command = payload["ip"]["dhcp"]["pool"]
        entry = self.trees["ip/dhcp/pool"][command["name"]]
        if self.write_mode == "error":
            return {"status": [{"status": "error", "code": "test", "message": "test error"}]}
        if self.write_mode == "noop":
            return {}
        if "range" in command:
            entry["range"] = dict(command["range"], size=123)
        if "lease" in command:
            entry["lease"] = command["lease"]["lease"]
        if self.write_mode == "drop-bind":
            entry.pop("bind", None)
        if self.write_mode == "drop-enable":
            entry.pop("enable", None)
        if self.write_mode == "transport":
            raise OSError("test response lost")
        return {}

    def get_pool(self, **args):
        return json.loads(config.tool_get_dhcp_pool(args))

    def set_pool(self, **args):
        return config.tool_set_dhcp_pool(args)

    def refused(self, args, fragment=None):
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run, args=args):
                result = self.set_pool(**dict(args, dry_run=dry_run))
                self.assertTrue(result.startswith("Refused:"), result)
                if fragment:
                    self.assertIn(fragment, result)
                self.assertEqual(self.posts, [])
                self.save.assert_not_called()


class LeaseTests(FakeRCI):
    def leases(self):
        return json.loads(network.tool_get_dhcp_leases({}))

    def test_inactive_reserved_and_missing_hosts_are_listed_sorted(self):
        self.trees["show/ip/dhcp/bindings"]["lease"] = [
            binding(10, expires="400", name="named"), binding(11, expires=100),
            binding(12, expires="infinity"), binding(13, expires=True),
            binding(14, expires=0), binding(15, expires=-1),
            binding(16, expires="nan"), binding(17, expires="inf")]
        self.trees["ip/dhcp/host"] = [reservation(10)]
        self.trees["show/ip/hotspot"]["host"] = [dict(binding(10), active=False)]
        self.assertEqual(self.leases(), [
            {"name": "test-client", "mac": mac(11), "ip": ip(11), "expires_sec": 100,
             "active": False, "reserved": False},
            {"name": "named", "mac": mac(10), "ip": ip(10), "expires_sec": 400,
             "active": False, "reserved": True}])

    def test_unwrapped_binding_and_reservation_case_insensitive_mac(self):
        self.trees["show/ip/dhcp/bindings"]["lease"] = binding(10, name="")
        self.trees["ip/dhcp/host"] = reservation(99, 10)
        self.trees["ip/dhcp/host"]["mac"] = mac(10).upper()
        self.trees["show/ip/hotspot"]["host"] = [dict(binding(10), active=True)]
        out = self.leases()[0]
        self.assertTrue(out["reserved"])
        self.assertTrue(out["active"])
        self.assertEqual(out["name"], "test-client")

    def test_no_lease_key_is_empty_list(self):
        self.trees["show/ip/dhcp/bindings"] = {}
        self.assertEqual(self.leases(), [])

    def test_read_failure_names_source(self):
        self.trees["show/ip/dhcp/bindings"] = OSError("test failure")
        self.assertIn("show/ip/dhcp/bindings", network.tool_get_dhcp_leases({}))
        self.assertEqual(self.posts, [])


class OccupancyTests(unittest.TestCase):
    def usage(self, begin=10, end=19, reservations=(), bindings=(), hosts=(), own="192.0.2.1"):
        return config._dhcp_occupancy(ip(begin), ip(end), own,
                                      list(reservations), list(bindings), list(hosts))

    def test_distinct_addresses_and_mac_at_another_ip(self):
        out = self.usage(reservations=[reservation(10), reservation(99)],
                         bindings=[binding(10), binding(11, 10), binding(11, 10)])
        self.assertEqual((out["occupied"], out["free"], out["reserved_in_range"],
                          out["leased_without_reservation"]), (2, 8, 1, 1))
        self.assertEqual([x["ip"] for x in out["dynamic_leases"]], [ip(11), ip(11)])
        self.assertEqual(out["idle_reservations"], [{"ip": ip(10), "mac": mac(10), "name": "test-client"}])

    def test_router_address_and_idle_reservations_occupy_pool(self):
        out = self.usage(1, 3, reservations=[reservation(2)])
        self.assertEqual((out["occupied"], out["free"]), (2, 1))
        self.assertEqual(out["free_ranges"], [ip(3)])

    def test_full_and_single_address_pools(self):
        for begin, end in ((10, 10), (10, 12)):
            with self.subTest(begin=begin, end=end):
                out = self.usage(begin, end, reservations=[reservation(i) for i in range(begin, end + 1)])
                self.assertEqual(out["free"], 0)
                self.assertEqual(out["free_ranges"], [])
        self.assertEqual(self.usage(10, 10)["free_ranges"], [ip(10)])

    def test_free_ranges_at_both_edges(self):
        out = self.usage(reservations=[reservation(12), reservation(15)])
        self.assertEqual(out["free_ranges"], [ip(10) + "-" + ip(11),
                                             ip(13) + "-" + ip(14), ip(16) + "-" + ip(19)])

    def test_free_ranges_cap_and_exactly_twenty(self):
        for end, truncated in ((49, False), (51, True)):
            out = self.usage(10, end, reservations=[reservation(i) for i in range(11, end + 1, 2)])
            self.assertEqual(len(out["free_ranges"]), 20)
            self.assertEqual(out.get("free_ranges_truncated", False), truncated)
            self.assertEqual(out["free"], (end - 10 + 1) // 2)

    def test_active_manual_hosts_do_not_reduce_free(self):
        out = self.usage(bindings=[binding(11)], reservations=[reservation(12)],
                         hosts=[dict(binding(i), active=True) for i in (10, 11, 12, 99)])
        self.assertEqual(out["free"], 8)
        self.assertEqual([h["ip"] for h in out["unmanaged_in_range"]], [ip(10)])
        self.assertEqual(out["idle_reservations"], [])
        self.assertTrue(out["dynamic_leases"][0]["active"])

    def test_infinity_bool_nonpositive_not_occupied(self):
        out = self.usage(bindings=[binding(i, expires=e) for i, e in
                                   zip(range(10, 17), ["infinity", True, False, 0, -1, "nan", "inf"])])
        self.assertEqual(out["occupied"], 0)

    def test_slash16_under_one_second(self):
        started = time.monotonic()
        out = config._dhcp_occupancy("198.18.0.0", "198.18.255.255", "198.19.0.1", [], [], [])
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(out["free"], 65536)
        self.assertEqual(out["free_ranges"], ["198.18.0.0-198.18.255.255"])


class PoolReadTests(FakeRCI):
    def test_measured_shape_and_fixed_read_budget(self):
        self.trees["ip/dhcp/pool"]["main"] = pool(33, 120)
        self.trees["show/ip/dhcp/pool"]["main"]["used"] = 35
        self.trees["ip/dhcp/host"] = [reservation(i) for i in range(33, 72)]
        self.trees["show/ip/dhcp/bindings"]["lease"] = [binding(i) for i in range(33, 66)] + [binding(72), binding(73)]
        result = self.get_pool()
        main, guest = result
        self.assertEqual((main["size"], main["occupied"], main["free"], main["router_used"]), (88, 41, 47, 35))
        self.assertNotEqual(main["free"], main["size"] - main["router_used"])
        self.assertEqual(main["interface"], "Bridge0")
        self.assertEqual(main["network"], "192.0.2.1/24")
        self.assertTrue(main["enabled"])
        self.assertEqual(guest, {"name": "guest", "interface": None, "network": None,
                                 "state": "down", "enabled": True, "begin": None,
                                 "end": None, "size": None, "lease_sec": 25200,
                                 "note": "no range configured"})
        self.assertCountEqual(self.reads, self.trees)
        self.assertEqual(self.posts, [])

    def test_named_pool_and_unknown_name(self):
        self.assertEqual([p["name"] for p in self.get_pool(pool="main")], ["main"])
        message = config.tool_get_dhcp_pool({"pool": "missing"})
        self.assertIn("main", message)
        self.assertIn("guest", message)
        self.assertIn("missing", message)

    def test_every_read_failure_is_explicit(self):
        for path in self.trees:
            with self.subTest(path=path):
                original = self.trees[path]
                self.trees[path] = OSError("test failure")
                self.assertIn(path, config.tool_get_dhcp_pool({}))
                self.trees[path] = original

    def test_malformed_and_rci_error_are_not_empty_data(self):
        for path, invalid in (("ip/dhcp/pool", []), ("show/ip/dhcp/pool", {}),
                              ("show/ip/dhcp/bindings", {"status": [{"status": "error"}]}),
                              ("ip/dhcp/host", "bad"), ("show/ip/hotspot", {})):
            with self.subTest(path=path):
                original = self.trees[path]
                self.trees[path] = invalid
                self.assertIn(path, config.tool_get_dhcp_pool({}))
                self.trees[path] = original


class PoolWriteTests(FakeRCI):
    def test_no_changes_requested(self):
        self.refused({})

    def test_unknown_pool(self):
        self.refused({"pool": "missing", "end": ip(20)}, "main")

    def test_ambiguous_or_no_default_pool(self):
        self.trees["ip/dhcp/pool"]["other"] = pool(40, 50)
        self.trees["show/ip/dhcp/pool"]["other"] = copy.deepcopy(self.trees["show/ip/dhcp/pool"]["main"])
        self.refused({"end": ip(20)}, "other")
        self.trees["ip/dhcp/pool"].pop("other")
        self.trees["ip/dhcp/pool"]["main"].pop("range")
        self.refused({"lease_sec": 600}, "guest")

    def test_invalid_ipv4_and_reverse_range(self):
        for field in ("begin", "end"):
            for value in ("999.0.0.1", "::1", "bad", 123, True, None, "192.0.2.010"):
                self.refused({field: value})
        self.refused({"begin": ip(20), "end": ip(10)})

    def test_range_without_both_ends_on_unconfigured_pool(self):
        self.refused({"pool": "guest", "begin": ip(20)})
        self.refused({"pool": "guest", "end": ip(20)})

    def test_outside_network_network_broadcast_and_router_address(self):
        for args in ({"end": "198.51.100.10"}, {"begin": ip(0)}, {"end": ip(255)},
                     {"begin": ip(1)}, {"begin": ip(0), "end": ip(255)}):
            self.refused(args)

    def test_unknown_network_refuses_range_but_allows_lease(self):
        self.trees["show/ip/dhcp/pool"]["main"]["network"] = "0.0.0.0/0"
        self.refused({"end": ip(20)})
        out = json.loads(self.set_pool(pool="guest", lease_sec=600))
        self.assertTrue(out["dry_run"])

    def test_overlap_with_another_pool_inclusive(self):
        self.trees["ip/dhcp/pool"]["other"] = pool(20, 25)
        self.trees["show/ip/dhcp/pool"]["other"] = copy.deepcopy(self.trees["show/ip/dhcp/pool"]["main"])
        for begin, end in ((10, 20), (22, 30), (19, 26)):
            self.refused({"pool": "main", "begin": ip(begin), "end": ip(end)})

    def test_invalid_lease(self):
        for value in (True, False, 59, 259201, "600", 60.0, None):
            self.refused({"lease_sec": value})

    def test_payload_range_only_lease_only_both_and_one_end(self):
        cases = [({"begin": ip(11), "end": ip(21)}, {"range": {"begin": ip(11), "end": ip(21)}}),
                 ({"lease_sec": 60}, {"lease": {"lease": 60}}),
                 ({"end": ip(20), "lease_sec": 259200},
                  {"range": {"begin": ip(10), "end": ip(20)}, "lease": {"lease": 259200}}),
                 ({"begin": ip(11)}, {"range": {"begin": ip(11), "end": ip(19)}})]
        for args, changes in cases:
            with self.subTest(args=args):
                out = json.loads(self.set_pool(**args))
                self.assertEqual(out["would_send"], {"ip": {"dhcp": {"pool": dict(name="main", **changes)}}})
                self.assertEqual(out["warnings"], [])
        self.assertEqual(self.posts, [])
        self.save.assert_not_called()

    def test_noop_does_not_post_or_save(self):
        for args in ({"begin": ip(10)}, {"lease_sec": 25200},
                     {"begin": ip(10), "end": ip(19), "lease_sec": 25200}):
            result = self.set_pool(**dict(args, dry_run=False))
            self.assertIn("already", result.lower())
        self.assertEqual(self.posts, [])
        self.save.assert_not_called()

    def test_warnings_and_free_before_after_in_both_answers(self):
        self.trees["ip/dhcp/host"] = [reservation(10)]
        self.trees["show/ip/dhcp/bindings"]["lease"] = [binding(19), binding(11, 10)]
        self.trees["show/ip/hotspot"]["host"] = [dict(binding(12), active=True)]
        dry = json.loads(self.set_pool(end=ip(12)))
        real = json.loads(self.set_pool(end=ip(12), dry_run=False))
        self.assertEqual((dry["free_before"], dry["free_after"]), (7, 1))
        self.assertEqual(real["warnings"], dry["warnings"])
        self.assertEqual(len(dry["warnings"]), 3)
        self.assertIn(ip(19), dry["warnings"][0])
        self.assertIn("1", dry["warnings"][0])
        self.assertIn("renew", dry["warnings"][0])
        self.assertIn(ip(12), dry["warnings"][2])
        self.assertEqual((real["free_before"], real["free_after"]), (7, 1))

    def test_full_pool_warning(self):
        self.trees["ip/dhcp/host"] = [reservation(i) for i in range(10, 20)]
        out = json.loads(self.set_pool(lease_sec=600))
        self.assertEqual(out["free_after"], 0)
        self.assertTrue(out["warnings"])

    def test_success_and_whole_entry_intent_without_size(self):
        out = json.loads(self.set_pool(end=ip(20), dry_run=False))
        self.assertTrue(out["matches_intent"])
        self.assertTrue(out["changed"])
        self.assertTrue(out["config_saved"])
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.posts[0], {"ip": {"dhcp": {"pool": {
            "name": "main", "range": {"begin": ip(10), "end": ip(20)}}}}})
        self.save.assert_called_once()

    def test_silent_noop(self):
        self.write_mode = "noop"
        out = json.loads(self.set_pool(end=ip(20), dry_run=False))
        self.assertFalse(out["matches_intent"])
        self.assertFalse(out["changed"])
        self.assertIsNotNone(out["intent_error"])
        self.save.assert_not_called()

    def test_rci_error(self):
        self.write_mode = "error"
        out = json.loads(self.set_pool(end=ip(20), dry_run=False))
        self.assertTrue(out["errors"])
        self.assertFalse(out["matches_intent"])
        self.save.assert_not_called()

    def test_dropped_bind_and_enable_fail_intent(self):
        for mode in ("drop-bind", "drop-enable"):
            with self.subTest(mode=mode):
                self.trees["ip/dhcp/pool"]["main"] = pool()
                self.write_mode = mode
                out = json.loads(self.set_pool(end=ip(20), dry_run=False))
                self.assertFalse(out["matches_intent"])
                self.assertIsNotNone(out["intent_error"])

    def test_exception_reading_post_answer_still_checks_state(self):
        self.write_mode = "transport"
        out = json.loads(self.set_pool(end=ip(20), dry_run=False))
        self.assertEqual(out["transport_error"], "test response lost")
        self.assertTrue(out["matches_intent"])
        self.assertTrue(out["config_saved"])

    def test_any_preflight_read_failure_sends_nothing(self):
        for path in self.trees:
            with self.subTest(path=path):
                original = self.trees[path]
                self.trees[path] = OSError("test failure")
                result = self.set_pool(end=ip(20), dry_run=False)
                self.assertIn(path, result)
                self.assertEqual(self.posts, [])
                self.save.assert_not_called()
                self.trees[path] = original


class CommitCompatibilityTests(FakeRCI):
    def test_existing_tool_dry_run_bytes(self):
        expected = json.dumps({"dry_run": True, "summary": "reserve %s for %s" % (ip(10), mac(10)),
                               "would_send": {"ip": {"dhcp": {"host": {"mac": mac(10), "ip": ip(10)}}}},
                               "note": "nothing was changed. Re-run with dry_run=false to apply."},
                              ensure_ascii=False, indent=2)
        self.assertEqual(config.tool_set_dhcp_host(reservation(10)), expected)

    def test_existing_commit_real_bytes(self):
        payload = {"test": {}}
        with mock.patch("tools_config._rci_tree", side_effect=[[], []]), \
                mock.patch("tools_config.rci", return_value={}):
            result = config._commit(payload, "test", False, "summary", "key", None, lambda after: None)
        expected = {"dry_run": False, "summary": "summary", "sent": payload,
                    "statuses": [], "errors": [], "intent_error": None, "transport_error": None,
                    "before": [], "after": [], "changed": False, "matches_intent": True,
                    "save_attempted": True, "config_saved": True, "save_verified": True,
                    "save_detail": {"ok": True, "verified": True}}
        self.assertEqual(result, json.dumps(expected, ensure_ascii=False, indent=2))


class Part1bTests(FakeRCI):
    def test_pool_dry_run_requires_literal_false(self):
        for value in (None, 0, "", "false"):
            with self.subTest(dry_run=value):
                self.trees["ip/dhcp/pool"]["main"] = pool()
                self.posts.clear()
                self.save.reset_mock()
                result = json.loads(self.set_pool(end=ip(20), dry_run=value))
                self.assertEqual(self.posts, [])
                self.save.assert_not_called()
                self.assertIs(result["dry_run"], True)
                self.assertIn("would_send", result)

    def test_existing_tool_dry_run_requires_literal_false(self):
        for value in (None, 0, "", "false"):
            with self.subTest(dry_run=value):
                self.posts.clear()
                self.save.reset_mock()
                with mock.patch("tools_config.rci", side_effect=lambda payload: self.posts.append(payload) or {}):
                    result = json.loads(config.tool_set_dhcp_host(dict(reservation(10), dry_run=value)))
                self.assertEqual(self.posts, [])
                self.save.assert_not_called()
                self.assertIs(result["dry_run"], True)
                self.assertIn("would_send", result)

    def test_literal_false_still_writes_pool_and_existing_tool(self):
        result = json.loads(self.set_pool(end=ip(20), dry_run=False))
        self.assertIs(result["dry_run"], False)
        self.assertEqual(len(self.posts), 1)
        self.posts.clear()
        with mock.patch("tools_config.rci", side_effect=lambda payload: self.posts.append(payload) or {}):
            result = json.loads(config.tool_set_dhcp_host(dict(reservation(10), dry_run=False)))
        self.assertIs(result["dry_run"], False)
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.posts[0]["ip"]["dhcp"]["host"], {"mac": mac(10), "ip": ip(10)})

    def test_pool_prewrite_read_failure_says_nothing_sent(self):
        for failure_at in (1, 2):
            with self.subTest(pool_read=failure_at):
                pool_reads = 0

                def get(path, **kwargs):
                    nonlocal pool_reads
                    if path == "ip/dhcp/pool":
                        pool_reads += 1
                        if pool_reads == failure_at:
                            raise OSError("test read timed out")
                    return self.get(path, **kwargs)

                with mock.patch("tools_config._rci_get", get):
                    result = self.set_pool(end=ip(20), dry_run=False)
                self.assertIn("nothing was sent", result.lower())
                self.assertIn("ip/dhcp/pool", result)
                self.assertEqual(self.posts, [])
                self.save.assert_not_called()

    def test_pool_postwrite_read_failure_reports_sent_and_unknown(self):
        for mode in ("success", "transport"):
            with self.subTest(write_mode=mode):
                self.write_mode = mode
                self.trees["ip/dhcp/pool"]["main"] = pool()
                self.posts.clear()

                def get(path, **kwargs):
                    if path == "ip/dhcp/pool" and self.posts:
                        raise OSError("test read timed out")
                    return self.get(path, **kwargs)

                with mock.patch("tools_config._rci_get", get):
                    answer = self.set_pool(end=ip(20), dry_run=False)
                self.assertIn('"sent"', answer)
                result = json.loads(answer)
                self.assertEqual(result["sent"], self.posts[0])
                self.assertIsNone(result["matches_intent"])
                self.assertIsNone(result["config_saved"])
                self.assertIn("sent", result["note"].lower())
                self.assertIn("unknown", result["note"].lower())
                self.assertIn("save", result["note"].lower())
                self.assertIn("get_dhcp_pool", result["note"])
                self.assertIn("diff_saved_config", result["note"])
                self.assertIn("test read timed out", answer)
                self.assertEqual(len(self.posts), 1)
                self.save.assert_not_called()

    def test_existing_commit_postwrite_read_failure_unchanged(self):
        with mock.patch("tools_config._rci_tree", side_effect=[[], OSError("test read timed out")]), \
                mock.patch("tools_config.rci", return_value={}):
            with self.assertRaisesRegex(OSError, "test read timed out"):
                config._commit({}, "test", False, "summary", "key", None, lambda after: None)
        self.save.assert_not_called()

    def test_pool_lease_falls_back_to_live_or_null(self):
        self.trees["ip/dhcp/pool"]["main"].pop("lease")
        for value in (25200, {"default": "yes", "lease": "25200"}, None):
            with self.subTest(live_lease=value):
                live = self.trees["show/ip/dhcp/pool"]["main"]
                if value is None:
                    live.pop("lease", None)
                else:
                    live["lease"] = value
                answer = config.tool_get_dhcp_pool({})
                self.assertTrue(answer.startswith("["), answer)
                result = json.loads(answer)
                self.assertEqual(result[0]["lease_sec"], None if value is None else 25200)
                self.assertEqual(result[1]["name"], "guest")

    def test_config_lease_takes_precedence_over_live(self):
        self.trees["show/ip/dhcp/pool"]["main"]["lease"] = {"lease": "600"}
        self.assertEqual(self.get_pool(pool="main")[0]["lease_sec"], 25200)

    def test_setting_lease_without_config_lease_matches_intent(self):
        self.trees["ip/dhcp/pool"]["main"].pop("lease")
        self.trees["show/ip/dhcp/pool"]["main"]["lease"] = {"default": "yes", "lease": "25200"}
        before = self.get_pool(pool="main")[0]
        self.assertEqual(before["lease_sec"], 25200)
        result = json.loads(self.set_pool(lease_sec=600, dry_run=False))
        self.assertEqual(result["sent"], {"ip": {"dhcp": {"pool": {
            "name": "main", "lease": {"lease": 600}}}}})
        self.assertTrue(result["matches_intent"])
        self.assertTrue(result["config_saved"])
        self.assertEqual(self.get_pool(pool="main")[0]["lease_sec"], 600)

    def test_idle_reservation_uses_binding_name_without_hotspot(self):
        reservations = [reservation(10)]
        for entry in (binding(10, expires="infinity", name="binding-name"),
                      binding(10, expires="infinity")):
            with self.subTest(binding=entry):
                result = config._dhcp_occupancy(ip(10), ip(19), ip(1), reservations, [entry], [])
                self.assertEqual(result["idle_reservations"], [{
                    "ip": ip(10), "mac": mac(10),
                    "name": entry.get("name") or entry["hostname"]}])
                self.assertEqual(result["occupied"], 1)
                self.assertEqual(result["dynamic_leases"], [])

    def test_idle_reservation_prefers_hotspot_name_and_defaults_empty(self):
        reservations = [reservation(10)]
        result = config._dhcp_occupancy(ip(10), ip(19), ip(1), reservations,
                                      [binding(10, expires="infinity", name="binding-name")],
                                      [dict(binding(10), active=False, name="hotspot-name")])
        self.assertEqual(result["idle_reservations"][0]["name"], "hotspot-name")
        result = config._dhcp_occupancy(ip(10), ip(19), ip(1), reservations, [], [])
        self.assertEqual(result["idle_reservations"][0]["name"], "")


class Part3bTests(FakeRCI):
    def apply(self, dry_run, **args):
        self.trees["ip/dhcp/pool"]["main"] = pool()
        self.posts.clear()
        self.reads.clear()
        self.save.reset_mock()
        result = json.loads(self.set_pool(dry_run=dry_run, **args))
        if dry_run:
            self.assertEqual(self.posts, [])
            self.save.assert_not_called()
        else:
            self.assertEqual(len(self.posts), 1)
            self.assertTrue(result["matches_intent"])
            self.save.assert_called_once()
        reads = list(self.trees)
        if not dry_run:
            reads += ["ip/dhcp/pool"] * 2
        self.assertCountEqual(self.reads, reads)
        return result

    def assertMeshWarning(self, warning):
        for fragment in ("mesh extenders", "re-apply", "Wi-Fi clients", "30 s"):
            self.assertIn(fragment, warning)

    def test_range_warning_for_extender_in_bindings(self):
        extender = dict(binding(99, expires="infinity", mode="extender"), device="test-model")
        for records in ([extender], extender):
            self.trees["show/ip/dhcp/bindings"]["lease"] = records
            for dry_run in (True, False):
                with self.subTest(unwrapped=isinstance(records, dict), dry_run=dry_run):
                    result = self.apply(dry_run, end=ip(20))
                    self.assertEqual(len(result["warnings"]), 1)
                    self.assertMeshWarning(result["warnings"][0])
                    payload = result["would_send"] if dry_run else result["sent"]
                    self.assertEqual(payload, {"ip": {"dhcp": {"pool": {
                        "name": "main", "range": {"begin": ip(10), "end": ip(20)}}}}})

    def test_range_warning_for_extender_only_in_hotspot(self):
        self.trees["show/ip/hotspot"]["host"] = [dict(binding(99), active=True, mode="extender")]
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                result = self.apply(dry_run, end=ip(20))
                self.assertEqual(len(result["warnings"]), 1)
                self.assertMeshWarning(result["warnings"][0])

    def test_range_warning_appended_after_existing_warnings(self):
        self.trees["ip/dhcp/host"] = [reservation(10)]
        self.trees["show/ip/dhcp/bindings"]["lease"] = [binding(19), binding(11, 10)]
        self.trees["show/ip/hotspot"]["host"] = [dict(binding(12), active=True)]
        original_warnings = self.apply(True, end=ip(12))["warnings"]
        self.assertEqual(len(original_warnings), 3)
        self.trees["show/ip/dhcp/bindings"]["lease"].append(binding(99, mode="extender"))
        self.trees["show/ip/hotspot"]["host"].append(dict(binding(99), active=True, mode="extender"))
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                result = self.apply(dry_run, end=ip(12))
                self.assertEqual(len(result["warnings"]), 4)
                self.assertEqual(result["warnings"][:-1], original_warnings)
                self.assertMeshWarning(result["warnings"][-1])

    def test_range_without_extender_has_no_mesh_warning(self):
        self.trees["show/ip/dhcp/bindings"]["lease"] = [dict(binding(99, mode="router"), device="test-extender")]
        self.trees["show/ip/hotspot"]["host"] = [dict(binding(98), active=True, mode="client")]
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                self.assertEqual(self.apply(dry_run, end=ip(20))["warnings"], [])

    def test_lease_only_with_extender_has_no_mesh_warning(self):
        for source in ("show/ip/dhcp/bindings", "show/ip/hotspot"):
            self.trees["show/ip/dhcp/bindings"]["lease"] = []
            self.trees["show/ip/hotspot"]["host"] = []
            key = "lease" if source.endswith("bindings") else "host"
            self.trees[source][key] = [binding(99, mode="extender")]
            for dry_run in (True, False):
                with self.subTest(source=source, dry_run=dry_run):
                    result = self.apply(dry_run, lease_sec=600)
                    self.assertEqual(result["warnings"], [])
                    payload = result["would_send"] if dry_run else result["sent"]
                    self.assertNotIn("range", payload["ip"]["dhcp"]["pool"])

    def test_unchanged_range_with_extender_is_noop(self):
        self.trees["show/ip/dhcp/bindings"]["lease"] = [binding(99, mode="extender")]
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                result = self.set_pool(end=ip(19), dry_run=dry_run)
                self.assertIn("already", result)
                self.assertEqual(self.posts, [])
                self.save.assert_not_called()


if __name__ == "__main__":
    unittest.main()

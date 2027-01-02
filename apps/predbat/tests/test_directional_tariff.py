"""Planner input from individual supplier contracts. No external connections."""

from datetime import datetime, timedelta, timezone
import os
import unittest
from unittest.mock import Mock, patch

from fetch import Fetch


def planner(args):
    """Real fetch and basic_rates methods with a synthetic SaaS home and clock."""
    pb = Fetch()
    pb.components = None
    pb._tariff_cache = {}
    pb._tariff_sources = {}
    pb._compare_prices = None
    pb.midnight_utc = datetime(2027, 1, 1, tzinfo=timezone.utc)
    pb.minutes_now = 1435
    pb.now_utc = pb.midnight_utc + timedelta(minutes=pb.minutes_now)
    pb.forecast_minutes = 2880
    pb.args = args
    pb.load_scaling_dynamic = {}
    pb.currency_symbols = ["£", "p"]
    pb.prefix = "predbat"
    pb.get_arg = lambda name, default=None, **kwargs: args.get(name, default)
    pb.get_manual_api = lambda name: []
    pb.resolve_arg = lambda name, value, default: value if value is not None else default
    pb.time_abs_str = str
    pb.dashboard_item = Mock()
    pb.fetch_octopus_rates = Mock(return_value={1435: 22, 1440: 23})
    pb.log = Mock()
    pb.record_status = Mock()
    return pb


def response(pb, direction, revision):
    """Adjacent intervals with a change of price at midnight."""
    midnight = int(pb.midnight_utc.timestamp()) + 86400
    slots = [{"start": midnight - 1800, "end": midnight, "price": -1.25}, {"start": midnight, "end": midnight + 1800, "price": 9.75}]
    return {"direction": direction, "revision": revision, "slots": slots}


class DirectionalTariffTest(unittest.TestCase):
    """A live choice, a disconnected side and an explicit fallback are different decisions."""

    def setUp(self):
        """Leave native rates present to catch accidental precedence inversions."""
        self.route = {"instance_id": "example", "price_key": "synthetic", "revision": "r1", "supplier": "octopus"}
        self.pb = planner({"user_id": "example", "metric_octopus_import": "edf", "metric_octopus_export": "unwanted", "rates_export": [{"rate": 18}], "tariff_directions": {"export": self.route}})
        self.post = Mock()
        self.body = response(self.pb, "export", "r1")
        self.post.return_value.json.return_value = self.body
        self.post.return_value.ok = True
        for context in [patch.dict(os.environ, SUPABASE_URL="https://fake.invalid"), patch("directional_tariff.http_post", self.post)]:
            context.start()
            self.addCleanup(context.stop)

    def test_midnight_and_return_to_native(self):
        """EDF import remains selected even with a second export meter."""
        self.assertEqual(self.pb.fetch_import_rates()[1435], 22)
        prices = self.pb.fetch_export_rates()
        self.assertEqual([prices[i] for i in (1439, 1440, 1469)], [-1.25, 9.75, 9.75])
        self.assertEqual(self.pb.fetch_octopus_rates.call_count, 1)
        self.assertEqual(self.post.call_args.kwargs["json"]["direction"], "export")
        self.assertEqual(self.pb.dashboard_item.call_args.kwargs["state"], "live")
        del self.pb.args["tariff_directions"]
        self.assertEqual(self.pb.fetch_export_rates()[1435], 22)
        self.post.assert_called_once()

    def test_reverse_and_same_supplier(self):
        """Each direction uses its own price key and separate current agreement."""
        self.route["supplier"] = "edf"
        self.pb.args["metric_octopus_import"] = "octopus"
        self.assertEqual(self.pb.fetch_export_rates()[1440], 9.75)
        self.assertEqual(self.pb.fetch_import_rates()[1435], 22)
        self.pb.args["tariff_directions"]["import"] = dict(self.route, revision="r2", price_key="different")
        self.post.return_value.json.return_value = response(self.pb, "import", "r2")
        self.assertEqual(self.pb.fetch_import_rates()[1440], 9.75)
        self.assertEqual(self.post.call_args.kwargs["headers"]["x-tariff-key"], "different")

    def test_stale_gap_changed_revision_wrong_side(self):
        """An unexpected response cannot reactivate an older live supplier."""
        for bad in ({"revision": "r0"}, {"direction": "import"}, {"slots": []}, {"slots": self.body["slots"][1:]}, {"slots": [dict(self.body["slots"][0], end=1)]}):
            self.post.return_value.json.return_value = dict(self.body, **bad)
            with self.assertRaises(ValueError):
                self.pb.fetch_export_rates()
            self.assertEqual(self.pb.dashboard_item.call_args.kwargs["state"], "unavailable")
        self.pb.fetch_octopus_rates.assert_not_called()

    def test_fallback_and_fixed_zero(self):
        """No silent substitution of a saved flat rate behind an explicit live choice."""
        self.post.return_value.ok = False
        self.post.return_value.status_code = 503
        self.route["fallback"] = 12.5
        self.assertEqual(self.pb.fetch_export_rates()[1435], 12.5)
        self.assertEqual(self.pb.dashboard_item.call_args.kwargs["state"], "fallback")
        self.route.update(supplier="fixed", rate=0)
        self.assertEqual(self.pb.fetch_export_rates()[1435], 0)
        self.assertEqual(self.pb.dashboard_item.call_args.kwargs["state"], "fixed")
        self.assertEqual(self.post.call_count, 2)

    def test_revoked_during_refresh(self):
        """A retired tariff also loses the right to supply its fallback."""
        self.route["fallback"] = 8
        self.post.return_value.status_code = 409
        with self.assertRaises(ValueError):
            self.pb.fetch_export_rates()
        self.assertEqual(self.pb.dashboard_item.call_args.kwargs["state"], "unavailable")

    def test_wrong_home(self):
        """Reject a copied route before leaving the process."""
        self.pb.args["user_id"] = "different"
        with self.assertRaises(ValueError):
            self.pb.fetch_export_rates()
        self.post.assert_not_called()

    def test_same_agreement_cache_survives_restart_and_midnight(self):
        """Re-expand absolute intervals, not yesterday's minute offsets. Never store the credential."""
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from storage import StorageLocalFiles
        from http_sync import HttpTimeout

        self.route["fallback"] = 8
        with TemporaryDirectory() as root:
            storage = StorageLocalFiles(root, self.pb.log)
            self.pb.components = Mock()
            self.pb.components.get_component.return_value = storage
            self.pb.midnight_utc = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
            self.pb.now_utc = self.pb.midnight_utc + timedelta(minutes=1435)
            self.post.return_value.json.return_value = response(self.pb, "export", "r1")
            self.assertEqual(self.pb.fetch_export_rates()[1435], -1.25)
            self.assertNotIn("synthetic", "".join(p.read_text() for p in (Path(root) / "cache").iterdir()))
            other = planner(self.pb.args)
            other.components = self.pb.components
            other.midnight_utc = self.pb.midnight_utc + timedelta(days=1)
            other.minutes_now = 0
            other.now_utc = other.midnight_utc
            self.post.side_effect = HttpTimeout("private failure with synthetic key")
            self.assertEqual(other.fetch_export_rates()[0], 9.75)
            self.assertEqual(other.dashboard_item.call_args.kwargs["state"], "cached")
            self.assertEqual(self.post.call_count, 3)
            self.assertIn("Timeout", other.record_status.call_args.kwargs["message"])
            self.assertNotIn("synthetic", str(other.log.mock_calls) + str(other.dashboard_item.mock_calls))
            other.minutes_now = 26
            other.now_utc += timedelta(minutes=26)
            self.assertEqual(other.fetch_export_rates()[26], 9.75)
            self.assertEqual(other.dashboard_item.call_args.kwargs["state"], "cached")
            other.minutes_now = 30
            other.now_utc += timedelta(minutes=4)
            self.assertEqual(other.fetch_export_rates()[30], 8)
            self.assertEqual(other.dashboard_item.call_args.kwargs["state"], "fallback")

    def test_outage_through_midnight_until_coverage_ends(self):
        """Refresh age cannot retire a valid price. Expiry with no fallback must stop planning."""
        from directional_tariff import PriceUnavailable
        from http_sync import HttpTimeout

        for supplier in ["edf", "eon"]:
            with self.subTest(supplier=supplier):
                route = dict(self.route, supplier=supplier)
                pb = planner({"user_id": "example", "tariff_directions": {"import": route}})
                data = response(pb, "import", "r1")
                data["slots"][1]["end"] += 9000
                self.post.side_effect = None
                self.post.return_value.json.return_value = data
                self.assertEqual(pb.fetch_import_rates()[1435], -1.25)
                fetched = int(pb.now_utc.timestamp())
                pb.midnight_utc += timedelta(days=1)
                pb.now_utc += timedelta(hours=3)
                pb.minutes_now = 175
                for code in [408, 429, 500, 503, 529, 599, None]:
                    outage = Mock(ok=False, status_code=code or 503)
                    self.post.side_effect = [outage, outage if code else HttpTimeout("synthetic")]
                    before = self.post.call_count
                    self.assertEqual(pb.fetch_import_rates()[175], 9.75)
                    self.assertEqual(self.post.call_count, before + 2)
                    report = pb.dashboard_item.call_args.kwargs
                    self.assertEqual(report["state"], "cached")
                    self.assertEqual(report["attributes"]["received"], fetched)
                    self.assertEqual(report["attributes"]["until"], fetched + 11100)
                    self.assertIn(str(code) if code else "Timeout", report["attributes"]["reason"])
                pb.minutes_now = 180
                pb.now_utc += timedelta(minutes=5)
                self.post.side_effect = HttpTimeout("synthetic")
                with self.assertRaisesRegex(PriceUnavailable, "expired or incomplete"):
                    pb.fetch_import_rates()
                report = pb.dashboard_item.call_args.kwargs
                self.assertEqual(report["state"], "unavailable")
                self.assertIsNone(report["attributes"]["current"])
                self.assertNotIn("synthetic", str(report))

    def test_rejection_blocks_old_prices_and_fallback(self):
        """A pending refresh, HTTP rejection or mismatched success must invalidate both paths."""
        self.route["fallback"] = 8
        for status, fields in [(200, {"revision": "r2"}), (200, {"direction": "import"}), (401, {}), (403, {}), (409, {})]:
            with self.subTest(status=status, fields=fields):
                self.post.return_value = Mock(ok=True, status_code=200)
                self.post.return_value.json.return_value = self.body
                self.pb.fetch_export_rates()
                self.post.return_value = Mock(ok=status == 200, status_code=status)
                self.post.return_value.json.return_value = dict(self.body, **fields)
                with self.assertRaises(ValueError):
                    self.pb.fetch_export_rates()
                self.post.return_value = Mock(ok=False, status_code=503)
                with self.assertRaises(ValueError):
                    self.pb.fetch_export_rates()
                self.assertEqual(self.pb.dashboard_item.call_args.kwargs["state"], "unavailable")
                self.assertTrue(self.pb.record_status.call_args.kwargs["had_errors"])

    def test_retry_then_invalid_prices(self):
        """Retry once, but never revive cached prices after a gapped or expired response."""
        good = self.post.return_value
        self.post.side_effect = [Mock(ok=False, status_code=502), good]
        self.assertEqual(self.pb.fetch_export_rates()[1435], -1.25)
        self.post.side_effect = None
        self.route["fallback"] = 0
        for slots, reason in [([], "Expired"), ([self.body["slots"][0], dict(self.body["slots"][1], start=1)], "Incomplete"), ([{}], "Malformed")]:
            good.json.return_value = dict(self.body, slots=slots)
            self.assertEqual(self.pb.fetch_export_rates()[1435], 0)
            self.assertIn(reason, self.pb.record_status.call_args.kwargs["message"])
        self.post.return_value = Mock(ok=False, status_code=503)
        self.assertEqual(self.pb.fetch_export_rates()[1435], 0)
        self.route["supplier"] = "edf"
        self.assertEqual(self.pb.fetch_export_rates()[1435], 0)

    def test_cache_scope_and_compare(self):
        """Separate homes and credentials. Compare edits must never mutate the shared snapshot."""
        self.pb._compare_prices = {}
        self.pb.fetch_export_rates()[1435] = 40
        self.assertEqual(self.pb.fetch_export_rates()[1435], -1.25)
        self.post.assert_called_once()
        self.pb.dashboard_item.assert_not_called()
        self.assertEqual(self.pb._tariff_cache, {})
        self.assertEqual(self.pb._tariff_sources, {})
        self.pb._compare_prices = None
        self.pb.fetch_export_rates()
        live = self.pb._tariff_cache["export"]
        self.pb._compare_prices = {}
        self.post.return_value = Mock(ok=False, status_code=403)
        with self.assertRaises(ValueError):
            self.pb.fetch_export_rates()
        self.assertIs(self.pb._tariff_cache["export"], live)
        self.pb.dashboard_item.assert_called_once()
        self.pb.record_status.assert_not_called()
        self.pb._compare_prices = None
        self.post.return_value = Mock(ok=False, status_code=503)
        self.assertEqual(self.pb.fetch_export_rates()[1435], -1.25)
        for changes in [{"price_key": "other"}, {"revision": "r2"}, {"instance_id": "other"}, {"supplier": "other"}]:
            self.pb.args["tariff_directions"]["export"] = dict(self.route, **changes)
            self.pb.args["user_id"] = changes.get("instance_id", "example")
            with self.assertRaises(ValueError):
                self.pb.fetch_export_rates()

    def forecast_base(self, direction, route):
        """Use a legacy sensor that must never be read for the selected direction."""
        from tests.test_futurerate_auto import MockFutureRateBase

        b = MockFutureRateBase()
        b.midnight_utc = self.pb.midnight_utc
        b._tariff_sources = {}
        b.args = {"user_id": "example", "tariff_directions": {direction: route}, "metric_octopus_" + direction: "sensor.stale", "futurerate_adjust_auto": True, "futurerate_agilepredict": True}
        b.get_state_wrapper = Mock(side_effect=AssertionError("stale tariff sensor read"))
        return b

    def test_selected_forecast_region_and_switch(self):
        """A forecast is valid only for the chosen side, region and agreement interval."""
        from futurerate import FutureRate
        from tests.test_futurerate_agilepredict import _make_agilepredict_data

        midnight = int(self.pb.midnight_utc.timestamp())
        for side in ["import", "export"]:
            with self.subTest(side=side):
                b = self.forecast_base(side, dict(self.route, agile={"region": "A", "start": midnight + 1800, "end": midnight + 3600}))
                f = FutureRate(b)
                f.download_agilepredict_data = Mock(return_value=_make_agilepredict_data(b, 0, 3, price=17))
                buy, sell = f.futurerate_analysis({}, {})
                self.assertEqual(buy if side == "export" else sell, {})
                self.assertEqual(buy if side == "import" else sell, dict.fromkeys(range(30, 60), 17))
                self.assertEqual(set((f.band_import if side == "import" else f.band_export).points), set(range(30, 60)))
                url = f.download_agilepredict_data.call_args.args[0]
                self.assertIn("/A/", url)
                self.assertEqual("export=true" in url, side == "export")
                b.get_state_wrapper.assert_not_called()

    def test_non_agile_selection_blocks_legacy_prediction(self):
        """The first unpublished minute cannot inherit the old supplier's forecast."""
        from futurerate import FutureRate

        for route in [self.route, dict(self.route, supplier="edf"), dict(self.route, supplier="fixed"), dict(self.route, agile={"region": "X"})]:
            b = self.forecast_base("export", route)
            b.get_state_wrapper = Mock(return_value="E-1R-AGILE-OUTGOING-19-05-13-B")
            f = FutureRate(b)
            f.download_agilepredict_data = Mock(return_value=[])
            self.assertEqual(f.futurerate_analysis({}, {}), ({}, {}))
            self.assertFalse(b.args["futurerate_adjust_export"])
            b.get_state_wrapper.assert_not_called()
            f.download_agilepredict_data.assert_not_called()

    def test_selected_forecast_keeps_other_side_and_manual_settings(self):
        """A native import and selected export each use their own region. Backup has no forecast."""
        from futurerate import FutureRate

        b = self.forecast_base("export", dict(self.route, agile={"region": "A"}))
        b.args["metric_octopus_import"] = "sensor.native"

        def read(entity, attribute):
            """Only the unselected direction can use a native sensor."""
            self.assertEqual(entity, "sensor.native")
            return "E-1R-AGILE-24-10-01-B"

        b.get_state_wrapper = read
        f = FutureRate(b)
        f.download_agilepredict_data = Mock(return_value=[])
        f.futurerate_analysis({}, {})
        self.assertEqual([c.args[0].split("/")[-2] for c in f.download_agilepredict_data.call_args_list], ["B", "A"])
        b._tariff_sources["export"] = ("r1", "fixed", True)
        FutureRate(b)
        self.assertTrue(b.args["futurerate_adjust_import"])
        self.assertFalse(b.args["futurerate_adjust_export"])
        b._tariff_sources.clear()
        b.args.update(futurerate_adjust_auto=False, futurerate_adjust_import=False, futurerate_adjust_export=True, futurerate_agilepredict_region="G")
        f = FutureRate(b)
        f.download_agilepredict_data = Mock(return_value=[])
        f.futurerate_analysis({}, {})
        f.download_agilepredict_data.assert_called_once()
        self.assertIn("/G/", f.download_agilepredict_data.call_args.args[0])

    def test_first_missing_export_price(self):
        """A stale Agile forecast must not replace the EDF price after its final published minute."""
        from futurerate import FutureRate
        from tests.test_futurerate_agilepredict import _make_agilepredict_data

        b = self.forecast_base("export", dict(self.route, supplier="edf"))
        b.get_state_wrapper = Mock(return_value="E-1R-AGILE-OUTGOING-19-05-13-B")
        f = FutureRate(b)
        f.download_agilepredict_data = Mock(return_value=_make_agilepredict_data(b, 360, 1, price=87))
        pb = planner(b.args)
        pb.metric_future_rate_offset_export = 0
        real = dict.fromkeys(range(360), 23)
        pb.future_energy_rates_import, pb.future_energy_rates_export = f.futurerate_analysis({}, real)
        prices, origin = pb.rate_replicate(real, is_import=False, use_future=True)
        self.assertEqual((prices[359], prices[360], origin[360]), (23, 23, "copy"))
        b.get_state_wrapper.assert_not_called()
        f.download_agilepredict_data.assert_not_called()

    def test_native_status(self):
        """Distinguish a genuine zero from basic_rates filling an unconfigured export table."""
        for side in ("import", "export"):
            other = "export" if side == "import" else "import"
            rates = "rates_" + side
            metric = "metric_octopus_" + side
            for expected, fixed, sensor in [("unavailable", False, True), ("unavailable", False, False), ("fixed", True, False), ("fallback", True, True)]:
                args = {"tariff_directions": {other: self.route}}
                if sensor:
                    args[metric] = "missing"
                if fixed:
                    args[rates] = [{"rate": 0}]
                pb = planner(args)
                pb.fetch_octopus_rates.return_value = {}
                getattr(pb, "fetch_" + side + "_rates")()
                result = pb.dashboard_item.call_args.kwargs
                self.assertEqual(result["state"], expected)
                self.assertEqual(result["attributes"]["current"], 0 if fixed else None)
                self.assertEqual(result["attributes"]["source"], rates if fixed else metric if sensor else None)


def _active_instruction(p, executions):
    """Model latched services with and without a working stop. No provider I/O."""
    from inverter import Inverter

    for action, supported in [("charge", True), ("discharge", True), ("discharge", False)]:
        active = set()

        def service(name, *args, **kwargs):
            kind, verb, _ = name.split("_")
            if verb == "start":
                active.add(kind)
            elif kind == "discharge" and not supported:
                return False
            else:
                active.discard(kind)
            return True

        inv = Mock(id=0, soc_percent=50, inv_has_target_soc=False, inv_has_solis_energy_control=False)
        inv.call_service_template.side_effect = service
        inv.get_current_charge_rate.return_value = inv.get_current_discharge_rate.return_value = 3000
        charge = action == "charge"
        adjust = Inverter.adjust_charge_immediate if charge else Inverter.adjust_export_immediate
        adjust(inv, 80 if charge else 20)
        assert active == {action}
        inv.reset_mock()
        p.inverters = [inv]
        p.isCharging, p.isExporting = charge, not charge
        p.record_status = Mock()
        before = len(executions)
        assert p.update_pred(scheduled=True) is None and len(executions) == before
        assert active == {action} and not inv.mock_calls and not p.plan_valid
        warning = "Last {} instruction may still be active".format("charging" if charge else "export")
        assert any(warning in call.kwargs.get("message", "") and call.kwargs["had_errors"] for call in p.record_status.call_args_list)
        # A separate stop works only where the provider implements it.
        adjust(inv, 0 if charge else 100)
        assert active == (set() if supported else {action})


def _planner_cycles(pb):
    """Drive real update_pred, plan_once and sensor acquisition with a stub optimiser and inverter."""
    from tests.test_fetch_sensor_data import _cycle_stubs, _run_fetch

    route = {"instance_id": "example", "price_key": "synthetic", "revision": "r1", "supplier": "octopus", "fallback": 8}
    args = {"user_id": "example", "load_today": "sensor.load_today_test", "rates_import": [{"rate": 25}], "tariff_directions": {"export": route}}
    plans, executions = [], []
    stubs = _cycle_stubs(pb, plans, executions)
    stubs.update(dashboard_item=Mock(), _tariff_cache={}, _tariff_sources={})
    post = Mock()

    def cycles(p):
        """A lost or replaced agreement must not let an earlier plan reach execution."""
        now = int(p.now_utc.timestamp())
        good = {"revision": "r1", "direction": "export", "slots": [{"start": now - 3600, "end": now + 172800, "price": 15}]}
        for status, changes, state, price in [
            (200, {}, "live", 15),
            (503, {}, "cached", 15),
            (200, {"slots": []}, "fallback", 8),
            (200, {}, "live", 15),
            (200, {"revision": "changed"}, "unavailable", None),
            (503, {}, "unavailable", None),
            (200, {}, "live", 15),
        ]:
            post.return_value = Mock(ok=status == 200, status_code=status)
            post.return_value.json.return_value = dict(good, **changes)
            before = len(executions)
            outcome = p.update_pred(scheduled=True)
            report = [c for c in stubs["dashboard_item"].call_args_list if c.args and c.args[0].endswith("_price_source_export")][-1]
            assert report.kwargs["state"] == state, (state, report)
            if price is None:
                assert outcome is None and len(executions) == before and not p.plan_valid
            else:
                assert len(executions) == before + 1 and p.rate_export[p.minutes_now] == price
                assert p.rate_import[p.minutes_now] == 25
                assert state == "cached" or outcome["recomputed"], outcome
        p.args["tariff_directions"] = {"import": dict(route, revision="new")}
        post.return_value = Mock(ok=False, status_code=503)
        before = len(executions)
        assert p.update_pred(scheduled=True) is None and len(executions) == before
        _active_instruction(p, executions)

    with patch.dict(os.environ, SUPABASE_URL="https://fake.invalid"), patch("directional_tariff.http_post", post):
        _run_fetch(pb, args=args, patches=stubs, call=cycles)


def run_directional_tariff_tests(my_predbat):
    """Run the independent pricing regressions in the standard quick suite."""
    _planner_cycles(my_predbat)
    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(DirectionalTariffTest))
    return not result.wasSuccessful()

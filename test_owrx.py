"""Tests against a fake OpenWebRX server: python -m unittest -v"""
import asyncio
import json
import unittest

import websockets

import owrx
import sync_profiles

owrx.PROFILE_GAP = owrx.CONNECT_GAP = 0
PROFILES = [
    {"sdr": "a", "profile": "p1", "name": "A1", "center": 145_000_000, "rate": 2_400_000},
    {"sdr": "b", "profile": "p2", "name": "B1", "center": 433_000_000, "rate": 2_400_000},
]
MODES = [{"modulation": "nfm", "type": "analog", "bandpass": {"low_cut": -4000, "high_cut": 4000}},
         {"modulation": "usb", "type": "analog", "bandpass": {"low_cut": 150, "high_cut": 2750}},
         {"modulation": "ft8", "type": "digimode", "underlying": ["usb"],
          "bandpass": {"low_cut": 0, "high_cut": 3000}}]


class FakeServer:
    def __init__(self, clients=1):
        self.clients, self.received = clients, []

    async def handle(self, ws):
        send = lambda kind, value: ws.send(json.dumps({"type": kind, "value": value}))

        async def config(sdr, profile):
            p = next(p for p in PROFILES if p["sdr"] == sdr and p["profile"] == profile)
            await send("config", {"sdr_id": sdr, "profile_id": profile, "center_freq": p["center"],
                                  "samp_rate": p["rate"], "start_mod": "nfm"})

        assert await ws.recv() == owrx.HANDSHAKE
        await ws.send("CLIENT DE SERVER server=openwebrx version=test")
        await send("modes", MODES)
        await send("profiles", [{"id": f"{p['sdr']}|{p['profile']}", "name": p["name"]} for p in PROFILES])
        await send("clients", self.clients)
        async for raw in ws:
            msg = json.loads(raw)
            self.received.append(msg)
            if msg["type"] == "setsdr":
                await config(msg["params"]["sdr"], "p1")
            elif msg["type"] == "selectprofile":
                await config(*msg["params"]["profile"].split("|"))
            elif msg.get("action") == "start":
                await send("smeter", 0.001)
                await send("secondary_demod", {"mode": "FT8", "msg": "CQ TEST"})


class ClientTest(unittest.IsolatedAsyncioTestCase):
    async def start(self, clients=1, running="a"):
        self.fake = FakeServer(clients)
        server = await websockets.serve(self.fake.handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        radio = owrx.OpenWebRX(f"http://127.0.0.1:{port}/", PROFILES, lambda _: running)

        async def stop():
            await radio.close()
            server.close()

        self.addAsyncCleanup(stop)
        return radio

    def sent(self, kind):
        return [m for m in self.fake.received if m["type"] == kind]

    async def test_tune_inside_window_keeps_profile(self):
        radio = await self.start(clients=3)
        status = await radio.set_frequency(145_500_000)
        self.assertEqual(status["frequency_hz"], 145_500_000)
        self.assertEqual(status["smeter_dbfs"], -30.0)
        self.assertEqual(self.sent("selectprofile"), [])
        self.assertEqual(self.sent("dspcontrol")[0]["params"]["offset_freq"], 500_000)

    async def test_digimode_and_messages(self):
        radio = await self.start()
        await radio.set_modulation("FT8")
        params = self.sent("dspcontrol")[0]["params"]
        self.assertEqual((params["mod"], params["secondary_mod"]), ("usb", "ft8"))
        result = await radio.read(1)
        self.assertIn("CQ TEST", json.dumps(result))

    async def test_switches_group_when_alone(self):
        radio = await self.start(clients=1)
        status = await radio.set_frequency(433_920_000)
        self.assertEqual(self.sent("selectprofile")[0]["params"]["profile"], "b|p2")
        self.assertIn("profile_switched", status)

    async def test_refuses_group_switch_while_others_listen(self):
        radio = await self.start(clients=2)
        with self.assertRaisesRegex(owrx.OwrxError, "other client"):
            await radio.set_frequency(433_920_000)
        self.assertEqual(self.sent("selectprofile"), [])

    async def test_header_profiles_are_never_selected(self):
        radio = await self.start()
        radio.profiles = [{**PROFILES[1], "profile": "_header", "tunable": False}, *PROFILES]
        await radio.set_frequency(433_000_000)
        self.assertEqual(self.sent("selectprofile")[0]["params"]["profile"], "b|p2")

    async def test_leaves_header_profile_even_if_window_covers(self):
        radio = await self.start()
        radio.profiles = [{**PROFILES[0], "tunable": False},
                          {**PROFILES[0], "profile": "p3", "name": "A3", "tunable": True}]
        fake_profiles = list(PROFILES)
        PROFILES.append(radio.profiles[1])
        self.addCleanup(lambda: PROFILES.__setitem__(slice(None), fake_profiles))
        await radio.set_frequency(145_000_000)
        self.assertEqual(self.sent("selectprofile")[0]["params"]["profile"], "a|p3")

    async def test_unknown_mode_and_uncovered_frequency(self):
        radio = await self.start()
        with self.assertRaisesRegex(owrx.OwrxError, "Unknown mode"):
            await radio.set_modulation("xyz")
        with self.assertRaisesRegex(owrx.OwrxError, "No profile covers"):
            await radio.set_frequency(10_000)

    async def test_select_profile_by_name_without_profiles_file(self):
        radio = await self.start()
        radio.profiles = []
        listing = await radio.list_profiles()
        self.assertEqual([p["name"] for p in listing["profiles"]], ["A1", "B1"])
        await radio.select_profile("b1")
        self.assertEqual(self.sent("selectprofile")[0]["params"]["profile"], "b|p2")
        with self.assertRaisesRegex(owrx.OwrxError, "matches 0"):
            await radio.select_profile("nothing")


class SyncTest(unittest.TestCase):
    def test_windows_keep_only_frequency_data(self):
        config = {"magic_key": "secret", "sdrs": {"a": {"type": "rtl_sdr", "profiles": {
            "hf": {"name": "HF", "center_freq": 7_100_000},
            "hfd": {"name": "HF direct", "center_freq": 7_100_000, "direct_sampling": "2"},
            "vhf": {"name": "2m", "center_freq": 145_000_000, "samp_rate": 2_048_000}}}}}
        result = sync_profiles.windows(config)
        self.assertEqual([p["tunable"] for p in result], [False, True, True])
        self.assertNotIn("secret", json.dumps(result))


if __name__ == "__main__":
    unittest.main()

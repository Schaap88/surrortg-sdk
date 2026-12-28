"""A restarted Controller can be told about a seat before it knows the peer on it."""
import asyncio
import unittest

from surrortg.network.message_router import MultiSeatMessageRouter
from surrortg.network.socket_handler import Message


class FakeInput:
    def __init__(self):
        self.stopped = []

    async def reset(self, seat):
        self.stopped.append(seat)


def engine(event, payload):
    return Message(event, "c", src="gameEngine", payload=payload)


class UnknownSeatTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.device = FakeInput()
        self.routes = MultiSeatMessageRouter(lambda message: None)
        self.routes.register_input("drive", self.device)

    async def test_disabling_an_unknown_seat_stops_it_instead_of_failing(self):
        await self.routes.handle_message(engine("disableRouting", {"seat": 2}))
        await asyncio.sleep(0.01)
        self.assertEqual(self.device.stopped, [2])
        self.assertEqual(self.routes.seat_statuses, {})

    async def test_enabling_an_unknown_seat_is_still_an_error(self):
        # The runtime notes an enable on its own, so letting this pass could enable a later peer.
        with self.assertRaises(KeyError):
            await self.routes.handle_message(engine("enableRouting", {"seat": 2}))
        self.assertEqual(self.routes.seat_statuses, {})

    async def test_a_known_seat_is_disabled_and_stopped(self):
        await self.routes.handle_message(
            engine("newPeer", {"id": "player", "seat": 2, "clientType": "player"})
        )
        await self.routes.handle_message(engine("enableRouting", {"seat": 2}))
        self.assertTrue(self.routes.seat_statuses[2].enabled)
        await self.routes.handle_message(engine("disableRouting", {"seat": 2}))
        await asyncio.sleep(0.01)
        self.assertFalse(self.routes.seat_statuses[2].enabled)
        self.assertEqual(self.device.stopped, [2])

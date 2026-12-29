import threading
import unittest

from core.capital_stream import CapitalStreamSession
from core.management.commands import (
    stream_benchmarks,
    stream_open_trades,
    stream_vse_stops,
    stream_vse_trail_touch,
)


def _session() -> CapitalStreamSession:
    return CapitalStreamSession(
        name="subscription-test",
        endpoint="wss://example.invalid/connect",
        tokens={},
        ping_seconds=300,
        on_open=lambda *_args: None,
        on_message=lambda *_args: None,
    )


class TestStreamSubscriptionBookkeeping(unittest.TestCase):
    def test_benchmark_subscribe_failure_is_not_recorded_as_success(self):
        command = stream_benchmarks.Command()
        command._benchmarks = ["NEW"]
        command._bench_by_epic = {"NEW": {"epic": "NEW"}}
        command._tokens = {}
        command._corr_id = 0
        command._ws_send = lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("send failed")
        )
        session = _session()

        with self.assertRaisesRegex(RuntimeError, "send failed"):
            command._send_subscribe(session=session)
        self.assertEqual(session.subscribed_epics(), set())

    def test_dynamic_streams_keep_only_successful_subscription_changes(self):
        command_factories = (
            stream_open_trades.Command,
            stream_vse_stops.Command,
            stream_vse_trail_touch.Command,
        )
        for command_factory in command_factories:
            with self.subTest(command=command_factory.__module__):
                command = command_factory()
                command._tokens = {}
                command._corr_id = 0
                if isinstance(command, stream_open_trades.Command):
                    command.debug = False
                    command._epic_map = {"NEW": "NEW"}
                else:
                    command._trades_lock = threading.Lock()
                    command._trades_by_epic = {"NEW": []}

                sends = []

                def send(payload, **_kwargs):
                    sends.append(payload["destination"])
                    if len(sends) == 2:
                        raise RuntimeError("subscribe failed")
                    return True

                command._ws_send = send
                session = _session()
                session.replace_subscriptions({"OLD"})

                with self.assertRaisesRegex(RuntimeError, "subscribe failed"):
                    command._send_subscribe(session=session)
                self.assertEqual(
                    sends,
                    ["marketData.unsubscribe", "marketData.subscribe"],
                )
                self.assertEqual(session.subscribed_epics(), set())


if __name__ == "__main__":
    unittest.main()

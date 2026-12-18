import subprocess
import unittest
from unittest.mock import patch
from game_adapter import Ra2Adapter


class ReadRecoveryTests(unittest.TestCase):
    def test_transport_timeout_is_normalized_only_for_reads(self):
        adapter = Ra2Adapter.__new__(Ra2Adapter)
        def timeout(*args, **kwargs):
            raise subprocess.TimeoutExpired(['node', 'control'], 40)
        adapter.call = timeout
        adapter.channel = "1"
        with self.assertRaisesRegex(RuntimeError, '无法读取当前战况'):
            adapter.observe()
        with patch("ra2_realtime.Reader") as client:
            reader = client.return_value
            reader.read.side_effect = ConnectionError("timeout")
            with self.assertRaisesRegex(RuntimeError, '无法确认原生对局状态'):
                adapter.native_status()
            reader.read.assert_called_once_with("ui.status")
            reader.http.close.assert_called_once()
        with self.assertRaises(subprocess.TimeoutExpired):
            adapter.next_battle({'pageId': '1'}, 'session', 'command')


if __name__ == '__main__': unittest.main()

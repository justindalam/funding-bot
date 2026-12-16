import unittest
from unittest.mock import patch

from fundbot.config import HOUR
from fundbot.market import API


class CandleTimestampTests(unittest.TestCase):
    def test_hour_alignment_and_duplicate_rows(self):
        start = 1789585200000
        end = start + 2 * HOUR

        def row(t, close):
            return dict(t=t, c=str(close), h='20', l='5', v='2')

        rows = [
            row(start + 54, 11),
            row(start + HOUR + 37, 13),
            row(start + 83, 12),
            row(start + 12, 10),  # Older duplicate received out of order.
            row(end + 19, 14),  # Incomplete candle, beyond requested end.
        ]
        api = API()
        with patch.object(api, 'post', return_value=rows):
            candles = api.candles('HYPE', start, end)

        self.assertEqual(set(candles), {start + HOUR, end})
        self.assertTrue(all(t % HOUR == 0 for t in candles))
        self.assertEqual(candles[start + HOUR]['close'], 12)
        self.assertEqual(candles[start + HOUR]['volume'], 24)
        self.assertEqual(candles[end]['close'], 13)

    def test_missing_volume_candle_still_usable(self):
        api=API()
        with patch.object(api,'post',return_value=[dict(t=0,c='10',h='11',l='9')]):
            self.assertEqual(api.candles('HYPE',0,HOUR)[HOUR]['volume'],0)

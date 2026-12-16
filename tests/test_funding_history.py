import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fundbot.config import HOUR
from fundbot.market import API, refresh
from fundbot.store import Store


class FundingTimestampTests(unittest.TestCase):
    def test_settlement_alignment_and_boundary(self):
        h = 1789588800000
        rows = [
            dict(time=h+91, fundingRate='0.00001'),
            dict(time=h+HOUR+54, fundingRate='0.00002'),
            dict(time=h+101, fundingRate='0.00003'),
            dict(time=h+12, fundingRate='0.00004'),
            dict(time=h+2*HOUR+1, fundingRate='0.00005'),
        ]
        def response(payload):
            return [r for r in rows if payload['startTime']<=r['time']<=payload['endTime']]

        api = API()
        with patch.object(api, 'post', side_effect=response):
            result = api.history('HYPE', h, h+HOUR)
        self.assertEqual(result, [(h, 0.00003), (h+HOUR, 0.00002)])
        self.assertTrue(all(t % HOUR == 0 for t, _ in result))
        with patch.object(api,'post',return_value=[
            dict(t=h-HOUR+54,c='10',h='11',l='9',v='2'),
            dict(t=h+37,c='11',h='12',l='10',v='2'),
        ]):
            candles=api.candles('HYPE',h-HOUR,h+HOUR)
        self.assertEqual(set(dict(result)),set(candles))

    def test_pagination_uses_raw_cursor(self):
        h = 1789588800000
        rows = [dict(time=h+i*HOUR+91, fundingRate='0.00001') for i in range(501)]
        api = API()
        def response(payload):
            return [r for r in rows if payload['startTime']<=r['time']<=payload['endTime']][:500]
        with patch.object(api, 'post', side_effect=response) as post:
            result = api.history('HYPE', h, h+500*HOUR)
        self.assertEqual(len(result), 501)
        self.assertTrue(all(row==(h+i*HOUR, 0.00001) for i,row in enumerate(result)))
        self.assertEqual(post.call_args_list[1].args[0]['startTime'], rows[499]['time']+1)

    def test_existing_offset_cache_refetched_without_touching_ledger(self):
        h = 1789588800000
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d)/'test.sqlite')
            try:
                with store.transaction():
                    store.db.execute('INSERT INTO funding VALUES(?,?,?)', ('HYPE',h+91,0.00001))
                    store.db.execute('INSERT INTO funding VALUES(?,?,?)', ('BTC',h+91,0.00002))
                    store.db.execute('INSERT INTO coverage VALUES(?,?,?)', ('HYPE',h-HOUR,h+10*HOUR))
                    store.save({'cash':123})
                api = API()
                with patch.object(api,'history',return_value=[(h,0.00001)]) as history:
                    result=refresh(store,api,'HYPE',h-HOUR,h+HOUR)
                history.assert_called_once_with('HYPE',h-HOUR,h+HOUR)
                self.assertEqual(result,[(h,0.00001)])
                self.assertEqual(store.get(),{'cash':123})
                self.assertEqual(store.rows('BTC',h-HOUR,h+HOUR),[(h+91,0.00002)])
            finally:
                store.close()

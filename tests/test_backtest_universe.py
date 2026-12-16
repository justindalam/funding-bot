import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import backtest
from fundbot.config import HOUR


class UniverseValidationTests(unittest.TestCase):
    def setUp(self):
        self.warm=100*HOUR
        self.end=self.warm+48*HOUR
        self.assets=('HYPE','BTC')
        self.meta={a:dict(spot_coin='@'+a,max_leverage=10) for a in self.assets}
        self.series={
            coin:{t:dict(close=10.,high=10.,low=10.,volume=100.) for t in range(self.warm+HOUR,self.end+1,HOUR)}
            for a in self.assets for coin in (a,'@'+a)
        }

    def load(self, benchmark=None):
        class FakeAPI:
            def candles(_, coin, warm, end):
                return self.series[coin]
        with patch.object(backtest,'ASSETS',self.assets), patch.object(backtest,'refresh',return_value=[(self.end,0.)]), contextlib.redirect_stdout(io.StringIO()):
            return backtest.load_history(FakeAPI(),None,self.meta,self.warm,self.end,benchmark)

    def test_full_universe_records_counts(self):
        series,funding,prices,counts=self.load()
        self.assertEqual(list(series),list(self.assets))
        self.assertEqual(counts['BTC']['spot'],48)
        self.assertEqual(counts['BTC']['perp_expected'],48)
        self.assertEqual(counts['BTC']['last_close_ms'],self.end)
        self.assertEqual(set(funding),set(prices))

    def test_missing_pair_aborts_even_if_other_asset_loaded(self):
        del self.meta['BTC']
        with self.assertRaisesRegex(RuntimeError,'required asset BTC.*no approved spot pair'):
            self.load()

    def test_download_exception_aborts(self):
        del self.series['BTC']
        with self.assertRaisesRegex(RuntimeError,'required asset BTC failed to load'):
            self.load()

    def test_empty_candle_response_aborts(self):
        self.series['@BTC']={}
        with self.assertRaisesRegex(RuntimeError,'BTC.*no spot candles'):
            self.load()

    def test_interior_gap_aborts(self):
        del self.series['BTC'][self.warm+24*HOUR]
        with self.assertRaisesRegex(RuntimeError,'BTC.*incomplete perp candles: loaded 47/48'):
            self.load()

    def test_short_tail_aborts(self):
        for t in range(self.end-11*HOUR,self.end+1,HOUR):
            del self.series['@BTC'][t]
        with self.assertRaisesRegex(RuntimeError,'BTC.*incomplete spot candles: loaded 36/48'):
            self.load()

    def test_shorter_listing_prefix_allowed_per_leg(self):
        self.series['@BTC']={t:c for t,c in self.series['@BTC'].items() if t>self.warm+24*HOUR}
        _,_,_,counts=self.load()
        self.assertEqual(counts['BTC']['spot'],24)
        self.assertEqual(counts['BTC']['spot_expected'],24)
        self.assertEqual(counts['BTC']['perp'],48)
        self.assertEqual(counts['BTC']['spot_first_close_ms'],self.warm+25*HOUR)

    def test_truncated_prefix_is_not_treated_as_short_listing(self):
        outer=self
        class FakeAPI:
            def candles(self,coin,warm,end):
                candles=outer.series[coin]
                if coin=='@BTC' and end==outer.end:
                    return {h:c for h,c in candles.items() if h>outer.warm+24*HOUR}
                return {h:c for h,c in candles.items() if warm<h<=end}
        with patch.object(backtest,'ASSETS',self.assets), patch.object(backtest,'refresh',return_value=[(self.end,0.)]), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError,'BTC.*earlier candles exist'):
                backtest.load_history(FakeAPI(),None,self.meta,self.warm,self.end)

    def test_empty_funding_response_aborts(self):
        class FakeAPI:
            def candles(self,coin,warm,end):
                raise AssertionError('Must reject empty funding first')
        with patch.object(backtest,'ASSETS',self.assets), patch.object(backtest,'refresh',return_value=[]):
            with self.assertRaisesRegex(RuntimeError,'HYPE.*no funding settlements'):
                backtest.load_history(FakeAPI(),None,self.meta,self.warm,self.end)

    def test_shorter_listing_with_missing_tail_still_aborts(self):
        self.series['@BTC']={t:c for t,c in self.series['@BTC'].items() if self.warm+24*HOUR<t<self.end}
        with self.assertRaisesRegex(RuntimeError,'BTC.*incomplete spot candles: loaded 23/24'):
            self.load()

    def test_optional_external_benchmark_does_not_hide_required_asset_failure(self):
        series,_,_,_=self.load('ETH')
        self.assertEqual(list(series),list(self.assets))
        del self.meta['BTC']
        with self.assertRaisesRegex(RuntimeError,'required asset BTC'):
            self.load('ETH')

    def test_main_writes_loaded_assets_and_counts_to_json(self):
        meta=self.meta
        class FakeAPI:
            def markets(self): return meta
            def candles(self,coin,warm,end):
                return {h:dict(close=10.,high=10.,low=10.,volume=100.) for h in range(warm+HOUR,end+1,HOUR)}
        original=os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            try:
                os.chdir(tmp)
                with patch.object(backtest,'ASSETS',self.assets), patch.object(backtest,'API',FakeAPI), patch.object(backtest,'now_hour',return_value=1000*HOUR), patch.object(backtest,'refresh',side_effect=lambda s,a,n,w,e:[(h,0.) for h in range(w+HOUR,e+1,HOUR)]), patch('sys.argv',['backtest.py','--days','1','--benchmark','none']), contextlib.redirect_stdout(io.StringIO()):
                    backtest.main()
                results=json.loads(Path('data/backtest.json').read_text())['results']
                self.assertEqual(results['loaded_assets'],list(self.assets))
                self.assertEqual(results['configured_assets'],list(self.assets))
                self.assertEqual(results['candle_counts']['BTC']['spot'],31*24)
                self.assertEqual(results['candle_counts']['HYPE']['perp'],31*24)
                self.assertEqual(results['history_window']['full_window_candles'],31*24)
            finally:
                os.chdir(original)

    def test_failed_validation_does_not_write_report_or_replay(self):
        meta={'HYPE':self.meta['HYPE']}
        class FakeAPI:
            def markets(self): return meta
            def candles(self,coin,warm,end):
                return {h:dict(close=10.,high=10.,low=10.,volume=100.) for h in range(warm+HOUR,end+1,HOUR)}
        original=os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            try:
                os.chdir(tmp)
                with patch.object(backtest,'ASSETS',self.assets), patch.object(backtest,'API',FakeAPI), patch.object(backtest,'now_hour',return_value=1000*HOUR), patch.object(backtest,'refresh',return_value=[(999*HOUR,0.)]), patch.object(backtest,'step') as step, patch('sys.argv',['backtest.py','--days','1','--benchmark','none']), contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaisesRegex(RuntimeError,'required asset BTC'):
                        backtest.main()
                    step.assert_not_called()
                self.assertFalse(Path('data/backtest.json').exists())
            finally:
                os.chdir(original)

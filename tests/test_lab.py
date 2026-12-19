import unittest
from unittest.mock import patch
import lab

class LabTests(unittest.TestCase):
    def test_window_and_universe(self):
        meta,series,funding,prices,counts,warm,start,end=lab.load()
        self.assertEqual(list(series),list(lab.ASSETS))
        self.assertEqual(len(funding['BTC']),2880)
        self.assertEqual(len(series['NEAR'][0]),2054)
        self.assertEqual(end-start,90*lab.DAY)

    def test_corrupt_input_rejected(self):
        with patch.object(lab,'digest',return_value='bad'):
            with self.assertRaisesRegex(ValueError,'Checksum mismatch'):
                lab.load()

    def test_bad_threshold(self):
        for value in [float('nan'),6,5]:
            with self.assertRaises(ValueError):
                lab.run([value])

    def test_mismatch_stops_sweep(self):
        with patch.object(lab,'load',return_value=()),patch.object(lab,'replay',return_value={}) as run:
            with self.assertRaisesRegex(RuntimeError,'baseline mismatch'):
                lab.run([8])
            self.assertEqual(run.call_count,1)

    def test_control_offline(self):
        with patch('requests.sessions.Session.request',side_effect=AssertionError('network access')):
            cfg=lab.Config()
            result=lab.replay(cfg,*lab.load())
        self.assertEqual(result,lab.json.loads((lab.DATA/'control.json').read_text()))
        row=lab.metrics(result,cfg)
        self.assertEqual(row['entries'],6)
        self.assertAlmostEqual(row['slot_use_pct'],98.3641975308642)

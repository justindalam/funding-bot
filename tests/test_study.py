import json
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
import study as lab


class StudyTests(unittest.TestCase):
    def test_risk_and_recovery(self):
        r=lab.risk([100,90,95,100]+[100]*20+[99],100)
        self.assertAlmostEqual(r['drawdown_pct'],10)
        self.assertEqual(r['mean_drawdown_hours'],1.5)
        self.assertAlmostEqual(r['worst_day_pct'],-1)
        self.assertIsNone(r['worst_week_pct'])

    def test_flat_window(self):
        r=lab.risk([100]*169,100)
        for name in ('sharpe','sortino','calmar'):
            self.assertIsNone(r[name])
        self.assertEqual(r['worst_week_pct'],0)

    def test_grid(self):
        self.assertEqual(len(set(lab.GRID.values())),42)
        self.assertEqual(lab.GRID[lab.BASE],lab.DYNAMIC)

    def test_winner(self):
        def row(r,d,h=False,o=0):
            return dict(metrics=dict(return_pct=r,drawdown_pct=d,halted=h,open_end=o))
        self.assertEqual(lab.winner(dict(a=row(3,3),b=row(3,2),c=row(5,2,True),d=row(9,1,o=1))),'b')

    def test_walk_only_uses_training_scores(self):
        fs=[(t,) for t in range(2161)]
        def simulate(part,prices,c):
            training=len(part)==721
            return dict(metrics=dict(return_pct=c.forecast_days*(1 if training else -1),
                                     drawdown_pct=0,halted=False,open_end=0))
        with patch.object(lab,'run',simulate):
            folds=lab.walk(fs,{},dict(short=lab.Config(forecast_days=7),long=lab.DYNAMIC))
        self.assertEqual([f['test_start'] for f in folds],[720,1080,1440,1800])
        self.assertTrue(all(f['pick']=='long' and f['selected']==-30 for f in folds))
        self.assertEqual(folds[-1]['phase'],'Holdout')

    def test_shocks_do_not_mutate_source(self):
        m=dict(A=dict(spot=100,spot_volume=100,perp_volume=200,spot_candle=dict(volume=50,close=100)))
        self.assertEqual(lab.perturb(m,0,0,'10% depth')['A']['spot_candle']['volume'],5)
        self.assertEqual(lab.perturb(m,45*lab.DAY,0,'Spot −15%')['A']['spot'],85)
        self.assertEqual(lab.perturb(m,0,0,'Remove A'),{})
        self.assertEqual(m['A']['spot_candle']['volume'],50)
        self.assertEqual(m['A']['spot'],100)

    def test_offline_export(self):
        report=dict(runs={lab.BASE:dict(metrics=dict(entries=0))},stress={},capacity={},text='</script>')
        with tempfile.TemporaryDirectory() as tmp:
            out=Path(tmp)
            lab.export(report,out)
            self.assertEqual(json.loads((out/'study.json').read_text()),report)
            self.assertIn(r'\u003c/script>',(out/'dashboard.html').read_text())
            self.assertIn('entries',(out/'experiments.csv').read_text())

    def test_control_and_attribution(self):
        data=lab.load()
        r=lab.run(lab.frames(data),data[3],lab.DYNAMIC)
        lab.verify(r,lab.DATA/'dynamic-example/run-dynamic.json')
        self.assertAlmostEqual(sum(v['net'] for v in r['assets'].values()),r['metrics']['net_carry'])
        self.assertAlmostEqual(r['metrics']['net_carry']+r['metrics']['basis_pnl'],r['curve'][-1]-10000)

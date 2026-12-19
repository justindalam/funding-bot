import unittest
from dataclasses import replace

from fundbot.config import Config, HOUR
from fundbot.engine import new_state, step
from test_variants import cfg, snap, tick
from test_engine import T, history


class CombinedTests(unittest.TestCase):
    def test_combined_requires_dynamic_and_historical(self):
        with self.assertRaises(ValueError):
            Config(variant='combined')
        c=cfg('combined')
        with self.assertRaisesRegex(ValueError,'historical'):
            tick(new_state(c),c,0,{'HYPE':snap(historical=False)})

    def test_combined_basis_early_exit_and_idle_accrual(self):
        c=cfg('combined')
        s=new_state(c)
        tick(s,c,0)
        before=s['idle_eligible_cash']
        self.assertGreater(before,0)
        self.assertIn('HYPE',s['positions'])
        events=tick(s,c,1,{'HYPE':snap(spot=9.45)})
        self.assertAlmostEqual(s['idle_yield'],before*.05/(365*24))
        self.assertTrue(any(k=='exit' and 'early basis protection' in d for k,a,d in events))
        self.assertFalse(s['positions'])
        self.assertFalse(s['halt'])
        self.assertEqual(s['basis_cooldown']['HYPE'],T+25*HOUR)
        tick(s,c,2)
        self.assertFalse(s['positions'])
        self.assertGreater(s['idle_yield'],before*.05/(365*24))
        tick(s,c,25)
        self.assertIn('HYPE',s['positions'])
        events=tick(s,c,26,{'HYPE':snap(spot=8.5)})
        self.assertTrue(s['halt'])
        self.assertTrue(any(k=='exit' and 'basis blowout' in d for k,a,d in events))
        interest=s['idle_yield']
        tick(s,c,27)
        self.assertEqual(s['idle_yield'],interest)

    def test_zero_interest_combined_matches_basis(self):
        pair=[cfg('basis'), cfg('combined',idle_yield_apr=0)]
        states=[new_state(c) for c in pair]
        for i,m in enumerate([snap(), snap(), snap(spot=9.45),snap()]):
            events=[tick(s,c,i,{'HYPE':m}) for s,c in zip(states,pair)]
            self.assertEqual(events[0],events[1])
            for key in ('cash','positions','cost','funding','halt','basis_cooldown'):
                self.assertEqual(states[0].get(key),states[1].get(key))

    def test_explicit_benchmark_idle_overlay(self):
        # 50% per-asset cap does not cap the passive HYPE benchmark.
        # Low signal must still enter under the passive benchmark path.
        a,b=cfg('control'),cfg('idle')
        states=[new_state(c) for c in (a,b)]
        events=[[],[]]
        for i in range(3):
            t=T+i*HOUR
            for j,c in enumerate((a,b)):
                m={'HYPE':snap()}
                step(states[j],c,t,m,{'HYPE':history(t,0)},
                     {'HYPE':{t:10}},lambda *e:events[j].append(e),
                     benchmark=True,finish=i==2,prepared_signals={'HYPE':(0,0)})
        self.assertEqual(events[0],events[1])
        self.assertGreater(states[1]['idle_yield'],0)
        self.assertAlmostEqual(states[1]['cash']-states[0]['cash'],states[1]['idle_yield'])
        self.assertEqual(states[0]['cost'],states[1]['cost'])


if __name__=='__main__':
    unittest.main()

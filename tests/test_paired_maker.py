import unittest
from paired_maker import PAIRED_MAKER
from portfolio_study import OPTIONS

class PairedMakerPresetTests(unittest.TestCase):
    def test_exact_selected_research_configuration(self):
        self.assertEqual(PAIRED_MAKER, OPTIONS['75%, paired maker only'][0])
        self.assertFalse(PAIRED_MAKER.portfolio_hybrid)
        self.assertTrue(PAIRED_MAKER.portfolio_basis)
        self.assertEqual(PAIRED_MAKER.execution_mode,'maker')
        self.assertEqual(PAIRED_MAKER.idle_yield_apr,0)
        self.assertEqual(PAIRED_MAKER.max_asset_share,.75)
        self.assertEqual(PAIRED_MAKER.maker_timeout_hours,4)

import unittest
from fundbot.market import API, SPOT_ALIASES
from live import spot_inventory

class AliasTests(unittest.TestCase):
    def markets(self, pairs):
        tokens=[dict(index=0,name='USDC',szDecimals=2)]
        universe=[]; ctx=[]
        for i,(index,name,volume) in enumerate(pairs,1):
            tokens.append(dict(index=i,name=name,szDecimals=i))
            universe.append(dict(index=index,name=f'@{index}',tokens=[i,0]))
            ctx.append(dict(coin=f'@{index}',midPx='10',dayNtlVlm=str(volume)))
        names=['BTC','HYPE','PURR','OTHER']+[a for a,_ in SPOT_ALIASES.values() if a!='BTC']
        api=API(); api.post=lambda p: ({'tokens':tokens,'universe':universe},ctx) if p['type']=='spotMetaAndAssetCtxs' else ({'universe':[dict(name=n,szDecimals=3,maxLeverage=2) for n in names]},[dict(midPx='10',markPx='10',dayNtlVlm='100',openInterest='100') for _ in names])
        return api.markets()
    def test_all_pinned_pairs(self):
        m=self.markets([(i,token,1000) for i,(a,token) in SPOT_ALIASES.items()]);
        for i,(a,token) in SPOT_ALIASES.items():
            self.assertEqual(m[a]['spot_coin'],f'@{i}'); self.assertEqual(m[a]['spot_token'],token); self.assertEqual(m[a]['spot_volume'],1000)
    def test_impostor_rejected(self):
        self.assertNotIn('spot_coin',self.markets([(999,'BTC',1e9),(998,'UBTC',1e9)])['BTC'])
        self.assertEqual(self.markets([(999,'BTC',1e9),(142,'UBTC',1)])['BTC']['spot_coin'],'@142')
    def test_pin_wrong_token_fails_closed(self):
        self.assertNotIn('spot_coin',self.markets([(142,'BTC',1e9)])['BTC'])
    def test_unmapped_highest_volume(self):
        m=self.markets([(800,'OTHER',1),(801,'OTHER',2)])['OTHER'];self.assertEqual(m['spot_coin'],'@801');self.assertEqual(m['spot_decimals'],2)
    def test_hype_purr_unchanged(self):
        m=self.markets([(800,'HYPE',1),(801,'PURR',2)]);self.assertEqual(m['HYPE']['spot_coin'],'@800');self.assertEqual(m['PURR']['spot_coin'],'@801')
    def test_unmapped_pair_at_reused_pin(self):
        m=self.markets([(142,'HYPE',1)]);self.assertEqual(m['HYPE']['spot_coin'],'@142');self.assertNotIn('spot_coin',m['BTC'])
    def test_spot_balance_uses_pinned_token_index(self):
        balances=[{'coin':'UBTC','token':99,'total':'100'},{'coin':'UBTC','token':42,'total':'1'}]
        self.assertEqual(spot_inventory(balances,'UBTC',42),1)
        self.assertEqual(spot_inventory(balances,'UBTC',41),0)
        self.assertEqual(spot_inventory([],'UBTC',42),0)

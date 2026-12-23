import unittest
import tradable


class ShareExchangeHaltTests(unittest.TestCase):
    issuer = dict(ex='tse', code='6674', name='鋐寶科技',
                  company_name='鋐寶科技股份有限公司', listing_date='20181128')

    def test_notice_window(self):
        for date, halted in [('2026-12-22', False), ('2026-12-23', True),
                             ('2026-12-30', True), ('2026-12-31', False)]:
            with self.subTest(date=date):
                kept, excluded = tradable.active_events(
                    [self.issuer], tradable.share_exchange_halts(), date)
                self.assertEqual(len(excluded), int(halted))
                self.assertEqual(kept, [] if halted else [self.issuer])
                if halted:
                    self.assertIn('twse.com.tw/', excluded[0]['official_source'])

    def test_unrelated_and_relisted_securities_stay(self):
        others = [dict(self.issuer, **change) for change in
                  [dict(ex='otc'), dict(code='6675'), dict(company_name='other'),
                   dict(listing_date='20261224')]]
        for symbol in others:
            self.assertEqual(tradable.active_events(
                [symbol], tradable.share_exchange_halts(), '2026-12-24'), ([symbol], []))

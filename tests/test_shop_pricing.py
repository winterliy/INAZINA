import unittest

from managers.shop_pricing import next_shop_price


class ShopPricingTests(unittest.TestCase):
    def price(self, sold, **changes):
        policy = dict(current=1000, target=100, floor=800, ceiling=1200,
                      sensitivity_bps=1000)
        return next_shop_price(sold=sold, **(policy | changes))

    def test_demand(self):
        self.assertEqual([self.price(n) for n in (0, 50, 100, 150, 100000)],
                         [900, 950, 1000, 1050, 1100])

    def test_limits(self):
        self.assertEqual(self.price(0, current=810), 800)
        self.assertEqual(self.price(200, current=1190), 1200)
        self.assertEqual(self.price(200, sensitivity_bps=0), 1000)

    def test_rounding(self):
        self.assertEqual(self.price(150, current=1010), 1061)
        self.assertEqual(self.price(50, current=1010), 959)

    def test_invalid(self):
        for policy in (dict(target=0), dict(floor=1001), dict(sensitivity_bps=-1)):
            with self.assertRaises(ValueError):
                self.price(1, **policy)
        with self.assertRaises(TypeError):
            self.price(1.5)

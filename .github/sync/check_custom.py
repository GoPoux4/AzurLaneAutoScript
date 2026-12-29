"""Run the fork's Windows tests and exercise AP box selection without a device."""
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

# This file is on master, but all application code and tests come from candidate/.
sys.path.insert(0, str(Path.cwd()))


class ActionPointOrderTest(unittest.TestCase):
    def test_small_first(self):
        from module.os_handler.action_point import ACTION_POINT_BOX, ActionPointHandler

        args = json.loads(Path('module/config/argument/args.json').read_text(encoding='utf-8'))
        order = args['OpsiGeneral']['OpsiGeneral']['ActionPointBoxOrder']
        self.assertIn('small_first', order['option'])
        self.assertIn('auto', order['option'])

        for stock, expected in [([0, 1, 1, 1], 20), ([0, 0, 1, 1], 50), ([0, 0, 0, 1], 100)]:
            with self.subTest(stock=stock):
                handler = Mock(
                    _action_point_box=stock, _action_point_current=0,
                    _action_point_total=sum(ACTION_POINT_BOX[i] * n for i, n in enumerate(stock)),
                    config=SimpleNamespace(OpsiGeneral_ActionPointBoxOrder='small_first',
                                           OpsiGeneral_BuyActionPointLimit=0, OS_ACTION_POINT_PRESERVE=0))

                def use_box():
                    index, = handler.action_point_set_button.call_args[0]
                    handler._action_point_current += ACTION_POINT_BOX[index]

                handler.action_point_use.side_effect = use_box
                self.assertTrue(ActionPointHandler.handle_action_point(handler, None, None, cost=5))
                handler.action_point_set_button.assert_called_once()
                handler.action_point_use.assert_called_once_with()
                self.assertEqual(handler._action_point_current, expected)


if __name__ == '__main__':
    suite = unittest.defaultTestLoader.discover('tests', pattern='test_*.py')
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(ActionPointOrderTest))
    result = unittest.TextTestRunner().run(suite)
    if result.testsRun < 62 or result.skipped:
        sys.exit('Expected all 61 Windows tests and the AP box check to run.')
    sys.exit(0 if result.wasSuccessful() else 1)

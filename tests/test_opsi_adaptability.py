import json
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, call, patch

from module.config.config import TaskEnd
from module.config.config_updater import ConfigUpdater
from module.os.adaptability import OCR_OS_ADAPTABILITY, adaptability_ready
from module.os.operation_siren import OperationSiren


TASKS = {
    'OpsiObscure': OperationSiren.os_obscure,
    'OpsiAbyssal': OperationSiren.os_abyssal,
    'OpsiArchive': OperationSiren.os_archive,
    'OpsiStronghold': OperationSiren.os_stronghold,
}


class AdaptabilityTest(unittest.TestCase):
    def setUp(self):
        ocr = patch.object(OCR_OS_ADAPTABILITY, 'ocr', return_value=[203, 203, 156])
        self.ocr = ocr.start()
        self.addCleanup(ocr.stop)

    @staticmethod
    def campaign(task, *enabled):
        campaign = Mock()
        campaign.config.task.command = task
        campaign.config.OpsiObscure_ForceRun = False
        settings = {f'{name}.OpsiAdaptability.CheckAdaptability': True for name in enabled}
        campaign.config.cross_get.side_effect = lambda keys, default=None: settings.get(keys, default)
        campaign.config.task_stop.side_effect = TaskEnd
        campaign.is_in_opsi_explore.return_value = False
        return campaign

    def test_independent_settings_and_legacy_profile(self):
        args = json.loads(Path('module/config/argument/args.json').read_text(encoding='utf-8'))
        template = json.loads(Path('config/template.json').read_text(encoding='utf-8'))
        self.assertEqual({t for t, groups in args.items() if 'OpsiAdaptability' in groups}, set(TASKS))
        for task in TASKS:
            option = args[task]['OpsiAdaptability']['CheckAdaptability']
            self.assertEqual(option['type'], 'checkbox')
            self.assertIs(option['value'], False)
            self.assertIs(template[task].pop('OpsiAdaptability')['CheckAdaptability'], False)
        updater = ConfigUpdater()
        profile = updater.config_update(template)
        profile['OpsiAbyssal']['OpsiAdaptability']['CheckAdaptability'] = True
        profile['OpsiMonthBoss']['OpsiMonthBoss']['CheckAdaptability'] = False
        updated = updater.config_update(profile)
        for task in TASKS:
            self.assertEqual(updated[task]['OpsiAdaptability']['CheckAdaptability'], task == 'OpsiAbyssal')
        self.assertFalse(updated['OpsiMonthBoss']['OpsiMonthBoss']['CheckAdaptability'])

    def test_disabled_does_not_open_globe_or_read_ocr(self):
        campaign = self.campaign('OpsiObscure', 'OpsiAbyssal')
        OperationSiren.os_obscure(campaign)
        campaign.clear_obscure.assert_called_once_with()
        campaign.os_map_goto_globe.assert_not_called()
        self.ocr.assert_not_called()

    def test_disabled_archive_keeps_daily_checkout_unchanged(self):
        campaign = self.campaign('OpsiDaily')
        campaign.loop.return_value = [None]
        campaign.get_zone_pinned_name.return_value = 'ARCHIVE'
        self.assertEqual(OperationSiren.os_get_next_mission(campaign), 'pinned_at_archive_zone')
        self.ocr.assert_not_called()
        campaign.globe_enter.assert_called_once()

    def test_each_task_defers_before_spending_even_when_forced(self):
        for task, run in TASKS.items():
            for values in ([202, 999, 999], [999, 202, 999], [999, 999, 155]):
                with self.subTest(task=task, values=values):
                    campaign = self.campaign(task, task)
                    setattr(campaign.config, task + '_ForceRun', True)
                    campaign.config.check_task_switch.side_effect = AssertionError('Entered a gated task')
                    self.ocr.return_value = values
                    with self.assertRaises(TaskEnd), patch('module.os.tasks.archive.VoucherShop') as shop:
                        run(campaign)
                    campaign.config.task_delay.assert_called_once_with(minute=120)
                    campaign.config.opsi_task_delay.assert_not_called()
                    campaign.os_map_goto_globe.assert_called_once_with(unpin=False)
                    campaign.os_globe_goto_map.assert_called_once_with()
                    campaign.clear_obscure.assert_not_called()
                    campaign.clear_abyssal.assert_not_called()
                    campaign.clear_stronghold.assert_not_called()
                    campaign.os_finish_daily_mission.assert_not_called()
                    shop.assert_not_called()

    def test_exact_minimum_is_enough_and_checked_once_per_run(self):
        campaign = self.campaign('OpsiAbyssal', 'OpsiAbyssal')
        campaign.clear_abyssal.side_effect = [None, TaskEnd]
        with self.assertRaises(TaskEnd):
            OperationSiren.os_abyssal(campaign)
        self.assertEqual(campaign.clear_abyssal.call_count, 2)
        campaign.os_map_goto_globe.assert_called_once_with(unpin=False)
        campaign.os_globe_goto_map.assert_called_once_with()
        campaign.config.task_delay.assert_not_called()

    def test_ocr_retries_with_new_frames_and_fails_closed(self):
        for values in ([None, [0, 0, 0], [203, 203]], [[999, 999, 999], [190, 200, 170], [0, 0, 0]]):
            campaign = self.campaign('OpsiObscure', 'OpsiObscure')
            self.ocr.side_effect = values
            with self.assertRaises(TaskEnd):
                OperationSiren.os_obscure(campaign)
            self.assertEqual(campaign.device.screenshot.call_count, 2)
            campaign.config.task_delay.assert_called_once_with(minute=120)
            campaign.clear_obscure.assert_not_called()
        self.ocr.side_effect = [ValueError('OCR'), [208, 210, 198], [208, 210, 198]]
        self.assertTrue(adaptability_ready(campaign, 'OpsiObscure'))

    def test_single_spurious_reading_cannot_pass_or_block_the_check(self):
        campaign = self.campaign('OpsiStronghold', 'OpsiStronghold')
        high, low = [250, 240, 230], [200, 200, 150]
        self.ocr.side_effect = [low, high, low]
        self.assertFalse(adaptability_ready(campaign, 'OpsiStronghold'))
        self.ocr.side_effect = [high, low, high]
        self.assertTrue(adaptability_ready(campaign, 'OpsiStronghold'))

    def test_cross_month_skips_only_the_gated_step_and_continues_to_farming(self):
        self.ocr.return_value = [110, 120, 130]
        for task, other in [('OpsiAbyssal', 'OBSCURE'), ('OpsiObscure', 'ABYSSAL')]:
            campaign = self.campaign('OpsiCrossMonth', task)
            campaign.os_finish_daily_mission.return_value = 1
            campaign.storage_get_next_item.return_value = False
            campaign.zone_select.side_effect = TaskEnd
            reset = datetime(2027, 1, 1)
            with patch('module.os.tasks.cross_month.get_os_next_reset', return_value=reset), \
                    patch('module.os.tasks.cross_month.datetime') as clock:
                clock.now.return_value = reset
                with self.assertRaises(TaskEnd):
                    OperationSiren.os_cross_month(campaign)
            campaign.storage_get_next_item.assert_called_once_with(other, use_logger=True)
            campaign.zone_select.assert_called_once_with(hazard_level=3)
            campaign.config.task_delay.assert_not_called()

    def test_daily_skips_blocked_archive_and_checks_the_next_row(self):
        self.ocr.return_value = [150, 150, 150]
        for boss, offset in [(False, (-20, 100, 20, 150)), (True, (-20, 225, 20, 275))]:
            campaign = self.campaign('OpsiDaily', 'OpsiArchive')
            campaign.os_get_next_mission.side_effect = lambda **kw: OperationSiren.os_get_next_mission(campaign, **kw)
            campaign.loop.return_value = [None]
            campaign.appear.return_value = boss
            campaign.match_template_color.side_effect = [True, True, False]
            campaign.get_zone_pinned_name.side_effect = ['ARCHIVE', 'SAFE']
            self.assertEqual(OperationSiren.os_finish_daily_mission(campaign), 1)
            self.assertEqual(campaign.match_template_color.call_args_list[1][1]['offset'], offset)
            campaign.os_map_goto_globe.assert_not_called()
            campaign.os_globe_goto_map.assert_called_once_with()
            campaign.globe_enter.assert_called_once()
            campaign.run_auto_search.assert_called_once()

    def test_passed_archive_keeps_original_checkout_without_checking_direct_entry_twice(self):
        for task in ('OpsiArchive', 'OpsiDaily', 'OpsiCrossMonth'):
            campaign = self.campaign(task, 'OpsiArchive')
            campaign.loop.return_value = [None]
            campaign.get_zone_pinned_name.return_value = 'ARCHIVE'
            self.assertEqual(OperationSiren.os_get_next_mission(campaign), 'pinned_at_archive_zone')
            campaign.globe_enter.assert_called_once()
            campaign.os_globe_goto_map.assert_not_called()
            if task == 'OpsiArchive':
                self.ocr.assert_not_called()

    def test_full_list_does_not_loop_when_only_the_blocked_archive_remains(self):
        campaign = self.campaign('OpsiDaily', 'OpsiArchive')
        campaign.os_mission_overview_accept.side_effect = [False]
        campaign.os_finish_daily_mission.side_effect = lambda: OperationSiren.os_finish_daily_mission(campaign)
        campaign.os_get_next_mission.side_effect = ['archive_deferred', False]
        OperationSiren.os_daily(campaign)
        self.assertEqual(campaign.os_get_next_mission.call_args_list,
                         [call(skip_archive=False), call(skip_archive=True)])
        campaign.config.task_delay.assert_called_once_with(minute=120)


if __name__ == '__main__':
    unittest.main()

"""Optional adaptability checks for OpSi tasks, including indirect mission entry."""

from module.logger import logger
from module.os_handler.action_point import OCR_OS_ADAPTABILITY


MIN_ADAPTABILITY = (203, 203, 156)  # Attack, durability, recovery
RETRY_MINUTES = 120


def _read_adaptability(device):
    """Require two matching readings from up to three frames before spending a coordinate."""
    readings = set()
    for attempt in range(3):
        if attempt:
            device.screenshot()
        try:
            values = OCR_OS_ADAPTABILITY.ocr(device.image)
        except ValueError as exc:
            logger.warning(f'Invalid adaptability OCR: {exc}')
            continue
        # Digit returns zero for an empty field while the globe is still loading.
        if not isinstance(values, (list, tuple)) or len(values) != 3:
            continue
        if not all(isinstance(value, int) and value > 0 for value in values):
            continue
        values = tuple(values)
        if values in readings:
            return values
        readings.add(values)
    return None


def adaptability_ready(campaign, task, *, on_globe=False):
    """Consult the target task's own setting, even during daily or cross-month runs."""
    if not campaign.config.cross_get(f'{task}.OpsiAdaptability.CheckAdaptability', default=False):
        return True

    if not on_globe:
        campaign.os_map_goto_globe(unpin=False)
    values = _read_adaptability(campaign.device)
    if not on_globe:
        campaign.os_globe_goto_map()

    if values is None:
        logger.warning(f'{task}: unable to confirm adaptability, skipping')
        return False
    ready = all(value >= minimum for value, minimum in zip(values, MIN_ADAPTABILITY))
    logger.info(f'{task}: adaptability {values}, required {MIN_ADAPTABILITY}, ready={ready}')
    return ready


def require_adaptability(campaign):
    """Defer only the scheduled task. A forced run still needs enough adaptability."""
    if not adaptability_ready(campaign, campaign.config.task.command):
        campaign.config.task_delay(minute=RETRY_MINUTES)
        campaign.config.task_stop()

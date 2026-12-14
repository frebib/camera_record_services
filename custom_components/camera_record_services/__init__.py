"""
Custom integration: camera_record_services (fork-v1-rev11)

Converted from pyscript script fork-v1-rev11. Provides two services
callable from automations:

  camera_record_services.camera_start_recording
    entity_id:        camera.my_camera        # required
    filename:         /media/clip.mp4         # required — plain string, template on the HA side
    duration:         30                      # optional, seconds, default 30
    lookback:         0                       # optional, seconds, default 0
    stop_trigger:     [ ...triggers... ]      # optional — one or more standard HA triggers
                                              # (state, numeric_state, template, ...). The
                                              # recording stops as soon as ANY of them fires.
                                              # Use `for:` on a state trigger for "at least".
  camera_record_services.camera_stop_recording
    entity_id:        camera.my_camera        # required
Both services are best-effort. camera_stop_recording will silently no-op if
no recording is in progress or if the stream does not exist yet.

No custom state entities are created or maintained by this integration.

Installation
------------
Place this directory at:
  <config>/custom_components/camera_record_services/

Then restart HA and add the integration via Settings → Integrations → Add Integration.
"""

import asyncio
import logging
import os

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.trigger import (
    async_initialize_triggers,
    async_validate_trigger_config,
)
from homeassistant.helpers.typing import ConfigType

_LOGGER = logging.getLogger(__name__)

from .const import DOMAIN

# The string value of stream.const.RECORDER_PROVIDER.
# We import it at runtime so that if the constant is ever renamed we get a
# clean ImportError rather than a silent wrong-key miss. The fallback keeps
# things working on older HA versions that already had the string as "recorder".
try:
    from homeassistant.components.stream.const import RECORDER_PROVIDER as _RECORDER_PROVIDER
except ImportError:
    _RECORDER_PROVIDER = "recorder"


# Minimum valid recording file size in bytes. Files smaller than this contain
# only the MP4 container header with no actual video data — indicating the
# stream failed to capture anything meaningful.
_MIN_RECORDING_SIZE = 1024


def _get_camera(hass, entity_id):
    """Return the Camera entity object, or None if not found."""
    component = hass.data.get("camera")
    if component is None:
        _LOGGER.error("camera_record_services: camera component not loaded")
        return None
    camera = component.get_entity(entity_id)
    if camera is None:
        _LOGGER.error(
            "camera_record_services: entity '%s' not found in camera component",
            entity_id,
        )
    return camera


async def _check_recording_file(filename):
    """Validate that a recording file exists and contains real video data.

    Waits up to 5 seconds (1 second at a time) for the final file to appear
    and reach a valid size — covering cameras that are slow to finalise the
    MP4 after async_record returns.

    If the final file is still not found after 5 attempts, checks for a .tmp
    version left behind by a failed stream rename and renames it if present
    (6.7 safety fix — only renames if the final file does NOT already exist).

    In all cases, checks the file size is above _MIN_RECORDING_SIZE to
    confirm actual video data was written.

    Returns True if a valid recording file is confirmed, False otherwise.
    """
    for attempt in range(5):
        await asyncio.sleep(1)
        if os.path.isfile(filename):
            size = os.path.getsize(filename)
            if size > _MIN_RECORDING_SIZE:
                return True

    # Final file not found after 5 attempts — try .tmp fallback.
    tmp_path = filename + ".tmp"
    if not os.path.isfile(filename) and os.path.isfile(tmp_path):
        try:
            os.rename(tmp_path, filename)
        except OSError as err:
            _LOGGER.error(
                "camera_record_services: failed to rename .tmp file '%s': %s",
                tmp_path,
                err,
            )
            return False

        if os.path.isfile(filename):
            size = os.path.getsize(filename)
            if size > _MIN_RECORDING_SIZE:
                return True
            _LOGGER.warning(
                "camera_record_services: renamed .tmp file '%s' is too small (%d bytes) "
                "— no real video data was captured",
                filename,
                size,
            )
            return False

    if not os.path.isfile(filename) and not os.path.isfile(tmp_path):
        _LOGGER.warning(
            "camera_record_services: neither '%s' nor '%s' found after 5 seconds "
            "— stream object may have failed silently",
            filename,
            tmp_path,
        )

    return False


def _normalize_stop_triggers(stop_trigger):
    """Return `stop_trigger` as a list of trigger config dicts, or None if unset.

    The trigger selector yields a list; a single trigger dict is accepted too
    (e.g. when the service is called from YAML). Raises ValueError for
    malformed input.
    """
    if not stop_trigger:
        return None

    if isinstance(stop_trigger, dict):
        return [dict(stop_trigger)]

    if isinstance(stop_trigger, (list, tuple)):
        configs = []
        for item in stop_trigger:
            if not isinstance(item, dict):
                raise ValueError("'stop_trigger' entries must be trigger objects")
            configs.append(dict(item))
        return configs or None

    raise ValueError("'stop_trigger' must be a trigger or a list of triggers")


async def camera_start_recording(hass, entity_id=None, filename=None, duration=30, lookback=0, stop_trigger=None, extend_running_task=True):
    """Start recording a camera stream to a file.

    Replicates camera.record but registers under camera_record_services so it
    can be extended alongside camera_stop_recording without touching HA core.
    """
    _LOGGER.info("camera_start_recording: called with entity_id='%s' filename='%s' duration=%s lookback=%s stop_trigger=%s extend_running_task=%s", entity_id, filename, duration, lookback, stop_trigger, extend_running_task)

    if entity_id is None or filename is None:
        _LOGGER.error("camera_start_recording: 'entity_id' and 'filename' are both required")
        return

    try:
        stop_trigger_configs = _normalize_stop_triggers(stop_trigger)
        if stop_trigger_configs:
            stop_trigger_configs = cv.TRIGGER_SCHEMA(stop_trigger_configs)
            stop_trigger_configs = await async_validate_trigger_config(
                hass, stop_trigger_configs
            )
    except Exception as err:  # ValueError, schema errors, unknown trigger platform...
        _LOGGER.error("camera_start_recording: invalid stop condition: %r", err)
        return

    camera = _get_camera(hass, entity_id)
    if camera is None:
        return

    # async_create_stream returns the existing Stream if already alive,
    # or creates a new one. It mirrors what camera.__init__ does in
    # async_handle_record_service.
    stream = await camera.async_create_stream()
    if stream is None:
        _LOGGER.error(
            "camera_start_recording: could not create stream for '%s' — "
            "does the camera support streaming?",
            entity_id,
        )
        return

    # If a recording is already in progress, optionally extend it and return early.
    recorder_output = stream.outputs().get(_RECORDER_PROVIDER)
    if recorder_output is not None:
        if extend_running_task:
            try:
                # --- OPTIMISTIC CALL ---
                # Optimistically try to extend the timer.
                recorder_output.idle_timer.awake()
                _LOGGER.info(
                    "camera_start_recording: '%s' is already recording to '%s' - this task has been extended. "
                    "New request ignored: filename='%s' duration=%s lookback=%s stop_trigger=%s",
                    entity_id, recorder_output.video_path, filename, duration, lookback, stop_trigger,
                )
            except Exception as err:
                # --- ERROR DIAGNOSIS ---
                # An error occurred. Let's figure out if it's because the API changed
                # or if something else went wrong.

                # 1. Check for the 'idle_timer' attribute
                timer_exists = hasattr(recorder_output, 'idle_timer')

                # 2. Check for the 'awake' method
                # (Use nested getattr with defaults to ensure this check never crashes)
                method_exists = callable(
                    getattr(getattr(recorder_output, 'idle_timer', None), 'awake', None)
                )

                if not timer_exists or not method_exists:
                    # The internal API has changed/removed.
                    # We include the diagnostic details in the error message.
                    raise HomeAssistantError(
                        f"Cannot extend recording: Internal API mismatch. "
                        f"idle_timer found: {timer_exists}, awake method found: {method_exists}. "
                        f"The Stream component structure has likely changed and this integration needs an update."
                    ) from err

                # The API exists, so the error was a genuine runtime error (e.g. inside awake()).
                # Log the technical details and re-raise the original exception.
                _LOGGER.error(
                    "camera_start_recording: Failed to extend recording for '%s' due to an internal error: %s",
                    entity_id,
                    err
                )
                raise
        return

    try:
        _LOGGER.info(
            "camera_start_recording: starting recording '%s' → %s (duration=%ss, lookback=%ss)",
            entity_id,
            filename,
            duration,
            lookback,
        )

        if stop_trigger_configs:
            stop_event = asyncio.Event()

            async def _stop_trigger_fired(run_variables, context=None):
                trigger_info = (run_variables or {}).get("trigger", {})
                _LOGGER.info(
                    "camera_start_recording: stop trigger fired for '%s' (%s)",
                    entity_id,
                    trigger_info.get("description", "no description"),
                )
                stop_event.set()

            # Home Assistant's trigger machinery does the heavy lifting here,
            # including `for:` timers (which are cancelled if the condition
            # stops holding) and all trigger platforms.
            detach_triggers = await async_initialize_triggers(
                hass,
                stop_trigger_configs,
                _stop_trigger_fired,
                DOMAIN,
                f"{DOMAIN} stop trigger ({entity_id})",
                _LOGGER.log,
            )
            if detach_triggers is None:
                _LOGGER.error(
                    "camera_start_recording: could not set up stop trigger for '%s' — "
                    "recording not started",
                    entity_id,
                )
                return

            try:
                # Run recording as a background task so we can race it against
                # the stop trigger.
                record_task = asyncio.create_task(
                    stream.async_record(
                        video_path=str(filename),
                        duration=int(duration),
                        lookback=int(lookback),
                    )
                )
                stop_task = asyncio.create_task(stop_event.wait())

                # Wait for whichever completes first.
                done, _ = await asyncio.wait(
                    [record_task, stop_task],
                    return_when=asyncio.FIRST_COMPLETED,
                )

                if record_task not in done:
                    # Stop trigger fired before duration expired — stop the recording.
                    _LOGGER.info("camera_start_recording: stop trigger fired — stopping recording")
                    recorder_output = stream.outputs().get(_RECORDER_PROVIDER)
                    if recorder_output is not None:
                        await stream.remove_provider(recorder_output)
                    # Wait for record_task to finish cleanly after the stop signal.
                    await record_task
                else:
                    # Duration expired naturally — cancel the waiter.
                    stop_task.cancel()
            finally:
                # Always detach: also cancels any pending `for:` timer.
                detach_triggers()
        else:
            # No stop condition — await directly.
            await stream.async_record(
                video_path=str(filename),
                duration=int(duration),
                lookback=int(lookback),
            )

        await _check_recording_file(str(filename))
        _LOGGER.info(
            "camera_start_recording: recording completed for '%s' → %s",
            entity_id,
            filename,
        )
    except Exception as err:  # HomeAssistantError, OSError, etc.
        _LOGGER.error(
            "camera_start_recording: failed to start recording for '%s': %s",
            entity_id,
            err,
        )


async def camera_stop_recording(hass, entity_id=None):
    """Stop an in-progress camera recording.

    This is best-effort:
    - If no stream exists, silently returns.
    - If no recording is in progress, silently returns.
    - The actual file will be finalised at the next segment boundary,
      identical to normal end-of-duration behaviour.
    - There is no guarantee that anything was recorded.
    """
    _LOGGER.info("camera_stop_recording: called with entity_id='%s'", entity_id)

    if entity_id is None:
        _LOGGER.error("camera_stop_recording: 'entity_id' is required")
        return

    camera = _get_camera(hass, entity_id)
    if camera is None:
        return

    # camera.stream is None until the first stream is created.
    stream = getattr(camera, "stream", None)
    if stream is None:
        _LOGGER.debug(
            "camera_stop_recording: '%s' has no active stream, nothing to stop",
            entity_id,
        )
        return

    # Use the public outputs() method (returns a MappingProxyType copy of
    # the internal outputs dict) rather than accessing _outputs directly.
    recorder_output = stream.outputs().get(_RECORDER_PROVIDER)

    if recorder_output is None:
        _LOGGER.debug(
            "camera_stop_recording: no recording in progress for '%s'",
            entity_id,
        )
        return

    try:
        # remove_provider signals the recorder_save_worker thread, drains
        # its queue, finalises the MP4 container and flushes to disk —
        # exactly the same teardown path as normal end-of-duration.
        await stream.remove_provider(recorder_output)
        await _check_recording_file(recorder_output.video_path)
        _LOGGER.info(
            "camera_stop_recording: recording stopped for '%s'", entity_id
        )
    except Exception as err:
        _LOGGER.error(
            "camera_stop_recording: error while stopping recording for '%s': %s",
            entity_id,
            err,
        )


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the camera_record_services integration."""
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up camera_record_services from a config entry."""

    async def handle_camera_start_recording(call: ServiceCall) -> None:
        await camera_start_recording(
            hass,
            entity_id=call.data.get("entity_id"),
            filename=call.data.get("filename"),
            duration=call.data.get("duration", 30),
            lookback=call.data.get("lookback", 0),
            stop_trigger=call.data.get("stop_trigger"),
            extend_running_task=call.data.get("extend_running_task", True),
        )

    async def handle_camera_stop_recording(call: ServiceCall) -> None:
        await camera_stop_recording(
            hass,
            entity_id=call.data.get("entity_id"),
        )

    hass.services.async_register(DOMAIN, "camera_start_recording", handle_camera_start_recording)
    hass.services.async_register(DOMAIN, "camera_stop_recording", handle_camera_stop_recording)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    hass.services.async_remove(DOMAIN, "camera_start_recording")
    hass.services.async_remove(DOMAIN, "camera_stop_recording")
    return True

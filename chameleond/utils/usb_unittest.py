# -*- coding: utf-8 -*-
# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Unit tests for USBAudioController configfs support."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.modules.setdefault("serial", MagicMock())

from chameleond.devices import analog_audio_testbed
from chameleond.devices import usb_audio_flow
from chameleond.utils import audio
from chameleond.utils import gadget_configfs
from chameleond.utils import ids
from chameleond.utils import usb


class TestUSBAudioController(unittest.TestCase):
    """Tests for USBAudioController using configfs uac2."""

    def setUp(self):
        super().setUp()
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp_dir.cleanup)
        self._configfs_dir = Path(self._tmp_dir.name) / "usb_gadget"
        self._configfs_dir.mkdir(parents=True)

        self._patch_cfg = patch.object(
            gadget_configfs, "CONFIGFS_DEFAULT_PATH", self._configfs_dir
        )
        self._patch_cfg.start()
        self.addCleanup(self._patch_cfg.stop)

        self._patch_check_output = patch(
            "chameleond.utils.usb.subprocess.check_output",
            side_effect=[b"5.4.94\n", b""],
        )
        self._patch_check_output.start()
        self.addCleanup(self._patch_check_output.stop)

        self._patch_output = patch(
            "chameleond.utils.usb.system_tools.SystemTools.Output",
            return_value="Module Size Used by\n",
        )
        self.mock_output = self._patch_output.start()
        self.addCleanup(self._patch_output.stop)

        self._patch_call = patch(
            "chameleond.utils.usb.system_tools.SystemTools.Call"
        )
        self.mock_call = self._patch_call.start()
        self.addCleanup(self._patch_call.stop)

        self._patch_set_udc = patch.object(
            gadget_configfs, "SetUDC", side_effect=self._fake_set_udc
        )
        self.mock_set_udc = self._patch_set_udc.start()
        self.addCleanup(self._patch_set_udc.stop)

        self._patch_reset_udc = patch.object(
            gadget_configfs, "ResetUDC", side_effect=self._fake_reset_udc
        )
        self.mock_reset_udc = self._patch_reset_udc.start()
        self.addCleanup(self._patch_reset_udc.stop)

        # Kernel configfs rmdir() succeeds with virtual attribute files present;
        # regular /tmp directories require rmtree once UDC is cleared.
        self._patch_remove_gadget = patch.object(
            gadget_configfs,
            "RemoveGadget",
            side_effect=self._fake_remove_gadget,
        )
        self.mock_remove_gadget = self._patch_remove_gadget.start()
        self.addCleanup(self._patch_remove_gadget.stop)

        self.ctrl = usb.USBAudioController()

    def _fake_set_udc(self, gadget_name):
        udc_file = self._configfs_dir / gadget_name / "UDC"
        udc_file.write_text("ffb40000.usb\n", encoding="utf-8")

    def _fake_reset_udc(self, gadget_name):
        udc_file = self._configfs_dir / gadget_name / "UDC"
        if udc_file.exists():
            udc_file.write_text("\n", encoding="utf-8")

    def _fake_remove_gadget(self, gadget_name):
        gadget_dir = self._configfs_dir / gadget_name
        if gadget_dir.exists():
            udc_file = gadget_dir / "UDC"
            if udc_file.exists():
                self.assertEqual(
                    udc_file.read_text(encoding="utf-8").strip(), ""
                )
            shutil.rmtree(gadget_dir)

    def test_enable_and_disable_driver(self):
        self.assertFalse(self.ctrl.DriverIsEnabled())

        status = self.ctrl.EnableDriver()
        self.assertEqual(status, self.ctrl.MODPROBE_SUCCESS)
        self.assertTrue(self.ctrl.DriverIsEnabled())

        gadget_dir = self._configfs_dir / "g_audio_cfg"
        uac2_dir = gadget_dir / "functions" / "uac2.usb0"
        self.assertEqual((uac2_dir / "req_number").read_text(), "8")
        self.assertEqual((uac2_dir / "c_srate").read_text(), "48000")
        self.assertEqual((uac2_dir / "p_srate").read_text(), "48000")
        self.assertEqual((uac2_dir / "c_ssize").read_text(), "2")
        self.assertEqual((uac2_dir / "p_ssize").read_text(), "2")
        self.assertEqual((uac2_dir / "c_chmask").read_text(), "3")
        self.assertEqual((uac2_dir / "p_chmask").read_text(), "3")
        self.assertFalse((uac2_dir / "c_hs_bint").exists())
        self.assertFalse((uac2_dir / "p_hs_bint").exists())
        self.assertTrue(
            (gadget_dir / "configs" / "c.1" / "uac2.usb0").is_symlink()
        )

        self.mock_call.assert_any_call("modprobe", "libcomposite")
        self.mock_call.assert_any_call("modprobe", "usb_f_uac2")

        # Second EnableDriver call is a no-op and returns MODPROBE_DUPLICATED.
        self.assertEqual(
            self.ctrl.EnableDriver(), self.ctrl.MODPROBE_DUPLICATED
        )

        # Disable removes gadget dir cleanly; repeat Disable returns DUPLICATED.
        self.assertEqual(self.ctrl.DisableDriver(), self.ctrl.MODPROBE_SUCCESS)
        self.assertFalse(self.ctrl.DriverIsEnabled())
        self.assertFalse(gadget_dir.exists())
        self.assertEqual(
            self.ctrl.DisableDriver(), self.ctrl.MODPROBE_DUPLICATED
        )

    def test_set_driver_configs_recreates_gadget_when_enabled(self):
        self.ctrl.EnableDriver()
        playback_fmt = audio.AudioDataFormat("raw", "S24_LE", 1, 44100)
        self.ctrl.SetDriverPlaybackConfigs(playback_fmt)

        self.assertTrue(self.ctrl.DriverIsEnabled())
        uac2_dir = (
            self._configfs_dir / "g_audio_cfg" / "functions" / "uac2.usb0"
        )
        self.assertEqual((uac2_dir / "p_srate").read_text(), "44100")
        self.assertEqual((uac2_dir / "p_chmask").read_text(), "1")
        self.assertEqual((uac2_dir / "p_ssize").read_text(), "3")
        self.assertEqual((uac2_dir / "req_number").read_text(), "8")
        supported = self.ctrl.GetSupportedPlaybackDataFormat()
        self.assertEqual(supported.rate, 44100)
        self.assertEqual(supported.channel, 1)

    def test_enable_driver_cleans_up_on_udc_failure(self):
        self.mock_set_udc.side_effect = gadget_configfs.GadgetConfigFSException(
            "no UDC"
        )
        with self.assertRaises(gadget_configfs.GadgetConfigFSException):
            self.ctrl.EnableDriver()
        self.assertFalse((self._configfs_dir / "g_audio_cfg").exists())
        self.assertFalse(self.ctrl.DriverIsEnabled())

    def test_detect_driver_checks_required_modules(self):
        self.assertTrue(self.ctrl.DetectDriver())
        self.mock_call.assert_any_call("modinfo", "libcomposite")
        self.mock_call.assert_any_call("modinfo", "usb_f_uac2")

        self.mock_call.side_effect = [None, RuntimeError("missing module")]
        self.assertFalse(self.ctrl.DetectDriver())

    def test_init_does_not_unload_libcomposite_or_uac2(self):
        self.mock_call.reset_mock()
        self.mock_output.return_value = (
            "Module Size Used by\n"
            "libcomposite 45056 1 g_hid\n"
            "usb_f_uac2 36864 0\n"
            "u_audio 16384 1 usb_f_uac2\n"
            "g_audio 16384 0\n"
        )
        with patch(
            "chameleond.utils.usb.subprocess.check_output",
            side_effect=[b"5.4.94\n", b""],
        ):
            usb.USBAudioController()

        self.mock_call.assert_called_once_with("modprobe", "-r", "g_audio")

    def test_init_skips_unloading_builtin_g_audio(self):
        self.mock_call.reset_mock()
        self.mock_output.return_value = (
            "Module Size Used by\ng_audio 16384 0\n"
        )
        with patch(
            "chameleond.utils.usb.subprocess.check_output",
            side_effect=[
                b"5.4.94\n",
                b"kernel/drivers/usb/gadget/g_audio.ko\n",
            ],
        ):
            usb.USBAudioController()

        self.mock_call.assert_not_called()

    def test_prebound_gadget_guards_uninitialized_configs(self):
        udc_file = self._configfs_dir / "g_audio_cfg" / "UDC"
        udc_file.parent.mkdir(parents=True)
        udc_file.write_text("ffb40000.usb\n", encoding="utf-8")

        self.assertTrue(self.ctrl.DriverIsEnabled())
        with self.assertRaises(usb.USBControllerError):
            self.ctrl.GetSupportedPlaybackDataFormat()
        with self.assertRaises(usb.USBControllerError):
            self.ctrl.GetSupportedCaptureDataFormat()

        self.assertEqual(
            self.ctrl.EnableDriver(), self.ctrl.MODPROBE_DUPLICATED
        )
        self.assertEqual(
            self.ctrl.GetSupportedPlaybackDataFormat().rate, 48000
        )
        self.assertEqual(self.ctrl.GetSupportedCaptureDataFormat().rate, 48000)

    def test_build_gadget_config_preserves_zero_ids(self):
        self.ctrl._driver_configs_to_set.SetDeviceInfo(
            {"vendor_id": 0, "product_id": 0, "bcd_device": 0}
        )
        config = self.ctrl._BuildGadgetConfig()
        self.assertEqual(config["idVendor"], 0)
        self.assertEqual(config["idProduct"], 0)
        self.assertEqual(config["bcdDevice"], 0)

    def test_create_gadget_mounts_configfs_when_missing(self):
        missing_cfg = Path(self._tmp_dir.name) / "unmounted" / "usb_gadget"
        with patch.object(
            gadget_configfs, "CONFIGFS_DEFAULT_PATH", missing_cfg
        ), patch.object(
            Path, "is_mount", return_value=False
        ), patch(
            "chameleond.utils.gadget_configfs.subprocess.run"
        ) as mock_run:
            def _mount(*_args, **_kwargs):
                missing_cfg.mkdir(parents=True)
                return subprocess.CompletedProcess(
                    [], 0, stdout="", stderr=""
                )

            mock_run.side_effect = _mount
            gadget_configfs.CreateGadget("g_audio_cfg", {"idVendor": "0x1d6b"})
            mock_run.assert_called_once_with(
                ["mount", "-t", "configfs", "none", str(missing_cfg.parent)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                (missing_cfg / "g_audio_cfg" / "idVendor").read_text(), "0x1d6b"
            )

    def test_create_gadget_skips_mount_when_already_mounted(self):
        missing_cfg = Path(self._tmp_dir.name) / "mounted" / "usb_gadget"
        with patch.object(
            gadget_configfs, "CONFIGFS_DEFAULT_PATH", missing_cfg
        ), patch.object(
            Path, "is_mount", return_value=True
        ), patch(
            "chameleond.utils.gadget_configfs.subprocess.run"
        ) as mock_run:
            with self.assertRaises(ValueError):
                gadget_configfs.CreateGadget(
                    "g_audio_cfg", {"idVendor": "0x1d6b"}
                )
            mock_run.assert_not_called()


class TestUSBAudioFlowAnalogTestbed(unittest.TestCase):
    """Tests that analog audio testbeds skip UDC gadget driver control."""

    def _create_real_usb_ctrl(self):
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        configfs_dir = Path(tmp_dir.name) / "usb_gadget"
        configfs_dir.mkdir(parents=True)

        patch_cfg = patch.object(
            gadget_configfs, "CONFIGFS_DEFAULT_PATH", configfs_dir
        )
        patch_cfg.start()
        self.addCleanup(patch_cfg.stop)

        with patch(
            "chameleond.utils.usb.subprocess.check_output",
            side_effect=[b"5.4.94\n", b""],
        ), patch(
            "chameleond.utils.usb.system_tools.SystemTools.Output",
            return_value="Module Size Used by\n",
        ), patch(
            "chameleond.utils.usb.system_tools.SystemTools.Call"
        ):
            return usb.USBAudioController()

    def test_plug_unplug_and_audio_flows_on_analog_audio_testbed(self):
        usb_ctrl = self._create_real_usb_ctrl()
        in_flow = usb_audio_flow.InputUSBAudioFlow(ids.USB_AUDIO_IN, usb_ctrl)
        out_flow = usb_audio_flow.OutputUSBAudioFlow(
            ids.USB_AUDIO_OUT, usb_ctrl
        )

        with patch.object(
            analog_audio_testbed, "Exists", return_value=True
        ), patch.object(
            analog_audio_testbed, "SwitchRelay"
        ) as mock_relay, patch(
            "chameleond.devices.usb_audio_flow.subprocess.check_output",
            return_value=b"card 2: ICUSBAUDIO7D [ICUSBAUDIO7D], device 0\n",
        ), patch(
            "chameleond.devices.usb_audio_flow.system_tools.SystemTools."
            "RunInSubprocess"
        ) as mock_run:
            mock_proc = MagicMock()
            mock_proc.poll.return_value = None
            mock_run.return_value = mock_proc

            self.assertFalse(in_flow.IsPlugged())
            self.assertFalse(out_flow.IsPlugged())

            in_flow.Plug()
            out_flow.Plug()
            self.assertTrue(in_flow.IsPlugged())
            self.assertTrue(out_flow.IsPlugged())
            self.assertFalse(usb_ctrl.DriverIsEnabled())

            self.assertEqual(in_flow.GetAudioChannelMapping(), [0, 1])

            in_flow.StartCapturingAudio(True)
            captured_path, captured_fmt = in_flow.StopCapturingAudio()
            self.addCleanup(
                lambda: os.remove(captured_path)
                if os.path.exists(captured_path)
                else None
            )
            self.assertEqual(captured_fmt["rate"], 48000)
            self.assertEqual(captured_fmt["channel"], 2)
            self.assertEqual(captured_fmt["sample_format"], "S16_LE")
            self.assertEqual(captured_fmt["file_type"], "raw")
            arecord_call = mock_run.call_args_list[0][0]
            self.assertEqual(arecord_call[0], "arecord")
            self.assertIn("hw:2,0", arecord_call)

            play_fmt = {
                "file_type": "wav",
                "sample_format": "S16_LE",
                "channel": 2,
                "rate": 48000,
            }
            out_flow.StartPlayingAudio("/tmp/test.wav", play_fmt)
            out_flow.StopPlayingAudio()
            aplay_call = mock_run.call_args_list[1][0]
            self.assertEqual(aplay_call[0], "aplay")
            self.assertIn("hw:2,0", aplay_call)
            self.assertIn("/tmp/test.wav", aplay_call)

            in_flow.Unplug()
            out_flow.Unplug()
            self.assertFalse(in_flow.IsPlugged())
            self.assertFalse(out_flow.IsPlugged())
            self.assertFalse(usb_ctrl.DriverIsEnabled())

        mock_relay.assert_any_call(True, False)
        mock_relay.assert_any_call(True, True)
        mock_relay.assert_any_call(False, False)
        mock_relay.assert_any_call(False, True)

    def test_plug_and_unplug_control_driver_without_analog_testbed(self):
        usb_ctrl = MagicMock()
        flow = usb_audio_flow.USBAudioFlow(ids.USB_AUDIO_IN, usb_ctrl)
        with patch.object(analog_audio_testbed, "Exists", return_value=False):
            flow.Plug()
            flow.Unplug()

        usb_ctrl.EnableDriver.assert_called_once_with()
        usb_ctrl.DisableDriver.assert_called_once_with()

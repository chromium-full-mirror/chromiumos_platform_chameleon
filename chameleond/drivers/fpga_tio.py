# -*- coding: utf-8 -*-
# Copyright 2014 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Chameleond Driver for FPGA customized platform with the TIO card."""

from __future__ import print_function

import functools
import glob
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
import xmlrpc.client

from chameleond.devices import audio_board
from chameleond.devices import avsync_probe
from chameleond.devices import bluetooth_base_flow
from chameleond.devices import bluetooth_hid_flow
from chameleond.devices import codec_flow
from chameleond.devices import input_flow
from chameleond.devices import motor_board
from chameleond.devices import usb_audio_flow
from chameleond.devices import usb_hid_flow
from chameleond.devices import usb_printer_device
from chameleond.interface import ChameleondInterface
from chameleond.utils import audio_utils
from chameleond.utils import bluetooth_a2dp
from chameleond.utils import caching_server
from chameleond.utils import device_manager
from chameleond.utils import file_utils
from chameleond.utils import flow_manager
from chameleond.utils import fpga
from chameleond.utils import i2c
from chameleond.utils import ids
from chameleond.utils import system_tools
from chameleond.utils import usb
from chameleond.utils import usb_multifunctional_gadget
from chameleond.utils import usb_printer_control
from chameleond.utils.common import lazy

from . import chameleon_common  # pylint: disable=W0611, C0411


if os.environ.get("PLATFORM") != "FPGA":
    # pylint: disable=C0412
    from chameleond.utils import bluetooth_tester

if os.environ.get("PLATFORM") == "RASPI":
    # pylint: disable=C0412
    from chameleond.devices import raspi_bluetooth_flow


# Block up to init.d/chameleond's maximum RETRY_PERIOD (10s) for SIGTERM so
# restart_chameleond drops the XMLRPC connection instead of returning HTTP 200
# while the old daemon is still alive.
_CHAMELEOND_STOP_WAIT_SECONDS = 10


class DriverError(Exception):
    """Exception raised when any error on FPGA driver."""


def _DeviceMethod(device_id):
    """Decorator that checks if the device exists.

    Args:
      device_id: The device ID.
    """

    def _ActualDecorator(func):
        @functools.wraps(func)
        def wrapper(instance, *args, **kwargs):
            if not instance.HasDevice(device_id):
                raise DriverError(
                    "There is no %s" % ids.DEVICE_NAMES[device_id]
                )
            return func(instance, *args, **kwargs)

        return wrapper

    return _ActualDecorator


def AudioHIDMultiFunctionalUSBGadget(
    gadget_name: str = "chameleon_audio_hid",
    gadget_config_file: str = (
        "/etc/usb_multifunctional_gadget_config/audio_hid_default.json"
    ),
):
    gadget_config = None
    if not os.path.exists(gadget_config_file):
        logging.warning(
            "Configuration file(%s) is not found. Using default config",
            gadget_config_file,
        )
        gadget_config = {
            "idVendor": "0x1d6b",
            "idProduct": "0x0104",
            "bcdDevice": "0x0100",
            "bcdUSB": "0x0110",
            "max_speed": "full-speed",
            "functions": {
                "uac2.usb0": {"c_hs_bint": 1, "p_hs_bint": 1},
                "hid.usb0": {
                    "protocol": 1,
                    "subclass": 1,
                    "report_length": 8,
                    "report_desc": "base64:BQEJBqEBBQcZ4CnnFQAlAXUBlQiBApUBdQiBA5UFdQEFCBkBKQWRApUBdQORA5UGdQgVACVlBQcZACllgQDA",
                },
            },
            "configs/c.1": {
                "strings/0x409": None,
                "uac2.usb0": "ln:functions/uac2.usb0",
                "hid.usb0": "ln:functions/hid.usb0",
            },
        }
    else:
        with open(gadget_config_file, "r", encoding="utf-8") as f:
            gadget_config = json.load(f)
    return usb_multifunctional_gadget.USBMultiFunctionalGadget(
        gadget_name, gadget_config
    )


class ChameleondDriver(ChameleondInterface):
    """Chameleond Driver for FPGA customized platform."""

    _I2C_BUS_MAIN = 0
    _I2C_BUS_AUDIO_CODEC = 1
    _I2C_BUS_EXT_BOARD = 3

    # Time to wait for video frame dump to start before a timeout error is raised
    _TIMEOUT_FRAME_DUMP_PROBE = 60.0

    # The frame index which is used for the regular DumpPixels API.
    _DEFAULT_FRAME_INDEX = 0
    _DEFAULT_FRAME_LIMIT = _DEFAULT_FRAME_INDEX + 1

    # Limit the period of async capture to 3min (in 60fps).
    _MAX_CAPTURED_FRAME_COUNT = 3 * 60 * 60

    def __init__(self, *args, **kwargs):
        super(ChameleondDriver, self).__init__(*args, **kwargs)

        self._ready = False

        self._platform = os.environ.get("PLATFORM")
        logging.info("platform: %s", self._platform)

        self.dump_bt_peer_info()

        self._captured_params = {}
        self._process = None
        self._route_processes = None
        self._route_start_time = None
        self._route_delay = None

        # waihong@chromium.org suggests to use a lazy wrapper which instantiates
        # the following control objects when requested at the first time.
        self._main_bus = lazy(i2c.I2cBus)(self._I2C_BUS_MAIN)
        self._ext_board_bus = lazy(i2c.I2cBus)(self._I2C_BUS_EXT_BOARD)
        self._audio_codec_bus = lazy(i2c.I2cBus)(self._I2C_BUS_AUDIO_CODEC)
        self._fpga_ctrl = lazy(fpga.FpgaController)()
        self._usb_multifunctional_gadget = lazy(
            AudioHIDMultiFunctionalUSBGadget
        )()
        self._usb_audio_ctrl = lazy(usb.USBAudioController)()
        self._usb_hid_ctrl = lazy(usb.USBController)("g_hid")
        self._usb_printer_ctrl = lazy(
            usb_printer_control.USBPrinterController
        )()
        self._bluetooth_hid_ctrl = lazy(usb.USBController)(
            bluetooth_hid_flow.BluetoothHIDMouseFlow.DRIVER
        )
        self._bluetooth_a2dp_sink_ctrl = lazy(usb.USBController)(
            bluetooth_a2dp.BluetoothA2DPSinkFlow.DRIVER
        )
        # See explanation for using DRIVER_MODULE in bluetooth_nrf52.py
        self._ble_hid_ctrl = lazy(usb.USBController)(
            bluetooth_hid_flow.BleHIDMouseFlow.DRIVER_MODULE
        )
        # A base control comes without any driver.
        self._base_ctrl = lazy(usb.USBController)("")
        self._file_dict = {}

        if self._platform == "CHROMEOS":
            self._devices = self.init_devices_for_chromeos()
        elif self._platform == "RASPI":
            self._devices = self.init_devices_for_raspi()
        else:
            self._devices = self.init_devices_for_fpga()

        self._device_manager = device_manager.DeviceManager(self._devices)
        self._device_manager.Init()
        self._flows = self._device_manager.GetDetectedFlows()

        # Allow to access the methods through object.
        # Hence, there is no need to export the methods in ChameleondDriver.
        # An object in the following would be None if it is not instantiated
        # in self._devices above.
        self.audio_board = self._device_manager.GetChameleonDevice(
            ids.AUDIO_BOARD
        )
        self.bluetooth_audio = self._device_manager.GetChameleonDevice(
            ids.BLUETOOTH_AUDIO
        )
        self.bluetooth_base = self._device_manager.GetChameleonDevice(
            ids.BLUETOOTH_BASE
        )
        self.bluetooth_mouse = self._device_manager.GetChameleonDevice(
            ids.BLUETOOTH_HID_MOUSE
        )
        self.bluetooth_keyboard = self._device_manager.GetChameleonDevice(
            ids.BLUETOOTH_HID_KEYBOARD
        )
        self.bluetooth_gamepad = self._device_manager.GetChameleonDevice(
            ids.BLUETOOTH_HID_GAMEPAD
        )
        self.bluetooth_tester = self._device_manager.GetChameleonDevice(
            ids.BLUETOOTH_TESTER
        )
        self.avsync_probe = self._device_manager.GetChameleonDevice(
            ids.AVSYNC_PROBE
        )
        self.motor_board = self._device_manager.GetChameleonDevice(
            ids.MOTOR_BOARD
        )
        self.printer = self._device_manager.GetChameleonDevice(ids.USB_PRINTER)
        self.bluetooth_a2dp_sink = self._device_manager.GetChameleonDevice(
            ids.BLUETOOTH_A2DP_SINK
        )
        self.ble_mouse = self._device_manager.GetChameleonDevice(ids.BLE_MOUSE)
        self.ble_keyboard = self._device_manager.GetChameleonDevice(
            ids.BLE_KEYBOARD
        )
        self.ble_phone = self._device_manager.GetChameleonDevice(ids.BLE_PHONE)
        self.ble_fast_pair = self._device_manager.GetChameleonDevice(
            ids.BLE_FAST_PAIR
        )
        self.bluetooth_dev_kit = self._device_manager.GetChameleonDevice(
            ids.BLUETOOTH_DEV_KIT
        )
        self._flow_manager = flow_manager.FlowManager(self._flows)

        self.Reset()

        self._ready = True

    def cleanup(self):
        logging.info("ChameleondDriver: cleanup")
        self.bluetooth_audio.cleanup()
        self.bluetooth_mouse.cleanup()
        self.bluetooth_keyboard.cleanup()
        self.bluetooth_gamepad.cleanup()
        self.ble_mouse.cleanup()
        self.ble_keyboard.cleanup()
        self.ble_phone.cleanup()
        self.ble_fast_pair.cleanup()
        self.bluetooth_dev_kit.cleanup()

    def _dispatch(self, method, params):
        try:
            logging.info("Receive method %s", method)
            attrs = method.split(".")
            func = self
            for attr in attrs:
                if attr.startswith("_") or not hasattr(func, attr):
                    raise Exception('method "%s" is not supported' % method)
                func = getattr(func, attr)
            return func(*params)
        except:
            logging.error(
                "Failed to run method %s,  %s", method, traceback.format_exc()
            )
            raise

    def get_platform(self):
        return self._platform

    def init_devices_for_chromeos(self):
        devices = {
            ids.BLUETOOTH_HID_MOUSE: bluetooth_hid_flow.BluetoothHIDMouseFlow(
                ids.BLUETOOTH_HID_MOUSE, self._bluetooth_hid_ctrl
            ),
            ids.BLUETOOTH_A2DP_SINK: bluetooth_a2dp.BluetoothA2DPSinkFlow(
                ids.BLUETOOTH_A2DP_SINK, self._bluetooth_a2dp_sink_ctrl
            ),
            ids.BLE_MOUSE: bluetooth_hid_flow.BleHIDMouseFlow(
                ids.BLE_MOUSE, self._ble_hid_ctrl
            ),
            ids.BLUETOOTH_BASE: bluetooth_base_flow.BluetoothBaseFlow(
                ids.BLUETOOTH_BASE, self._base_ctrl
            ),
        }
        return devices

    def init_devices_for_fpga(self):
        devices = {
            ids.DP1: input_flow.DpInputFlow(
                ids.DP1, self._main_bus, self._fpga_ctrl
            ),
            ids.DP2: input_flow.DpInputFlow(
                ids.DP2, self._main_bus, self._fpga_ctrl
            ),
            ids.HDMI: input_flow.HdmiInputFlow(
                ids.HDMI, self._main_bus, self._fpga_ctrl
            ),
            ids.VGA: input_flow.VgaInputFlow(
                ids.VGA, self._main_bus, self._fpga_ctrl
            ),
            ids.MIC: codec_flow.InputCodecFlow(
                ids.MIC, self._audio_codec_bus, self._fpga_ctrl
            ),
            ids.LINEIN: codec_flow.InputCodecFlow(
                ids.LINEIN, self._audio_codec_bus, self._fpga_ctrl
            ),
            ids.LINEOUT: codec_flow.OutputCodecFlow(
                ids.LINEOUT, self._audio_codec_bus, self._fpga_ctrl
            ),
            ids.USB_AUDIO_IN: usb_audio_flow.InputUSBAudioFlow(
                ids.USB_AUDIO_IN, self._usb_audio_ctrl
            ),
            ids.USB_AUDIO_OUT: usb_audio_flow.OutputUSBAudioFlow(
                ids.USB_AUDIO_OUT, self._usb_audio_ctrl
            ),
            ids.USB_KEYBOARD: usb_hid_flow.KeyboardUSBHIDFlow(
                ids.USB_KEYBOARD, self._usb_hid_ctrl
            ),
            ids.USB_TOUCH: usb_hid_flow.TouchUSBHIDFlow(
                ids.USB_TOUCH, self._usb_hid_ctrl
            ),
            ids.AVSYNC_PROBE: avsync_probe.AVSyncProbe(ids.AVSYNC_PROBE),
            ids.AUDIO_BOARD: audio_board.AudioBoard(self._ext_board_bus),
            ids.MOTOR_BOARD: motor_board.MotorBoard(self._ext_board_bus),
            ids.USB_PRINTER: usb_printer_device.USBPrinter(
                self._usb_printer_ctrl
            ),
        }

        return devices

    def init_devices_for_raspi(self):
        devices = {
            ids.BLUETOOTH_HID_KEYBOARD: raspi_bluetooth_flow.RaspiHIDKeyboard(),
            ids.BLUETOOTH_HID_MOUSE: raspi_bluetooth_flow.RaspiHIDMouse(),
            ids.BLUETOOTH_HID_GAMEPAD: raspi_bluetooth_flow.RaspiHIDGamepad(),
            ids.BLE_KEYBOARD: raspi_bluetooth_flow.RaspiHIDKeyboard(),
            ids.BLE_MOUSE: raspi_bluetooth_flow.RaspiHIDMouse(),
            ids.BLUETOOTH_BASE: bluetooth_base_flow.BluetoothBaseFlow(
                ids.BLUETOOTH_BASE, self._base_ctrl
            ),
            ids.BLUETOOTH_TESTER: bluetooth_tester.BluetoothTester(),
            ids.BLE_PHONE: raspi_bluetooth_flow.RaspiBLEPhone(),
            ids.BLUETOOTH_AUDIO: raspi_bluetooth_flow.RaspiBluetoothAudioFlow(),
            ids.BLE_FAST_PAIR: raspi_bluetooth_flow.RaspiBLEFastPair(),
            ids.BLUETOOTH_DEV_KIT: raspi_bluetooth_flow.RaspiDevKit(),
            ids.USB_AUDIO_IN: usb_audio_flow.InputUSBAudioFlow(
                ids.USB_AUDIO_IN, self._usb_audio_ctrl
            ),
            ids.USB_AUDIO_OUT: usb_audio_flow.OutputUSBAudioFlow(
                ids.USB_AUDIO_OUT, self._usb_audio_ctrl
            ),
            ids.USB_MFG_AUDIO_IN: usb_audio_flow.InputUSBAudioFlow(
                ids.USB_MFG_AUDIO_IN, self._usb_multifunctional_gadget
            ),
            ids.USB_MFG_AUDIO_OUT: usb_audio_flow.OutputUSBAudioFlow(
                ids.USB_MFG_AUDIO_OUT, self._usb_multifunctional_gadget
            ),
        }
        return devices

    def is_ready(self):
        return self._ready

    def Reset(self):
        """Resets Chameleon board."""
        self._ready = False

        logging.info("Execute the reset process")
        self._flow_manager.Reset()
        self._device_manager.Reset()

        self._ClearAudioFiles()
        self._ClearPrinterFiles()
        caching_server.ClearCachedDir()

        self._ready = True

    def Reboot(self):
        """Reboots Chameleon board."""
        logging.info("The chameleon board is going to reboot.")
        system_tools.SystemTools.Call("reboot")

    def restart_chameleond(self) -> None:
        """Restarts chameleond service."""
        self._ready = False
        if self._platform == "RASPI":
            try:
                self.cleanup()
            except Exception as e:
                logging.warning(
                    "Cleanup before restart_chameleond failed: %s", e
                )
        subprocess.Popen(  # pylint: disable=consider-using-with
            ["/usr/sbin/service", "chameleond", "restart"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
        # Block without returning an HTTP response until SIGTERM stops this
        # daemon, so XMLRPC clients see the expected connection close and
        # reconnect to the newly started chameleond.
        time.sleep(_CHAMELEOND_STOP_WAIT_SECONDS)

    def dump_bt_peer_info(self):
        """Dump the kernel, BlueZ, chameleon bundle info"""
        kernel_info = system_tools.SystemTools.Output("uname", "-a").strip()
        bluez_info = system_tools.SystemTools.Output("bluetoothd", "-v").strip()

        logging.info("kernel_info: %s", kernel_info)
        logging.info("bluez_version: %s", bluez_info)
        logging.info("bt_pkg_commit: %s", self.get_bt_commit_hash())

    def get_bt_commit_hash(self):
        """Return the last commit hash in chameleon_commits."""
        try:
            output = system_tools.SystemTools.Output(
                "grep", "BUNDLE_COMMIT_HASH", "/etc/default/chameleond"
            )
            logging.debug("output is %s", output)
            commit = output.split("=")[1].strip().replace('"', "")
            logging.debug("got commit %s", commit)
            return commit
        except Exception as e:
            logging.error("Exception %s in get_bt_commit_hash", str(e))
            return ""

    def log_message(self, msg):
        """Write the msg to the chamelond log and system log."""
        try:
            logging.info(msg)
            system_tools.SystemTools.Call("logger", msg)
        except Exception as e:
            logging.error("Exception '%s' in log_message msg '%s'", str(e), msg)

    def GetDetectedStatus(self):
        """Returns detetcted status of all devices.

        User can use this API to know the capability of the chameleon board.

        Returns:
          A list of a tuple of detected devices' strings detected status.
          e.g. [('HDMI', True), ('MIC', False)]
        """
        detected_list = []
        for device_id in self._devices:
            detected = False
            if self._device_manager.GetChameleonDevice(device_id):
                detected = True
            detected_list.append((ids.DEVICE_NAMES[device_id], detected))
        return detected_list

    def GetSupportedPorts(self):
        """Returns all supported ports on the board.

        Not like the ProbePorts() method which only returns the ports which
        are connected, this method returns all supported ports on the board.

        Returns:
          A tuple of port_id, for all supported ports on the board.
        """
        return self._flow_manager.GetSupportedPorts()

    def GetSupportedInputs(self):
        """Returns all supported input ports on the board.

        Not like the ProbeInputs() method which only returns the input ports which
        are connected, this method returns all supported input ports on the board.

        Returns:
          A tuple of port_id, for all supported input port on the board.
        """
        return self._flow_manager.GetSupportedInputs()

    def GetSupportedOutputs(self):
        """Returns all supported output ports on the board.

        Not like the ProbeOutputs() method which only returns the output ports which
        are connected, this method returns all supported output ports on the board.

        Returns:
          A tuple of port_id, for all supported output port on the board.
        """
        return self._flow_manager.GetSupportedOutputs()

    def IsPhysicalPlugged(self, port_id):
        """Returns true if the physical cable is plugged between DUT and Chameleon.

        Args:
          port_id: The ID of the input/output port.

        Returns:
          True if the physical cable is plugged; otherwise, False.
        """
        return self._flow_manager.IsPhysicalPlugged(port_id)

    def ProbePorts(self):
        """Probes all the connected ports on Chameleon board.

        Returns:
          A tuple of port_id, for the ports connected to DUT.
        """
        return self._flow_manager.ProbePorts()

    def ProbeInputs(self):
        """Probes all the connected input ports on Chameleon board.

        Returns:
          A tuple of port_id, for the input ports connected to DUT.
        """
        return self._flow_manager.ProbeInputs()

    def ProbeOutputs(self):
        """Probes all the connected output ports on Chameleon board.

        Returns:
          A tuple of port_id, for the output ports connected to DUT.
        """
        return self._flow_manager.ProbeOutputs()

    def GetConnectorType(self, port_id):
        """Returns the human readable string for the connector type.

        Args:
          port_id: The ID of the input/output port.

        Returns:
          A string, like "HDMI", "DP", "MIC", etc.
        """
        return self._flow_manager.GetConnectorType(port_id)

    def HasAudioSupport(self, port_id):
        """Returns true if the port has audio support.

        Args:
          port_id: The ID of the input/output port.

        Returns:
          True if the input/output port has audio support; otherwise, False.
        """
        return self._flow_manager.HasAudioSupport(port_id)

    def HasVideoSupport(self, port_id):
        """Returns true if the port has video support.

        Args:
          port_id: The ID of the input/output port.

        Returns:
          True if the input/output port has video support; otherwise, False.
        """
        return self._flow_manager.HasVideoSupport(port_id)

    def SetVgaMode(self, port_id, mode):
        """Sets the mode for VGA monitor.

        Args:
          port_id: The ID of the VGA port.
          mode: A string of the mode name, e.g. 'PC_1920x1080x60'. Use 'auto'
                to detect the VGA mode automatically.
        """
        return self._flow_manager.SetVgaMode(port_id, mode)

    def WaitVideoInputStable(self, port_id, timeout=None):
        """Waits the video input stable or timeout.

        Args:
          port_id: The ID of the video input port.
          timeout: The time period to wait for.

        Returns:
          True if the video input becomes stable within the timeout period;
          otherwise, False.
        """
        return self._flow_manager.WaitVideoInputStable(port_id, timeout)

    def CreateEdid(self, edid):
        """Creates an internal record of EDID using the given byte array.

        Args:
          edid: A byte array of EDID data, wrapped in a xmlrpclib.Binary object.

        Returns:
          An edid_id.
        """
        return self._flow_manager.CreateEdid(edid)

    def DestroyEdid(self, edid_id):
        """Destroys the internal record of EDID. The internal data will be freed.

        Args:
          edid_id: The ID of the EDID, which was created by CreateEdid().
        """
        self._flow_manager.DestroyEdid(edid_id)

    def SetDdcState(self, port_id, enabled):
        """Sets the enabled/disabled state of DDC bus on the given video input.

        Args:
          port_id: The ID of the video input port.
          enabled: True to enable DDC bus due to an user request; False to
                   disable it.
        """
        self._flow_manager.SetDdcState(port_id, enabled)

    def IsDdcEnabled(self, port_id):
        """Checks if the DDC bus is enabled or disabled on the given video input.

        Args:
          port_id: The ID of the video input port.

        Returns:
          True if the DDC bus is enabled; False if disabled.
        """
        return self._flow_manager.IsDdcEnabled(port_id)

    def ReadEdid(self, port_id):
        """Reads the EDID content of the selected video input on Chameleon.

        Args:
          port_id: The ID of the video input port.

        Returns:
          A byte array of EDID data, wrapped in a xmlrpclib.Binary object,
          or None if the EDID is disabled.
        """
        return self._flow_manager.ReadEdid(port_id)

    def ApplyEdid(self, port_id, edid_id):
        """Applies the EDID to the selected video input.

        Note that this method doesn't pulse the HPD line. Should call Plug(),
        Unplug(), or FireHpdPulse() later.

        Args:
          port_id: The ID of the video input port.
          edid_id: The ID of the EDID.
        """
        self._flow_manager.ApplyEdid(port_id, edid_id)

    def IsPlugged(self, port_id):
        """Returns true if the port is emulated as plugged.

        Args:
          port_id: The ID of the input/output port.

        Returns:
          True if the port is emualted as plugged; otherwise, False.
        """
        return self._flow_manager.IsPlugged(port_id)

    def Plug(self, port_id):
        """Emualtes plug, like asserting HPD line to high on a video port.

        Args:
          port_id: The ID of the input/output port.
        """
        return self._flow_manager.Plug(port_id)

    def Unplug(self, port_id):
        """Emulates unplug, like deasserting HPD line to low on a video port.

        Args:
          port_id: The ID of the input/output port.
        """
        return self._flow_manager.Unplug(port_id)

    def UnplugHPD(self, port_id):
        """Only deassert HPD line to low on a video port.

        Args:
          port_id: The ID of the input/output port.
        """
        return self._flow_manager.UnplugHPD(port_id)

    def FireHpdPulse(
        self,
        port_id,
        deassert_interval_usec,
        assert_interval_usec=None,
        repeat_count=1,
        end_level=1,
    ):
        """Fires one or more HPD pulse (low -> high -> low -> ...).

        Args:
          port_id: The ID of the video input port.
          deassert_interval_usec: The time in microsecond of the deassert pulse.
          assert_interval_usec: The time in microsecond of the assert pulse.
                                If None, then use the same value as
                                deassert_interval_usec.
          repeat_count: The count of HPD pulses to fire.
          end_level: HPD ends with 0 for LOW (unplugged) or 1 for HIGH (plugged).
        """
        return self._flow_manager.FireHpdPulse(
            port_id,
            deassert_interval_usec,
            assert_interval_usec,
            repeat_count,
            end_level,
        )

    def FireMixedHpdPulses(self, port_id, widths_msec):
        """Fires one or more HPD pulses, starting at low, of mixed widths.

        One must specify a list of segment widths in the widths_msec argument where
        widths_msec[0] is the width of the first low segment, widths_msec[1] is that
        of the first high segment, widths_msec[2] is that of the second low segment,
        etc.
        The HPD line stops at low if even number of segment widths are specified;
        otherwise, it stops at high.

        The method is equivalent to a series of calls to Unplug() and Plug()
        separated by specified pulse widths.

        Args:
          port_id: The ID of the video input port.
          widths_msec: list of pulse segment widths in milli-second.
        """
        return self._flow_manager.FireMixedHpdPulses(port_id, widths_msec)

    def ScheduleHpdToggle(self, port_id, delay_ms, rising_edge):
        """Schedules one HPD Toggle, with a delay between the toggle.

        Args:
          port_id: The ID of the video input port.
          delay_ms: Delay in milli-second before the toggle takes place.
          rising_edge: Whether the toggle should be a rising edge or a falling edge.
        """
        return self._flow_manager.ScheduleHpdToggle(
            port_id, delay_ms, rising_edge
        )

    def SetContentProtection(self, port_id, enabled):
        """Sets the content protection state on the port.

        Args:
          port_id: The ID of the video input port.
          enabled: True to enable; False to disable.
        """
        self._flow_manager.SetContentProtection(port_id, enabled)

    def IsContentProtectionEnabled(self, port_id):
        """Returns True if the content protection is enabled on the port.

        Args:
          port_id: The ID of the video input port.

        Returns:
          True if the content protection is enabled; otherwise, False.
        """
        return self._flow_manager.IsContentProtectionEnabled(port_id)

    def IsVideoInputEncrypted(self, port_id):
        """Returns True if the video input on the port is encrypted.

        Args:
          port_id: The ID of the video input port.

        Returns:
          True if the video input is encrypted; otherwise, False.
        """
        return self._flow_manager.IsVideoInputEncrypted(port_id)

    def StartMonitoringAudioVideoCapturingDelay(self):
        """Starts an audio/video synchronization utility

        The example of usage:
          chameleon.StartMonitoringAudioVideoCapturingDelay()
          chameleon.StartCapturingVideo(hdmi_input)
          chameleon.StartCapturingAudio(hdmi_input)
          time.sleep(2)
          chameleon.StopCapturingVideo()
          chameleon.StopCapturingAudio(hdmi_input)
          delay = chameleon.GetAudioVideoCapturingDelay()
        """
        self._process = system_tools.SystemTools.RunInSubprocess("avsync")

    def GetAudioVideoCapturingDelay(self):
        """Get the time interval between the first audio/video cpatured data

        Returns:
          A floating points indicating the time interval between the first
          audio/video data captured. If the result is negative, then the first
          video data is earlier, otherwise the first audio data is earlier.

        Raises:
          DriverError if there is no output from the monitoring process.
        """

        if self._process.poll() is None:
            self._process.terminate()
            raise DriverError("The monitoring process has not finished.")

        return_code, out, err = system_tools.SystemTools.GetSubprocessOutput(
            self._process
        )

        if return_code != 0 or err:
            raise DriverError("Runtime error in the monitoring process")

        if not out:
            raise DriverError("No output from the monitoring process.")

        return float(out)

    def DumpPixels(self, port_id, x=None, y=None, width=None, height=None):
        """Dumps the raw pixel array of the selected area.

        If not given the area, default to capture the whole screen.

        Args:
          port_id: The ID of the video input port.
          x: The X position of the top-left corner.
          y: The Y position of the top-left corner.
          width: The width of the area.
          height: The height of the area.

        Returns:
          A byte-array of the pixels, wrapped in a xmlrpclib.Binary object.
        """
        x, y, width, height = self._AutoFillArea(port_id, x, y, width, height)
        self.CaptureVideo(
            port_id, self._DEFAULT_FRAME_LIMIT, x, y, width, height
        )
        return self.ReadCapturedFrame(self._DEFAULT_FRAME_INDEX)

    def _AutoFillArea(self, port_id, x, y, width, height):
        """Verifies the area argument correctness and fills the default values.

        It keeps x=None and y=None if all of the x, y, width, and height are None.
        That hints FPGA to use a full-screen capture, not a cropped-sccren capture.

        Args:
          port_id: The ID of the video input port.
          x: The X position of the top-left corner.
          y: The Y position of the top-left corner.
          width: The width of the area.
          height: The height of the area.

        Returns:
          A tuple of (x, y, width, height)

        Raises:
          DriverError if the area is not specified correctly.
        """
        if (x, y, width, height) == (None,) * 4:
            return (None, None) + self.DetectResolution(port_id)
        elif (x, y) == (None,) * 2 or None not in (x, y, width, height):
            return (x, y, width, height)
        else:
            raise DriverError("Some of area arguments are not specified.")

    def GetMaxFrameLimit(self, port_id, width, height):
        """Gets the maximal number of frames which are accommodated in the buffer.

        It depends on the size of the internal buffer on the board and the
        size of area to capture (full screen or cropped area).

        Args:
          port_id: The ID of the video input port.
          width: The width of the area to capture.
          height: The height of the area to capture.

        Returns:
          A number of the frame limit.
        """
        return self._flow_manager.GetMaxFrameLimit(port_id, width, height)

    def _PrepareCapturingVideo(self, port_id, width, height):
        """Prepares capturing video on the given video input.

        Args:
          port_id: The ID of the video input port.
          width: The width of the area of crop.
          height: The height of the area of crop.
        """
        caching_server.ClearCachedDir()
        self._flow_manager.SelectInput(port_id)
        if not self._flow_manager.IsPlugged(port_id):
            raise DriverError("HPD is unplugged. No signal is expected.")
        self._captured_params = {
            "port_id": port_id,
            "max_frame_limit": self._flow_manager.GetMaxFrameLimit(
                port_id, width, height
            ),
        }

    def StartCapturingVideo(
        self, port_id, x=None, y=None, width=None, height=None
    ):
        """Starts video capturing continuously on the given video input.

        This API is an asynchronous call. It returns after the video starts
        capturing. The caller should call StopCapturingVideo to stop it.

        The example of usage:
          chameleon.StartCapturingVideo(hdmi_input)
          time.sleep(2)
          chameleon.StopCapturingVideo()
          for i in xrange(chameleon.GetCapturedFrameCount()):
            frame = chameleon.ReadCapturedFrame(i, *area).data
            CompareFrame(frame, golden_frames[i])

        Args:
          port_id: The ID of the video input port.
          x: The X position of the top-left corner of crop.
          y: The Y position of the top-left corner of crop.
          width: The width of the area of crop.
          height: The height of the area of crop.
        """
        x, y, width, height = self._AutoFillArea(port_id, x, y, width, height)
        self._PrepareCapturingVideo(port_id, width, height)
        max_frame_limit = self._captured_params["max_frame_limit"]
        logging.info("Start capturing video from port #%d", port_id)
        self._flow_manager.StartDumpingFrames(
            port_id,
            max_frame_limit,
            x,
            y,
            width,
            height,
            self._MAX_CAPTURED_FRAME_COUNT,
        )

    def StopCapturingVideo(self, stop_index=None):
        """Stops video capturing which was started previously.

        Args:
          stop_index: Wait for the captured frame count to reach this index. If
                      not given, stop immediately. Note that the captured frame of
                      stop_index should not be read.

        Raises:
          DriverError if the capture period is longer than the capture limitation.
        """
        port_id = self._captured_params["port_id"]
        if stop_index:
            if stop_index >= self._MAX_CAPTURED_FRAME_COUNT:
                raise DriverError(
                    "Exceeded the limit of capture, stop_index >= %d"
                    % self._MAX_CAPTURED_FRAME_COUNT
                )
            logging.info(
                "Waiting the captured frame count reaches %d...", stop_index
            )
            while self.GetCapturedFrameCount() < stop_index:
                pass

        self._flow_manager.StopDumpingFrames(port_id)
        logging.info("Stopped capturing video from port #%d", port_id)
        if self.GetCapturedFrameCount() >= self._MAX_CAPTURED_FRAME_COUNT:
            raise DriverError(
                "Exceeded the limit of capture, frame_count >= %d"
                % self._MAX_CAPTURED_FRAME_COUNT
            )

    def CaptureVideo(
        self, port_id, total_frame, x=None, y=None, width=None, height=None
    ):
        """Captures the video stream on the given video input to the buffer.

        This API is a synchronous call. It returns after all the frames are
        captured. The frames can be read using the ReadCapturedFrame API.

        The example of usage:
          chameleon.CaptureVideo(hdmi_input, total_frame)
          for i in xrange(total_frame):
            frame = chameleon.ReadCapturedFrame(i, *area).data
            CompareFrame(frame, golden_frames[i])

        Args:
          port_id: The ID of the video input port.
          total_frame: The total number of frames to capture, should not larger
                       than value of GetMaxFrameLimit.
          x: The X position of the top-left corner of crop.
          y: The Y position of the top-left corner of crop.
          width: The width of the area of crop.
          height: The height of the area of crop.
        """
        x, y, width, height = self._AutoFillArea(port_id, x, y, width, height)
        logging.info("Capture video from port #%d", port_id)
        self._PrepareCapturingVideo(port_id, width, height)
        max_frame_limit = self._captured_params["max_frame_limit"]
        if total_frame > max_frame_limit:
            raise DriverError(
                "Exceed the max frame limit %d > %d"
                % (total_frame, max_frame_limit)
            )

        # TODO(waihong): Make the timeout value based on the FPS rate.
        self._flow_manager.DumpFramesToLimit(
            port_id,
            total_frame,
            x,
            y,
            width,
            height,
            self._TIMEOUT_FRAME_DUMP_PROBE,
        )

    def GetCapturedFrameCount(self):
        """Gets the total count of the captured frames.

        Returns:
          The number of frames captured.
        """
        port_id = self._captured_params["port_id"]
        return self._flow_manager.GetDumpedFrameCount(port_id)

    def GetCapturedResolution(self):
        """Gets the resolution of the captured frame.

        If a cropping area is specified on capturing, returns the cropped
        resolution.

        Returns:
          A (width, height) tuple.
        """
        port_id = self._captured_params["port_id"]
        return self._flow_manager.GetCapturedResolution(port_id)

    def ReadCapturedFrame(self, frame_index):
        """Reads the content of the captured frame from the buffer.

        Args:
          frame_index: The index of the frame to read.

        Returns:
          A byte-array of the pixels, wrapped in a xmlrpclib.Binary object.
        """
        port_id = self._captured_params["port_id"]
        total_frame = self.GetCapturedFrameCount()
        max_frame_limit = self._captured_params["max_frame_limit"]
        # The captured frames are store in a circular buffer. Only the latest
        # max_frame_limit frames are valid.
        first_valid_index = max(0, total_frame - max_frame_limit)
        if not first_valid_index <= frame_index < total_frame:
            raise DriverError(
                "The frame index is out-of-range: %d not in [%d, %d)"
                % (frame_index, first_valid_index, total_frame)
            )

        # Use the projected index.
        frame_index = frame_index % max_frame_limit
        screen = self._flow_manager.ReadCapturedFrame(port_id, frame_index)
        return xmlrpc.client.Binary(screen)

    def CacheFrameThumbnail(self, frame_index, ratio=2):
        """Caches the thumbnail of the dumped field to a temp file.

        Args:
          frame_index: The index of the frame to cache.
          ratio: The ratio to scale down the image.

        Returns:
          An ID to identify the cached thumbnail.
        """
        port_id = self._captured_params["port_id"]
        return self._flow_manager.CacheFrameThumbnail(
            port_id, frame_index, ratio
        )

    def _GetCapturedSignals(
        self, signal_func_name, start_index=0, stop_index=None
    ):
        """Gets the list of signals of the captured frames.

        Args:
          signal_func_name: The name of the signal function, e.g. 'GetFrameHashes'.
          start_index: The index of the start frame. Default is 0.
          stop_index: The index of the stop frame (excluded). Default is the
                      value of GetCapturedFrameCount.

        Returns:
          The list of signals.
        """
        port_id = self._captured_params["port_id"]
        total_frame = self.GetCapturedFrameCount()
        if stop_index is None:
            stop_index = total_frame
        if not 0 <= start_index < total_frame:
            raise DriverError(
                "The start index is out-of-range: %d not in [0, %d)"
                % (start_index, total_frame)
            )
        if not 0 < stop_index <= total_frame:
            raise DriverError(
                "The stop index is out-of-range: %d not in (0, %d]"
                % (stop_index, total_frame)
            )
        signal_func = getattr(self._flows[port_id], signal_func_name)
        return signal_func(start_index, stop_index)

    def GetCapturedChecksums(self, start_index=0, stop_index=None):
        """Gets the list of checksums of the captured frames.

        Args:
          start_index: The index of the start frame. Default is 0.
          stop_index: The index of the stop frame (excluded). Default is the
                      value of GetCapturedFrameCount.

        Returns:
          The list of checksums of frames.
        """
        return self._GetCapturedSignals(
            "GetFrameHashes", start_index, stop_index
        )

    def GetCapturedHistograms(self, start_index=0, stop_index=None):
        """Gets the list of histograms of the captured frames.

        Args:
          start_index: The index of the start frame. Default is 0.
          stop_index: The index of the stop frame (excluded). Default is the
                      value of GetCapturedFrameCount.

        Returns:
          The list of histograms of frames.
        """
        return self._GetCapturedSignals(
            "GetHistograms", start_index, stop_index
        )

    def ComputePixelChecksum(
        self, port_id, x=None, y=None, width=None, height=None
    ):
        """Computes the checksum of pixels in the selected area.

        If not given the area, default to compute the whole screen.

        Args:
          port_id: The ID of the video input port.
          x: The X position of the top-left corner.
          y: The Y position of the top-left corner.
          width: The width of the area.
          height: The height of the area.

        Returns:
          The checksum of the pixels.
        """
        x, y, width, height = self._AutoFillArea(port_id, x, y, width, height)
        self.CaptureVideo(
            port_id, self._DEFAULT_FRAME_LIMIT, x, y, width, height
        )
        return self.GetCapturedChecksums(
            self._DEFAULT_FRAME_INDEX, self._DEFAULT_FRAME_INDEX + 1
        )[0]

    def DetectResolution(self, port_id):
        """Detects the video source resolution.

        Args:
          port_id: The ID of the video input port.

        Returns:
          A (width, height) tuple.
        """
        return self._flow_manager.DetectResolution(port_id)

    def GetVideoParams(self, port_id):
        """Gets video parameters.

        Args:
          port_id: The ID of the video input port.

        Returns:
          A dict containing video parameters. Fields are omitted if unknown.
        """
        return self._flow_manager.GetVideoParams(port_id)

    def GetLastInfoFrame(self, port_id, infoframe_type):
        """Obtains the last received InfoFrame of the specified type.

        Args:
          port_id: The ID of the video input port
          infoframe_type (string): the InfoFrame type

        Returns:
          A dict containing the InfoFrame.
        """
        infoframe = self._flow_manager.GetLastInfoFrame(port_id, infoframe_type)
        # Wrap the binary blob in an xmlrpclib object so that it can be serialized
        # in the XML-RPC reply.
        infoframe["payload"] = xmlrpc.client.Binary(infoframe["payload"])
        return infoframe

    def HasAudioBoard(self):
        """Returns True if there is an audio board.

        Returns:
          True if there is an audio board. False otherwise.
        """
        return self.audio_board is not None

    def HasDevice(self, device_id):
        """Returns True if there is a device.

        Returns:
          True if there is a device . False otherwise.
        """
        return self._device_manager.GetChameleonDevice(device_id) is not None

    def GetAudioChannelMapping(self, port_id):
        """Obtains the channel mapping for an audio port.

        Args:
          port_id: The ID of the audio port.

        Returns:
          An array of integers. There is one element per Chameleon channel.
          For audio input ports, each element indicates which input channel the
          capture channel is mapped to. For audio output ports, each element
          indicates which output channel the playback channel is mapped to. As a
          special case, -1 means the channel isn't mapped.

        Raises:
          FlowManagerError: no audio capture in progress
        """
        return self._flow_manager.GetAudioChannelMapping(port_id)

    def GetAudioFormat(self, port_id):
        """Gets the format currently used by audio capture.

        Args:
          port_id: The ID of the audio input port.

        Returns:
          A dict containing the format properties. The keys are:
          file_type: 'raw' or 'wav'
          sample_format: 'S32_LE' for 32-bit signed integers in little-endian. See
            aplay(1) for more formats.
          channel: number of channels
          rate: sampling rate in Hz (or zero if unknown)

        Raises:
          FlowManagerError: no audio capture in progress
        """
        return self._flow_manager.GetAudioFormat(port_id).AsDict()

    def TriggerLinkFailure(self, port_id):
        """Trigger a link failure on the port.

        Args:
          port_id: The ID of the input port.
        """
        self._flow_manager.TriggerLinkFailure(port_id)

    def StartCapturingAudio(self, port_id, has_file=True):
        """Starts capturing audio.

        Refer to the docstring of StartPlayingEcho about the restriction of
        capturing and echoing at the same time.

        Args:
          port_id: The ID of the audio input port.
          has_file: True for saving audio data to file. False otherwise.
        """
        self._flow_manager.StartCapturingAudio(port_id, has_file)

    def StopCapturingAudio(self, port_id):
        """Stops capturing audio and returns recorded data path and format.

        Args:
          port_id: The ID of the audio input port.

        Returns:
          A tuple (path, format).
          path: The path to the captured audio data.
          format: The format of the captured data. See GetAudioFormat. Note that
            the returned audio frequency may not be correct, for this reason
            calling GetAudioFormat during the capture is preferred.
          If we assign parameter has_file=False in StartCapturingAudio, we will get
          both empty string in path and format.
        """
        return self._flow_manager.StopCapturingAudio(port_id)

    def StartPlayingAudio(self, port_id, path, data_format):
        """Playing audio data from an output port.

        Play audio data at given path using given format from port_id port.

        Args:
          port_id: The ID of the output connector.
          path: The path to the audio data to play.
          data_format: The dict representation of AudioDataFormat.
            Refer to docstring of utils.audio.AudioDataFormat for detail.
            Currently Chameleon only accepts data format if it meets
            dict(file_type='raw', sample_format='S32_LE', channel=8, rate=48000)
            Chameleon user should do the format conversion to minimize work load
            on Chameleon board.
        """
        self._flow_manager.StartPlayingAudio(port_id, path, data_format)

    def StopCapturingAudioAndGetToken(self, port_id):
        """Stops capturing audio and returns a string to string dictionary.

        Args:
          port_id: The ID of the audio input port.

        Returns:
          response: a string to string dictionary, including these keys:
            token: a string that points to the captured audio data.
            file_type: file type, e.g. 'raw'
            sample_format: sample format, e.g. 'S16_LE'
            channel: number of channels, e.g. '2'
            rate: sampling rate, e.g. '48000'

        Raises:
          DriverError: Input is selected to port other than port_id.
            This happens if user has used API related to input operation on
            other port. The API includes CaptureVideo, StartCapturingVideo,
            DetectResolution, StartCapturingAudio, StartPlayingEcho.
          xmlrpc.client.Fault: Audio file being empty, there is no audio
            recorded.
        """
        logging.info("Stop Capturing Audio: %d", port_id)
        path, fmt = self._flow_manager.StopCapturingAudio(port_id)

        file_size = os.stat(path).st_size
        if file_size == 0:
            raise xmlrpc.client.Fault(500, "File is empty, no audio recorded.")

        token, filename = file_utils.GetFileToken(path)
        file_utils.RegisterFileToken(self._file_dict, token, filename)

        response = fmt.copy()
        response["token"] = token
        response["rate"] = str(fmt["rate"])
        response["channel"] = str(fmt["channel"])
        return response

    def _GetPathByToken(self, token):
        """Get file path by token.

        Args:
          token: The token indicates the desired audio data to play.

        Raises:
          FileNotFoundError: unable to find the file. Check chameleon log for
                             more details.
        """
        logging.info("Getting file path by token ...")
        if token not in self._file_dict:
            logging.info("Token not found: " + token)
            raise FileNotFoundError("Invalid token: " + token)

        filename = self._file_dict[token]
        path = os.path.join("/tmp/", filename)
        return path

    def StartPlayingAudioWithToken(self, port_id, token, data_format):
        """Playing audio data from an output port.

        Play audio data at given token using given format from port_id port.

        The original API StartPlayingAudio uses path, which is a side-effect
        of using SSH connection to deal with files in chameleon.

        The way how chameleon stores the file should be managed by chameleon side.
        The implementation should not affect with how it's going to be played.

        For example:
          handle = open("audio_fix_1k_440_16.wav", "rb")
          tmp = xmlrpc.client.Binary(handle.read())
          token = p.CopyFileToChameleon(tmp, "audio_fix_1k_440_16.wav")
          ft, sf, ch, rt = 'file_type', 'sample_format', 'channel', 'rate'
          fmt = {ft:'wav', sf:'S16_LE', ch:2, rt:48000}
          p.Plug(9)
          p.StartPlayingAudioWithToken(9, token, fmt)

        Args:
          port_id: The ID of the output connector.
          token: The token indicates the desired audio data to play.
          data_format: The dict representation of AudioDataFormat.
            Refer to docstring of utils.audio.AudioDataFormat for detail.
            Chameleon user should do the format conversion to minimize work load
            on Chameleon board.

        Raises:
          xmlrpc.client.Fault: unable to play the file. Check faultCode and also
                               chameleon log for more details.
        """

        try:
            path = self._GetPathByToken(token)
            self._flow_manager.StartPlayingAudio(port_id, path, data_format)
        except FileNotFoundError as fe:
            raise xmlrpc.client.Fault(400, "Token not found: " + token) from fe
        except DriverError as de:
            raise xmlrpc.client.Fault(500, "Unable to play file.") from de
        return

    def StartPlayingEcho(self, port_id, input_id):
        """Echoes audio data received from input_id and plays to port_id.

        Echoes audio data received from input_id and plays to port_id.

        Chameleon does not support echoing from HDMI and capturing from LineIn/Mic
        at the same time. The echoing/capturing needs to be stop first before
        another action starts.

        For example, user can call

        StartPlayingEcho(3, 7) --> StopPlayingAudio(3) --> StartCapturingAudio(6)

        or

        StartCapturingAudio(6) --> StopCapturingAudio(6) --> StartPlayingEcho(3, 7)

        but user can not call

        StartPlayingEcho(3, 7) --> StartCapturingAudio(6)

        or

        StartCapturingAudio(6) --> StartPlayingEcho(3, 7)

        Exception is raised when conflicting actions are performed.

        Args:
          port_id: The ID of the output connector. Check the value in ids.py.
          input_id: The ID of the input connector. Check the value in ids.py.
        """
        self._flow_manager.StartPlayingEcho(port_id, input_id)

    def _FindALSANode(self, name_pattern, is_capture=True):
        """Finds ALSA node like 'plughw:4,0' for given name pattern."""
        tool = "arecord" if is_capture else "aplay"
        output = ""
        try:
            output = subprocess.check_output([tool, "-l"], encoding="utf-8")
            for line in output.splitlines():
                if name_pattern in line:
                    match = re.search(r"card (\d+): .*, device (\d+):", line)
                    if match:
                        return f"plughw:{match.group(1)},{match.group(2)}"
        except subprocess.CalledProcessError as e:
            logging.error("Failed to run %s -l", tool)
            raise DriverError(f"Failed to run {tool} -l: {e}") from e
        except Exception as e:
            logging.error("Error in _FindALSANode: %s", e)
            raise
        # Unable to find ALSA node
        raise DriverError(
            f"Unable to find ALSA node for pattern '{name_pattern}'.\n"
            f"{tool} -l output:\n{output}"
        )

    def StartRouteWithMultiTapDelay(
        self,
        input_device=ids.USB_AUDIO_IN,
        output_device=ids.USB_AUDIO_OUT,
        delay_in_sec=10,
    ):
        """Runs an audio echo pipeline for AEC testing.

        The captured raw audio is saved to a unique file in /tmp.

        Args:
          input_device: AudioDevice identifier (from utils/ids.py).
          output_device: AudioDevice identifier (from utils/ids.py).
          delay_in_sec: The delay of the echo in seconds (default 10).

        Returns:
          A token that points to the captured audio data.
        """

        if self._route_processes is not None:
            raise DriverError("A route is already in progress.")

        # Check devices
        if input_device != ids.USB_AUDIO_IN:
            raise NotImplementedError(
                f"Input device {input_device} is not implemented."
            )
        if output_device != ids.USB_AUDIO_OUT:
            raise NotImplementedError(
                f"Output device {output_device} is not implemented."
            )

        # Find ALSA nodes
        input_node = self._FindALSANode("UAC2", is_capture=True)
        output_node = self._FindALSANode("UAC2", is_capture=False)

        # Create unique file and token
        with tempfile.NamedTemporaryFile(
            delete=False, suffix=".wav", dir="/tmp"
        ) as f:
            full_path = f.name

        token, filename = file_utils.GetFileToken(full_path)
        file_utils.RegisterFileToken(self._file_dict, token, filename)

        arecord_cmd = audio_utils.GetArecordCommand(input_node)
        # BusyBox tee throughput caps below 48 kHz stereo PCM (192 KB/s) and
        # triggers ALSA XRUNs in the capture->sox pipeline.
        tee_cmd = [
            sys.executable,
            "-c",
            (
                "import sys\n"
                "with open(sys.argv[1], 'wb', buffering=0) as f:\n"
                "    while True:\n"
                "        b = sys.stdin.buffer.read1(16384)\n"
                "        if not b:\n"
                "            break\n"
                "        sys.stdout.buffer.write(b)\n"
                "        sys.stdout.buffer.flush()\n"
                "        f.write(b)\n"
            ),
            full_path,
        ]
        sox_cmd = audio_utils.GetSoxEchoCommand(output_node, delay_in_sec)

        logging.info(
            "Running StartRouteWithMultiTapDelay command pipeline: %s | %s | %s",
            " ".join(arecord_cmd),
            f"{sys.executable} <tee> {full_path}",
            " ".join(sox_cmd),
        )

        processes = []
        try:
            p1 = subprocess.Popen(arecord_cmd, stdout=subprocess.PIPE)
            processes.append(("arecord", p1))
            p2 = subprocess.Popen(
                tee_cmd, stdin=p1.stdout, stdout=subprocess.PIPE
            )
            processes.append(("tee", p2))
            p1.stdout.close()  # Allow p1 to receive a SIGPIPE if p2 exits.
            p3 = subprocess.Popen(sox_cmd, stdin=p2.stdout)
            processes.append(("sox", p3))
            p2.stdout.close()

            self._route_processes = dict(processes)
            self._route_start_time = time.time()
            self._route_delay = delay_in_sec

        except OSError as e:
            logging.error(f"Failed to start pipeline: {e}. Cleaning up...")
            for name, p in processes:
                logging.info(
                    f"Terminating orphaned process {name} (pid: {p.pid})"
                )
                p.terminate()
                try:
                    p.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    logging.warning(
                        f"Process {name} didn't terminate, killing it."
                    )
                    p.kill()
            raise DriverError(f"Failed to start pipeline: {e}") from e

        return token

    def StopRouteWithMultiTapDelay(self):
        """Stops the audio echo pipeline for AEC testing."""
        if self._route_processes is None:
            raise DriverError("No route with multi tap delay is in progress.")

        elapsed_time = time.time() - self._route_start_time

        logging.info("Stopping route with multi tap delay...")
        for name, p in self._route_processes.items():
            logging.info(f"Terminating process {name} (pid: {p.pid})")
            p.terminate()
            try:
                p.wait(timeout=2)
            except subprocess.TimeoutExpired:
                logging.warning(f"Process {name} didn't terminate, killing it.")
                p.kill()

        self._route_processes = None
        self._route_start_time = None
        self._route_delay = None
        logging.info("Stopped route with multi tap delay.")

    def StopPlayingAudio(self, port_id):
        """Stops playing audio from port_id port.

        Args:
          port_id: The ID of the output connector.
        """
        self._flow_manager.StopPlayingAudio(port_id)

    def CopyFileToChameleon(self, content, filename):
        """Copy a file to Chameleon

        This function is designed to be idempotent: if a file with same name
        exists, then it will be overwritten with the new given content.

        Example:
          handle = open("fix_1k_440_16.wav", "rb")
          tmp = xmlrpc.client.Binary(handle.read())
          token = p.CopyFileToChameleon(tmp, "fix_1k_440_16.wav")

        chameleon is responsible of file writing, and requestor is responsible
        of file reading and conversion to binary form. Over-simplification should
        be avoided.

        Args:
          content: the data to be copied in the binary form. See above example.
          filename: the filename (including file format) in the binary form.
        Returns:
          token: a token that refers to the file for further usage.
        Raises:
          xmlrpc.client.Fault: unable to write the file. Check chameleon log for
                               more details.
        """
        logging.info("Copy file to chameleon:" + filename)
        token, filename = file_utils.GetFileToken(filename)

        if token in self._file_dict:
            logging.info("File already exist in chameleon: " + filename)
            logging.info("Overwrite with given file.")

        try:
            with open("/tmp/" + filename, "wb") as handle:
                handle.write(content.data)
        except:
            raise xmlrpc.client.Fault(
                500, "Unable to write the file: " + filename
            )

        file_utils.RegisterFileToken(self._file_dict, token, filename)
        return token

    def GetFileFromChameleon(self, token):
        """Get the specified file from Chameleon

        This function will return the data in a binary form.

        Check the faultCode to triage the error. For example:
        try:
          p.GetFileFromChameleon(token)
        except xmlrpc.client.Fault as err:
          if err.faultCode == 400:
            # something's wrong from the request
          else:
            # something's wrong from xmlrpc, check chameleon's log for more details

        Args:
          token: A token that refers to the data for further usage.
        Returns:
          content: the data to be used in the binary form.
        Raises:
          xmlrpc.client.Fault: unable to read the file. Check chameleon
                               log for more details.
        """
        try:
            path = self._GetPathByToken(token)
            content = xmlrpc.client.Binary(open(path, "rb").read())
        except FileNotFoundError as fe:
            raise xmlrpc.client.Fault(400, "Token not found: " + token) from fe
        except:
            raise xmlrpc.client.Fault(
                500, "Unable to read the file: " + filename
            )
        return content

    def DeleteFileInChameleon(self, token):
        """Delete a file in Chameleon

        This function is designed to be idempotent: if given file is not found,
        it be regarded as same as successfully deleted.

        Check the faultCode to triage the error. For example:
        try:
          p.DeleteFileInChameleon(token)
        except xmlrpc.client.Fault as err:
          if err.faultCode == 400:
            # something's wrong from the request
          else:
            # something's wrong from xmlrpc, check chameleon's log for more details

        Arg:
          token: a token that points to the file that you want to delete.
        Returns:
          isDeleted: a boolean value, True if the file is successfully removed. For
                     the False case, now we're returning faultCode 500 to provide
                     more error messages, but we can change those into False if we
                     found that's not necessary.
        Raises:
          xmlrpc.client.Fault: unable to delete the file. Check chameleon log for
                               more details.
        """
        logging.info("Delete file in chameleon. Given token:" + token)

        if token not in self._file_dict:
            logging.info("Given token not found: " + token)
            raise xmlrpc.client.Fault(400, "Given token not found: " + token)

        filename = self._file_dict[token]
        path = os.path.join("/tmp/", filename)
        if not os.path.isfile(path):
            logging.info("Found given token, but file does not exist: " + token)
            del self._file_dict[token]
            return True

        try:
            os.remove(path)
        except:
            raise xmlrpc.client.Fault(500, "Unable to delete: " + filename)

        del self._file_dict[token]
        logging.info("Successfully deleted file: " + path)
        return True

    def _ClearPrinterFiles(self):
        """Clears temporary printer files.

        Chameleon board does not reboot very often. We should clear the temporary
        printer files used in capturing printer data.
        """
        for path in glob.glob("/tmp/printer_*"):
            os.unlink(path)

    def _ClearAudioFiles(self):
        """Clears temporary audio files.

        Chameleon board does not reboot very often. We should clear the temporary
        audio files used in capturing audio or playing audio when Reset is called.
        """
        for path in glob.glob("/tmp/audio_*"):
            os.unlink(path)

    @_DeviceMethod(ids.AUDIO_BOARD)
    def AudioBoardConnect(self, bus_number, endpoint):
        """Connects an endpoint to an audio bus.

        Args:
          bus_number: 1 or 2 for audio bus 1 or bus 2.
          endpoint: An endpoint defined in audio_board.AudioBusEndpoint.

        Raises:
          DriverError: If the endpoint is a source and there is other source
                       endpoint occupying audio bus.
        """
        if audio_board.IsSource(endpoint):
            current_sources, _ = self.audio_board.GetConnections(bus_number)
            if current_sources and endpoint not in current_sources:
                raise DriverError(
                    "Sources %s other than %s are currently occupying audio bus."
                    % (current_sources, endpoint)
                )

        self.audio_board.SetConnection(bus_number, endpoint, True)

    @_DeviceMethod(ids.AUDIO_BOARD)
    def AudioBoardDisconnect(self, bus_number, endpoint):
        """Disconnects an endpoint to an audio bus.

        Args:
          bus_number: 1 or 2 for audio bus 1 or bus 2.
          endpoint: An endpoint defined in audio_board.AudioBusEndpoint.

        Raises:
          DriverError: If the endpoint is not connected to audio bus.
        """
        if not self.audio_board.IsConnected(bus_number, endpoint):
            raise DriverError(
                "Endpoint %s is not connected to audio bus %d."
                % (endpoint, bus_number)
            )

        self.audio_board.SetConnection(bus_number, endpoint, False)

    @_DeviceMethod(ids.AUDIO_BOARD)
    def AudioBoardGetRoutes(self, bus_number):
        """Gets a list of routes on audio bus.

        Args:
          bus_number: 1 or 2 for audio bus 1 or bus 2.

        Returns:
          A list of tuples (source, sink) that are routed on audio bus
          where source and sink are endpoints defined in
          audio_board.AudioBusEndpoint.
        """
        sources, sinks = self.audio_board.GetConnections(bus_number)
        routes = []
        for source in sources:
            for sink in sinks:
                logging.info(
                    "Route on bus %d: %s ---> %s", bus_number, source, sink
                )
                routes.append((source, sink))
        return routes

    @_DeviceMethod(ids.AUDIO_BOARD)
    def AudioBoardClearRoutes(self, bus_number):
        """Clears routes on an audio bus.

        Args:
          bus_number: 1 or 2 for audio bus 1 or bus 2.
        """
        self.audio_board.ResetConnections(bus_number)

    @_DeviceMethod(ids.AUDIO_BOARD)
    def AudioBoardHasJackPlugger(self):
        """If there is jack plugger on audio board.

        Audio board must have the motor cable connected in order to control
        jack plugger of audio box.

        Returns:
          True if there is jack plugger on audio board. False otherwise.
        """
        return self.audio_board.HasJackPlugger()

    @_DeviceMethod(ids.AUDIO_BOARD)
    def AudioBoardAudioJackPlug(self):
        """Plugs audio jack to connect audio board and Cros device."""
        logging.info("Plug audio jack to connect audio board and Cros device.")
        self.audio_board.SetJackPlugger(True)

    @_DeviceMethod(ids.AUDIO_BOARD)
    def AudioBoardAudioJackUnplug(self):
        """Unplugs audio jack to disconnect audio board and Cros device."""
        logging.info(
            "Unplug audio jack to disconnect audio board and Cros device."
        )
        self.audio_board.SetJackPlugger(False)

    @_DeviceMethod(ids.AUDIO_BOARD)
    def AudioBoardAudioJackReset(self):
        """Resets audio jack to default state."""
        logging.info("Resets audio jack to default state.")
        self.audio_board.ResetJackPlugger()

    @_DeviceMethod(ids.AUDIO_BOARD)
    def AudioBoardResetBluetooth(self):
        """Resets bluetooth module on audio board."""
        logging.info("Resets bluetooth module on audio board.")
        self.audio_board.ResetBluetooth()

    @_DeviceMethod(ids.AUDIO_BOARD)
    def AudioBoardDisableBluetooth(self):
        """Disables bluetooth module on audio board."""
        logging.info("Disables bluetooth module on audio board.")
        self.audio_board.DisableBluetooth()

    @_DeviceMethod(ids.AUDIO_BOARD)
    def AudioBoardIsBluetoothEnabled(self):
        """Checks if bluetooth module on audio board is enabled.

        Returns:
          True if bluetooth module is enabled. False otherwise.
        """
        return self.audio_board.IsBluetoothEnabled()

    def SetUSBDriverPlaybackConfigs(self, playback_data_format):
        """Updates the corresponding playback configurations to argument values.

        This provides flexibility for simulating the USB gadget driver using other
        configurations different from the default values.

        Args:
          playback_data_format: The dict form of an AudioDataFormat object. The
            'file_type' field will be ignored since for playback, there is no need
            for setting file type before playing audio. It is specified by the audio
            file passed in for playback. Other fields are used to set USB driver
            configurations.
        """
        self._flow_manager.SetUSBDriverPlaybackConfigs(playback_data_format)

    def SetUSBDriverCaptureConfigs(self, capture_data_format):
        """Updates the corresponding capture configurations to argument values.

        This provides flexibility for simulating the USB gadget driver using other
        configurations different from the default values.

        Args:
          capture_data_format: The dict form of an AudioDataFormat object. The
            'file_type' field will be saved by InputUSBAudioFlow as the file type
            for captured data. Other fields are used to set USB driver
            configurations.
        """
        self._flow_manager.SetUSBDriverCaptureConfigs(capture_data_format)

    def GetBluetoothMacAddress(self):
        """Gets the Bluetooth MAC address of this Chameleon.

        @return: A string for Bluetooth MAC address.
        """
        data = open("/sys/kernel/debug/bluetooth/hci0/identity").read().strip()
        lines = data.split(" ")
        if lines:
            return lines[0].upper()
        return ""

    def GetMacAddress(self):
        """Gets the MAC address of this Chameleon.

        Returns:
          A string for MAC address.
        """
        return open("/sys/class/net/eth0/address").read().strip()

    def SendHIDEvent(self, port_id, event_type, *args, **kwargs):
        """Sends HID event with event_type and arguments for HID port #port_id.

        Args:
          port_id: The ID of the HID port.
          event_type: Supported event type of string for HID port #port_id.

        Returns:
          Returns as event function if applicable.
        """
        return self._flow_manager.SendHIDEvent(
            port_id, event_type, *args, **kwargs
        )

    def ResetBluetoothRef(self):
        """Reset BTREF"""
        # Reset the RN52 and wait for it to reset
        RN52_RESET_WAIT_SECS = 3
        self.bluetooth_a2dp_sink.PowerCycle()
        time.sleep(RN52_RESET_WAIT_SECS)
        # Reloads serial port driver if needed
        self._bluetooth_a2dp_sink_ctrl.EnableDriver()
        # Reads peripheral configuration settings
        self.bluetooth_a2dp_sink.GetBasicSettings()

    def EnableBluetoothRef(self):
        """Enable BTREF"""
        self._bluetooth_a2dp_sink_ctrl.EnableDriver()

    def DisableBluetoothRef(self):
        """Disable BTREF"""
        self.bluetooth_a2dp_sink.Close()

    def IsBluetoothRefDisabled(self):
        """Check if BTREF is enabled"""
        raise NotImplementedError("IsBluetoothRefDisabled")

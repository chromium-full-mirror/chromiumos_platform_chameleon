# -*- coding: utf-8 -*-
# Lint as: python3
# pylint: disable=import-error,logging-not-lazy

# Copyright 2019 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""This module implements gatt server functionality on bluez"""

from __future__ import print_function

import logging
import os
import random
import sys
import threading
import time

import dbus
import dbus.mainloop.glib
import dbus.service


try:
    from gi.repository import GObject
except ImportError:
    import gobject as GObject

from chameleond.utils import system_tools

from .bluetooth_peripheral_kit import PeripheralKit
from .bluez_le_better_together_service import PhoneLEBetterTogetherApplication
from .bluez_le_fast_pair_service import FastPairLEApplication
from .bluez_le_hid_service import BatteryLevelCharacteristic
from .bluez_le_hid_service import BatteryService
from .bluez_le_hid_service import HIDApplication
from .bluez_service_consts import PERIPHERAL_DEVICE_APPEARANCE
from .bluez_service_consts import PERIPHERAL_DEVICE_NAME
from .example_gatt_server import Application
from .example_gatt_server import BLUEZ_SERVICE_NAME
from .example_gatt_server import DBUS_OM_IFACE
from .example_gatt_server import DBUS_PROP_IFACE
from .example_gatt_server import GATT_MANAGER_IFACE
from .example_gatt_server import InvalidArgsException
from .hci_cmd import HciCommands
from .hci_cmd import HciTool


mainloop = None

LE_ADVERTISING_MANAGER_IFACE = "org.bluez.LEAdvertisingManager1"
LE_ADVERTISEMENT_IFACE = "org.bluez.LEAdvertisement1"

# Advertising parameter own address type
PUBLIC_DEVICE_ADDRESS = 0x00
RANDOM_DEVICE_ADDRESS = 0x01

# Advertising interval randomization for BlueZ LEAdvertisement1 (ms).
# On RPi OS 12, HardwareReset() cold-boots BCM4345C0 before each test,
# resetting its BLE advDelay PRNG to the same seed across peers. If two peers
# share the same hardware advertising interval and enable advertising within
# ~1 ms, they stay phase-locked and collide for the entire scan (b/594852790).
# BCM4345C0 quantizes advInterval onto a 3.75 ms (6 x 0.625 ms slot) grid
# (11 hardware buckets across 20..60 ms), while standard controllers honor
# 0.625 ms steps (41 integer-ms values). Randomizing MinInterval across 20..60
# ms separates peers on every event, and the 0..50 ms start jitter prevents
# collisions when two peers land in the same hardware bucket.
ADV_MIN_INTERVAL_MIN_MS = 20
ADV_MIN_INTERVAL_MAX_MS = 60
ADV_INTERVAL_SPAN_MS = 5
ADV_START_JITTER_MAX_S = 0.05


class Advertisement(dbus.service.Object):
    """org.bluez.LEAdvertisement1 interface implementation."""

    PATH_BASE = "/org/bluez/example/advertisement"

    def __init__(self, bus, index, gatt_server):
        self.path = self.PATH_BASE + str(index)
        self._server = gatt_server
        self._min_interval_ms = self._next_min_interval_ms()
        dbus.service.Object.__init__(self, bus, self.path)

    @staticmethod
    def _next_min_interval_ms():
        return random.randint(ADV_MIN_INTERVAL_MIN_MS, ADV_MIN_INTERVAL_MAX_MS)

    def randomize_interval(self):
        """Picks a randomized MinInterval/MaxInterval pair in ms."""
        min_ms = self._next_min_interval_ms()
        self._min_interval_ms = min_ms
        return min_ms, min_ms + ADV_INTERVAL_SPAN_MS

    def get_path(self):
        return dbus.ObjectPath(self.path)

    def get_properties(self):
        min_ms = self._min_interval_ms
        properties = {
            "Type": dbus.String("peripheral"),
            "Discoverable": dbus.Boolean(True),
            "MinInterval": dbus.UInt32(min_ms),
            "MaxInterval": dbus.UInt32(min_ms + ADV_INTERVAL_SPAN_MS),
        }
        if "FAST_PAIR" in self._server.device_type:
            service_data = self._server.app.GetServiceData()
            properties["ServiceData"] = dbus.Dictionary(
                {
                    "FE2C": dbus.Array(
                        [dbus.Byte(b) for b in service_data], signature="y"
                    )
                },
                signature="sv",
            )
            if self._server.GetAdvertiseNameAndHID():
                properties["LocalName"] = dbus.String(
                    self._server.GetAdvLocalName()
                )
                properties["ServiceUUIDs"] = dbus.Array(["1812"], signature="s")
        else:
            properties["LocalName"] = dbus.String(
                self._server.GetAdvLocalName()
            )
            properties["ServiceUUIDs"] = dbus.Array(["1812"], signature="s")
            appearance_bytes = PERIPHERAL_DEVICE_APPEARANCE.get(
                self._server.peripheral_type, [0, 0]
            )
            appearance = appearance_bytes[0] | (appearance_bytes[1] << 8)
            properties["Appearance"] = dbus.UInt16(appearance)

        return {LE_ADVERTISEMENT_IFACE: properties}

    @dbus.service.method(
        DBUS_PROP_IFACE, in_signature="s", out_signature="a{sv}"
    )
    def GetAll(self, interface):
        if interface != LE_ADVERTISEMENT_IFACE:
            raise InvalidArgsException()
        return self.get_properties()[LE_ADVERTISEMENT_IFACE]

    @dbus.service.method(
        LE_ADVERTISEMENT_IFACE, in_signature="", out_signature=""
    )
    def Release(self):
        logging.info("%s: Released!", self.path)
        self._server.OnAdvertisementReleased()


class GATTServer(object):
    """Bluez gatt server implementation"""

    def __init__(self, device=None, local_name=None):
        self.app = None
        self.receiver = None
        self.interfaces_receiver = None
        self._bus = None
        self._reregistering = False

        bus = dbus.SystemBus()

        adapter = self._FindAdapter(bus)
        if not adapter:
            logging.error("GattManager1 interface not found")
            return

        service_manager = dbus.Interface(
            bus.get_object(BLUEZ_SERVICE_NAME, adapter), GATT_MANAGER_IFACE
        )

        self.device_type = "generic" if not device else device.device_type
        self.peripheral_type = None
        if "MOUSE" in self.device_type:
            self.peripheral_type = PeripheralKit.MOUSE
        elif "KEYBOARD" in self.device_type:
            self.peripheral_type = PeripheralKit.KEYBOARD
        elif "PHONE" in self.device_type:
            self.peripheral_type = PeripheralKit.PHONE
        elif "FAST_PAIR" in self.device_type:
            self.peripheral_type = PeripheralKit.FAST_PAIR

        # Choose application using args
        if "MOUSE" in self.device_type or "KEYBOARD" in self.device_type:
            self.app = HIDApplication(bus, self.device_type)
            logging.info("HID %s application starting...", self.device_type)
        elif "PHONE" in self.device_type:
            self.app = PhoneLEBetterTogetherApplication(bus, self.device_type)
            logging.info("%s LE application starting...", self.device_type)
        elif "FAST_PAIR" in self.device_type:
            self.app = FastPairLEApplication(bus, device)
            logging.info("Fast Pair application starting...")

        else:
            # Default to generic application provided in example
            self.app = Application(bus)
            logging.info("Generic application starting...")

        # We register application with empty callbacks to run it async
        service_manager.RegisterApplication(
            self.app.GetPath(),
            {},
            reply_handler=self._RegisterAppCB,
            error_handler=self._RegisterAppErrCB,
        )

        # Start with discoverable disabled until BluezPeripheral.Init() /
        # SetDiscoverable(True) enables Adapter1.Discoverable and configures
        # advertisements.
        if local_name:
            self._adv_local_name = local_name
        else:
            self._adv_local_name = PERIPHERAL_DEVICE_NAME[self.peripheral_type]
        self._discoverable = False
        self._own_address_type = PUBLIC_DEVICE_ADDRESS
        self._advertise_name_and_hid = False

        self._bus = bus
        self._adapter_path = adapter
        self._advertisement = None
        self._ad_registered = False
        self._ad_reg_event = threading.Event()
        if system_tools.SystemTools.IsBookworm():
            self._advertisement = Advertisement(bus, 0, self)

        # Add a handler for changes in state, specifically requesting caller's
        # device_path in the callback
        self.receiver = bus.add_signal_receiver(
            self.OnPropertyChanged,
            signal_name="PropertiesChanged",
            bus_name="org.bluez",
            path_keyword="device_path",
        )

        # bluetoothd forgets registered GATT applications whenever it restarts
        # (HardwareReset(), crash + dbus activation) or the adapter object is
        # re-created. Watch for the adapter's GattManager1 to (re)appear so the
        # application can be registered again.
        self.interfaces_receiver = bus.add_signal_receiver(
            self.OnInterfacesAdded,
            signal_name="InterfacesAdded",
            dbus_interface=DBUS_OM_IFACE,
            bus_name=BLUEZ_SERVICE_NAME,
        )

    def cleanup(self):
        logging.info("GATTServer: cleanup")
        if self._advertisement:
            self._UnregisterAdvertisement()
            self._advertisement.remove_from_connection()
            self._advertisement = None

        if self.app:
            self.app.cleanup()

        if self.receiver:
            self.receiver.remove()
            self.receiver = None

        if self.interfaces_receiver:
            self.interfaces_receiver.remove()
            self.interfaces_receiver = None

    def OnAdvertisementReleased(self):
        """Callback invoked when bluetoothd releases the D-Bus advertisement."""
        self._ad_registered = False

    def _GetAdManager(self):
        if not self._bus or not self._adapter_path:
            return None
        return dbus.Interface(
            self._bus.get_object(BLUEZ_SERVICE_NAME, self._adapter_path),
            LE_ADVERTISING_MANAGER_IFACE,
        )

    def _RegisterAdvertisementCB(self):
        logging.info("Registered LE advertisement via LEAdvertisingManager1")
        self._ad_registered = True
        self._ad_reg_event.set()

    def _RegisterAdvertisementErrCB(self, error):
        err_str = str(error)
        if "AlreadyExists" in err_str:
            logging.info("LE advertisement already registered")
            self._ad_registered = True
        else:
            logging.error("Failed to register LE advertisement: %s", error)
            self._ad_registered = False
        self._ad_reg_event.set()

    def _RegisterAdvertisement(self):
        if (
            not self._advertisement
            or self._ad_registered
            or self._reregistering
        ):
            return
        on_main_loop = GObject.MainContext.default().is_owner()
        if not on_main_loop:
            # Skip jitter on the GLib main loop to avoid blocking D-Bus
            # dispatch; on RPC threads, jitter start time so concurrent
            # multi-peer registrations do not collide if two peers pick the
            # same hardware interval.
            time.sleep(random.uniform(0.0, ADV_START_JITTER_MAX_S))
            # Re-check state after sleeping in case cleanup(),
            # SetDiscoverable(False), or an adapter restart
            # (OnInterfacesAdded) raced with the sleep.
            if (
                not self._discoverable
                or self._ad_registered
                or self._reregistering
            ):
                return
        ad = self._advertisement
        if not ad:
            return
        ad_manager = self._GetAdManager()
        if not ad_manager:
            return
        min_ms, max_ms = ad.randomize_interval()
        logging.info(
            "Registering LE advertisement (interval=%d-%d ms)",
            min_ms,
            max_ms,
        )
        self._ad_reg_event.clear()
        ad_manager.RegisterAdvertisement(
            ad.get_path(),
            {},
            reply_handler=self._RegisterAdvertisementCB,
            error_handler=self._RegisterAdvertisementErrCB,
        )
        if not on_main_loop:
            self._ad_reg_event.wait(timeout=2.0)

    def _UnregisterAdvertisement(self):
        if not self._advertisement or not self._ad_registered:
            return
        ad_manager = self._GetAdManager()
        self._ad_registered = False
        if not ad_manager:
            return
        try:
            ad_manager.UnregisterAdvertisement(self._advertisement.get_path())
            logging.info(
                "Unregistered LE advertisement via LEAdvertisingManager1"
            )
        except Exception as e:
            logging.debug("UnregisterAdvertisement ignored error: %s", e)

    def _ConfigureDBusAdvertisements(self, force_refresh=False):
        """Configures LE advertisement via BlueZ LEAdvertisingManager1."""
        if not self._discoverable:
            self._UnregisterAdvertisement()
            return
        if force_refresh and self._ad_registered:
            self._UnregisterAdvertisement()
        self._RegisterAdvertisement()

    def _RegisterAppCB(self):
        """Callback for app registration"""

        pass

    def _RegisterAppErrCB(self, error):
        """Callback for app registration error"""
        logging.error("Failed to register application: " + str(error))
        if mainloop is not None:
            mainloop.quit()

    def _FindAdapter(self, bus):
        """Finds adapter within dbus tree"""

        remote_om = dbus.Interface(
            bus.get_object(BLUEZ_SERVICE_NAME, "/"), DBUS_OM_IFACE
        )

        # TODO b:142131418 occasionally this stalls and times out, causing 25s delay
        objects = remote_om.GetManagedObjects()

        for o, props in list(objects.items()):
            if GATT_MANAGER_IFACE in list(props.keys()):
                return o

        return None

    def _FormatDataField(self, attr_id, data):
        """Puts each data block into the correct structure

        Returns:
          data in structure [attr len, attr id, attr data]
        """

        formatted_data = [len(data) + 1, attr_id]
        formatted_data.extend(data)

        return formatted_data

    def _ConfigureAdvertisements(self):
        """Configures and registers LE advertisement"""
        if system_tools.SystemTools.IsBookworm():
            self._ConfigureDBusAdvertisements()
            return

        FULL_LOCAL_NAME_ID = 0x09
        FLAGS_ID = 0x01
        APPEARANCE_ID = 0x19
        ADV_SERVICE_ID = 0x03
        ADV_SERVICE_DATA_ID = 0x16

        # Assign local name based on peripheral type
        local_name_data = [ord(ch) for ch in self._adv_local_name]

        # LE only, general discoverable
        flag_data = [0x06]

        # Appearance - based on peripheral
        appearance_data = PERIPHERAL_DEVICE_APPEARANCE[self.peripheral_type]

        # Data structure is as follows
        # total len | attr 1 len, attr 1 id, attr 1 data | attr2 ...

        # Create data structure
        data = []

        if "FAST_PAIR" in self.device_type:
            data.extend(self._FormatDataField(FLAGS_ID, flag_data))
            data.extend(
                self._FormatDataField(
                    ADV_SERVICE_DATA_ID,
                    [0x2C, 0xFE] + self.app.GetServiceData(),
                )
            )
            if self._advertise_name_and_hid:
                data.extend(
                    self._FormatDataField(FULL_LOCAL_NAME_ID, local_name_data)
                )
                data.extend(self._FormatDataField(ADV_SERVICE_ID, [0x12, 0x18]))
        else:
            data.extend(
                self._FormatDataField(FULL_LOCAL_NAME_ID, local_name_data)
            )
            data.extend(self._FormatDataField(FLAGS_ID, flag_data))
            data.extend(self._FormatDataField(APPEARANCE_ID, appearance_data))
            data.extend(self._FormatDataField(ADV_SERVICE_ID, [0x12, 0x18]))

        # Pad the packet with zeros to make bluez happy
        data.extend([0] * (31 - len(data)))

        # hci commands can be found in Version 5.1 | Vol 2, Part E Sec 7.8
        # Advertisement structure
        set_adv_data_cmd = HciCommands.le_set_advertising_data(
            data_length=len(data), data=data
        )

        # (TODO b/158217517) we have found that a race condition exists in two-peer
        # tests where the adv and scan response of a peer is interrupted, which
        # causes the dev info to be incorrect on the DUT. We make the scan response
        # data identical to adv data as a work-around to ameliorate these failures
        # while the underlying issue is fixed

        # Also apply adv data to scan response
        set_adv_resp_cmd = HciCommands.le_set_scan_response_data(
            data_length=len(data), data=data
        )

        # Stop advertising
        stop_adv = HciCommands.le_set_advertising_enable(enable=False)
        # Start advertising
        start_adv = HciCommands.le_set_advertising_enable(enable=True)

        # Advertise with low duty-cycle (30-35ms) to make discovery faster
        rapid_adv = HciCommands.le_set_advertising_params(
            interval_min=0x30,
            interval_max=0x38,
            own_address_type=self._own_address_type,
        )

        cmds = (
            [stop_adv, set_adv_data_cmd, set_adv_resp_cmd, rapid_adv, start_adv]
            if self._discoverable
            else [stop_adv]
        )

        # Add commands and run them via hcitool
        tool = HciTool(sudo=True, wait_time=0.1)

        for cmd in cmds:
            tool.add_command(cmd)

        tool.run_commands()

    def SetDiscoverable(self, discoverable):
        """Change whether device is discoverable and configure advertisements.

        Only configures advertisements if discoverable is True or the
        discoverable value has changed.

        Args:
          discoverable: Whether the device should advertise.
        """
        prev_discoverable = self._discoverable
        self._discoverable = discoverable

        if discoverable or discoverable != prev_discoverable:
            self._ConfigureAdvertisements()

    def SetDiscoverableNoConfigAdv(self, discoverable):
        """Change whether device is discoverable. Do not configure advertisements.
        The caller is responsible to configure advertisements later.

        Args:
          discoverable: Whether the device should advertise.
        """
        prev_discoverable = self._discoverable
        self._discoverable = discoverable

    def IsDiscoverable(self):
        """Returns whether LE advertising is requested to be enabled.

        Returns:
          True if the GATT server has been set discoverable via
          SetDiscoverable() or SetDiscoverableNoConfigAdv().
        """
        return bool(self._discoverable)

    def SetAdvLocalName(self, adv_local_name):
        self._adv_local_name = adv_local_name
        if system_tools.SystemTools.IsBookworm():
            self._ConfigureDBusAdvertisements(force_refresh=True)
        else:
            self._ConfigureAdvertisements()

    def SetOwnAddressType(self, addr_type):
        """Change own address type for advertising parameters."""
        if (
            addr_type != PUBLIC_DEVICE_ADDRESS
            and addr_type != RANDOM_DEVICE_ADDRESS
        ):
            logging.error("Address type not supported: " + hex(addr_type))
            return
        self._own_address_type = addr_type

    def SetAdvertiseNameAndHID(self, enabled):
        self._advertise_name_and_hid = enabled
        if system_tools.SystemTools.IsBookworm():
            self._ConfigureDBusAdvertisements(force_refresh=True)
        else:
            self._ConfigureAdvertisements()

    def GetAdvertiseNameAndHID(self):
        return self._advertise_name_and_hid

    def SetBatteryLevel(self, level):
        """Sets the device battery level.

        Args:
          level: battery level to set, from 0 to 100.
        """
        for service in self.app.services:
            if service.uuid == BatteryService.BATTERY_SERVICE_UUID:
                for char in service.characteristics:
                    if char.uuid == BatteryLevelCharacteristic.BATTERY_LVL_UUID:
                        if getattr(char, "set_battery_level", None):
                            char.set_battery_level(level)

    def GetAdvLocalName(self):
        return self._adv_local_name

    def OnPropertyChanged(self, *args, **kwargs):
        """Called when a property changes on the bluez d-bus interface

        Useful for tracking the peer's connection and discovery status

        Args:
          args: list of form [caller, property_dict]
          kwargs: dict containing keyword arguments requested in the
          add_signal_receiver call i.e. device_path of calling object
        """

        # Renaming to be more human readable while satisfying pylint
        changed_prop = args
        caller_info = kwargs

        caller = str(changed_prop[0])
        prop_dict = changed_prop[1]

        if "Device1" in caller:
            if dbus.String("Connected") in prop_dict:
                remote_addr = str(caller_info["device_path"]).split("dev_")[-1]
                conn_status = bool(prop_dict[dbus.String("Connected")])

                info_msg = "Connection change to {}: {}".format(
                    remote_addr, conn_status
                )
                logging.info(info_msg)

                if conn_status:
                    if (
                        os.environ.get("DISABLE_AUTO_ADVERTISE_ON_DISCONNECT")
                        == "true"
                        and system_tools.SystemTools.IsBookworm()
                    ):
                        self._UnregisterAdvertisement()
                else:
                    # Re-enable advertising on disconnect so server can continue
                    if (
                        os.environ.get("DISABLE_AUTO_ADVERTISE_ON_DISCONNECT")
                        == "true"
                    ):
                        logging.info(
                            "Auto-enable advertisement on disconnect is disabled"
                        )
                        if system_tools.SystemTools.IsBookworm():
                            self._UnregisterAdvertisement()
                    else:
                        self._ConfigureAdvertisements()

        if "Adapter1" in caller:
            if dbus.String("Powered") in prop_dict:
                power_status = bool(prop_dict[dbus.String("Powered")])

                # Re-enable advertising on power up so server can continue.
                # While the application is being re-registered, advertising is
                # started by the registration callback instead, so that the DUT
                # can't reconnect before our services exist again.
                if power_status and not self._reregistering:
                    if system_tools.SystemTools.IsBookworm():
                        self._ConfigureDBusAdvertisements(force_refresh=True)
                    else:
                        self._ConfigureAdvertisements()

    def OnInterfacesAdded(self, object_path, interfaces):
        """Re-registers the application when bluez (re)creates the adapter.

        Args:
          object_path: dbus object path that got new interfaces.
          interfaces: dict of the added interfaces and their properties.
        """
        device_props = interfaces.get("org.bluez.Device1")
        if device_props is not None:
            conn_status = bool(device_props.get(dbus.String("Connected"), False))
            if conn_status:
                remote_addr = str(object_path).split("dev_")[-1]
                logging.info(
                    "Connection change to %s: %s (InterfacesAdded)",
                    remote_addr,
                    conn_status,
                )
                if (
                    os.environ.get("DISABLE_AUTO_ADVERTISE_ON_DISCONNECT")
                    == "true"
                    and system_tools.SystemTools.IsBookworm()
                ):
                    self._UnregisterAdvertisement()

        if GATT_MANAGER_IFACE not in interfaces:
            return

        logging.info(
            "%s appeared on %s, re-registering %s application",
            GATT_MANAGER_IFACE,
            object_path,
            self.device_type,
        )
        self._adapter_path = object_path
        self._ad_registered = False
        self._reregistering = True
        service_manager = dbus.Interface(
            self._bus.get_object(
                BLUEZ_SERVICE_NAME, object_path, introspect=False
            ),
            GATT_MANAGER_IFACE,
        )
        service_manager.RegisterApplication(
            self.app.GetPath(),
            {},
            reply_handler=self._ReRegisterAppCB,
            error_handler=self._ReRegisterAppErrCB,
        )

    def _ReRegisterAppCB(self):
        """Callback for successful app re-registration"""
        logging.info("Re-registered %s application", self.device_type)
        self._reregistering = False
        self._ConfigureAdvertisements()

    def _ReRegisterAppErrCB(self, error):
        """Callback for app re-registration error"""
        logging.error("Failed to re-register application: %s", error)
        self._reregistering = False


def main():
    # Allow logging to work like print when server is run standalone
    logging.basicConfig(stream=sys.stdout, level=logging.DEBUG)

    global mainloop  # pylint: disable=global-statement

    # Set up main loop for incoming activity on the bus
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    mainloop = GObject.MainLoop()

    # Establish and run server with example HoG application
    server = GATTServer("MOUSE")  # pylint: disable=unused-variable

    mainloop.run()


if __name__ == "__main__":
    main()

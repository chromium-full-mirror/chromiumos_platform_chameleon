# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Unit tests for AudioBoard and SW25 CTIA/OMTP jack mode control."""

# pylint: disable=protected-access

import unittest
from unittest import mock

from chameleond.devices import audio_board


class _FakeIOController:
    """In-memory fake _AudioBoardIOController tracking expander output bits."""

    def __init__(self):
        # TCA9555 power-on default output latches are 0xFFFF.
        self.outputs = [0xFFFF, 0xFFFF, 0xFFFF]
        self.directions = [0xFFFF, 0xFFFF, 0xFFFF]
        self.set_bit_calls = []

    def IsDetected(self):
        """Returns True."""
        return True

    def Reset(self):
        """Resets all expander directions to input."""
        self.directions = [0xFFFF, 0xFFFF, 0xFFFF]

    def SetBit(self, index, offset, value):
        """Marks bit as output and updates the output register."""
        self.set_bit_calls.append((index, offset, value))
        self.directions[index] &= ~(1 << offset) & 0xFFFF
        if value:
            self.outputs[index] |= 1 << offset
        else:
            self.outputs[index] &= ~(1 << offset) & 0xFFFF

    def ReadBit(self, index, offset):
        """Reads bit from output state (unused in switch tests)."""
        self.directions[index] |= 1 << offset
        return 1 if self.outputs[index] & (1 << offset) else 0

    def ReadOutputBit(self, index, offset):
        """Reads current value of an output bit."""
        return 1 if self.outputs[index] & (1 << offset) else 0


class AudioBoardSwitchControllerTest(unittest.TestCase):
    """Tests for _AudioBoardSwitchController default and read/write logic."""

    def test_init_enables_sw25_and_disables_all_other_switches(self):
        io_ctrl = _FakeIOController()
        switch_ctrl = audio_board._AudioBoardSwitchController(io_ctrl)

        # Verify SW25 (expander 2, bit 5) is enabled without toggling to 0.
        sw25_calls = [
            call for call in io_ctrl.set_bit_calls if call[:2] == (2, 5)
        ]
        self.assertEqual(sw25_calls, [(2, 5, 1)])
        self.assertTrue(switch_ctrl.IsSwitchEnabled(25))

        # Verify every other switch defaults to disabled (0).
        for number in switch_ctrl._SWITCH_EXPANDER_BIT_MAP:
            if number == 25:
                continue
            self.assertFalse(
                switch_ctrl.IsSwitchEnabled(number),
                "Expected switch %d to default to disabled" % number,
            )

    def test_enable_and_read_switch_state(self):
        io_ctrl = _FakeIOController()
        switch_ctrl = audio_board._AudioBoardSwitchController(io_ctrl)

        switch_ctrl.EnableSwitch(25, False)
        self.assertFalse(switch_ctrl.IsSwitchEnabled(25))
        self.assertEqual(io_ctrl.ReadOutputBit(2, 5), 0)

        switch_ctrl.EnableSwitch(25, True)
        self.assertTrue(switch_ctrl.IsSwitchEnabled(25))
        self.assertEqual(io_ctrl.ReadOutputBit(2, 5), 1)


class AudioBoardJackModeTest(unittest.TestCase):
    """Tests for AudioBoard CTIA/OMTP jack mode initialization and reset."""

    def _create_initialized_board(self):
        fake_io = _FakeIOController()
        mock_jack_plugger = mock.MagicMock()

        with mock.patch.object(
            audio_board, "_AudioBoardIOController", return_value=fake_io
        ), mock.patch.object(
            audio_board, "_JackPlugger", return_value=mock_jack_plugger
        ):
            board = audio_board.AudioBoard(mock.MagicMock())
            board.InitDevice()

        return board, fake_io, mock_jack_plugger

    def test_init_device_defaults_to_ctia(self):
        board, fake_io, _ = self._create_initialized_board()

        self.assertEqual(board.GetJackMode(), audio_board.AudioJackMode.CTIA)
        # Expander 2 (0x22): SW25 (bit 5)=1, SW19 (bit 1)=0, SW18 (bit 0)=0.
        self.assertEqual(fake_io.ReadOutputBit(2, 5), 1)
        self.assertEqual(fake_io.ReadOutputBit(2, 1), 0)
        self.assertEqual(fake_io.ReadOutputBit(2, 0), 0)
        # Confirm SW25 was never driven to 0 during InitDevice.
        sw25_calls = [
            call for call in fake_io.set_bit_calls if call[:2] == (2, 5)
        ]
        self.assertEqual(sw25_calls, [(2, 5, 1)])

    def test_set_and_get_jack_mode(self):
        board, fake_io, _ = self._create_initialized_board()

        board.SetJackMode(audio_board.AudioJackMode.OMTP)
        self.assertEqual(board.GetJackMode(), audio_board.AudioJackMode.OMTP)
        self.assertEqual(fake_io.ReadOutputBit(2, 5), 0)

        board.SetJackMode(audio_board.AudioJackMode.CTIA)
        self.assertEqual(board.GetJackMode(), audio_board.AudioJackMode.CTIA)
        self.assertEqual(fake_io.ReadOutputBit(2, 5), 1)

    def test_set_jack_mode_invalid_raises_and_preserves_state(self):
        board, fake_io, _ = self._create_initialized_board()

        with self.assertRaises(audio_board.AudioBoardException):
            board.SetJackMode("INVALID")

        self.assertEqual(board.GetJackMode(), audio_board.AudioJackMode.CTIA)
        self.assertEqual(fake_io.ReadOutputBit(2, 5), 1)

    def test_reset_restores_ctia_and_clears_routes(self):
        board, fake_io, mock_jack_plugger = self._create_initialized_board()

        board.SetConnection(1, audio_board.AudioBusEndpoint.FPGA_LINEOUT, True)
        board.SetConnection(
            1, audio_board.AudioBusEndpoint.CROS_EXTERNAL_MICROPHONE, True
        )
        board.SetJackMode(audio_board.AudioJackMode.OMTP)
        self.assertEqual(board.GetJackMode(), audio_board.AudioJackMode.OMTP)

        board.Reset()

        self.assertEqual(board.GetJackMode(), audio_board.AudioJackMode.CTIA)
        self.assertEqual(fake_io.ReadOutputBit(2, 5), 1)
        self.assertEqual(board.GetConnections(1), ([], []))
        self.assertEqual(board.GetConnections(2), ([], []))
        mock_jack_plugger.Reset.assert_called_once_with()

    def test_audio_bus_routing_preserves_ctia(self):
        board, fake_io, _ = self._create_initialized_board()

        board.SetConnection(
            1, audio_board.AudioBusEndpoint.CROS_HEADPHONE, True
        )
        board.SetConnection(1, audio_board.AudioBusEndpoint.FPGA_LINEIN, True)
        board.ResetConnections(1)
        board.ResetConnections(2)

        self.assertEqual(board.GetJackMode(), audio_board.AudioJackMode.CTIA)
        self.assertEqual(fake_io.ReadOutputBit(2, 5), 1)

    def test_reset_restores_ctia_even_if_jack_plugger_reset_fails(self):
        board, fake_io, mock_jack_plugger = self._create_initialized_board()

        board.SetJackMode(audio_board.AudioJackMode.OMTP)
        mock_jack_plugger.Reset.side_effect = audio_board._JackPluggerException(
            "motor stuck"
        )

        with self.assertRaises(audio_board._JackPluggerException):
            board.Reset()

        self.assertEqual(board.GetJackMode(), audio_board.AudioJackMode.CTIA)
        self.assertEqual(fake_io.ReadOutputBit(2, 5), 1)


if __name__ == "__main__":
    unittest.main()

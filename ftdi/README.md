# sport_tool

Uploads `.frk`/`.frsk` images to an FrSky STM32F1 receiver over S.Port, and
captures the output of `flashdump/`, with an FT232R USB-serial adapter, a
diode and a resistor. It needs Linux and Python 3, no other packages.

`../pico/` is the more thorough tool: it checks everything against
`PROTOCOL.md`, has exact timing and can switch the receiver's power. This one
is for when an FT232R is what's at hand.

**Status:** the wiring and `probe`, `flash` and `capture` were used on an X8R
and an R168, to dump their flash and restore their firmware, with a dumper that
uses the same output format as `flashdump/`. Skipping the `.frsk` header was
added later and hasn't been tried on a receiver.

## Wiring

```
FT232R                          receiver S.Port connector
TXD ────►|────┬──────────────── S   (signal)
      1N4007  │
RXD ──────────┤
             10k
              │
GND ──────────┴──────────────── −   (ground)

battery ─────────────────────── + and −   (receiver power)
```

- S.Port is a single wire, idle low. TXD can only pull it high, through the
  diode (cathode, the end with the ring, towards the receiver); the 10 kΩ
  resistor pulls it back low. So the receiver can answer on the same wire
  without TXD holding it low.
- RXD also hears what TXD sends. The tool ignores that echo.
- A 1N4007 worked at 57600 baud. A faster diode (1N4148, Schottky) should do
  too, but wasn't tried.
- Only signal and ground go to the adapter. The receiver runs from its own
  battery, so the adapter's supply pin stays unconnected. The receiver has to
  be power-cycled to enter the bootloader, and unplugging the adapter for that
  would take the serial port away as well.
- The adapter was set to 3.3 V signal level. 5 V wasn't tried.

## Inverting the FT232R

S.Port is inverted compared to a normal UART. The FT232R can invert TXD and RXD
itself; the setting is in its EEPROM (byte `0x0B`: bit 0 for TXD, bit 1 for
RXD). Set it with FTDI's FT_PROG on Windows, or with `ftdi_eeprom` on Linux
(`invert_txd` and `invert_rxd`).

**Save the original EEPROM contents first.** With the inversion on, the adapter
doesn't work with normal serial devices until it is undone. Unplug and replug
the adapter after changing it.

## Use

Check the wiring first. This doesn't write anything:

```
python3 sport_tool.py probe
```

Power-cycle the receiver when told to. The bootloader is then left waiting:
power-cycle again to start the firmware.

To dump the bootloader, with the receiver's original `.frk` at hand to flash
back afterwards:

```
python3 sport_tool.py flash ../flashdump/flashdump.frk
# power-cycle the receiver: the dumper starts
python3 sport_tool.py capture bootloader.bin
python3 sport_tool.py flash original_firmware.frk
```

`capture` stops once two rounds with a valid CRC-32 agree.

The port is `/dev/ttyUSB0` unless given with `--port`, before the command. If it
doesn't exist, the first `ttyUSB` or `ttyACM` port found is used.

Uploads are slow, at least 20 ms per 4-byte word: over 5 minutes for a 64 KB
image. Don't cut the power meanwhile. If an upload fails, power-cycle the
receiver and start again; the bootloader itself isn't overwritten.

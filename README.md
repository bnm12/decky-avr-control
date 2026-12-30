# AVR Control

Control your home cinema receiver from the Steam Quick Access menu instead of reaching for another remote. Adjust volume, mute, power, and listening modes over your local network, or let the plugin remember settings per game and lower the volume at night.

## Supported receivers

Only the eISCP driver for Onkyo, Integra, and 2016 or newer Pioneer receivers has been tried on real hardware. We tested volume, discovery, and listening modes on a Pioneer VSX-935, while power, push updates, schedules, and sleep automation are still unverified on hardware.

Drivers for Yamaha, Denon, Marantz, HEOS, Sony, pre-2016 Pioneer, Sonos or UPnP, and Home Assistant are tested only against simulators and are experimental. See [docs/GUIDE.md](docs/GUIDE.md#supported-receivers) for capabilities, protocol specs, and Home Assistant setup.

If you own an experimental receiver, a two-minute read-only capture helps us confirm it. Follow [CONTRIBUTING.md](CONTRIBUTING.md#reporting-a-receiver) and open a [Receiver report](https://github.com/bnm12/decky-avr-control/issues/new?template=receiver-report.yml).

## Install

AVR Control is not in the Decky store yet, so install it from GitHub.

1. Download [avr-control.zip](https://github.com/bnm12/decky-avr-control/releases/latest/download/avr-control.zip) from the latest release.
2. Unzip it into `~/homebrew/plugins/` with `sudo` so it extracts to `~/homebrew/plugins/avr-control/`.
3. Run `sudo systemctl restart plugin_loader`.
4. Open AVR Control in the Quick Access menu. It searches your network automatically on first run. If your receiver does not appear, tap Search network, enter its IP address, or follow [the Home Assistant steps](docs/GUIDE.md#using-home-assistant).

## Everyday use

Unsupported controls stay hidden. You can set a volume cap so the slider never gets too loud, toggle late night mode for a quieter cap, or schedule quiet hours in local time. While a game runs, opt it in to remember its volume, listening mode, or both. Optional sleep and wake toggles turn supported receivers on when Steam wakes and off when Steam sleeps. See [docs/GUIDE.md](docs/GUIDE.md#controls-and-automation) for details.

## Troubleshooting

- **Receiver ignores commands in standby.** Turn on network standby in the receiver menu. Pioneer, Onkyo, and Yamaha call it "Network Standby", and Denon and Marantz call it "Network Control: Always On".
- **Connection fails or drops.** eISCP and many Denon receivers accept one active controller at a time, so close the vendor app while testing. Denon falls back to HTTP when telnet is busy.
- **Search network finds nothing.** Discovery stays inside one subnet. Enter the receiver IP manually across VLANs or guest networks.
- **Plugin logs.** Check `~/homebrew/logs/avr-control/` or run `journalctl -u plugin_loader`.

## Privacy

AVR Control contacts only your receiver on the local network and any Home Assistant URL you enter, which may be outside your LAN. It sends no telemetry. Decky stores settings, volume caps, game profiles, and any Home Assistant token locally, and the panel never shows a saved token again.

## Development and license

To build locally, run tests, collect eISCP listening-mode codes, or publish a release, see [CONTRIBUTING.md](CONTRIBUTING.md).

AVR Control is released under the MIT License. See [LICENSE](LICENSE).

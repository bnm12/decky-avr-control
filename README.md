# AVR Control

![A Steam Deck controls a home cinema receiver over Wi-Fi.](docs/avr-control.svg)

Control your home cinema receiver from the Steam Quick Access menu without another remote. Adjust volume, mute, power, and listening modes over your local network, or let the plugin remember settings per game and lower the volume at night.

## Supported receivers

Only the eISCP driver for Onkyo, Integra, and 2016 or newer Pioneer receivers has been tried on real hardware. We tested volume, discovery, and listening modes on a Pioneer VSX-935, while power, push updates, schedules, and sleep automation remain unverified.

Drivers for Yamaha, Denon, Marantz, HEOS, Sony, pre-2016 Pioneer, Sonos or UPnP, and Home Assistant are tested only against simulators and are experimental. See [docs/GUIDE.md](docs/GUIDE.md#supported-receivers) for capabilities, protocol specs, and Home Assistant setup.

If you own an experimental receiver, a two-minute read-only capture helps us confirm it. Follow [CONTRIBUTING.md](CONTRIBUTING.md#reporting-a-receiver) and open a [Receiver report](https://github.com/bnm12/decky-avr-control/issues/new?template=receiver-report.yml).

## Install

AVR Control is not in the Decky store yet, so install it in Desktop Mode. Run `passwd` first if you have no `sudo` password.

1. Download [avr-control.zip](https://github.com/bnm12/decky-avr-control/releases/latest/download/avr-control.zip) to your Downloads folder.
2. Open Konsole and run this to install or update without deleting your settings:

   ```sh
   unzip -tq ~/Downloads/avr-control.zip &&
     sudo rm -rf ~/homebrew/plugins/avr-control &&
     sudo unzip -q ~/Downloads/avr-control.zip -d ~/homebrew/plugins/ &&
     sudo systemctl restart plugin_loader
   ```

3. Open AVR Control in the Quick Access menu. It searches your network automatically on first run. If your receiver does not appear, tap Search network, enter its IP address, or follow [the Home Assistant steps](docs/GUIDE.md#using-home-assistant).

## Everyday use

Controls vary by receiver. Set a volume cap in **Setup**. In **Now**, turn on late night mode for a lower cap. In **Game**, remember volume and listening mode per game. In **Auto**, [schedule quiet hours or link receiver power to Steam sleep and wake](docs/GUIDE.md#controls-and-automation).

<img src="docs/now-preview.png" width="46%" align="top" alt="Now showing saved volume"> <img src="docs/auto-preview.png" width="46%" align="top" alt="Auto showing quiet hours">

*Local previews use mock data and approximate Steam controls.*

## Troubleshooting

- **Receiver ignores commands in standby.** Turn on network standby in the receiver menu. Pioneer, Onkyo, and Yamaha call it "Network Standby", and Denon and Marantz call it "Network Control: Always On".
- **Connection fails or drops.** eISCP and many Denon receivers accept one active controller at a time, so close the vendor app while testing. Denon falls back to HTTP when telnet is busy.
- **Search network finds nothing.** Discovery stays inside one subnet. Enter the receiver IP manually across VLANs or guest networks.
- **Plugin logs.** Check `~/homebrew/logs/avr-control/` or run `journalctl -u plugin_loader`.

## Privacy

AVR Control contacts only your receiver on the local network and any Home Assistant URL you enter, which may be outside your LAN. It sends no telemetry. Decky stores settings, volume caps, game profiles, and any Home Assistant token locally, and the panel never shows a saved token again.

## Development and license

See [CONTRIBUTING.md](CONTRIBUTING.md) for builds, tests, listening-mode codes and releases.

AVR Control is released under the MIT License. See [LICENSE](LICENSE).

# AVR Control guide

This guide covers receiver support, controls, network discovery, and Home Assistant setup.

## Supported receivers

| Receiver and driver | Volume | Mute | Power | Listening modes | Discovery | Status |
|---|---|---|---|---|---|---|
| Onkyo, 2016 or newer Pioneer, Integra, [eISCP](../py_modules/avr_control/drivers/eiscp.md) | Yes | Yes | Yes | Yes | UDP broadcast | Tested on Pioneer VSX-935, not every feature verified |
| Yamaha MusicCast, [YXC](../py_modules/avr_control/drivers/yamaha.md) | Advertised | Advertised | Advertised | Advertised | SSDP | Experimental |
| Yamaha pre-MusicCast, 2010 to 2016, [XML](../py_modules/avr_control/drivers/yamaha_ync.md) | Yes | Yes | Yes | Yes | SSDP | Experimental |
| Denon and Marantz, [telnet and HTTP](../py_modules/avr_control/drivers/denon.md) | Yes | Yes | Yes | Yes | SSDP | Experimental |
| Denon HEOS speakers and soundbars, [HEOS](../py_modules/avr_control/drivers/heos.md) | Yes | Yes | No | No | SSDP | Experimental |
| Sony receivers and soundbars, [Audio Control API](../py_modules/avr_control/drivers/sony.md) | Advertised | Advertised | Advertised | Advertised | SSDP | Experimental |
| Pioneer before 2016, [telnet](../py_modules/avr_control/drivers/pioneer_telnet.md) | Yes | Yes | Yes | No | Manual IP | Experimental |
| Sonos and other UPnP or DLNA renderers, [UPnP](../py_modules/avr_control/drivers/upnp.md) | Yes | Yes | No | No | SSDP | Experimental |
| Home Assistant media player, [Home Assistant](../py_modules/avr_control/drivers/homeassistant.md) | By entity | By entity | By entity | By entity | Manual setup | Experimental |

"Advertised" means the driver exposes a control only when the receiver advertises it. "By entity" means Home Assistant controls depend on the selected `media_player` entity. Each driver name links to its protocol spec.

Only eISCP has been tried on real hardware, a Pioneer VSX-935. Power, push updates, schedules, and sleep automation remain unverified there. Every other driver is tested against simulators only and is experimental. If you own an experimental receiver, a two-minute read-only capture helps us verify it. See [CONTRIBUTING.md](../CONTRIBUTING.md#reporting-a-receiver).

## Controls and automation

- **Volume, mute, and power.** The slider uses the driver's dB, percent, or step scale, and the panel hides unsupported controls. Set your volume cap and late night cap in the Setup tab under Volume limits using the same display unit so the slider cannot exceed your cap. While the Quick Access panel is open, AVR Control refreshes status every 2 seconds when polling, or every 15 seconds when push updates are active. Push updates are implemented for eISCP, Denon telnet, legacy Pioneer telnet, and HEOS, though push has not yet been measured on real hardware.
- **Listening mode picker.** Choose a listening mode from the Now tab. Yamaha YXC, Sony, and Home Assistant report their own mode lists, and pre-MusicCast Yamaha reads a list from the receiver when available. We collected the eISCP list from a Pioneer VSX-935 with `tools/collect_modes.py`, so it may be incomplete. Codes outside a driver's list still work, with unknown eISCP codes shown as `Mode XX`, and game profiles store the raw code. Some modes work only for certain inputs or audio signals, and the panel tells you if the receiver refuses a change. To record missing eISCP mode names, see [CONTRIBUTING.md](../CONTRIBUTING.md#collecting-listening-mode-codes).
- **Per-game profiles.** Game profiles are opt-in. While a game runs, turn on Remember volume, Remember listening mode, or both in the Game tab or with the gamepad icon next to the control. Each toggle works on its own, so a game can remember just volume, just listening mode, or both. AVR Control applies saved settings when the game launches, updates them whenever you adjust volume or mode with the panel, the remote, or the vendor app during play, and restores your receiver's global profile when the game exits. Games you have not opted in are never changed. You can delete saved profiles in the Game tab.
- **Late night mode.** Switching on late night mode in the Now tab lowers the volume to your late night cap and caps the slider there. Switching it off restores your previous volume and cap. Saved game profiles do not change while late night mode is on.
- **Time-of-day schedule.** In the Auto tab, pick a daily local-time quiet-hours window in 24-hour `HH:MM` format. The window may cross midnight. At the start of the window, AVR Control enables late night mode and can switch to a chosen listening mode unless the running game remembers its own mode. A manual late night toggle overrides the schedule until the next window boundary.
- **Steam sleep and wake.** In the Auto tab, you can independently power the receiver on when Steam wakes and power it off before Steam sleeps. Wake runs only when the receiver's power state is known to be off, and sleep power-off runs best-effort before suspend. Both switches are disabled for receivers without power support.

## How discovery works

Selecting **Search network** runs every driver's discovery at once. eISCP sends a UDP broadcast to port 60128, the same probe used by the Pioneer and Onkyo apps. Yamaha, Denon and Marantz, HEOS, Sony, and UPnP or Sonos drivers use SSDP searches.

If a receiver answers several protocols, AVR Control lists it once under its brand driver rather than a generic fallback such as UPnP. When you select a receiver from Search network, AVR Control saves its receiver ID and runs rediscovery automatically if the receiver's IP address changes. Entering an IP manually with an explicit driver disables rediscovery, and manual IP probing does not recover a stable hardware ID for eISCP or Denon.

Discovery broadcasts and SSDP multicast traffic stay inside one subnet. If your Steam device and receiver are on different VLANs or a guest network, enter the receiver IP manually.

Enable network standby on your receiver so it answers commands while idle. Pioneer, Onkyo, and Yamaha call it "Network Standby", and Denon and Marantz call it "Network Control: Always On".

## Using Home Assistant

Choose **Home Assistant** as the connection type in the Setup tab to control any `media_player` entity, including receivers without a native driver. Available controls depend on the capabilities that entity advertises.

1. In Home Assistant, open your profile, go to Security, then Long-lived access tokens, and create a token.
2. In AVR Control, enter your server URL, for example `http://homeassistant.local:8123`, and paste the token.
3. Tap **Find media players** to choose an entity from the list, or type an entity ID manually.
4. Tap **Save & connect**.

Decky stores the token locally in its settings file and never shows it in the panel again. AVR Control sends the token only to the Home Assistant URL you enter. Leave the token field empty when editing settings or using **Find media players** to keep the saved token.

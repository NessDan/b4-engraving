# 12. Does a service with no network still see the laser being switched on?

> Tested by Claude on the real Pi (`laser-pi`, Raspberry Pi 4, Debian 13, kernel 6.18.60, systemd 257, python3-usb 1.2.1) on 2026-11-15. No laser was connected. This is a measurement, not research from documents.

## Answer

**No, not with `PrivateNetwork=yes`.** A process in a private network namespace never hears that a USB device came or went. libusb goes on reporting the device list it read when it started. The station would never notice the laser being switched on, and would go on believing a switched-off laser was there.

**Yes, with `RestrictAddressFamilies=AF_UNIX AF_NETLINK` plus `IPAddressDeny=any`.** The process cannot create an internet socket at all, and libusb sees devices come and go exactly as an unrestricted process does.

So the station service uses the second pair of settings. This changes one line of the first design, which named `PrivateNetwork=yes`. Research report 10 had warned that it needed testing.

Reading `/sys/bus/usb/devices/*/idVendor` was right in every case, with no library involved. The station uses that to decide whether the controller is present, and libusb only to talk to it.

## How it was tested

The Pi 4's own USB controller can be detached from its driver and attached again, which makes every USB device (two root hubs and the on-board hub) disappear and come back, as unplugging would:

```
echo 0000:01:00.0 | sudo tee /sys/bus/pci/drivers/xhci_hcd/unbind
sleep 4
echo 0000:01:00.0 | sudo tee /sys/bus/pci/drivers/xhci_hcd/bind
```

Three copies of one Python script ran through that, each printing once a second what pyusb's `usb.core.find(find_all=True)` listed and what sysfs listed, and first trying to open a UDP socket:

| Where it ran | Internet socket | libusb while the devices were gone | libusb after they came back |
|---|---|---|---|
| Ordinary process | Works | Empty list (correct) | All three again |
| `systemd-run -p PrivateNetwork=yes` | "Network is unreachable" | **Still listed all three (wrong)** | All three (never changed) |
| `systemd-run -p "RestrictAddressFamilies=AF_UNIX AF_NETLINK" -p IPAddressDeny=any` | "Address family not supported by protocol" | Empty list (correct) | All three again |

sysfs showed the empty list and the return correctly in all three.

## Why

libusb learns about plug events from the udev daemon over a netlink socket. The daemon's messages stay in the network namespace it lives in, so a process in its own namespace gets none, and libusb keeps the list it built at start. Forbidding address families is a filter on the `socket()` call instead: netlink still works, IP does not exist.

## What this does not show

- The real controller was not connected. The laser's own behaviour when switched on (how long until it appears, whether it first appears under another product id) is still unknown.
- Only this Pi, kernel and library version were tested.

## Also seen on the Pi that day

- `/sys/class/leds/ACT/brightness` and `trigger` belong to root with mode 0644. The station's user needs a udev rule to drive the Pi's own green lamp.
- The lamp's default trigger is `mmc0` (it flickers with SD-card activity).
- The groups `gpio`, `spi`, `i2c`, `video` and `plugdev` exist. The first user is in all of them.

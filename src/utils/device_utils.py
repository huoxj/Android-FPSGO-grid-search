from utils.adb import adb_shell

_THERMAL_ZONE_PATH = "/sys/class/thermal/thermal_zone{}/temp"
_BATTERY_CAPACITY = "/sys/class/power_supply/battery/capacity"
_BATTERY_CURRENT = "/sys/class/power_supply/battery/current_now"

def toggle_screen(on: bool = True):
    event = "KEYCODE_WAKEUP" if on else "KEYCODE_SLEEP"
    adb_shell(f"input keyevent {event}")

    # Additional unlock when on
    if on:
        adb_shell("wm dismiss-keyguard")

def screen_birghtness(percnet: float):
    """
    percent: 0.0 - 1.0
    """
    # Turn off auto brightness
    adb_shell("settings put system screen_brightness_mode 0")
    adb_shell(f"settings put system screen_brightness {int(percnet * 255)}")

def read_temp(thermal_zone: int) -> int:
    # Return temperature in millidegree Celsius
    return int(
        adb_shell(f"cat {_THERMAL_ZONE_PATH.format(thermal_zone)}")
    )


def zone_index_by_type(name: str) -> int | None:
    """Resolve a thermal zone index from its type string.

    Zone numbers are not stable across devices (this MT6878 has battery at
    zone48 and tsx at zone36, while the MT6897 tree assumed 53/44), and a
    wrong index reads a real but unrelated sensor - silently wrong, never an
    error. Resolve by `type`, and let the caller fail loudly on None.
    """
    raw = adb_shell(
        "for z in /sys/class/thermal/thermal_zone*; do "
        "echo \"${z##*thermal_zone} $(cat $z/type 2>/dev/null)\"; done"
    )
    for line in raw.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[1].strip() == name:
            return int(parts[0])
    return None

def read_capacity() -> int:
    # Battery gauge percent
    return int(adb_shell(f"cat {_BATTERY_CAPACITY}"))


def read_current_ma() -> int:
    """Battery-side current in mA. Positive = charging, negative = discharging."""
    return round(int(adb_shell(f"cat {_BATTERY_CURRENT}")) / 1000)

def get_tgid(package_name: str) -> str:
    tgid = adb_shell(f"pidof {package_name}").strip()
    if not tgid or not tgid.isdigit():
        raise ValueError(f"Package '{package_name}' not running")
    return tgid

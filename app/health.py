"""Read local Linux sysfs health indicators without privileged access."""

from pathlib import Path


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return None


def _number(path: Path) -> int | None:
    try:
        value = _read(path)
        return int(value) if value is not None else None
    except ValueError:
        return None


def read_health() -> tuple[str, dict[str, str]]:
    """Return a human-readable snapshot and currently active warnings."""
    alerts: dict[str, str] = {}
    parts: list[str] = []
    temperatures = []
    for hwmon in Path("/sys/class/hwmon").glob("hwmon*"):
        if _read(hwmon / "name") != "coretemp":
            continue
        for sensor in hwmon.glob("temp*_input"):
            value = _number(sensor)
            if value is not None and -40000 <= value <= 150000:
                temperatures.append(value / 1000)
    if temperatures:
        hottest = max(temperatures)
        parts.append(f"CPU {hottest:.1f} °C")
        if hottest >= 85:
            alerts["cpu_hot"] = f"Critical CPU temperature: {hottest:.1f} °C"
        elif hottest >= 75:
            alerts["cpu_hot"] = f"High CPU temperature: {hottest:.1f} °C"
    else:
        parts.append("CPU temperature unavailable")
        alerts["cpu_sensor_missing"] = "CPU temperature sensor unavailable"

    supplies = Path("/sys/class/power_supply")
    online = _number(supplies / "ACAD" / "online")
    if online in (0, 1):
        parts.append("AC online" if online else "AC offline")
        if not online:
            alerts["on_battery"] = "AC power is offline"
    else:
        parts.append("AC status unavailable")
        alerts["ac_sensor_missing"] = "AC power status unavailable"

    battery = supplies / "BAT1"
    capacity = _number(battery / "capacity")
    status = _read(battery / "status")
    if capacity is not None and not 0 <= capacity <= 100:
        capacity = None
    if capacity is None or status is None:
        alerts["battery_sensor_missing"] = "Battery capacity or status unavailable"
    if capacity is not None:
        parts.append(f"Battery {capacity}% ({status or 'unknown'})")
        if online != 1 and status and status.lower() == "discharging":
            alerts["on_battery"] = "Battery is discharging"
            if capacity <= 20:
                alerts["battery_low"] = f"Low battery: {capacity}%"
    else:
        parts.append("Battery capacity unavailable")
    full = _number(battery / "energy_full")
    design = _number(battery / "energy_full_design")
    if full is not None and design is not None and full > 0 and design > 0:
        parts.append(f"Battery health {100 * full / design:.0f}%")
    else:
        alerts["battery_energy_missing"] = "Battery health measurements unavailable"
    return " | ".join(parts), alerts

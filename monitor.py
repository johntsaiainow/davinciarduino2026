#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Arduino/STM32 JSON Monitor (Serial CLI) -- full menu + stream-or-poll live

Highlights
- Live monitor: try start_live_status stream; if no frames arrive, auto-fallback to polling get_status.
- Accepts frames tagged with {"command":"live_status"} or {"event":"live_status"}.
- Full 1–13 menu (temp presets + autofill volumes included).
- Compact reply echo after each command for fast sanity checks.
"""

import argparse
import json
import sys
import time
from typing import Any, Dict, Optional, List
import csv
from os import path
import requests
from datetime import datetime, timedelta, timezone
import os
import math
try:
    import serial  # pyserial
except ImportError:
    print("pyserial not found. Install with: pip install pyserial")
    sys.exit(1)
try:
    import matplotlib.pyplot as plt
except ImportError:
    print("matplotlib not found. Install with: pip install matplotlib")
    sys.exit(1)
try:
    from zoneinfo import available_timezones
except ImportError:
    available_timezones = None


# --- Defaults (overridable via CLI) ---
DEFAULT_SERIAL_PORT = '/dev/ttyUSB0'
DEFAULT_BAUD_RATE = 115200
DEFAULT_TIMEOUT = 1.0  # seconds

is_recording = False
csv_columns = []
last_energy_status: Optional[Dict[str, Any]] = None

# Weekday helpers for business scheduling.
_DAY_ALIASES = {
    "mon": 0, "monday": 0,
    "tue": 1, "tues": 1, "tuesday": 1,
    "wed": 2, "weds": 2, "wednesday": 2,
    "thu": 3, "thur": 3, "thurs": 3, "thursday": 3,
    "fri": 4, "friday": 4,
    "sat": 5, "saturday": 5,
    "sun": 6, "sunday": 6,
    "weekday": 0,  # handled specially
    "weekdays": 0, # handled specially
    "weekend": 5,  # handled specially
    "weekends": 5  # handled specially
}
_DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

if available_timezones:
    _ALL_TIMEZONES: Optional[List[str]] = sorted(available_timezones())
else:
    _ALL_TIMEZONES = None

_POPULAR_TIMEZONES = [
    "Etc/UTC",
    "America/Los_Angeles",
    "America/New_York",
    "America/Chicago",
    "America/Denver",
    "America/Phoenix",
    "Europe/London",
    "Europe/Berlin",
    "Europe/Paris",
    "Europe/Madrid",
    "Asia/Shanghai",
    "Asia/Tokyo",
    "Asia/Hong_Kong",
    "Asia/Singapore",
    "Asia/Kolkata",
    "Australia/Sydney",
    "Pacific/Auckland"
]

_last_selected_timezone = "Etc/UTC"
if _ALL_TIMEZONES:
    if _last_selected_timezone not in _ALL_TIMEZONES:
        _last_selected_timezone = _ALL_TIMEZONES[0]

# --- Serial helpers ---
log_messages = []
 
def _prompt_int(prompt: str, default: int) -> int:
    raw = input(f"{prompt} [{default}]: ").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        print("Invalid number. Keeping current value.")
        return default

def _prompt_int_range(prompt: str, default: int, minimum: int, maximum: int) -> int:
    value = _prompt_int(prompt, default)
    if value < minimum:
        print(f"Value too low. Using {minimum}.")
        return minimum
    if value > maximum:
        print(f"Value too high. Using {maximum}.")
        return maximum
    return value

def _prompt_bool(prompt: str, default: bool) -> bool:
    suffix = "Y/n" if default else "y/N"
    raw = input(f"{prompt} ({suffix}): ").strip().lower()
    if not raw:
        return default
    if raw in ("y", "yes"):
        return True
    if raw in ("n", "no"):
        return False
    print("Invalid choice. Keeping current value.")
    return default

def _prompt_time_of_day(prompt: str, default_minutes: int) -> Optional[int]:
    """Prompt the user for a HH:MM time string and return minutes from midnight."""
    default_label = f"{default_minutes // 60:02d}:{default_minutes % 60:02d}"
    raw = input(f"{prompt} [{default_label}] (HH:MM): ").strip()
    if not raw:
        return default_minutes
    try:
        hour_str, minute_str = raw.split(":", 1)
        hour = int(hour_str)
        minute = int(minute_str)
        if hour < 0 or hour > 23 or minute < 0 or minute > 59:
            raise ValueError
    except ValueError:
        print("Invalid time. Please enter as HH:MM using 24-hour clock.")
        return None
    return hour * 60 + minute

def _parse_business_days(raw: str, default: List[int]) -> Optional[List[int]]:
    """Parse a comma-separated list of weekday tokens into sorted unique indices."""
    if not raw.strip():
        return sorted(default)

    tokens = [token.strip().lower() for token in raw.split(",") if token.strip()]
    if not tokens:
        print("No days specified; please enter at least one day.")
        return None

    days: List[int] = []
    for token in tokens:
        if token in ("weekday", "weekdays"):
            days.extend([0, 1, 2, 3, 4])
            continue
        if token in ("weekend", "weekends"):
            days.extend([5, 6])
            continue
        index = _DAY_ALIASES.get(token)
        if index is None:
            print(f"Unrecognized day token '{token}'. Use names like Mon,Tue,...")
            return None
        days.append(index)

    unique = sorted(set(days))
    return unique


def _parse_utc_offset(offset_str: str) -> Optional[int]:
    """Convert a ±HH:MM offset string to minutes."""
    if not offset_str or not isinstance(offset_str, str):
        return None
    offset_str = offset_str.strip()
    if offset_str in ("Z", "z"):
        return 0
    sign = 1
    if offset_str.startswith("+"):
        offset_str = offset_str[1:]
    elif offset_str.startswith("-"):
        sign = -1
        offset_str = offset_str[1:]
    parts = offset_str.split(":")
    try:
        hours = int(parts[0])
        minutes = int(parts[1]) if len(parts) > 1 else 0
    except (ValueError, IndexError):
        return None
    return sign * (hours * 60 + minutes)


def _prompt_timezone_selection(default: str = "Etc/UTC") -> Optional[str]:
    """Interactive prompt for selecting an IANA timezone."""
    global _last_selected_timezone
    if _ALL_TIMEZONES is None:
        tz_input = input(f"Enter timezone (IANA format, e.g. America/Los_Angeles) [{default}]: ").strip()
        if not tz_input:
            return default
        return tz_input

    if default not in _ALL_TIMEZONES:
        default = _last_selected_timezone if _last_selected_timezone in _ALL_TIMEZONES else "Etc/UTC"
    if default not in _ALL_TIMEZONES:
        default = _ALL_TIMEZONES[0]

    print("Timezone selection: type a region/city (e.g. America/Los_Angeles).")
    print("Type '?' to view popular examples, or 'list <term>' to search.")
    while True:
        prompt = input(f"Timezone [{default}]: ").strip()
        if not prompt:
            _last_selected_timezone = default
            return default
        lowered = prompt.lower()
        if lowered in ("q", "quit", "cancel"):
            print("Cancelled timezone selection.")
            return None
        if prompt == "?":
            suggestions = [tz for tz in _POPULAR_TIMEZONES if tz in _ALL_TIMEZONES]
            print("Common timezones:")
            for tz in suggestions:
                print(f"  - {tz}")
            continue
        if lowered.startswith("list"):
            search_term = lowered[4:].strip()
            if not search_term:
                print("Usage: list <substring>")
                continue
            matches = [tz for tz in _ALL_TIMEZONES if search_term in tz.lower()]
            if not matches:
                print("No matches found. Try a different substring.")
                continue
            if len(matches) > 20:
                print(f"{len(matches)} matches found. Showing first 20. Refine your search for fewer results.")
            for idx, tz in enumerate(matches[:20], 1):
                print(f"{idx:2d}. {tz}")
            continue
        candidate = prompt.replace(" ", "_")
        if candidate in _ALL_TIMEZONES:
            _last_selected_timezone = candidate
            return candidate
        exact_matches = [tz for tz in _ALL_TIMEZONES if tz.lower() == candidate.lower()]
        if exact_matches:
            _last_selected_timezone = exact_matches[0]
            return exact_matches[0]
        partial_matches = [tz for tz in _ALL_TIMEZONES if candidate.lower() in tz.lower()]
        if 0 < len(partial_matches) <= 20:
            print("Did you mean:")
            for idx, tz in enumerate(partial_matches, 1):
                print(f"{idx:2d}. {tz}")
            selection = input("Enter number to select, press Enter to try again: ").strip()
            if selection.isdigit():
                idx = int(selection) - 1
                if 0 <= idx < len(partial_matches):
                    _last_selected_timezone = partial_matches[idx]
                    return partial_matches[idx]
            continue
        elif len(partial_matches) > 20:
            print("Too many matches. Try a more specific name (e.g. include the city).")
        else:
            print("Timezone not recognized. Use '?' for examples or 'list <term>' to search.")

def _fmt_float(value: Any, precision: int = 2) -> str:
    try:
        return f"{float(value):.{precision}f}"
    except (TypeError, ValueError):
        return "N/A"

def _handle_energy_status(payload: Dict[str, Any]) -> None:
    global last_energy_status
    if not isinstance(payload, dict):
        return
    last_energy_status = payload.copy()
    enabled = "ON" if payload.get("enabled") else "OFF"
    intent = payload.get("intent", "N/A")
    p_next = _fmt_float(payload.get("p_next30m"))
    hot = _fmt_float(payload.get("hot_target"))
    cold = _fmt_float(payload.get("cold_target"))
    deadband = _fmt_float(payload.get("deadbandC"))
    timestamp = payload.get("timestamp")
    tz_label = payload.get("tzLabel")
    prefix = ""
    if timestamp:
        prefix = timestamp
        if tz_label:
            prefix += f" {tz_label}"
        prefix = f"[{prefix}] "
    print(f"{prefix}[Energy] intent={intent} enabled={enabled} p_next30m={p_next} hot={hot}°C cold={cold}°C db={deadband}°C")

def _dispatch_json_frame(frame: Dict[str, Any]) -> bool:
    if not isinstance(frame, dict):
        return False
    energy_payload = frame.get("energy")
    if isinstance(energy_payload, dict):
        _handle_energy_status(energy_payload)
        return True
    if frame.get("command") == "hottank_status":
        handle_hottank_status(frame.get("data", {}))
        return True
    return False

def _read_json_line(ser: serial.Serial, *, timeout_s: float = 2.0) -> Optional[Dict[str, Any]]:
    """Read one JSON object (single-line) from serial within timeout; skip noise."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        raw = ser.readline()
        if not raw:
            continue
        line = raw.decode('utf-8', errors='replace').strip().strip('\r')
        if not line:
            continue
        try:
            obj = json.loads(line)
            if _dispatch_json_frame(obj):
                continue
            return obj
        except json.JSONDecodeError:
            log_messages.append(line)
            print(f"LOG: {line}")
            continue
    return None

def send_command(ser: serial.Serial, command: str, data: Optional[Dict[str, Any]] = None, *, timeout_s: float = 3.0, verbose: bool = True) -> Optional[Dict[str, Any]]:
    """Send one JSON command, wait for one JSON response, print compact echo."""
    msg = {"command": command}
    if data is not None:
        msg["data"] = data
    wire = json.dumps(msg)
    log_messages.append(f"Sent command: {wire}")
    if verbose:
        print(f"=> {wire}")
    ser.write((wire + "\n").encode('utf-8'))
    ser.flush()

    # Read responses until we find the one matching our command, or timeout
    deadline = time.time() + timeout_s
    resp = None
    while time.time() < deadline:
        current_resp = _read_json_line(ser, timeout_s=0.1) # Use a short timeout for individual reads
        if current_resp:
            # If the response command matches, or it's an error for our command, return it
            if current_resp.get("command") == command or \
               (current_resp.get("status") == "error" and current_resp.get("command") == "UNKNOWN_COMMAND" and command in current_resp.get("message", "")):
                resp = current_resp
                break
            elif verbose:
                # Print other unexpected JSON responses for debugging
                print(f"DEBUG (Raw Serial - Unexpected JSON): {current_resp}")
        else:
            # No JSON response, but might be non-JSON log messages. _read_json_line already prints them.
            pass

    if verbose:
        if resp is None:
            print("<= (timeout) no matching JSON response")
        else:
            print(f"<= status={resp.get('status','?')} msg={resp.get('message','')}")
    return resp

# --- High-level ops ---
def get_temperature(ser: serial.Serial) -> None:
    resp = send_command(ser, "get_temp")
    if resp and resp.get("status") == "success":
        d = resp.get("data") or {}
        tc = d.get("temperature_cold")
        th = d.get("temperature_hot")
        if tc is not None: print(f"Cold Temperature: {tc}°C")
        if th is not None: print(f"Hot Temperature:  {th}°C")
        if tc is None and th is None: print("No cold/hot values returned.")
    else:
        print(f"Failed: {(resp or {}).get('message','Unknown error')}")

def toggle_sleep_mode(ser: serial.Serial) -> None:
    """Toggles the device's sleep mode."""
    resp = send_command(ser, "toggle_sleep")
    if resp and resp.get("status") == "success":
        print(f"Successfully toggled sleep mode: {resp.get('message')}")
    else:
        print(f"Failed to toggle sleep mode: {(resp or {}).get('message','Unknown error')}")

def get_sleep_status(ser: serial.Serial) -> None:
    """Gets the current sleep status of the device."""
    resp = send_command(ser, "get_sleep")
    if resp and resp.get("status") == "success":
        data = resp.get("data", {})
        sleep_status = data.get("status", "unknown")
        if sleep_status == "in_sleep":
            time_in_sleep_ms = data.get("time_in_sleep_ms", 0)
            minutes_in_sleep = int(time_in_sleep_ms / (1000 * 60))
            seconds_in_sleep = (time_in_sleep_ms % (1000 * 60)) / 1000
            print(f"Device has been in sleep mode for {minutes_in_sleep} minutes and {seconds_in_sleep:.2f} seconds.")
        elif sleep_status == "awake":
            time_to_sleep_ms = data.get("time_to_sleep_ms", 0)
            minutes_to_sleep = int(time_to_sleep_ms / (1000 * 60))
            seconds_to_sleep = (time_to_sleep_ms % (1000 * 60)) / 1000
            print(f"Device is awake. Time until sleep: {minutes_to_sleep} minutes and {seconds_to_sleep:.2f} seconds.")
        else:
            print("Unknown sleep status received.")
    else:
        print(f"Failed to get sleep status: {(resp or {}).get('message','Unknown error')}")

def toggle_hot_tank(ser: serial.Serial) -> None:
    """Toggles the hot tank on or off."""
    resp = send_command(ser, "get_status")
    if resp and resp.get("status") == "success":
        is_hot_tank_enabled = resp.get("data", {}).get("isHotTankEnabled")
        if is_hot_tank_enabled is not None:
            new_state = not is_hot_tank_enabled
            resp = send_command(ser, "set_hot_tank_enabled", {"value": new_state})
            if resp and resp.get("status") == "success":
                print(f"Hot Tank toggled to {'ON' if new_state else 'OFF'}.")
            else:
                print(f"Failed to toggle Hot Tank: {(resp or {}).get('message','Unknown error')}")
        else:
            print("Could not determine current Hot Tank status from device.")
    else:
        print(f"Failed to get machine status: {(resp or {}).get('message','Unknown error')}")

def toggle_hot_water_safety(ser: serial.Serial) -> None:
    """Toggles the hot water safety sequence on or off."""
    # First, get the current status to determine the current state
    status_resp = send_command(ser, "get_status", verbose=False)
    if not (status_resp and status_resp.get("status") == "success"):
        print(f"Failed to get current status: {(status_resp or {}).get('message', 'Unknown error')}")
        return

    # The firmware sends isHotWaterSafetySequenceEnabled as 0 or 1 (uint8_t)
    current_state = status_resp.get("data", {}).get("isHotWaterSafetySequenceEnabled")
    
    if current_state is None:
        print("Could not determine current Hot Water Safety status from device.")
        return

    # Toggle the state
    new_state = not bool(current_state)
    
    # Send the command to set the new state
    resp = send_command(ser, "set_hot_water_safety_enabled", {"value": new_state})
    if resp and resp.get("status") == "success":
        print(f"Hot Water Safety toggled to {'ENABLED' if new_state else 'DISABLED'}.")
    else:
        print(f"Failed to toggle Hot Water Safety: {(resp or {}).get('message', 'Unknown error')}")

def reset_autofill_volumes(ser: serial.Serial) -> None:
    """Resets all autofill volumes to their default values."""
    resp = send_command(ser, "reset_autofill_volumes")
    if resp and resp.get("status") == "success":
        print(f"Autofill volumes reset: {resp.get('message')}")
    else:
        print(f"Failed to reset autofill volumes: {(resp or {}).get('message','Unknown error')}")

def get_machine_status(ser: serial.Serial, *, quiet: bool = False) -> Optional[Dict[str, Any]]:
    """Fetches machine status. If not quiet, prints to console."""
    resp = send_command(ser, "get_status", verbose=not quiet)
    if resp and resp.get("status") == "success":
        d = resp.get("data") or {}
        energy_blob = d.get("energy")
        if isinstance(energy_blob, dict):
            _handle_energy_status(energy_blob)
        if not quiet:
            print("Machine Status:")
            for k, v in d.items():
                if k == "energy" and isinstance(v, dict):
                    trimmed = {kk: vv for kk, vv in v.items() if kk != "weights"}
                    print(f"  {k}: {trimmed}")
                else:
                    print(f"  {k}: {v}")
            print(f"  Current System Time: {d.get('currentSystemTime', 'N/A')}")

        if is_recording:
            global csv_columns
            record = dict(d)
            energy_blob = record.get("energy")
            if isinstance(energy_blob, dict):
                for key, value in energy_blob.items():
                    if key == "weights":
                        continue
                    record[f"energy_{key}"] = value
                record.pop("energy", None)
            if not csv_columns:
                csv_columns = list(record.keys())
            else:
                for key in record.keys():
                    if key not in csv_columns:
                        csv_columns.append(key)

            try:
                file_exists = path.exists('machine_status.csv')
                with open('machine_status.csv', 'a', newline='') as f:
                    writer = csv.DictWriter(f, fieldnames=csv_columns)
                    if not file_exists or f.tell() == 0:
                        writer.writeheader()
                    writer.writerow(record)
                if not quiet:
                    print("Appended machine status to machine_status.csv")
            except IOError as e:
                if not quiet:
                    print(f"Error writing to CSV: {e}")
        return d
    else:
        if not quiet:
            print(f"Failed: {(resp or {}).get('message','Unknown error')}")
        return None


def set_date_time(ser: serial.Serial) -> None:
    print("Enter date/time (YYYY MM DD hh mm ss). Blank Year to cancel.")
    try:
        year = int(input("Year: ").strip() or "0")
        if year <= 0: print("Canceled."); return
        month  = int(input("Month (1-12): ").strip())
        day    = int(input("Day (1-31): ").strip())
        hour   = int(input("Hour (0-23): ").strip())
        minute = int(input("Minute (0-59): ").strip())
        second = int(input("Second (0-59): ").strip())
    except ValueError:
        print("Invalid input."); return
    dt = {"year":year,"month":month,"day":day,"hour":hour,"minute":minute,"second":second}
    resp = send_command(ser, "set_datetime", dt)
    if resp and resp.get("status") == "success":
        print(f"Device reports: {(resp.get('data') or {}).get('current_datetime')}")
    else:
        print(f"Failed: {(resp or {}).get('message','Unknown error')}")

def _set_float(ser: serial.Serial, title: str, cmd: str, units: str = "°C") -> None:
    try:
        val = float(input(f"Enter new {title} ({units}): ").strip())
    except ValueError:
        print("Invalid number."); return
    resp = send_command(ser, cmd, {"value": val})
    if resp and resp.get("status") == "success":
        print(f"{title} set to {val}{units}.")
    else:
        print(f"Failed: {(resp or {}).get('message','Unknown error')}")

# Individual temp setters (if you still need them)
def set_chiller_bucket_max_temp(ser): _set_float(ser, "Chiller Bucket Max Temperature", "setchillerbucketmax")
def set_chiller_bucket_min_temp(ser): _set_float(ser, "Chiller Bucket Min Temperature", "setchillerbucketmin")
def set_hot_tank_max_temp(ser):       _set_float(ser, "Hot Tank Max Temperature", "sethottankmax")
def set_hot_tank_min_temp(ser):       _set_float(ser, "Hot Tank Min Temperature", "sethottankmin")

def set_chiller_bucket_temps(ser: serial.Serial) -> None:
    """Sets both max and min chiller bucket temperatures on Arduino."""
    try:
        tmin = float(input("Chiller Bucket MIN (°C): ").strip())
        tmax = float(input("Chiller Bucket MAX (°C): ").strip())
    except ValueError:
        print("Invalid input."); return
    if tmin > tmax:
        print(f"MIN {tmin} > MAX {tmax}. Swapping.")
        tmin, tmax = tmax, tmin
    r1 = send_command(ser, "setchillerbucketmin", {"value": tmin})
    r2 = send_command(ser, "setchillerbucketmax", {"value": tmax})
    ok = (r1 and r1.get("status") == "success") and (r2 and r2.get("status") == "success")
    print("Chiller bucket temps set." if ok else "Failed to set chiller bucket temps.")

def set_hot_tank_temps(ser: serial.Serial) -> None:
    """Sets both max and min hot tank temperatures on Arduino."""
    try:
        tmin = float(input("Hot Tank MIN (°C): ").strip())
        tmax = float(input("Hot Tank MAX (°C): ").strip())
    except ValueError:
        print("Invalid input."); return
    if tmin > tmax:
        print(f"MIN {tmin} > MAX {tmax}. Swapping.")
        tmin, tmax = tmax, tmin
    r1 = send_command(ser, "sethottankmin", {"value": tmin})
    r2 = send_command(ser, "sethottankmax", {"value": tmax})
    ok = (r1 and r1.get("status") == "success") and (r2 and r2.get("status") == "success")
    print("Hot tank temps set." if ok else "Failed to set hot tank temps.")

# Presets
def set_chiller_bucket_temp_preset(ser: serial.Serial, preset_name: str) -> None:
    resp = send_command(ser, "temp", {"action": preset_name})
    if resp and resp.get("status") == "success":
        print(f"Chiller preset -> '{preset_name}'.")
    else:
        print(f"Failed preset '{preset_name}': {(resp or {}).get('message','Unknown error')}")

def set_hot_tank_temp_preset(ser: serial.Serial, preset_name: str) -> None:
    resp = send_command(ser, "temp", {"action": preset_name})
    if resp and resp.get("status") == "success":
        print(f"Hot preset -> '{preset_name}'.")
    else:
        print(f"Failed preset '{preset_name}': {(resp or {}).get('message','Unknown error')}")

def get_energy_policy(ser: serial.Serial) -> None:
    resp = send_command(ser, "get_energy_policy")
    if resp and resp.get("status") == "success":
        data = resp.get("data") or {}
        print("Energy Policy:")
        print(f"  Enabled: {'YES' if data.get('enabled') else 'NO'}")
        print(f"  pHigh: {data.get('pHigh')}")
        print(f"  pLow: {data.get('pLow')}")
        print(f"  Hot Normal: {data.get('hotNormal')}°C → Eco: {data.get('hotEco')}°C")
        print(f"  Cold Normal: {data.get('coldNormal')}°C → Eco: {data.get('coldEco')}°C")
        print(f"  Deadband Normal: {data.get('deadbandNormal')}°C → Eco: {data.get('deadbandEco')}°C")
        print(f"  Business Window: {data.get('bizStartMin')} to {data.get('bizEndMin')} minutes")
    else:
        print(f"Failed to get energy policy: {(resp or {}).get('message','Unknown error')}")

def toggle_energy_agent(ser: serial.Serial) -> None:
    status_resp = send_command(ser, "get_energy_policy", verbose=False)
    if not (status_resp and status_resp.get("status") == "success"):
        print(f"Failed to get energy policy: {(status_resp or {}).get('message','Unknown error')}")
        return

    data = status_resp.get("data") or {}
    new_state = not bool(data.get("enabled"))
    resp = send_command(ser, "set_energy_enabled", {"value": new_state})
    if resp and resp.get("status") == "success":
        print(f"Energy agent {'ENABLED' if new_state else 'DISABLED'}.")
    else:
        print(f"Failed to toggle energy agent: {(resp or {}).get('message','Unknown error')}")

def toggle_business_mode(ser: serial.Serial) -> None:
    """Toggle the machine-wide business mode flag."""
    status_resp = send_command(ser, "get_business_mode", verbose=False)
    if not (status_resp and status_resp.get("status") == "success"):
        print(f"Failed to read business mode: {(status_resp or {}).get('message','Unknown error')}")
        return

    data = status_resp.get("data") or {}
    current = bool(data.get("enabled"))
    desired = not current
    resp = send_command(ser, "set_business_mode", {"enabled": desired})
    if resp and resp.get("status") == "success":
        print(f"Business mode {'ENABLED' if desired else 'DISABLED'}.")
    else:
        print(f"Failed to toggle business mode: {(resp or {}).get('message','Unknown error')}")

def configure_business_schedule(ser: serial.Serial) -> None:
    """Configure business days and operating hours."""
    default_days = [0, 1, 2, 3, 4]  # Monday-Friday
    default_label = ",".join(_DAY_NAMES[idx] for idx in default_days)
    raw_days = input(f"Business days (comma separated) [{default_label}]: ").strip()
    days = _parse_business_days(raw_days, default_days)
    if days is None or not days:
        print("Aborted: no valid days selected.")
        return

    start_minutes = _prompt_time_of_day("Business start time", 8 * 60)
    if start_minutes is None:
        print("Aborted configuring business schedule.")
        return

    end_minutes = _prompt_time_of_day("Business end time", 18 * 60)
    if end_minutes is None:
        print("Aborted configuring business schedule.")
        return

    if end_minutes <= start_minutes:
        print("End time must be later than start time (same day). Aborting.")
        return

    payload = {
        "days": days,
        "startMin": int(start_minutes),
        "endMin": int(end_minutes),
    }
    resp = send_command(ser, "set_business_schedule", payload)
    if resp and resp.get("status") == "success":
        pretty_days = ", ".join(_DAY_NAMES[idx] for idx in days)
        print(f"Updated business schedule: days={pretty_days} {start_minutes//60:02d}:{start_minutes%60:02d}-{end_minutes//60:02d}:{end_minutes%60:02d}")
    else:
        print(f"Failed to update business schedule: {(resp or {}).get('message','Unknown error')}")

# Autofill helpers & schedule
def _clamp_float(value: float, minimum: float, maximum: float) -> float:
    return max(min(value, maximum), minimum)


def _parse_energy_timestamp(timestamp: str) -> Optional[datetime]:
    for fmt in ("%A %d %B %Y %H:%M:%S", "%a %d %b %Y %H:%M:%S"):
        try:
            return datetime.strptime(timestamp, fmt)
        except ValueError:
            continue
    return None


def _compute_energy_features(epoch_seconds: int) -> list:
    tm_struct = time.gmtime(epoch_seconds)
    hour = tm_struct.tm_hour + tm_struct.tm_min / 60.0
    angle = 2.0 * math.pi * hour / 24.0
    features = [0.0] * 10
    features[0] = 1.0
    features[1] = math.sin(angle)
    features[2] = math.cos(angle)
    wday = tm_struct.tm_wday
    if wday == 0:
        features[9] = 1.0
    else:
        idx = wday - 1
        if idx < 7:
            features[3 + idx] = 1.0
    return features


def _predict_probability(weights: Optional[list], features: list) -> Optional[float]:
    if not isinstance(weights, (list, tuple)):
        return None
    z = 0.0
    for w, f in zip(weights, features):
        try:
            z += float(w) * float(f)
        except (TypeError, ValueError):
            return None
    z = _clamp_float(z, -40.0, 40.0)
    try:
        return 1.0 / (1.0 + math.exp(-z))
    except OverflowError:
        return 0.0 if z < 0 else 1.0


def _compute_chiller_intent(prob_chiller: Optional[float],
                             prob_hot: Optional[float],
                             utc_minutes: int,
                             policy: Dict[str, Any],
                             enabled: bool) -> Dict[str, Any]:
    base_high = _clamp_float(float(policy.get("pHigh", 0.60)), 0.05, 0.95)
    base_low = _clamp_float(float(policy.get("pLow", 0.20)), 0.01, 0.90)
    base_very_low = _clamp_float(base_low * 0.5, 0.0, base_low - 0.01)
    p_high = base_high
    p_low = base_low
    p_very_low = base_very_low
    try:
        biz_start = int(policy.get("bizStartMin", 480))
        biz_end = int(policy.get("bizEndMin", 1080))
    except (TypeError, ValueError):
        biz_start, biz_end = 480, 1080
    if biz_start < biz_end:
        if biz_start <= utc_minutes < biz_end:
            p_high = _clamp_float(p_high - 0.05, 0.05, 0.95)
            p_low = _clamp_float(p_low + 0.05, 0.01, 0.90)
            p_very_low = _clamp_float(p_very_low + 0.02, 0.0, 0.90)
        else:
            p_high = _clamp_float(p_high + 0.05, 0.05, 0.95)
            p_low = _clamp_float(p_low - 0.05, 0.01, 0.90)
            p_very_low = _clamp_float(p_very_low - 0.02, 0.0, 0.90)

    if p_high <= p_low:
        p_high = _clamp_float(p_low + 0.05, 0.05, 0.95)
    if p_very_low >= p_low:
        p_very_low = max(0.0, min(p_low - 0.01, p_low * 0.5))

    def classify(prob: Optional[float]) -> str:
        if prob is None:
            return "NORMAL"
        if prob >= p_high:
            return "PEAK_PREP"
        if prob <= p_very_low:
            return "DEEP_IDLE"
        if prob <= p_low:
            return "ECO_IDLE"
        return "NORMAL"

    if not enabled:
        chiller_intent = "NORMAL"
        hot_intent = "NORMAL"
    else:
        chiller_intent = classify(prob_chiller)
        hot_intent = classify(prob_hot)
        if chiller_intent == "PEAK_PREP" and hot_intent in ("ECO_IDLE", "DEEP_IDLE"):
            chiller_intent = "NORMAL"
        if hot_intent == "PEAK_PREP" and chiller_intent in ("ECO_IDLE", "DEEP_IDLE"):
            hot_intent = "NORMAL"

    def _is_idle(intent: str) -> bool:
        return intent in ("ECO_IDLE", "DEEP_IDLE")

    if "PEAK_PREP" in (chiller_intent, hot_intent):
        overall = "PEAK_PREP"
    elif chiller_intent == hot_intent == "DEEP_IDLE":
        overall = "DEEP_IDLE"
    elif _is_idle(chiller_intent) and _is_idle(hot_intent):
        overall = "ECO_IDLE"
    else:
        overall = "NORMAL"

    return {
        "chiller": chiller_intent,
        "hot": hot_intent,
        "overall": overall,
        "p_very_low": p_very_low,
        "p_low": p_low,
        "p_high": p_high,
        "base_low": base_low,
        "base_high": base_high,
        "base_very_low": base_very_low,
    }


_CHILLER_PRESETS = {
    "NORMAL": {"max": 0.4, "min": -1.8},
    "PEAK_PREP": {"max": 0.3, "min": -2.1},
    "ECO_IDLE": {"max": 0.5, "min": -1.0},
    "DEEP_IDLE": {"max": 1.0, "min": -0.4},
}


def _chiller_preset_targets_for_intent(chiller_intent: str) -> Dict[str, float]:
    preset = _CHILLER_PRESETS.get(chiller_intent.upper(), _CHILLER_PRESETS["NORMAL"])
    max_c = _clamp_float(float(preset["max"]), 0.0, 9.0)
    min_c = float(preset["min"])
    if min_c < -5.0:
        min_c = -5.0
    if min_c > max_c - 0.1:
        min_c = max_c - 0.1
    deadband = _clamp_float(max_c - min_c, 0.5, 5.0)
    return {"max": max_c, "min": min_c, "deadband": deadband}

_HOT_PRESETS = {
    "NORMAL": {"max": 88.0, "min": 85.0},
    "PEAK_PREP": {"max": 91.0, "min": 88.0},
    "ECO_IDLE": {"max": 85.0, "min": 82.0},
    "DEEP_IDLE": {"max": 83.0, "min": 78.0},
}


def _hot_preset_targets_for_intent(hot_intent: str) -> Dict[str, float]:
    preset = _HOT_PRESETS.get(hot_intent.upper(), _HOT_PRESETS["NORMAL"])
    max_c = _clamp_float(float(preset["max"]), 80.0, 95.0)
    min_c = float(preset["min"])
    if min_c < 50.0:
        min_c = 50.0
    if min_c > max_c - 0.1:
        min_c = max_c - 0.1
    deadband = _clamp_float(max_c - min_c, 0.5, 10.0)
    return {"max": max_c, "min": min_c, "deadband": deadband}


def _build_energy_forecast(ser: serial.Serial,
                           hours: int,
                           slot_minutes: int) -> Optional[Dict[str, Any]]:
    slot_minutes = max(5, int(slot_minutes))
    if slot_minutes % 5 != 0:
        slot_minutes = max(5, (slot_minutes // 5) * 5)
        print(f"Slot minutes adjusted to {slot_minutes} to align with 5-minute buckets.")

    status = get_machine_status(ser, quiet=True)
    if not status:
        print("Unable to retrieve machine status.")
        return None

    energy = status.get("energy")
    if not isinstance(energy, dict):
        print("Energy telemetry missing; cannot build forecast.")
        return None

    weights = energy.get("weights")
    if not isinstance(weights, list) or not weights:
        print("Energy weights missing; cannot build forecast.")
        return None

    chiller_weights = weights[0] if len(weights) > 0 else None
    hot_weights = weights[1] if len(weights) > 1 else None
    if not isinstance(chiller_weights, (list, tuple)):
        print("Chiller weights missing; cannot build forecast.")
        return None
    if not isinstance(hot_weights, (list, tuple)):
        print("Hot weights missing; cannot build forecast.")
        return None

    policy_defaults = {
        "enabled": True,
        "pHigh": 0.60,
        "pLow": 0.20,
        "coldNormal": 5.0,
        "coldEco": 6.0,
        "deadbandNormal": 1.0,
        "deadbandEco": 1.5,
        "hotNormal": 90.0,
        "hotEco": 87.0,
        "bizStartMin": 480,
        "bizEndMin": 1080,
    }

    policy_resp = send_command(ser, "get_energy_policy", verbose=False)
    if policy_resp and policy_resp.get("status") == "success":
        policy = policy_defaults.copy()
        for key, value in (policy_resp.get("data") or {}).items():
            if value is not None:
                policy[key] = value
    else:
        policy = policy_defaults
        print("Energy policy unavailable; using defaults for forecast.")

    policy_enabled = bool(policy.get("enabled", True))

    tz_offset_min = energy.get("tzOffsetMin")
    try:
        tz_offset_min_int = int(tz_offset_min)
    except (TypeError, ValueError):
        tz_offset_min_int = 0
    tzinfo = timezone(timedelta(minutes=tz_offset_min_int))
    tz_label = energy.get("tzLabel", "UTC")

    timestamp_str = energy.get("timestamp") or status.get("currentSystemTime")
    parsed_ts = None
    if isinstance(timestamp_str, str):
        parsed_ts = _parse_energy_timestamp(timestamp_str)
    if parsed_ts is None:
        base_local = datetime.now(tzinfo)
    else:
        base_local = parsed_ts.replace(tzinfo=tzinfo)

    slot_seconds = slot_minutes * 60
    num_slots = max(1, int((hours * 60) / slot_minutes))
    start_epoch = int(base_local.timestamp())

    slots = []
    for idx in range(num_slots):
        slot_start = start_epoch + idx * slot_seconds
        bucket_epoch = (slot_start // 300) * 300
        features = _compute_energy_features(bucket_epoch)
        prob_chiller = _predict_probability(chiller_weights, features)
        prob_hot = _predict_probability(hot_weights, features)

        utc_dt = datetime.utcfromtimestamp(bucket_epoch)
        utc_minutes = utc_dt.hour * 60 + utc_dt.minute
        intents = _compute_chiller_intent(prob_chiller, prob_hot, utc_minutes, policy, policy_enabled)

        cold_normal = _clamp_float(float(policy.get("coldNormal", policy_defaults["coldNormal"])), 0.0, 9.0)
        cold_eco = _clamp_float(float(policy.get("coldEco", policy_defaults["coldEco"])), 0.0, 9.0)
        db_normal = _clamp_float(float(policy.get("deadbandNormal", policy_defaults["deadbandNormal"])), 0.5, 5.0)
        db_eco = _clamp_float(float(policy.get("deadbandEco", policy_defaults["deadbandEco"])), 0.5, 5.0)

        if not policy_enabled:
            chiller_target = cold_normal
            chiller_deadband = db_normal
            chiller_min = chiller_target - chiller_deadband
            if chiller_min < -5.0:
                chiller_min = -5.0
            if chiller_min > chiller_target - 0.1:
                chiller_min = chiller_target - 0.1
        else:
            preset_vals = _chiller_preset_targets_for_intent(intents["chiller"])
            chiller_target = preset_vals["max"]
            chiller_min = preset_vals["min"]
            chiller_deadband = preset_vals["deadband"]

        if not policy_enabled:
            hot_target = _clamp_float(float(policy.get("hotNormal", policy_defaults["hotNormal"])), 80.0, 95.0)
            hot_deadband = db_normal
            hot_min = hot_target - hot_deadband
            if hot_min < 50.0:
                hot_min = 50.0
            if hot_min > hot_target - 0.1:
                hot_min = hot_target - 0.1
        else:
            hot_preset = _hot_preset_targets_for_intent(intents["hot"])
            hot_target = hot_preset["max"]
            hot_min = hot_preset["min"]
            hot_deadband = hot_preset["deadband"]

        slot_record = {
            "time": datetime.fromtimestamp(slot_start, tzinfo),
            "prob_chiller": prob_chiller,
            "prob_hot": prob_hot,
            "intents": intents,
            "thresholds": (intents["p_very_low"], intents["p_low"], intents["p_high"]),
            "chiller": {
                "max": chiller_target,
                "min": chiller_min,
                "deadband": chiller_deadband,
            },
            "hot": {
                "max": hot_target,
                "min": hot_min,
                "deadband": hot_deadband,
            },
        }
        slots.append(slot_record)

    return {
        "slot_minutes": slot_minutes,
        "slots": slots,
        "tz_label": tz_label,
        "tz_offset_min": tz_offset_min_int,
        "base_local": base_local,
        "policy_enabled": policy_enabled,
        "policy": policy,
    }


def display_chiller_bucket_schedule(ser: serial.Serial,
                                    hours: int = 24,
                                    slot_minutes: int = 60) -> None:
    forecast = _build_energy_forecast(ser, hours, slot_minutes)
    if not forecast:
        return

    slots = forecast["slots"]
    if not slots:
        print("No schedule data computed.")
        return

    slot_minutes = forecast["slot_minutes"]
    base_local = forecast["base_local"]
    tz_label = forecast["tz_label"]
    tz_offset_min_int = forecast["tz_offset_min"]
    policy_enabled = forecast["policy_enabled"]
    policy = forecast["policy"]

    print(f"\nChiller Bucket Schedule — next {hours}h (slot {slot_minutes} min)")
    print(f"Reference time: {base_local.strftime('%Y-%m-%d %H:%M:%S')} {tz_label} (UTC{tz_offset_min_int/60:+.1f})")
    print(f"Energy agent: {'ENABLED' if policy_enabled else 'DISABLED'} | "
          f"coldNormal={float(policy.get('coldNormal', 5.0)):.1f}°C | "
          f"coldEco={float(policy.get('coldEco', 6.0)):.1f}°C")

    headers = ("Time", "Intent", "Prob", "Setpt", "Deadband", "Min", "Max", "pVL/pLow/pHigh")
    col_widths = [len(h) for h in headers]
    rows = []
    for slot in slots:
        time_str = slot["time"].strftime("%Y-%m-%d %H:%M")
        intent = slot["intents"]["chiller"]
        prob = slot["prob_chiller"]
        prob_str = "---" if prob is None else f"{prob * 100.0:5.1f}%"
        chiller = slot["chiller"]
        thresholds = slot["thresholds"]
        thresholds_str = f"{thresholds[0]:.2f}/{thresholds[1]:.2f}/{thresholds[2]:.2f}"
        row = {
            "time": time_str,
            "intent": intent,
            "prob": prob_str,
            "setpoint": f"{chiller['max']:5.2f}",
            "deadband": f"{chiller['deadband']:5.2f}",
            "min": f"{chiller['min']:5.2f}",
            "max": f"{chiller['max']:5.2f}",
            "thresholds": thresholds_str,
        }
        rows.append(row)
        col_widths[0] = max(col_widths[0], len(row["time"]))
        col_widths[1] = max(col_widths[1], len(row["intent"]))
        col_widths[2] = max(col_widths[2], len(row["prob"]))
        col_widths[3] = max(col_widths[3], len(row["setpoint"]))
        col_widths[4] = max(col_widths[4], len(row["deadband"]))
        col_widths[5] = max(col_widths[5], len(row["min"]))
        col_widths[6] = max(col_widths[6], len(row["max"]))
        col_widths[7] = max(col_widths[7], len(row["thresholds"]))

    header_line = (
        f"{headers[0]:<{col_widths[0]}} "
        f"{headers[1]:<{col_widths[1]}} "
        f"{headers[2]:>{col_widths[2]}} "
        f"{headers[3]:>{col_widths[3]}} "
        f"{headers[4]:>{col_widths[4]}} "
        f"{headers[5]:>{col_widths[5]}} "
        f"{headers[6]:>{col_widths[6]}} "
        f"{headers[7]:>{col_widths[7]}}"
    )
    print(header_line)
    print("-" * len(header_line))

    for row in rows:
        line = (
            f"{row['time']:<{col_widths[0]}} "
            f"{row['intent']:<{col_widths[1]}} "
            f"{row['prob']:>{col_widths[2]}} "
            f"{row['setpoint']:>{col_widths[3]}} "
            f"{row['deadband']:>{col_widths[4]}} "
            f"{row['min']:>{col_widths[5]}} "
            f"{row['max']:>{col_widths[6]}} "
            f"{row['thresholds']:>{col_widths[7]}}"
        )
        print(line)



def display_hot_tank_schedule(ser: serial.Serial,
                              hours: int = 24,
                              slot_minutes: int = 60) -> None:
    forecast = _build_energy_forecast(ser, hours, slot_minutes)
    if not forecast:
        return

    slots = forecast["slots"]
    if not slots:
        print("No schedule data computed.")
        return

    slot_minutes = forecast["slot_minutes"]
    base_local = forecast["base_local"]
    tz_label = forecast["tz_label"]
    tz_offset_min_int = forecast["tz_offset_min"]
    policy_enabled = forecast["policy_enabled"]
    policy = forecast["policy"]

    print(f"\nHot Tank Schedule — next {hours}h (slot {slot_minutes} min)")
    print(f"Reference time: {base_local.strftime('%Y-%m-%d %H:%M:%S')} {tz_label} (UTC{tz_offset_min_int/60:+.1f})")
    print(f"Energy agent: {'ENABLED' if policy_enabled else 'DISABLED'} | "
          f"hotNormal={float(policy.get('hotNormal', 90.0)):.1f}°C | "
          f"hotEco={float(policy.get('hotEco', 87.0)):.1f}°C")

    headers = ("Time", "Intent", "Prob", "Setpt", "Deadband", "Min", "Max", "pVL/pLow/pHigh")
    col_widths = [len(h) for h in headers]
    rows = []
    for slot in slots:
        time_str = slot["time"].strftime("%Y-%m-%d %H:%M")
        intent = slot["intents"]["hot"]
        prob = slot["prob_hot"]
        prob_str = "---" if prob is None else f"{prob * 100.0:5.1f}%"
        hot = slot["hot"]
        thresholds = slot["thresholds"]
        thresholds_str = f"{thresholds[0]:.2f}/{thresholds[1]:.2f}/{thresholds[2]:.2f}"
        row = {
            "time": time_str,
            "intent": intent,
            "prob": prob_str,
            "setpoint": f"{hot['max']:5.2f}",
            "deadband": f"{hot['deadband']:5.2f}",
            "min": f"{hot['min']:5.2f}",
            "max": f"{hot['max']:5.2f}",
            "thresholds": thresholds_str,
        }
        rows.append(row)
        col_widths[0] = max(col_widths[0], len(row["time"]))
        col_widths[1] = max(col_widths[1], len(row["intent"]))
        col_widths[2] = max(col_widths[2], len(row["prob"]))
        col_widths[3] = max(col_widths[3], len(row["setpoint"]))
        col_widths[4] = max(col_widths[4], len(row["deadband"]))
        col_widths[5] = max(col_widths[5], len(row["min"]))
        col_widths[6] = max(col_widths[6], len(row["max"]))
        col_widths[7] = max(col_widths[7], len(row["thresholds"]))

    header_line = (
        f"{headers[0]:<{col_widths[0]}} "
        f"{headers[1]:<{col_widths[1]}} "
        f"{headers[2]:>{col_widths[2]}} "
        f"{headers[3]:>{col_widths[3]}} "
        f"{headers[4]:>{col_widths[4]}} "
        f"{headers[5]:>{col_widths[5]}} "
        f"{headers[6]:>{col_widths[6]}} "
        f"{headers[7]:>{col_widths[7]}}"
    )
    print(header_line)
    print("-" * len(header_line))

    for row in rows:
        line = (
            f"{row['time']:<{col_widths[0]}} "
            f"{row['intent']:<{col_widths[1]}} "
            f"{row['prob']:>{col_widths[2]}} "
            f"{row['setpoint']:>{col_widths[3]}} "
            f"{row['deadband']:>{col_widths[4]}} "
            f"{row['min']:>{col_widths[5]}} "
            f"{row['max']:>{col_widths[6]}} "
            f"{row['thresholds']:>{col_widths[7]}}"
        )
        print(line)
def plot_chiller_bucket_forecast(ser: serial.Serial,
                                 hours: int = 24,
                                 slot_minutes: int = 60) -> None:
    forecast = _build_energy_forecast(ser, hours, slot_minutes)
    if not forecast:
        return

    slots = forecast["slots"]
    if not slots:
        print("No data available for plotting.")
        return

    times = [slot["time"] for slot in slots]
    setpoints = [slot["chiller"]["max"] for slot in slots]
    mins = [slot["chiller"]["min"] for slot in slots]
    maxs = [slot["chiller"]["max"] for slot in slots]

    plt.figure(figsize=(10, 5))
    plt.title("Chiller Bucket Setpoint Forecast")
    plt.plot(times, setpoints, label="Setpoint", color="tab:blue")
    plt.fill_between(times, mins, maxs, color="skyblue", alpha=0.3, label="Deadband Range")
    plt.ylabel("Temperature (°C)")
    plt.xlabel("Time")
    plt.grid(True, which="both", linestyle="--", alpha=0.4)
    plt.legend()
    plt.tight_layout()
    plt.show()


def plot_hot_tank_forecast(ser: serial.Serial,
                           hours: int = 24,
                           slot_minutes: int = 60) -> None:
    forecast = _build_energy_forecast(ser, hours, slot_minutes)
    if not forecast:
        return

    slots = forecast["slots"]
    if not slots:
        print("No data available for plotting.")
        return

    times = [slot["time"] for slot in slots]
    setpoints = [slot["hot"]["max"] for slot in slots]
    mins = [slot["hot"]["min"] for slot in slots]
    maxs = [slot["hot"]["max"] for slot in slots]

    plt.figure(figsize=(10, 5))
    plt.title("Hot Tank Setpoint Forecast")
    plt.plot(times, setpoints, label="Setpoint", color="tab:red")
    plt.fill_between(times, mins, maxs, color="salmon", alpha=0.3, label="Deadband Range")
    plt.ylabel("Temperature (°C)")
    plt.xlabel("Time")
    plt.grid(True, which="both", linestyle="--", alpha=0.4)
    plt.legend()
    plt.tight_layout()
    plt.show()

# Autofill volumes
def set_sparkling_autofill_volume(ser: serial.Serial) -> None:
    _set_float(ser, "Sparkling Water Autofill Volume", "setsparklingwaterautofillvolume", "mL")

def set_cold_autofill_volume(ser: serial.Serial) -> None:
    _set_float(ser, "Cold Water Autofill Volume", "setcoldwaterautofillvolume", "mL")

def set_alkaline_autofill_volume(ser: serial.Serial) -> None:
    _set_float(ser, "Ambient Water Autofill Volume", "setalkalinewaterautofillvolume", "mL")

def reset_filter(ser: serial.Serial) -> None:
    """Sends the reset_filter command to the Arduino."""
    resp = send_command(ser, "reset_filter")
    if resp and resp.get("status") == "success":
        print("Filter reset command sent successfully.")
    else:
        print(f"Failed to send filter reset command: {(resp or {}).get('message','Unknown error')}")

def get_autofill_volumes(ser: serial.Serial) -> None:
    """Retrieves and displays all autofill volumes from the Arduino."""
    resp = send_command(ser, "get_status")
    if resp and resp.get("status") == "success":
        d = resp.get("data") or {}
        print("Autofill Volumes:")
        print(f"  Sparkling Water: {d.get('sparklingWaterAutofillVolume', 'N/A')} mL")
        print(f"  Cold Water: {d.get('coldWaterAutofillVolume', 'N/A')} mL")
        print(f"  Ambient Water: {d.get('ambientWaterAutofillVolume', 'N/A')} mL")
    else:
        print(f"Failed to get autofill volumes: {(resp or {}).get('message','Unknown error')}")

def get_filter_life(ser: serial.Serial) -> None:
    """Retrieves and displays filter life information from the Arduino."""
    resp = send_command(ser, "get_status")
    if resp and resp.get("status") == "success":
        d = resp.get("data") or {}
        print("Filter Life Information:")
        print(f"  Total Volume Capacity: {d.get('filterLifeVolumeTotal', 'N/A')} mL")
        print(f"  Total Days Capacity: {d.get('filterLifeDaysTotal', 'N/A')} days")
        print(f"  Volume Used: {d.get('totalDispenseVolumeSinceFilterReset', 'N/A')} mL")
        print(f"  Days Since Reset: {d.get('daysSinceLastFilterReset', 'N/A')} days")
        print(f"  Volume Remaining: {d.get('filterVolumeRemaining', 'N/A')} mL")
        print(f"  Days Remaining: {d.get('filterDaysRemaining', 'N/A')} days")
    else:
        print(f"Failed to get filter life information: {(resp or {}).get('message','Unknown error')}")

def get_current_datetime(ser: serial.Serial) -> None:
    """Retrieves and displays the current date and time from the Arduino."""
    resp = send_command(ser, "get_status")
    if resp and resp.get("status") == "success":
        d = resp.get("data") or {}
        label = d.get("timezoneLabel")
        if label:
            print(f"Current Date/Time: {d.get('currentSystemTime', 'N/A')} ({label})")
        else:
            print(f"Current Date/Time: {d.get('currentSystemTime', 'N/A')}")
    else:
        print(f"Failed to get current date/time: {(resp or {}).get('message','Unknown error')}")

def set_timezone_offset(ser: serial.Serial) -> None:
    """Fetches current timezone info, applies a preset or custom offset."""
    status = send_command(ser, "get_status", verbose=False)
    data = (status or {}).get("data", {}) if status else {}
    current_label = data.get("timezoneLabel", "UTC+00:00")
    current_base = data.get("timezoneBaseMinutes", 0)
    print(f"Current timezone: {current_label} (base offset {current_base} minutes)")

    presets = [
        ("Pacific (Los Angeles)", -8.0),
        ("Mountain (Denver)", -7.0),
        ("Central (Chicago)", -6.0),
        ("Eastern (New York)", -5.0),
        ("London", 0.0),
        ("Berlin", 1.0),
        ("Dubai", 4.0),
        ("Mumbai", 5.5),
        ("Singapore", 8.0),
        ("Tokyo", 9.0),
        ("Sydney", 10.0),
    ]

    print("\nSelect Timezone Preset:")
    for idx, (name, hours) in enumerate(presets, start=1):
        print(f"  {idx}. {name} (UTC{hours:+.1f}h)")
    print("  C. Custom offset (enter hours)")

    choice = input("Enter choice: ").strip()
    if not choice:
        print("No change.")
        return

    if choice.lower() == "c":
        raw = input("Enter timezone offset in hours (e.g., -7, 2.5): ").strip()
        try:
            hours = float(raw)
        except ValueError:
            print("Invalid number.")
            return
    else:
        try:
            index = int(choice) - 1
            if index < 0 or index >= len(presets):
                print("Invalid selection.")
                return
        except ValueError:
            print("Invalid selection.")
            return
        hours = presets[index][1]

    minutes = int(round(hours * 60))
    resp = send_command(ser, "set_timezone_offset", {"minutes": minutes})
    if resp and resp.get("status") == "success":
        payload = resp.get("data") or {}
        label = payload.get("label", current_label)
        print(f"Timezone offset updated → {label}")
    else:
        print(f"Failed to set timezone offset: {(resp or {}).get('message','Unknown error')}")

def configure_dst(ser: serial.Serial) -> None:
    """Configure daylight saving rule on the machine."""
    status = send_command(ser, "get_status", verbose=False)
    data = (status or {}).get("data", {}) if status else {}
    dst_offset = data.get("dstOffsetMinutes", 60)
    start_month = data.get("dstStartMonth", 3)
    start_day = data.get("dstStartDay", 10)
    start_hour = data.get("dstStartHour", 2)
    end_month = data.get("dstEndMonth", 11)
    end_day = data.get("dstEndDay", 3)
    end_hour = data.get("dstEndHour", 2)
    enabled = bool(data.get("dstEnabled", False))
    active = bool(data.get("dstActive", False))

    print("\nCurrent DST settings:")
    print(f"  Offset: {dst_offset} minutes")
    print(f"  Start:  month={start_month}, day={start_day}, hour={start_hour}")
    print(f"  End:    month={end_month}, day={end_day}, hour={end_hour}")
    print(f"  Enabled: {enabled} (currently {'ACTIVE' if active else 'inactive'})")

    dst_offset = _prompt_int("DST offset minutes", dst_offset)
    start_month = _prompt_int_range("DST start month (1-12)", start_month, 1, 12)
    start_day = _prompt_int_range("DST start day (1-31)", start_day, 1, 31)
    start_hour = _prompt_int_range("DST start hour (0-23)", start_hour, 0, 23)
    end_month = _prompt_int_range("DST end month (1-12)", end_month, 1, 12)
    end_day = _prompt_int_range("DST end day (1-31)", end_day, 1, 31)
    end_hour = _prompt_int_range("DST end hour (0-23)", end_hour, 0, 23)
    enabled = _prompt_bool("Enable DST", enabled)

    payload = {
        "offset_minutes": dst_offset,
        "start_month": start_month,
        "start_day": start_day,
        "start_hour": start_hour,
        "end_month": end_month,
        "end_day": end_day,
        "end_hour": end_hour,
        "enabled": enabled,
    }
    resp = send_command(ser, "set_dst_config", payload)
    if resp and resp.get("status") == "success":
        updated = resp.get("data") or {}
        label = updated.get("label", data.get("timezoneLabel", "UTC+00:00"))
        print(f"DST configuration updated. Effective offset now {updated.get('effectiveOffsetMinutes')} minutes ({label}).")
    else:
        print(f"Failed to update DST configuration: {(resp or {}).get('message','Unknown error')}")

def get_internet_time(ser: serial.Serial) -> None:
    """Fetches current time from the internet (using timeapi.io) and sets it on the Arduino."""
    print("Attempting to fetch time from timeapi.io...")
    timezone_choice = _prompt_timezone_selection(_last_selected_timezone)
    if timezone_choice is None:
        print("Internet time sync cancelled.")
        return
    try:
        url = f"https://timeapi.io/api/Time/current/zone?timeZone={timezone_choice}"
        response = requests.get(url)
        response.raise_for_status()  # Raise an exception for HTTP errors
        time_data = response.json()
        
        local_iso = time_data.get("currentLocalTime") or time_data.get("dateTime")
        utc_offset_str = time_data.get("utcOffset") or time_data.get("currentUtcOffset")
        offset_minutes = _parse_utc_offset(utc_offset_str)

        if local_iso:
            try:
                local_dt = datetime.fromisoformat(local_iso.replace("Z", "+00:00"))
                if local_dt.tzinfo is not None:
                    local_dt = local_dt.astimezone(timezone.utc).replace(tzinfo=None)
                    offset_minutes = 0
                else:
                    if offset_minutes is None:
                        offset_minutes = time_data.get("minutesOffset")
            except ValueError:
                local_dt = None
        else:
            local_dt = None

        if local_dt is None:
            year = int(time_data["year"])
            month = int(time_data["month"])
            day = int(time_data["day"])
            hour = int(time_data["hour"])
            minute = int(time_data["minute"])
            second = int(time_data["seconds"])
            local_dt = datetime(year, month, day, hour, minute, second)

        if offset_minutes is None:
            offset_minutes = 0
        utc_dt = local_dt - timedelta(minutes=offset_minutes)
        day_of_week_str = time_data.get("dayOfWeek")

        print(f"Fetched internet time for {timezone_choice}: {local_dt.strftime('%Y-%m-%d %H:%M:%S')} (UTC offset {offset_minutes:+d} min)")
        
        # Now send this to the Arduino
        dt_to_send = {
            "year": utc_dt.year,
            "month": utc_dt.month,
            "day": utc_dt.day,
            "hour": utc_dt.hour,
            "minute": utc_dt.minute,
            "second": utc_dt.second,
            "wday": ((utc_dt.weekday() + 1) % 7)
        }
        resp = send_command(ser, "set_datetime", dt_to_send)
        if resp and resp.get("status") == "success":
            print(f"Arduino Date/Time set successfully. Device reports: {(resp.get('data') or {}).get('current_datetime')}")
        else:
            print(f"Failed to set Arduino Date/Time: {(resp or {}).get('message','Unknown error')}")

    except requests.exceptions.RequestException as e:
        print(f"Error fetching time from internet: {e}")
    except KeyError as e:
        print(f"Error parsing timeapi.io response: Missing key {e}")
    except ValueError as e:
        print(f"Error parsing datetime: {e}")

def get_temp_settings(ser: serial.Serial) -> None:
    resp = send_command(ser, "temp", {"action": "status"})
    if resp and resp.get("status") == "success":
        d = resp.get("data") or {}
        print("Temperature Settings:")
        print(f"  Chiller Bucket Max: {d.get('chillerBucketMax', 'N/A')}°C")
        print(f"  Chiller Bucket Min: {d.get('chillerBucketMin', 'N/A')}°C")
        print(f"  Hot Tank Max:       {d.get('hotTankMax', 'N/A')}°C")
        print(f"  Hot Tank Min:       {d.get('hotTankMin', 'N/A')}°C")
    else:
        print(f"Failed: {(resp or {}).get('message','Unknown error')}")

def _getch():
    """Gets a single character from standard input."""
    # This is a platform-dependent operation.
    if sys.platform.startswith('win'):
        import msvcrt
        return msvcrt.getch().decode('utf-8')
    else:
        import tty, termios
        fd = sys.stdin.fileno()
        old_settings = termios.tcgetattr(fd)
        try:
            tty.setraw(sys.stdin.fileno())
            ch = sys.stdin.read(1)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
        return ch

def _manual_dispense_ui(ser: serial.Serial, water_type: str, dispense_cmd: str) -> None:
    """UI for manually dispensing a specific water type."""
    volume = 100  # default starting volume in mL
    increment = 10  # mL

    while True:
        # Clear screen
        if sys.platform.startswith('win'):
            os.system('cls')
        else:
            os.system('clear')

        print(f"--- Manual Dispense: {water_type} ---")
        print(f"Volume: {volume} mL")
        print("\nControls:")
        print("  '+': Increase volume")
        print("  '-': Decrease volume")
        print("  'd': Dispense")
        print("  'q': Quit")

        choice = _getch()

        if choice == '+':
            volume += increment
        elif choice == '-':
            volume = max(0, volume - increment)
        elif choice == 'd':
            print(f"\nDispensing {volume} mL of {water_type}... ")
            send_command(ser, dispense_cmd, {"value": volume})
            time.sleep(1) # Give user time to see the message
        elif choice == 'q':
            break
        else:
            # On non-windows, arrow keys can send escape sequences
            pass

def water_dispensing_submenu(ser: serial.Serial) -> None:
    """Submenu for water dispensing options."""
    while True:
        print("\n--- Water Dispensing ---")
        print("1. Manual Dispense Sparkling")
        print("2. Manual Dispense Cold")
        print("3. Manual Dispense Ambient")
        print("4. Manual Dispense Hot")
        print("5. Set Autofill Volume - Sparkling")
        print("6. Set Autofill Volume - Cold")
        print("7. Set Autofill Volume - Ambient")
        print("8. Back to Main Menu")
        choice = input("Enter your choice: ").strip()

        if choice == '1':
            _manual_dispense_ui(ser, "Sparkling Water", "autofillsparkling")
        elif choice == '2':
            _manual_dispense_ui(ser, "Cold Water", "autofillcold")
        elif choice == '3':
            _manual_dispense_ui(ser, "Ambient Water", "autofillalkaline")
        elif choice == '4':
            _manual_dispense_ui(ser, "Hot Water", "autofillhot")
        elif choice == '5':
            set_sparkling_autofill_volume(ser)
        elif choice == '6':
            set_cold_autofill_volume(ser)
        elif choice == '7':
            set_alkaline_autofill_volume(ser)
        elif choice == '8':
            break
        else:
            print("Invalid choice.")

def _autofill_dispense_ui(ser: serial.Serial, water_type: str, dispense_cmd: str) -> None:
    """UI for autofill dispensing a specific water type."""
    try:
        volume_str = input(f"Enter volume in mL for {water_type} (default 250): ").strip()
        volume = int(volume_str) if volume_str else 250
    except ValueError:
        print("Invalid volume."); return

    print(f"\nDispensing {volume} mL of {water_type}... ")
    send_command(ser, dispense_cmd, {"value": volume})
    time.sleep(1)

def autofill_dispensing_submenu(ser: serial.Serial) -> None:
    """Submenu for autofill dispensing options."""
    while True:
        print("\n--- Autofill Dispensing ---")
        print("1. Dispense Sparkling")
        print("2. Dispense Cold")
        print("3. Dispense Ambient")
        print("4. Dispense Hot")
        print("5. Back to Main Menu")
        choice = input("Enter your choice: ").strip()

        if choice == '1':
            _autofill_dispense_ui(ser, "Sparkling Water", "autospk")
        elif choice == '2':
            _autofill_dispense_ui(ser, "Cold Water", "autocold")
        elif choice == '3':
            _autofill_dispense_ui(ser, "Ambient Water", "autoalk")
        elif choice == '4':
            _autofill_dispense_ui(ser, "Hot Water", "autohot")
        elif choice == '5':
            break
        else:
            print("Invalid choice.")

# --- Live status rendering ---
def _print_status_block(data: Dict[str, Any]) -> None:
    # Clear screen (platform-dependent, best effort)
    if sys.platform.startswith('win'):
        os.system('cls')
    else:
        os.system('clear')

    print("\n" + "=" * 40)
    print("Live Machine Status Update")
    print("=" * 40)

    # Row 1: Temperatures and System Mode
    cold_temp = data.get('chillerBucketCurrentTemp', 'N/A')
    chiller_min = data.get('chillerBucketMinTemp', 'N/A')
    chiller_max = data.get('chillerBucketMaxTemp', 'N/A')
    hot_temp = data.get('hotTankCurrentTemp', 'N/A')
    hottank_min = data.get('hotTankMinTemp', 'N/A')
    hottank_max = data.get('hotTankMaxTemp', 'N/A')
    sys_mode = data.get('systemMode', 'N/A')
    print(f"Temp: Cold={cold_temp}°C ({chiller_min}-{chiller_max}) | Hot={hot_temp}°C ({hottank_min}-{hottank_max})")

    # Row 2: Water Type, Flow Rate, and Component States
    water_type = data.get('waterType', 'N/A')
    flow_rate = data.get('currentFlowRate', 'N/A')
    is_hot_tank_enabled = "ON" if data.get('isHotTankEnabled') else "OFF"
    is_hot_tank_on = "ON" if data.get('isHotTankOn') else "OFF"
    is_compressor_enabled = "ON" if data.get('isCompressorEnabled') else "OFF"
    is_agitator_pump_enabled = "ON" if data.get('isAgitatorPumpEnabled') else "OFF"
    print(f"Mode: {sys_mode} | Water: {water_type} | Flow: {flow_rate} L/m")
    print(f"Hot Tank: Enabled={is_hot_tank_enabled} On={is_hot_tank_on} | Compressor: {is_compressor_enabled} | Agitator: {is_agitator_pump_enabled}")
    energy = data.get('energy')
    if isinstance(energy, dict):
        enabled = "ON" if energy.get('enabled') else "OFF"
        intent = energy.get('intent', 'N/A')
        p_next = _fmt_float(energy.get('p_next30m'))
        hot_target = _fmt_float(energy.get('hot_target'))
        cold_target = _fmt_float(energy.get('cold_target'))
        deadband = _fmt_float(energy.get('deadbandC'))
        print(f"Energy[{enabled}]: intent={intent} p={p_next} hot={hot_target}°C cold={cold_target}°C db={deadband}°C")

    # Row 3: Filter Life and Sensors
    vol_rem = data.get('filterVolumeRemaining', 'N/A')
    days_rem = data.get('filterDaysRemaining', 'N/A')
    is_float_sensor_low = "LOW" if data.get('isFloatSensorLow') else "OK"
    print(f"Filter: Vol={vol_rem} mL Days={days_rem} | Float Sensor: {is_float_sensor_low}")

    # Row 4: Valve States
    is_main_valve_on = "ON" if data.get('isMainValveOn') else "OFF"
    is_cold_valve_on = "ON" if data.get('isColdValveOn') else "OFF"
    is_hot_valve_on = "ON" if data.get('isHotValveOn') else "OFF"
    is_sparkling_valve_on = "ON" if data.get('isSparklingValveOn') else "OFF"
    is_alkaline_valve_on = "ON" if data.get('isAlkalineValveOn') else "OFF"
    is_co2_valve_on = "ON" if data.get('isCo2ValveOn') else "OFF"
    print(f"Valves: Main={is_main_valve_on} Cold={is_cold_valve_on} Hot={is_hot_valve_on} Spk={is_sparkling_valve_on} Amb={is_alkaline_valve_on} CO2={is_co2_valve_on}")

    # Row 5: Button LED States
    is_red_button_led_on = "ON" if data.get('isRedButtonLedOn') else "OFF"
    is_green_button_led_on = "ON" if data.get('isGreenButtonLedOn') else "OFF"
    is_blue_button_led_on = "ON" if data.get('isBlueButtonLedOn') else "OFF"
    is_yellow_button_led_on = "ON" if data.get('isYellowButtonLedOn') else "OFF"
    is_white_button_led_on = "ON" if data.get('isWhiteButtonLedOn') else "OFF"
    print(f"Buttons (LEDs): R={is_red_button_led_on} G={is_green_button_led_on} B={is_blue_button_led_on} Y={is_yellow_button_led_on} W={is_white_button_led_on}")

    # Row 6: System Info
    current_system_time = data.get('currentSystemTime', 'N/A')
    model = data.get('model', 'N/A')
    version = data.get('version', 'N/A')
    safety_reason = data.get('safetyModeReason', '')
    print(f"Time: {current_system_time} | Model: {model} v{version}")
    if safety_reason:
        print(f"Safety Mode Reason: {safety_reason}")

    print("=" * 40)

def live_status_monitor(ser: serial.Serial, *, poll_interval: float = 1.0) -> None:
    """Continuously polls get_status for live updates. Press Ctrl+C to quit."""
    print("Starting live status monitor (polling mode). Press Ctrl+C to quit.")
    old_timeout = ser.timeout
    ser.timeout = 0.1 # Small timeout for non-blocking read
    try:
        while True:
            status = get_machine_status(ser, quiet=True)
            if status:
                _print_status_block(status)
            time.sleep(poll_interval)
    except KeyboardInterrupt:
        print("\nStopped by user.")
    finally:
        ser.timeout = old_timeout

def live_graph_monitor(ser: serial.Serial, *, poll_interval: float = 1.0) -> None:
    """Continuously polls get_status and plots temperatures. Press Ctrl+C to quit."""
    print("Starting live temperature graph. Close the plot window to quit.")
    
    hottank_temps = []
    chiller_temps = []
    time_points = []
    
    plt.ion()
    fig, ax1 = plt.subplots()
    ax2 = ax1.twinx()

    ax1.set_xlabel("Time (s)")
    ax1.set_ylabel("Hot Tank (°C)", color='red')
    ax2.set_ylabel("Chiller (°C)", color='blue')
    
    line1, = ax1.plot(time_points, hottank_temps, 'r-', label="Hot Tank")
    line2, = ax2.plot(time_points, chiller_temps, 'b-', label="Chiller")

    start_time = time.time()

    try:
        while True:
            status = get_machine_status(ser, quiet=True)
            if status:
                hot_temp = status.get('hotTankCurrentTemp')
                cold_temp = status.get('chillerBucketCurrentTemp')
                
                if hot_temp is not None and cold_temp is not None:
                    current_time = time.time() - start_time
                    time_points.append(current_time)
                    hottank_temps.append(hot_temp)
                    chiller_temps.append(cold_temp)

                    # Limit data points to the last 50
                    if len(time_points) > 50:
                        time_points.pop(0)
                        hottank_temps.pop(0)
                        chiller_temps.pop(0)

                    line1.set_xdata(time_points)
                    line1.set_ydata(hottank_temps)
                    line2.set_xdata(time_points)
                    line2.set_ydata(chiller_temps)
                    
                    ax1.relim()
                    ax1.autoscale_view()
                    ax2.relim()
                    ax2.autoscale_view()
                    
                    fig.canvas.draw()
                    fig.canvas.flush_events()

            plt.pause(poll_interval)
            if not plt.fignum_exists(fig.number):
                print("Plot window closed. Exiting.")
                break

    except KeyboardInterrupt:
        print("\nStopped by user.")
    finally:
        plt.ioff()
        plt.close(fig)


def live_log_monitor(ser: serial.Serial) -> None:
    """Streams raw serial output (logs + JSON) until interrupted."""
    print("Starting live log monitor. Press Ctrl+C to quit.")
    old_timeout = ser.timeout
    ser.timeout = 0.1
    try:
        while True:
            try:
                line = ser.readline()
            except serial.SerialException as exc:
                print(f"Serial error: {exc}")
                break
            if not line:
                continue
            text = line.decode('utf-8', errors='replace').rstrip('\r\n')
            if not text:
                continue
            try:
                frame = json.loads(text)
            except json.JSONDecodeError:
                log_messages.append(text)
                print(text)
                continue
            if not _dispatch_json_frame(frame):
                print(text)
    except KeyboardInterrupt:
        print("\nStopped live log.")
    finally:
        ser.timeout = old_timeout


# --- CLI menu ---
import threading

# ... (rest of the code)

_recording_thread = None

def recording_thread(ser: serial.Serial, interval: float = 1.0) -> None:
    """Continuously fetches machine status and records it to CSV."""
    global is_recording
    print(f"Recording started. Data will be saved to machine_status.csv every {interval} seconds.")
    while is_recording:
        get_machine_status(ser, quiet=True)
        time.sleep(interval)
    print("Recording stopped.")

def restart_machine(ser: serial.Serial) -> None:
    """Sends the restart command to the Arduino."""
    resp = send_command(ser, "restart")
    if resp and resp.get("status") == "success":
        print("Machine restart command sent successfully.")
    else:
        print(f"Failed to send restart command: {(resp or {}).get('message','Unknown error')}")

def get_hottank_info(ser: serial.Serial) -> None:
    """Gets information about the hot tank inactivity."""
    resp = send_command(ser, "get_hottank_info")
    if resp and resp.get("status") == "success":
        data = resp.get("data")
        if not data:
            print(resp.get("message"))
        else:
            time_since_use_s = data.get("timeSinceLastUse_s")
            time_until_disable_s = data.get("timeUntilDisable_s")

            if time_since_use_s is not None:
                days = time_since_use_s // (24 * 3600)
                hours = (time_since_use_s % (24 * 3600)) // 3600
                minutes = (time_since_use_s % 3600) // 60
                print(f"Time since last hot water use: {days} days, {hours} hours, {minutes} minutes")

            if time_until_disable_s is not None:
                if time_until_disable_s > 0:
                    days = time_until_disable_s // (24 * 3600)
                    hours = (time_until_disable_s % (24 * 3600)) // 3600
                    minutes = (time_until_disable_s % 3600) // 60
                    print(f"Time until hot tank is disabled: {days} days, {hours} hours, {minutes} minutes")
                else:
                    print("Hot tank is due for disabling.")
    else:
        print(f"Failed to get hot tank info: {(resp or {}).get('message','Unknown error')}")

def handle_hottank_status(data: Dict[str, Any]) -> None:
    """Handles the hottank_status message from the Arduino."""
    is_hot_tank_enabled = data.get("isHotTankEnabled")
    if is_hot_tank_enabled is not None:
        print(f"\nHot tank status updated: {'ENABLED' if is_hot_tank_enabled else 'DISABLED'}")

def format_external_flash(ser: serial.Serial) -> None:
    """Format the external W25Q64 flash as FAT12 and stream progress updates."""
    print("\nWARNING: Formatting will erase all data stored on the external flash drive.")
    confirm = input("Type 'FORMAT' to proceed or anything else to cancel: ").strip().upper()
    if confirm != "FORMAT":
        print("Format canceled.")
        return

    print("Starting FAT12 format on external flash. This may take several minutes...")
    msg = {"command": "format_flash", "data": {"filesystem": "fat12"}}
    wire = json.dumps(msg)
    log_messages.append(f"Sent command: {wire}")
    print(f"=> {wire}")
    ser.write((wire + "\n").encode("utf-8"))
    ser.flush()

    start_time = time.time()
    silence_notice_at = start_time + 20.0
    overall_timeout = start_time + 600.0  # 10 minutes safety timeout

    try:
        while True:
            if time.time() > overall_timeout:
                print("Format timed out waiting for device response. Check device status.")
                break

            try:
                resp = _read_json_line(ser, timeout_s=5.0)
            except serial.SerialException as err:
                print(f"Serial link lost during format: {err}")
                break
            now = time.time()
            if resp is None:
                if now >= silence_notice_at:
                    print("...waiting for formatter response...")
                    silence_notice_at = now + 20.0
                continue

            silence_notice_at = now + 20.0

            if resp.get("command") == "format_flash":
                status = resp.get("status", "")
                payload = resp.get("data") or {}
                stage = payload.get("stage") or resp.get("stage") or resp.get("message") or "working"
                message = resp.get("message") or payload.get("message")
                progress_value = payload.get("progress")
                total_value = payload.get("total")
                percent: Optional[float] = None
                done_blocks: Optional[int] = None
                total_blocks: Optional[int] = None
                remaining_blocks: Optional[int] = None
                unit_label = payload.get("unit")

                if isinstance(progress_value, (int, float)):
                    done_blocks = int(progress_value)
                remaining_value = payload.get("remaining")
                if isinstance(remaining_value, (int, float)):
                    remaining_blocks = max(int(remaining_value), 0)
                if isinstance(total_value, (int, float)) and total_value:
                    total_blocks = int(total_value)
                if done_blocks is not None and total_blocks:
                    remaining_blocks = max(total_blocks - done_blocks, 0)
                    percent = max(0.0, min(100.0, (done_blocks / total_blocks) * 100.0))

                if status == "progress":
                    detail_parts = []
                    if percent is not None:
                        detail_parts.append(f"{percent:5.1f}% complete")
                    elif message:
                        detail_parts.append(message)
                    if done_blocks is not None and total_blocks:
                        units = unit_label or "steps"
                        detail_parts.append(f"{done_blocks}/{total_blocks} {units}")
                        if remaining_blocks is not None:
                            detail_parts.append(f"{remaining_blocks} remaining")
                    elif done_blocks is not None and percent is None:
                        detail_parts.append(f"{done_blocks} steps processed")
                    if not detail_parts and message:
                        detail_parts.append(message)
                    if not detail_parts:
                        detail_parts.append("in progress...")
                    print(f"[{stage}] {' | '.join(detail_parts)}")
                    continue
                if status == "success":
                    elapsed = now - start_time
                    success_msg = resp.get("message") or payload.get("message") or "External flash formatted successfully."
                    print(f"{success_msg} (elapsed {elapsed:.1f}s)")
                    break
                if status == "error":
                    error_msg = resp.get("message") or payload.get("message") or "Formatting failed."
                    print(f"Format failed: {error_msg}")
                    if payload:
                        for key, value in payload.items():
                            if key in {"stage", "progress", "total", "message"}:
                                continue
                            print(f"  {key}: {value}")
                    break
                # Unexpected payload but related to format command
                print(f"Format update: {resp}")
                continue

            if resp.get("command") == "hottank_status":
                handle_hottank_status(resp.get("data", {}))
                continue

            # Record and surface any other messages so technicians can diagnose issues.
            log_messages.append(json.dumps(resp))
            print(f"DEBUG (Format - unexpected JSON): {resp}")

    except KeyboardInterrupt:
        print("\nFormat monitoring interrupted by user. Device may still be formatting.")

def view_log():
    print("\n--- Log Messages ---")
    if not log_messages:
        print("No log messages yet.")
    else:
        for msg in log_messages:
            print(msg)
    print("--------------------\n")

def menu_loop(ser: serial.Serial) -> None:
    global is_recording, _recording_thread

    while True:
        print("\n--- Arduino/STM32 Monitor ---")
        print("\n--- General ---")
        print("1. Get Machine Status")
        print("2. Live Status")
        print("3. Live Temperature Graph")
        print("4. Live Log")
        print(f"5. Start/Stop Recording ({'ON' if is_recording else 'OFF'})")
        print("6. Restart Machine")

        print("\n--- Temperature ---")
        print("6. Get Temperature")
        print("7. Get Temperature Settings")
        print("8. Set Chiller Bucket Temperatures")
        print("9. Set Hot Tank Temperatures")
        print("10. Set Chiller Bucket Temp Preset")
        print("11. Set Hot Tank Temp Preset")
        print("12. Toggle Hot Tank")
        print("13. Get Hot Tank Info")

        print("\n--- Water & Dispensing ---")
        print("14. Water Dispensing")
        print("15. Get Autofill Volumes")
        print("16. Reset Autofill Volumes to Default")

        print("\n--- Filter ---")
        print("17. Get Filter Life")
        print("18. Reset Filter")

        print("\n--- System & Time ---")
        print("19. Set Date/Time")
        print("20. Set Date/Time from Internet")
        print("21. Get Current Date/Time")
        print("22. Set Timezone Offset")
        print("23. Configure Daylight Saving")
        print("24. Toggle Sleep Mode")
        print("25. Get Sleep Info")
        print("26. Toggle Hot Water Safety")
        print("27. View Log")

        print("\n--- Business Mode ---")
        print("28. Toggle Business Mode")
        print("29. Configure Business Schedule")

        print("\n--- Energy Agent ---")
        print("30. Get Energy Policy")
        print("31. Toggle Energy Agent")

        print("\n--- Energy Forecast ---")
        print("32. Show Chiller Bucket Schedule (24h)")
        print("33. Show Hot Tank Schedule (24h)")
        print("34. Plot Chiller Bucket Forecast (24h)")
        print("35. Plot Hot Tank Forecast (24h)")

        print("\n--- Storage ---")
        print("36. Format External Flash (FAT12)")

        print("\n37. Exit")

        choice = input("Enter your choice: ").strip()

        if choice == '1':
            get_machine_status(ser)
        elif choice == '2':
            live_status_monitor(ser)
        elif choice == '3':
            live_graph_monitor(ser)
        elif choice == '4':
            live_log_monitor(ser)
        elif choice == '5':
            is_recording = not is_recording
            if is_recording:
                _recording_thread = threading.Thread(target=recording_thread, args=(ser, 1.0))
                _recording_thread.daemon = True
                _recording_thread.start()
            else:
                if _recording_thread and _recording_thread.is_alive():
                    _recording_thread.join(timeout=2.0) # Wait for the thread to finish
            print(f"Recording is now {'ON' if is_recording else 'OFF'}.")
        elif choice == '6':
            restart_machine(ser)
        elif choice == '7':
            get_temperature(ser)
        elif choice == '8':
            get_temp_settings(ser)
        elif choice == '9':
            set_chiller_bucket_temps(ser)
        elif choice == '10':
            set_hot_tank_temps(ser)
        elif choice == '11':
            print("  Set Chiller Bucket Temp Preset:")
            print("    1. Default")
            print("    2. Coldest")
            print("3. Less Cold")
            print("4. Saving")
            preset_choice = input("  Enter your choice: ").strip()
            if preset_choice == '1':
                set_chiller_bucket_temp_preset(ser, "cold_default")
            elif preset_choice == '2':
                set_chiller_bucket_temp_preset(ser, "coldest")
            elif preset_choice == '3':
                set_chiller_bucket_temp_preset(ser, "lesscold")
            elif preset_choice == '4':
                set_chiller_bucket_temp_preset(ser, "saving")
            else:
                print("Invalid choice.")
        elif choice == '11':
            print("  Set Hot Tank Temp Preset:")
            print("    1. Default")
            print("    2. Hottest")
            print("    3. Less Hot")
            print("4. Saving")
            preset_choice = input("  Enter your choice: ").strip()
            if preset_choice == '1':
                set_hot_tank_temp_preset(ser, "hot_default")
            elif preset_choice == '2':
                set_hot_tank_temp_preset(ser, "hottest")
            elif preset_choice == '3':
                set_hot_tank_temp_preset(ser, "lesshot")
            elif preset_choice == '4':
                set_hot_tank_temp_preset(ser, "saving")
            else:
                print("Invalid choice.")
        elif choice == '12':
            toggle_hot_tank(ser)
        elif choice == '13':
            get_hottank_info(ser)
        elif choice == '14':
            water_dispensing_submenu(ser)
        elif choice == '15':
            get_autofill_volumes(ser)
        elif choice == '16':
            reset_autofill_volumes(ser)
        elif choice == '17':
            get_filter_life(ser)
        elif choice == '18':
            reset_filter(ser)
        elif choice == '19':
            set_date_time(ser)
        elif choice == '20':
            get_internet_time(ser)
        elif choice == '21':
            get_current_datetime(ser)
        elif choice == '22':
            set_timezone_offset(ser)
        elif choice == '23':
            configure_dst(ser)
        elif choice == '24':
            toggle_sleep_mode(ser)
        elif choice == '25':
            get_sleep_status(ser)
        elif choice == '26':
            toggle_hot_water_safety(ser)
        elif choice == '27':
            view_log()
        elif choice == '28':
            toggle_business_mode(ser)
        elif choice == '29':
            configure_business_schedule(ser)
        elif choice == '30':
            get_energy_policy(ser)
        elif choice == '31':
            toggle_energy_agent(ser)
        elif choice == '32':
            display_chiller_bucket_schedule(ser)
        elif choice == '33':
            display_hot_tank_schedule(ser)
        elif choice == '34':
            plot_chiller_bucket_forecast(ser)
        elif choice == '35':
            plot_hot_tank_forecast(ser)
        elif choice == '36':
            format_external_flash(ser)
        elif choice == '37':
            if is_recording:
                is_recording = False
                if _recording_thread and _recording_thread.is_alive():
                    _recording_thread.join(timeout=2.0)
            print("Bye."); break
        else:
            print("Invalid choice.")

def main() -> None:
    ap = argparse.ArgumentParser(description="Serial JSON Monitor")
    ap.add_argument("--port", default=DEFAULT_SERIAL_PORT, help="Serial port")
    ap.add_argument("--baud", type=int, default=DEFAULT_BAUD_RATE, help="Baud rate")
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="Read timeout (s)")
    args = ap.parse_args()

    print(f"Connecting to {args.port} @ {args.baud} ...")
    try:
        ser = serial.Serial(args.port, args.baud, timeout=args.timeout)
        time.sleep(5.0)  # Give Arduino time to initialize and millis() to advance
        print("Connected.")
    except serial.SerialException as e:
        print(f"Could not open {args.port}: {e}")
        sys.exit(2)

    try:
        menu_loop(ser)
    finally:
        ser.close()
        print("Serial port closed.")

if __name__ == "__main__":
    main()

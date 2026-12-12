#!/data/data/com.termux/files/usr/bin/bash
# Cron entry point for the smart-plug charging controller.
# Runs one tick; silent unless it acts or finds a fault.
exec /data/data/com.termux/files/usr/bin/python3.12 \
  /data/data/com.termux/files/home/.hermes/scripts/battery_charge.py

"""Constants of the Farm installer.

The config entry keeps the release source and the key; the Farm updater
reads them from here (entry of domain ``farm_installer``), so the names
below are a small contract: do not rename them.
"""

DOMAIN = "farm_installer"
TITLE = "Установщик U3DP FARM"  # visible name (owner, 2026-12-14); the domain stays

# Config entry data (read by the Farm updater)
CONF_SOURCE = "source"            # release address: "owner/repo", GitHub URL or https folder
CONF_FALLBACK = "fallback"        # second address, empty = none
CONF_KEY = "key"                  # read-only key (GitHub fine-grained token), may be empty
CONF_CHANNEL = "channel"          # "stable" | "early"
CONF_INSTALLED = "installed_version"
CONF_INSTALLED_FROM = "installed_from"

DEFAULT_SOURCE = "u3dp-admin/farm-releases"
CHANNEL_STABLE = "stable"
CHANNEL_EARLY = "early"

# What the installer writes: only this folder below custom_components
TARGET = "farm_u3dp"
BACKUP_DIR = "farm_u3dp_backup"     # /config/farm_u3dp_backup/<version>/farm_u3dp
STAGING_DIR = ".farm_installer_tmp"  # /config/.farm_installer_tmp (same disk: rename is atomic)

RESTART_ISSUE = "restart_required"

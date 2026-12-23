# shellcheck shell=sh
# 0068 — Roon Bridge: enable the (gated) unit.
#
# New images enable roonbridge.service from the build hook
# (0400-enable-services). A device that gets the feature by update receives
# the unit file with the System bundle, but nothing enables it there: this
# does.
#
# Enabling it starts nothing. The unit carries two ConditionPathExists: the
# owner's switch (/etc/hifi-player/roon-enabled, Settings → Roon) and the
# Bridge itself, which is downloaded from Roon on activation
# (hifi_roon.py) — so until the owner turns Roon on it is one skipped unit
# at boot.
#
# Idempotent: nothing to do once the unit is enabled.
ROON_UNIT=/etc/systemd/system/roonbridge.service

if [ -f "$ROON_UNIT" ]; then
    roon_state=$(systemctl is-enabled roonbridge.service 2>/dev/null) || roon_state=""
    if [ "$roon_state" != "enabled" ]; then
        systemctl daemon-reload 2>/dev/null || true
        systemctl enable roonbridge.service >/dev/null 2>&1 \
            && mark_changed "enabled roonbridge.service (Roon Bridge, off until the owner turns it on)"
    fi
fi

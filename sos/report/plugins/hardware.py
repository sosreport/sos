# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

from sos.report.plugins import Plugin, IndependentPlugin


class Hardware(Plugin, IndependentPlugin):

    short_desc = 'General hardware information'

    plugin_name = "hardware"
    profiles = ('system', 'hardware')

    def setup(self):

        self.add_copy_spec("/proc/interrupts", tags='interrupts')

        self.add_copy_spec([
            "/proc/device-tree/compatible",
            "/proc/device-tree/model",
            "/proc/irq",
            "/proc/dma",
            "/proc/devices",
            "/proc/rtc",
            "/var/log/mcelog",
            "/sys/class/drm/*/edid"
        ])

        # dmidecode and /sys/class/dmi/id are collected by the bios plugin,
        # which forbids the identifying DMI fields (serials, UUID, asset
        # tags) and scrubs their equivalents from the decoded output.
        self.add_cmd_output("lshw")


# vim: set et ts=4 sw=4 :

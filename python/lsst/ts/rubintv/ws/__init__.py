# This file is part of rubintv-v3.
#
# Developed for the Vera C. Rubin Observatory Telescope and Site Systems.
# This product includes software developed by the LSST Project
# (https://www.lsst.org).
# See the COPYRIGHT file at the top-level directory of this distribution
# for details of code ownership.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

"""WebSocket real-time layer.

The live layer is one endpoint (``/ws``), one connection per tab. Clients
subscribe to topics (camera, nightReport, detectors, admin); the server
translates ``StoreChange``s from the EventBus into typed messages and fans
them out to matching subscribers.

The DDV job relay (``ddv.py``) is separate: two endpoints of its own, and
nothing to do with topics or the bus.
"""

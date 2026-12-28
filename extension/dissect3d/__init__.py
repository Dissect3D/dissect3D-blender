# SPDX-FileCopyrightText: 2026 Patompongbig
# SPDX-License-Identifier: GPL-3.0-or-later
"""Dissect3D Blender extension. Blender modules load lazily on registration so plain Python can use importers."""


def register() -> None:
    from .blender import saved_result_ui

    saved_result_ui.register()


def unregister() -> None:
    from .blender import saved_result_ui

    saved_result_ui.unregister()

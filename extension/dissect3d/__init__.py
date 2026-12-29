# SPDX-FileCopyrightText: 2026 Patompongbig
# SPDX-License-Identifier: GPL-3.0-or-later
"""Dissect3D extension entry point, with lazy imports for offline Python use."""


def register() -> None:
    from .blender import engine_ui, jobs_ui, saved_result_ui

    saved_result_ui.register()
    try:
        engine_ui.register()
        try:
            jobs_ui.register()
        except BaseException:
            engine_ui.unregister()
            raise
    except BaseException:
        saved_result_ui.unregister()
        raise


def unregister() -> None:
    from .blender import engine_ui, jobs_ui, saved_result_ui

    jobs_ui.unregister()
    engine_ui.unregister()
    saved_result_ui.unregister()

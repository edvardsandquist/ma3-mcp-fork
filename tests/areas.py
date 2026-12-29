"""The parts of the show besides cues. Each has a file of its own: how the console behaves there, and its tools."""

import area_clone
import area_fixtures
import area_groups
import area_patch
import area_positions
import area_recipes
import area_sequences

AREAS = [area_groups, area_recipes, area_positions, area_patch, area_fixtures, area_sequences, area_clone]


def collect(name) -> dict:
    return {key: value for area in AREAS for key, value in getattr(area, name).items()}

"""Deterministic filters for TIDAL recommendation candidates."""

from __future__ import annotations

import re

from tidal_mcp.models import RecommendationFilters, Track


def recording_code(track: Track) -> str | None:
    code = (track.isrc or "").replace("-", "").upper()
    return code if re.fullmatch(r"[A-Z]{2}[A-Z0-9]{3}[0-9]{7}", code) else None


def _year(value: str | None) -> int | None:
    if not value or len(value) < 4:
        return None
    try:
        return int(value[:4])
    except ValueError:
        return None


class _RecommendationFilter:
    def __init__(self, filters: RecommendationFilters) -> None:
        self.filters = filters
        self.excluded_ids = set(filters.exclude_track_ids)
        self.seen_recordings: set[str] = set()
        self.artist_counts: dict[str, int] = {}

    def accept(self, track: Track, code: str | None) -> bool:
        filters = self.filters
        if track.id in self.excluded_ids or code in self.seen_recordings:
            return False
        if filters.explicit is not None and track.explicit is not filters.explicit:
            return False
        duration = track.duration_seconds
        if filters.duration_seconds_min is not None and (
            duration is None or duration < filters.duration_seconds_min
        ):
            return False
        if filters.duration_seconds_max is not None and (
            duration is None or duration > filters.duration_seconds_max
        ):
            return False
        if filters.release_year_min is not None or filters.release_year_max is not None:
            year = _year(track.release_date)
            if year is None:
                return False
            if filters.release_year_min is not None and year < filters.release_year_min:
                return False
            if filters.release_year_max is not None and year > filters.release_year_max:
                return False
        artist = track.artist_id or track.artist.casefold()
        count = self.artist_counts.get(artist, 0)
        if count >= filters.max_tracks_per_artist:
            return False
        self.artist_counts[artist] = count + 1
        if code is not None:
            self.seen_recordings.add(code)
        return True


def filter_recommendations(
    tracks: list[Track],
    filters: RecommendationFilters,
    *,
    distinct_recordings: bool = False,
) -> tuple[list[Track], int]:
    """Apply strict metadata filters and per-artist diversity limits."""
    selection = _RecommendationFilter(filters)
    accepted = []
    for track in tracks:
        code = (
            recording_code(track)
            if distinct_recordings and track.id not in selection.excluded_ids
            else None
        )
        if selection.accept(track, code):
            accepted.append(track)
    return accepted, len(tracks) - len(accepted)

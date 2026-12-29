"""A module for checking the quality of audio streams."""

import asyncio
import math
import re
from collections.abc import AsyncIterable, Iterable
from pathlib import Path
from typing import Literal, NamedTuple

from logzero import logger
from pydantic import BaseModel, ConfigDict

from .conversion_plan import EncodeAudio, FileConversionPlan
from .converted_video_file import ConvertedVideoFile
from .ffmpeg import FFmpegRunner
from .ffmpeg_input_args import build_input_args

# Re-encoding broadcast audio measured 22 dB or more, while misaligned, silent,
# or heavily degraded audio measured below 15 dB.
ASDR_THRESHOLD_DB = 15.0

# Unused broadcast channels can sit near the noise floor, around -95 dB, without
# being digital silence. Re-encoding changes that residue and drops ASDR even
# when every audible channel still matches. -80 dB is below program audio and
# above that residue.
SILENCE_RMS_DB = -80.0

_ASDR_LINE_PATTERN = re.compile(
    r"\[Parsed_asdr_\d+ @ [^\]]+\] SDR ch(?P<channel>\d+): "
    r"(?P<value>[-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?|-?inf|-?nan) dB"
)
_ASTATS_CHANNEL_PATTERN = re.compile(
    r"\[astats@(?P<side>ref|enc) @ [^\]]+\] Channel: (?P<channel>\d+)"
)
_ASTATS_RMS_PATTERN = re.compile(
    r"\[astats@(?P<side>ref|enc) @ [^\]]+\] RMS level dB: "
    r"(?P<value>[-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?|-?inf|-?nan)"
)
_ASTATS_OVERALL_PATTERN = re.compile(r"\[astats@(?:ref|enc) @ [^\]]+\] Overall")

_RmsSide = Literal["ref", "enc"]


class StreamComparison(NamedTuple):
    """The ASDR and per-channel RMS of one re-encoded audio stream."""

    asdr: tuple[float, ...]
    source_rms_db: tuple[float, ...]
    encoded_rms_db: tuple[float, ...]


async def parse_asdr(output_lines: AsyncIterable[str]) -> tuple[float, ...]:
    """Parse the Average Signal-to-Distortion Ratio of every channel from FFmpeg output."""
    asdr_by_channel: dict[int, float] = {}

    async for line in output_lines:
        match = _ASDR_LINE_PATTERN.search(line)
        if match is None:
            if "Parsed_asdr" in line:
                logger.warning(f"Could not parse ASDR from: {line}")
            continue

        asdr_by_channel[int(match["channel"])] = float(match["value"])

    return tuple(asdr_by_channel[channel] for channel in sorted(asdr_by_channel))


def parse_rms_db(output_lines: Iterable[str], side: _RmsSide) -> tuple[float, ...]:
    """Parse the per-channel RMS of ``side`` from FFmpeg astats output.

    ``astats`` reports channels from 1. The returned tuple is in that order.
    """
    rms_by_channel: dict[int, float] = {}
    current_channel: int | None = None

    for line in output_lines:
        channel_match = _ASTATS_CHANNEL_PATTERN.search(line)
        if channel_match is not None:
            current_channel = (
                int(channel_match["channel"]) if channel_match["side"] == side else None
            )
            continue

        if _ASTATS_OVERALL_PATTERN.search(line) is not None:
            current_channel = None
            continue

        rms_match = _ASTATS_RMS_PATTERN.search(line)
        if rms_match is None or rms_match["side"] != side or current_channel is None:
            continue

        rms_by_channel[current_channel] = float(rms_match["value"])

    return tuple(rms_by_channel[channel] for channel in sorted(rms_by_channel))


async def parse_comparison(output_lines: AsyncIterable[str]) -> StreamComparison:
    """Parse ASDR and both sides' RMS from one comparison run."""
    lines = tuple([line async for line in output_lines])
    return StreamComparison(
        asdr=await parse_asdr(_iterate_lines(lines)),
        source_rms_db=parse_rms_db(lines, "ref"),
        encoded_rms_db=parse_rms_db(lines, "enc"),
    )


async def _iterate_lines(lines: Iterable[str]) -> AsyncIterable[str]:
    for line in lines:
        yield line


def _format_asdr(asdr: tuple[float, ...]) -> str:
    """Return a description of ``asdr``, such as ``ASDR=[30.00, 31.00]dB``."""
    return f"ASDR=[{', '.join(f'{value:.2f}' for value in asdr)}]dB"


def _format_rms_db(rms_db: tuple[float, ...]) -> str:
    """Return a description of ``rms_db``, such as ``RMS=[-30.00, -95.20]dB``."""
    return f"RMS=[{', '.join(f'{value:.2f}' for value in rms_db)}]dB"


def _is_near_silent(rms_db: float) -> bool:
    """Return whether ``rms_db`` is at or below the near-silence floor."""
    return rms_db <= SILENCE_RMS_DB


def _channel_is_acceptable(
    asdr: float,
    source_rms_db: float | None,
    encoded_rms_db: float | None,
) -> bool:
    """Return whether one channel is close enough to its source.

    Channels silent in both streams have a NaN ASDR and are ignored. A channel
    below the ASDR threshold is also ignored when both sides are near-silent.
    Missing RMS leaves a low-ASDR channel unacceptable.
    """
    if math.isnan(asdr) or asdr >= ASDR_THRESHOLD_DB:
        return True

    if source_rms_db is None or encoded_rms_db is None:
        return False

    return _is_near_silent(source_rms_db) and _is_near_silent(encoded_rms_db)


def _rms_at(rms_db: tuple[float, ...], channel: int) -> float | None:
    """Return the RMS of ``channel``, or None when that channel was not measured."""
    if channel >= len(rms_db):
        return None

    return rms_db[channel]


def _near_silent_channel_indices(comparison: StreamComparison) -> tuple[int, ...]:
    """Return the channels ignored because both sides are near-silent."""
    return tuple(
        channel
        for channel, asdr in enumerate(comparison.asdr)
        if not math.isnan(asdr)
        and asdr < ASDR_THRESHOLD_DB
        and _channel_is_acceptable(
            asdr,
            _rms_at(comparison.source_rms_db, channel),
            _rms_at(comparison.encoded_rms_db, channel),
        )
    )


def _meets_quality_threshold(
    asdr: tuple[float, ...],
    source_rms_db: tuple[float, ...] = (),
    encoded_rms_db: tuple[float, ...] = (),
) -> bool:
    """Return whether every channel of a stream is acceptable.

    A stream without any channel does not meet the threshold.
    """
    return bool(asdr) and all(
        _channel_is_acceptable(
            value,
            _rms_at(source_rms_db, channel),
            _rms_at(encoded_rms_db, channel),
        )
        for channel, value in enumerate(asdr)
    )


class AudioQualityReport(BaseModel):
    """The result of comparing re-encoded output streams against their sources."""

    asdr_by_output_index: dict[int, tuple[float, ...]]
    source_rms_db_by_output_index: dict[int, tuple[float, ...]] = {}
    encoded_rms_db_by_output_index: dict[int, tuple[float, ...]] = {}

    model_config = ConfigDict(frozen=True)

    @property
    def degraded_output_indices(self) -> frozenset[int]:
        """Return the indices of the output streams whose quality is too low."""
        return frozenset(
            output_index
            for output_index, asdr in self.asdr_by_output_index.items()
            if not _meets_quality_threshold(
                asdr,
                self.source_rms_db_by_output_index.get(output_index, ()),
                self.encoded_rms_db_by_output_index.get(output_index, ()),
            )
        )

    @property
    def is_ok(self) -> bool:
        """Return True if every re-encoded stream is close enough to its source."""
        return not self.degraded_output_indices


def build_reference_args(
    original_file: Path, stream_index: int, audio_filter: str | None
) -> list[str]:
    """Build the arguments that write an original stream to stdout as PCM.

    ``audio_filter`` is applied so that the stream has the same channel layout
    as the re-encoded stream. Normalizing the layout here keeps it from changing
    in the comparison, where a change would misalign the two streams.
    """
    return [
        "-hide_banner",
        "-nostats",
        *build_input_args(original_file),
        "-map",
        f"0:{stream_index}",
        *(["-af", audio_filter] if audio_filter is not None else []),
        "-c:a",
        "pcm_f32le",
        "-f",
        "nut",
        "pipe:1",
    ]


def build_comparison_args(re_encoded_file: Path, stream_index: int) -> list[str]:
    """Build the arguments that compare the PCM from stdin with a re-encoded stream.

    The same run also measures the per-channel RMS of both sides, so that a
    near-silent channel can be told apart from a degraded one.
    """
    return [
        "-hide_banner",
        "-nostats",
        "-f",
        "nut",
        "-i",
        "pipe:0",
        *build_input_args(re_encoded_file),
        "-filter_complex",
        (
            f"[0:0]asplit=2[ref][refstats];"
            f"[1:{stream_index}]asplit=2[enc][encstats];"
            f"[ref][enc]asdr[asdr];"
            f"[refstats]astats@ref=metadata=1:reset=0[refout];"
            f"[encstats]astats@enc=metadata=1:reset=0[encout]"
        ),
        "-map",
        "[asdr]",
        "-map",
        "[refout]",
        "-map",
        "[encout]",
        "-f",
        "null",
        "-",
    ]


async def get_stream_comparisons(
    converted_file: ConvertedVideoFile[FileConversionPlan],
    ffmpeg_runner: FFmpegRunner,
) -> dict[int, StreamComparison]:
    """Compare every re-encoded audio stream with its source.

    Args:
    ----
        converted_file: The converted video file.
        ffmpeg_runner: The FFmpegRunner used to compare the audio streams.

    Returns
    -------
        A dictionary mapping the output audio stream index to its comparison.

    Raises
    ------
        FFmpegProcessError: If FFmpeg fails to compare a stream.
    """
    comparison_by_output_index: dict[int, StreamComparison] = {}

    for stream_with_conversion_plan in converted_file.streams_with_conversion_plans:
        conversion_plan = stream_with_conversion_plan.conversion_plan
        if not isinstance(conversion_plan.conversion_method, EncodeAudio):
            continue

        re_encoded_stream_index = stream_with_conversion_plan.stream.index

        lines = ffmpeg_runner.stream_stderr_piped(
            build_reference_args(
                conversion_plan.source_stream.file.path,
                conversion_plan.source_stream.index,
                conversion_plan.conversion_method.audio_filter,
            ),
            build_comparison_args(converted_file.path, re_encoded_stream_index),
        )
        comparison = await parse_comparison(lines)
        logger.info(
            f"Audio quality for stream {re_encoded_stream_index}: "
            f"{_format_asdr(comparison.asdr)}"
        )
        ignored_channels = _near_silent_channel_indices(comparison)
        if ignored_channels:
            logger.info(
                "Ignoring near-silent channels "
                f"{list(ignored_channels)} of stream {re_encoded_stream_index}: "
                f"source {_format_rms_db(comparison.source_rms_db)}, "
                f"encoded {_format_rms_db(comparison.encoded_rms_db)}"
            )
        comparison_by_output_index[re_encoded_stream_index] = comparison

    return comparison_by_output_index


async def get_asdr(
    converted_file: ConvertedVideoFile[FileConversionPlan],
    ffmpeg_runner: FFmpegRunner,
) -> dict[int, tuple[float, ...]]:
    """Calculate the per-channel ASDR of all re-encoded audio streams.

    Args:
    ----
        converted_file: The converted video file.
        ffmpeg_runner: The FFmpegRunner used to compare the audio streams.

    Returns
    -------
        A dictionary mapping the output audio stream index to its per-channel ASDR.

    Raises
    ------
        FFmpegProcessError: If FFmpeg fails to compare a stream.
    """
    return {
        output_index: comparison.asdr
        for output_index, comparison in (
            await get_stream_comparisons(converted_file, ffmpeg_runner)
        ).items()
    }


def check_audio_quality(
    converted_file: ConvertedVideoFile[FileConversionPlan],
    ffmpeg_runner: FFmpegRunner,
) -> AudioQualityReport:
    """Compare every re-encoded audio stream against its source.

    Raises
    ------
        FFmpegProcessError: If FFmpeg fails to compare a stream.
    """
    comparison_by_output_index = asyncio.run(
        get_stream_comparisons(converted_file, ffmpeg_runner)
    )
    return AudioQualityReport(
        asdr_by_output_index={
            output_index: comparison.asdr
            for output_index, comparison in comparison_by_output_index.items()
        },
        source_rms_db_by_output_index={
            output_index: comparison.source_rms_db
            for output_index, comparison in comparison_by_output_index.items()
        },
        encoded_rms_db_by_output_index={
            output_index: comparison.encoded_rms_db
            for output_index, comparison in comparison_by_output_index.items()
        },
    )

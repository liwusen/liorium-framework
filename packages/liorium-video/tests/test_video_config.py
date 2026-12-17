"""配置：Profile 默认、深合并、未知字段、宿主上限、不可变快照。"""

from __future__ import annotations

import pytest
from liorium.video import (
    HostPolicy,
    VideoConfigError,
    profile_defaults,
    profiles,
    resolve_config,
)


def test_builtin_profiles_have_expected_shape() -> None:
    screen = resolve_config("screen")
    generic = resolve_config("generic")

    assert screen.options.analysis_fps == 2.0
    assert screen.options.ocr.enabled is True
    assert screen.options.ocr.languages == ("chi_sim", "eng")
    assert screen.options.flow.enabled is False
    assert screen.options.frames.budget == 9
    assert generic.options.analysis_fps == 4.0
    assert generic.options.ocr.enabled is True
    assert generic.options.ocr.languages == ("chi_sim", "eng")
    assert generic.options.ocr.layout == "auto"
    assert generic.options.ocr.text_states == "timeline"
    assert generic.options.ocr.keep_state_frames is False
    assert generic.options.ocr.max_per_segment == 64
    assert generic.options.ocr.crop_scale == 2.5
    assert generic.options.ocr.layout_scale == 0.5
    assert generic.options.ocr.content_max_wait_ms == 3_000
    assert generic.options.flow.enabled is True
    assert generic.options.frames.budget == 6
    assert screen.profile != generic.profile
    assert screen.fingerprint != generic.fingerprint


def test_deep_merge_replaces_arrays_and_scalars_but_keeps_siblings() -> None:
    config = resolve_config(
        "screen",
        {
            "frames": {"budget": 3},
            "ocr": {"languages": ["chi_sim", "eng"]},
            "collage": {"target_cell_width": 320},
        },
    )
    assert config.options.frames.budget == 3
    # 没有被覆盖的同级默认值保留。
    assert config.options.frames.min_interval_ms == 700
    assert config.options.ocr.languages == ("chi_sim", "eng")
    assert config.options.collage.target_cell_width == 320
    assert config.options.collage.min_cell_width == 160


def test_options_input_is_not_mutated() -> None:
    override = {"frames": {"budget": 2}}
    resolve_config("generic", override)
    assert override == {"frames": {"budget": 2}}


def test_profiles_returns_deep_copy() -> None:
    first = profiles()
    first["screen"]["frames"]["budget"] = 1
    second = profile_defaults("screen")
    assert second["frames"]["budget"] == 9


def test_unknown_fields_are_rejected_with_path() -> None:
    with pytest.raises(VideoConfigError, match=r"frames\.budgte"):
        resolve_config("generic", {"frames": {"budgte": 1}})
    with pytest.raises(VideoConfigError, match="unknown_stage"):
        resolve_config("generic", {"unknown_stage": {"enabled": True}})


def test_unknown_profile_rejected() -> None:
    with pytest.raises(VideoConfigError, match="未知 profile"):
        resolve_config("cinema")


def test_host_limits_reject_instead_of_clamping() -> None:
    policy = HostPolicy(max_analysis_fps=4, max_frame_budget=4, max_retention_seconds=3_600)
    with pytest.raises(VideoConfigError, match="analysis_fps"):
        resolve_config("generic", {"analysis_fps": 8}, policy=policy)
    with pytest.raises(VideoConfigError, match="frames.budget"):
        resolve_config("generic", {"frames": {"budget": 5}}, policy=policy)
    with pytest.raises(VideoConfigError, match="retention.seconds"):
        resolve_config(
            "generic", {"frames": {"budget": 3}, "retention": {"seconds": 3_601}}, policy=policy
        )
    with pytest.raises(VideoConfigError, match="asr.provider"):
        resolve_config("generic", {"asr": {"enabled": True, "provider": "evil"}})


def test_max_pool_must_cover_budget() -> None:
    with pytest.raises(VideoConfigError, match="max_pool"):
        resolve_config("generic", {"frames": {"budget": 8, "max_pool": 4}})


def test_resolved_config_is_immutable_and_fingerprint_stable() -> None:
    config = resolve_config("generic", {"frames": {"budget": 3}})
    with pytest.raises(ValueError):
        config.options.frames.budget = 4  # type: ignore[misc]

    snapshot = config.snapshot()
    snapshot["options"]["frames"]["budget"] = 99
    assert config.options.frames.budget == 3

    again = resolve_config("generic", {"frames": {"budget": 3}})
    other = resolve_config("generic", {"frames": {"budget": 4}})
    assert config.fingerprint == again.fingerprint
    assert config.fingerprint != other.fingerprint
    assert len(config.fingerprint) == 64


def test_policy_object_is_accepted_and_snapshotted() -> None:
    policy = HostPolicy(max_active_watches=2)
    config = resolve_config("screen", policy=policy)
    assert config.policy.max_active_watches == 2
    assert config.snapshot()["policy"]["max_active_watches"] == 2


def test_asr_concurrency_defaults_to_40_for_deepseek() -> None:
    deepseek = resolve_config(
        "generic", {"asr": {"enabled": True, "provider": "deepseek"}}
    )
    assert deepseek.options.asr.concurrency is None
    assert deepseek.options.asr.concurrency_for() == 40
    assert deepseek.options.asr.concurrency_for("deepseek") == 40

    explicit = resolve_config(
        "generic",
        {"asr": {"enabled": True, "provider": "deepseek", "concurrency": 12}},
    )
    assert explicit.options.asr.concurrency_for("deepseek") == 12

    other = resolve_config(
        "generic", {"asr": {"enabled": True, "provider": "openai"}}
    )
    assert other.options.asr.concurrency_for() == 4


def test_output_defaults_and_mixed_thresholds_are_snapshotted() -> None:
    default = resolve_config("generic")
    assert default.options.output.mode == "image"
    assert default.options.output.image_active_max_ms == 3_000
    assert default.options.collage.max_frames == 6

    mixed = resolve_config(
        "screen",
        {
            "output": {
                "mode": "mixed",
                "image_active_max_ms": 4_000,
                "mixed_min_activity_ratio": 0.35,
                "mixed_min_duration_ms": 1_500,
            }
        },
    )
    assert mixed.options.output.mode == "mixed"
    assert mixed.options.output.image_active_max_ms == 4_000
    assert mixed.options.output.mixed_min_activity_ratio == 0.35
    assert mixed.options.output.mixed_min_duration_ms == 1_500
    assert mixed.snapshot()["options"]["output"]["mode"] == "mixed"

    with pytest.raises(VideoConfigError, match="output.mode"):
        resolve_config("generic", {"output": {"mode": "video"}})


def test_host_media_byte_limits_are_part_of_policy() -> None:
    policy = HostPolicy(max_video_bytes=123_456, max_audio_bytes=45_678)
    config = resolve_config("generic", policy=policy)
    assert config.policy.max_video_bytes == 123_456
    assert config.policy.max_audio_bytes == 45_678
    assert config.snapshot()["policy"]["max_video_bytes"] == 123_456


def test_ocr_text_state_defaults_and_validation() -> None:
    config = resolve_config(
        "screen",
        {"ocr": {"enabled": True, "text_states": "timeline"}},
    )
    assert config.options.ocr.layout == "auto"
    assert config.options.ocr.text_states == "timeline"
    assert config.options.ocr.keep_state_frames is False
    assert config.options.ocr.max_per_segment >= 16

    with pytest.raises(VideoConfigError, match="ocr.text_states"):
        resolve_config("screen", {"ocr": {"text_states": "speech"}})

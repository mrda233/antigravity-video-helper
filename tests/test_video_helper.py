# -*- coding: utf-8 -*-
"""Comprehensive unit tests for antigravity-video-helper Phase 1 - Step 1."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import wave
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from core import adapters, ass_builder, models, parser, video_muxer  # noqa: E402
from scripts import mcp_server, qwen_align_worker  # noqa: E402

REAL_SAMPLE_MD = Path(r"F:\gemini-mirror\音频转写\08 第八回.md")

FORMAT_A_FIXTURE = """# 测试广播剧 第1回

- **音频文件**：`sample.mp3`

---

## 开场小剧场（00:00 – 00:45）

- **[00:01] 千堂伊織**：メリークリスマス！瑛里華！
  中文：圣诞快乐！瑛里华！
- **[00:08] 千堂瑛里華（小声）**：ちょっと気が早いんじゃない？
  中文：是不是有点太早了？
- **[00:14] 千堂伊織・千堂瑛里華**：修智館学院 出張生徒会！
  中文：修智馆学院 出差学生会！
- **[00:14] 悠木陽菜**：こんにちは！（单语行测试）
"""

FORMAT_B_FIXTURE = """## 第一幕 雨夜书房

（SE：雷鸣与雨声渐起）

千堂伊織：「今夜は冷えるね。」
今晚真冷啊。

千堂瑛里華（小声）：「紅茶を入れましょうか？」
中文：要泡点红茶吗？

[SE 倒茶声]
※ 注：此处原作为冬季圣诞特别篇。
注：背景音乐淡出。
"""


class TestModels(unittest.TestCase):
    def test_project_roundtrip_atomic_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "out"
            proj = models.new_project("Test Show", str(out_dir), project_id="proj_test01")
            proj.tracks.append(
                models.Track(
                    track_id="trk_01",
                    order=0,
                    title="开场小剧场",
                    audio_path="a.mp3",
                    duration_sec=45.0,
                    cover_image_path="cover.png",
                    cues=[
                        models.SubtitleCue(
                            index=0,
                            cue_type="dialogue",
                            speaker="千堂伊織",
                            text_ja="おはよう",
                            text_zh="早上好",
                            start_sec=1.0,
                            end_sec=3.5,
                            timestamp_source="anchor",
                        )
                    ],
                    status="aligned",
                )
            )
            proj.ensure_speaker_styles(["千堂伊織", "千堂瑛里華"])
            p_path = Path(td) / "project.json"
            models.save_project(proj, p_path)
            self.assertTrue(p_path.is_file())

            loaded = models.load_project(p_path)
            self.assertEqual(loaded.project_id, "proj_test01")
            self.assertEqual(loaded.video_config.width, 1920)
            self.assertEqual(loaded.video_config.height, 1080)
            self.assertEqual(loaded.video_config.fps, 15)
            self.assertEqual(len(loaded.tracks), 1)
            self.assertEqual(loaded.tracks[0].cues[0].text_zh, "早上好")
            self.assertNotEqual(
                loaded.speaker_styles["千堂伊織"].primary_color,
                loaded.speaker_styles["千堂瑛里華"].primary_color,
            )


class TestParser(unittest.TestCase):
    def test_parse_format_a_fixture(self) -> None:
        res = parser.parse_script_text(FORMAT_A_FIXTURE)
        self.assertEqual(res.format_detected, "format_a_markdown_ts")
        self.assertEqual(len(res.headings), 1)
        self.assertEqual(res.headings[0].text_zh, "开场小剧场")
        self.assertEqual(res.headings[0].start_sec, 0.0)
        self.assertEqual(res.headings[0].end_sec, 45.0)

        dialogues = [c for c in res.cues if c.cue_type == "dialogue"]
        self.assertEqual(len(dialogues), 4)
        self.assertEqual(dialogues[0].speaker, "千堂伊織")
        self.assertEqual(dialogues[0].text_zh, "圣诞快乐！瑛里华！")
        # Stage direction normalized off speaker name and preserved in text_ja
        self.assertEqual(dialogues[1].speaker, "千堂瑛里華")
        self.assertIn("（小声）", dialogues[1].text_ja)
        # Chorus speaker preserved intact
        self.assertEqual(dialogues[2].speaker, "千堂伊織・千堂瑛里華")
        # Single-language line works cleanly
        self.assertEqual(dialogues[3].speaker, "悠木陽菜")
        self.assertEqual(dialogues[3].text_zh, "")
        # Distinct high-contrast colors assigned
        self.assertEqual(len(res.speaker_styles), 4)

    def test_parse_format_b_fixture(self) -> None:
        res = parser.parse_script_text(FORMAT_B_FIXTURE)
        self.assertEqual(res.format_detected, "format_b_drama_plain")
        types = [c.cue_type for c in res.cues]
        self.assertEqual(types.count("heading"), 1)
        self.assertEqual(types.count("dialogue"), 2)
        self.assertEqual(types.count("se"), 2)
        self.assertEqual(types.count("note"), 2)

        dialogues = [c for c in res.cues if c.cue_type == "dialogue"]
        self.assertEqual(dialogues[0].speaker, "千堂伊織")
        self.assertEqual(dialogues[0].text_zh, "今晚真冷啊。")
        self.assertEqual(dialogues[1].speaker, "千堂瑛里華")
        self.assertIn("（小声）", dialogues[1].text_ja)
        self.assertEqual(dialogues[1].text_zh, "要泡点红茶吗？")

    def test_parse_real_sample_if_exists(self) -> None:
        if not REAL_SAMPLE_MD.is_file():
            self.skipTest(f"Real sample file not found: {REAL_SAMPLE_MD}")
        res = parser.parse_script_file(REAL_SAMPLE_MD)
        self.assertEqual(res.format_detected, "format_a_markdown_ts")
        self.assertGreater(res.stats["dialogue_count"], 100)
        self.assertGreaterEqual(res.stats["heading_count"], 5)
        self.assertGreaterEqual(res.stats["speaker_count"], 3)
        print(
            f"\n[Real Sample Parse] file={REAL_SAMPLE_MD.name} "
            f"total={res.stats['total_cues']} dialogues={res.stats['dialogue_count']} "
            f"headings={res.stats['heading_count']} speakers={res.stats['speaker_count']} "
            f"elapsed_ms={res.stats['elapsed_ms']}"
        )


class TestAdapters(unittest.TestCase):
    def test_reserved_stubs_raise_not_implemented(self) -> None:
        t1 = adapters.InternalAgentTranscriber()
        t2 = adapters.ExternalApiTranscriber()
        a2 = adapters.QwenForcedAlignerStub()

        self.assertFalse(t1.capabilities()["implemented"])
        self.assertFalse(t2.capabilities()["implemented"])
        self.assertFalse(a2.capabilities()["implemented"])

        with self.assertRaises(NotImplementedError):
            t1.transcribe("dummy.mp3")
        with self.assertRaises(NotImplementedError):
            t2.transcribe("dummy.mp3")
        with self.assertRaises(NotImplementedError):
            a2.align("dummy.mp3", [])

    def test_anchor_aligner_monotonic_and_no_overlap(self) -> None:
        parsed = parser.parse_script_text(FORMAT_A_FIXTURE)
        aligner = adapters.AnchorInterpolateAligner(min_duration=0.8, max_duration=6.0, gap_sec=0.05)
        aligned = aligner.align(audio_path=None, cues=parsed.cues, duration_sec=45.0)
        timeline = [c for c in aligned if c.cue_type != "heading"]
        self.assertEqual(len(timeline), 4)

        for i, c in enumerate(timeline):
            self.assertIsNotNone(c.start_sec)
            self.assertIsNotNone(c.end_sec)
            self.assertGreater(c.end_sec, c.start_sec)
            self.assertLessEqual(c.end_sec - c.start_sec, 6.001)
            if i > 0:
                prev = timeline[i - 1]
                self.assertGreater(c.start_sec, prev.start_sec)
                self.assertGreaterEqual(c.start_sec, prev.end_sec)

    def test_unanchored_linear_interpolation(self) -> None:
        parsed = parser.parse_script_text(FORMAT_B_FIXTURE)
        aligner = adapters.AnchorInterpolateAligner(min_duration=0.8, max_duration=8.0, gap_sec=0.05)
        aligned = aligner.align(audio_path=None, cues=parsed.cues, duration_sec=30.0)
        timeline = [c for c in aligned if c.cue_type != "heading"]
        self.assertGreater(len(timeline), 0)

        for i, c in enumerate(timeline):
            self.assertEqual(c.timestamp_source, "interpolated")
            self.assertGreater(c.end_sec, c.start_sec)
            self.assertLessEqual(c.end_sec, 30.001)
            if i > 0:
                prev = timeline[i - 1]
                self.assertGreater(c.start_sec, prev.start_sec)
                self.assertGreaterEqual(c.start_sec, prev.end_sec)

    def test_long_dialogue_not_prematurely_truncated(self) -> None:
        long_ja = "あ" * 90  # 90 chars -> dynamic_max = max(8.0, 90/3.0) = 30.0s
        cues = [
            models.SubtitleCue(index=0, cue_type="dialogue", speaker="悠木陽菜", text_ja=long_ja, text_zh="长来信测试", start_sec=221.0),
            models.SubtitleCue(index=1, cue_type="dialogue", speaker="千堂瑛里華", text_ja="いい話ね", text_zh="真感人", start_sec=257.0),
        ]
        aligner = adapters.AnchorInterpolateAligner(min_duration=0.8, max_duration=8.0, gap_sec=0.05)
        aligned = aligner.align(audio_path=None, cues=cues, duration_sec=270.0)
        dur0 = aligned[0].end_sec - aligned[0].start_sec
        self.assertGreaterEqual(dur0, 29.0)
        self.assertLessEqual(aligned[0].end_sec, aligned[1].start_sec)

    def test_pure_python_wav_duration_probe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wav_path = Path(td) / "tone.wav"
            with wave.open(str(wav_path), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(b"\x00\x00" * 16000)  # 1.0 sec
            dur = adapters.probe_audio_duration(str(wav_path), ffprobe_path="nonexistent_ffprobe_bin")
            self.assertAlmostEqual(dur, 1.0, places=2)


class TestAssBuilder(unittest.TestCase):
    def test_export_ass_bilingual_multispeaker_and_heading(self) -> None:
        parsed = parser.parse_script_text(FORMAT_A_FIXTURE)
        aligner = adapters.AnchorInterpolateAligner()
        aligned = aligner.align(None, parsed.cues, duration_sec=45.0)

        with tempfile.TemporaryDirectory() as td:
            proj = models.new_project("广播剧测试", td)
            proj.speaker_styles = parsed.speaker_styles
            track = models.Track(
                track_id="trk_01",
                order=0,
                title="第一段：圣诞开场",
                duration_sec=45.0,
                cues=aligned,
            )
            proj.tracks.append(track)

            ass_path = Path(td) / "out.ass"
            ass_builder.export_track_ass(track, proj, ass_path)
            raw_bytes = ass_path.read_bytes()
            # Verify UTF-8 BOM
            self.assertTrue(raw_bytes.startswith(b"\xef\xbb\xbf"))
            text = raw_bytes.decode("utf-8-sig")

            self.assertIn("PlayResX: 1920", text)
            self.assertIn("PlayResY: 1080", text)
            self.assertIn("Style: Spk_千堂伊織_ZH,", text)
            self.assertIn("Style: Spk_千堂瑛里華_ZH,", text)
            self.assertIn("Style: TrackHeading,", text)
            self.assertIn(",TrackHeading,,", text)
            self.assertIn("第一段：圣诞开场", text)
            self.assertIn(r"\fad(", text)
            # Bilingual lines are merged into a single Dialogue event with \N and inline JA override
            self.assertIn(r"{\fnYu Gothic UI\fs34\b0}メリークリスマス！瑛里華！\N{\r}圣诞快乐！瑛里华！", text)
            dialogue_events = [ln for ln in text.splitlines() if ln.startswith("Dialogue: 0,")]
            self.assertEqual(len(dialogue_events), 4)
            self.assertFalse(any("_JA," in ln for ln in dialogue_events))

            # Toggle Chinese-only and disable track heading
            zh_only = ass_builder.build_ass_content(track, proj, bilingual=False, show_track_heading=False)
            self.assertIn("圣诞快乐！瑛里华！", zh_only)
            self.assertNotIn("メリークリスマス！瑛里華！", zh_only)
            self.assertNotIn(",TrackHeading,,", zh_only)

    def test_ass_long_cjk_lines_auto_wrap_and_wrap_style_1(self) -> None:
        long_zh = "这是一段超过六十个字符且完全没有任何空格分隔的超长中文字幕测试台词用来验证导出文件时会自动插入换行符而不会直接溢出到视频画面两侧之外"
        long_ja = "これは六十文字を超えて空白が一切含まれていない非常に長い日本語の字幕テスト用の台詞であり書き出し時に自動的に改行コードが挿入されることを確認するための文です"
        with tempfile.TemporaryDirectory() as td:
            proj = models.new_project("长字幕换行测试", td)
            track = models.Track(
                track_id="trk_wrap",
                order=0,
                title="长句换行",
                duration_sec=10.0,
                cues=[
                    models.SubtitleCue(
                        index=0,
                        cue_type="dialogue",
                        speaker="旁白",
                        text_zh=long_zh,
                        text_ja=long_ja,
                        start_sec=0.0,
                        end_sec=8.0,
                    )
                ],
            )
            content = ass_builder.build_ass_content(track, proj, bilingual=True, show_track_heading=False)
            self.assertIn("WrapStyle: 1", content)
            dialogue_events = [ln for ln in content.splitlines() if ln.startswith("Dialogue: 0,")]
            self.assertEqual(len(dialogue_events), 1)
            text_field = dialogue_events[0].split(",,", 1)[1]
            # Split JA override and ZH part
            ja_part, zh_part = text_field.split(r"\N{\r}", 1)
            self.assertIn(r"\N", ja_part)
            self.assertIn(r"\N", zh_part)
            # Ensure no line starts with closing punctuation
            for seg in ja_part.split(r"\N") + zh_part.split(r"\N"):
                clean = seg.split("}", 1)[-1] if seg.startswith("{") and "}" in seg else seg
                if clean:
                    self.assertNotIn(clean[0], "。！？，、；：”’）」』】")


class TestVideoMuxer(unittest.TestCase):
    def test_detect_media_tools_safe(self) -> None:
        info = video_muxer.detect_media_tools()
        self.assertIn("ffmpeg_found", info)
        self.assertIn("ffprobe_found", info)

    def test_single_and_multi_track_dry_run_commands(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ass_p = str(Path(td) / "sub.ass")
            out_mp4 = str(Path(td) / "seg01.mp4")
            res = video_muxer.render_single_track(
                image_path=str(Path(td) / "cover.png"),
                audio_path=str(Path(td) / "audio.mp3"),
                ass_path=ass_p,
                output_path=out_mp4,
                dry_run=True,
            )
            self.assertTrue(res["ok"])
            self.assertTrue(res["dry_run"])
            cmd = res["command"]
            self.assertNotIn("-loop", cmd)
            self.assertIn("-vf", cmd)
            vf = cmd[cmd.index("-vf") + 1]
            self.assertIn("scale=1920:1080:force_original_aspect_ratio=decrease", vf)
            self.assertIn("pad=1920:1080:(ow-iw)/2:(oh-ih)/2:color=black", vf)
            self.assertIn("format=yuv420p", vf)
            self.assertIn("loop=loop=-1:size=1:start=0", vf)
            self.assertIn("setpts=N/(15*TB)", vf)
            self.assertIn("ass='", vf)
            self.assertIn("-preset", cmd)
            if "h264_nvenc" in cmd:
                self.assertIn("p1", cmd)
                self.assertIn("-cq", cmd)
                self.assertIn("24", cmd)
            else:
                self.assertIn("superfast", cmd)
                self.assertIn("-crf", cmd)
                self.assertIn("23", cmd)
            self.assertIn("-shortest", cmd)

            # Explicit libx264 (use_nvenc=False) command
            x264_cmd = video_muxer.build_single_track_command(
                image_path=str(Path(td) / "cover.png"),
                audio_path=str(Path(td) / "audio.mp3"),
                ass_path=ass_p,
                output_path=out_mp4,
                use_nvenc=False,
            )
            self.assertNotIn("-loop", x264_cmd)
            self.assertIn("libx264", x264_cmd)
            self.assertIn("superfast", x264_cmd)
            self.assertIn("-crf", x264_cmd)
            self.assertIn("23", x264_cmd)

            # Explicit NVENC (use_nvenc=True) + pre_scaled=True command
            nv_cmd = video_muxer.build_single_track_command(
                image_path=str(Path(td) / "cover.png"),
                audio_path=str(Path(td) / "audio.mp3"),
                ass_path=ass_p,
                output_path=out_mp4,
                use_nvenc=True,
                pre_scaled=True,
            )
            self.assertNotIn("-loop", nv_cmd)
            self.assertIn("h264_nvenc", nv_cmd)
            self.assertIn("p1", nv_cmd)
            self.assertIn("-cq", nv_cmd)
            self.assertIn("24", nv_cmd)
            self.assertEqual(
                nv_cmd[nv_cmd.index("-vf") + 1],
                f"format=yuv420p,loop=loop=-1:size=1:start=0,setpts=N/(15*TB),ass='{video_muxer.escape_ffmpeg_filter_path(ass_p)}'",
            )

            # Empty image_path is allowed and uses lavfi solid black background
            black_bg = video_muxer.render_single_track(
                image_path="",
                audio_path=str(Path(td) / "audio.mp3"),
                ass_path=ass_p,
                output_path=out_mp4,
                dry_run=True,
            )
            self.assertTrue(black_bg["ok"])
            self.assertIn("-f", black_bg["command"])
            self.assertIn("lavfi", black_bg["command"])
            self.assertTrue(any("color=c=black:s=1920x1080:r=15" in a for a in black_bg["command"]))
            vf_black = black_bg["command"][black_bg["command"].index("-vf") + 1]
            self.assertTrue(vf_black.startswith("setsar=1,ass='"))

            # Empty audio_path validation still fails
            bad_empty = video_muxer.render_single_track(
                image_path="",
                audio_path="",
                ass_path=ass_p,
                output_path=out_mp4,
                dry_run=True,
            )
            self.assertFalse(bad_empty["ok"])
            self.assertIn("audio_path", bad_empty["error"])

            # Missing file validation when dry_run=False
            bad_missing = video_muxer.render_single_track(
                image_path=str(Path(td) / "no_cover.png"),
                audio_path=str(Path(td) / "no_audio.mp3"),
                ass_path=ass_p,
                output_path=out_mp4,
                dry_run=False,
            )
            self.assertFalse(bad_missing["ok"])
            self.assertIn("not found", bad_missing["error"])

            mf_path = Path(td) / "concat.txt"
            concat_res = video_muxer.concat_tracks(
                segment_paths=[out_mp4, str(Path(td) / "seg02.mp4")],
                output_path=str(Path(td) / "full.mp4"),
                manifest_path=mf_path,
                dry_run=True,
            )
            self.assertTrue(concat_res["ok"])
            self.assertTrue(mf_path.is_file())
            self.assertIn("-f", concat_res["command"])
            self.assertIn("concat", concat_res["command"])
            self.assertIn("file '", concat_res["manifest_content"])

    def test_auto_canvas_size_even_and_fit_modes(self) -> None:
        self.assertEqual(video_muxer.compute_auto_canvas_size(800, 600), (1440, 1080))
        self.assertEqual(video_muxer.compute_auto_canvas_size(1000, 1000), (1080, 1080))
        self.assertEqual(video_muxer.compute_auto_canvas_size(1280, 720), (1920, 1080))
        self.assertEqual(video_muxer.compute_auto_canvas_size(900, 1600), (1080, 1920))
        # Ensure odd dims are always even and >= 320
        w_odd, h_odd = video_muxer.compute_auto_canvas_size(777, 555)
        self.assertEqual(w_odd % 2, 0)
        self.assertEqual(h_odd % 2, 0)
        self.assertGreaterEqual(w_odd, 320)
        self.assertGreaterEqual(h_odd, 320)

        # VideoConfig odd width/height normalization & mode validation
        cfg_odd = models.VideoConfig.from_dict(
            {"width": 1279, "height": 719, "canvas_mode": "INVALID", "fit_mode": "BAD"}
        )
        self.assertEqual(cfg_odd.width, 1278)
        self.assertEqual(cfg_odd.height, 718)
        self.assertEqual(cfg_odd.canvas_mode, "auto")
        self.assertEqual(cfg_odd.fit_mode, "contain")

        with tempfile.TemporaryDirectory() as td:
            img_p = str(Path(td) / "cover.png")
            aud_p = str(Path(td) / "audio.mp3")
            ass_p = str(Path(td) / "sub.ass")
            out_p = str(Path(td) / "out.mp4")

            # contain
            c_cmd = video_muxer.build_single_track_command(
                img_p, aud_p, ass_p, out_p, video_config=models.VideoConfig(fit_mode="contain"), pre_scaled=False
            )
            self.assertIn("-vf", c_cmd)
            self.assertIn("force_original_aspect_ratio=decrease", c_cmd[c_cmd.index("-vf") + 1])
            self.assertIn("pad=", c_cmd[c_cmd.index("-vf") + 1])

            # cover
            v_cmd = video_muxer.build_single_track_command(
                img_p, aud_p, ass_p, out_p, video_config=models.VideoConfig(fit_mode="cover"), pre_scaled=False
            )
            self.assertIn("-vf", v_cmd)
            self.assertIn("force_original_aspect_ratio=increase", v_cmd[v_cmd.index("-vf") + 1])
            self.assertIn("crop=", v_cmd[v_cmd.index("-vf") + 1])

            # blur
            b_cmd = video_muxer.build_single_track_command(
                img_p, aud_p, ass_p, out_p, video_config=models.VideoConfig(fit_mode="blur"), pre_scaled=False
            )
            self.assertIn("-filter_complex", b_cmd)
            fc = b_cmd[b_cmd.index("-filter_complex") + 1]
            self.assertIn("boxblur=24:4", fc)
            self.assertIn("[vout]", fc)
            self.assertIn("-map", b_cmd)
            self.assertIn("[vout]", b_cmd)
            self.assertIn("1:a", b_cmd)


class TestMcpServer(unittest.TestCase):
    def test_tools_list_and_red_lines(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            srv = mcp_server.VideoStudioServer(PLUGIN_ROOT, Path(td) / "data")
            resp = srv.process_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
            tools = resp["result"]["tools"]
            public_tools = [
                t for t in tools if (t.get("_meta") or {}).get("ui", {}).get("visibility") != ["app"]
            ]
            app_tools = [
                t for t in tools if (t.get("_meta") or {}).get("ui", {}).get("visibility") == ["app"]
            ]
            self.assertEqual(len(public_tools), 2)
            self.assertGreaterEqual(len(app_tools), 14)
            names = [t["name"] for t in public_tools]
            self.assertEqual(names, ["open_video_studio", "video_run"])

            # Verify 64-char MCP tool name red line with serverKey="vid" for ALL tools
            for t in tools:
                full_name = f"mcp_antigravity-video-helper_vid_{t['name']}"
                self.assertLessEqual(len(full_name), 64, f"Tool name too long: {full_name}")

            # Verify open_video_studio slim payload (< 1 KB)
            open_resp = srv.process_message(
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "open_video_studio", "arguments": {}}}
            )
            payload_bytes = len(json.dumps(open_resp["result"], ensure_ascii=False).encode("utf-8"))
            self.assertLess(payload_bytes, 1024)

            # Verify UI resource readable and has --host-top-inset
            res_read = srv.process_message(
                {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": mcp_server.APP_URI}}
            )
            html = res_read["result"]["contents"][0]["text"]
            self.assertIn("--host-top-inset", html)

    def test_rerender_refreshes_stale_ass_and_app_tools_routing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            srv = mcp_server.VideoStudioServer(PLUGIN_ROOT, Path(td) / "data")
            out_dir = Path(td) / "app_proj"

            def call_tool(name: str, args: dict) -> dict:
                r = srv.process_message(
                    {"jsonrpc": "2.0", "id": 20, "method": "tools/call", "params": {"name": name, "arguments": args}}
                )
                self.assertFalse(r["result"].get("isError", False), f"Tool {name} failed: {r}")
                return r["result"]["structuredContent"]

            st0 = call_tool("app_get_state", {})
            self.assertTrue(st0["ok"])

            saved_cfg = call_tool("app_save_settings", {"custom_ffmpeg": ""})
            self.assertTrue(saved_cfg["ok"])

            st1 = call_tool("app_create_project", {"title": "App Studio Test", "output_dir": str(out_dir)})
            pid = st1["active_project_id"]
            self.assertTrue(pid)

            t1 = call_tool(
                "app_upsert_track",
                {
                    "project_id": pid,
                    "track_id": "trk_a",
                    "title": "段一",
                    "audio_path": str(out_dir / "a.mp3"),
                    "cover_image_path": str(out_dir / "a.png"),
                    "duration_sec": 30.0,
                },
            )
            t2 = call_tool(
                "app_upsert_track",
                {
                    "project_id": pid,
                    "track_id": "trk_b",
                    "title": "段二",
                    "audio_path": str(out_dir / "b.mp3"),
                    "cover_image_path": str(out_dir / "b.png"),
                    "duration_sec": 30.0,
                },
            )
            self.assertEqual(len(t2["project"]["tracks"]), 2)

            reord = call_tool("app_reorder_tracks", {"project_id": pid, "track_id": "trk_b", "direction": "up"})
            self.assertEqual(reord["project"]["tracks"][0]["track_id"], "trk_b")

            # Image preview test (small valid PNG + oversized >4MB guard)
            tiny_png = Path(td) / "tiny.png"
            tiny_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
            prev_ok = call_tool("app_read_image_preview", {"path": str(tiny_png)})
            self.assertTrue(prev_ok["ok"])
            self.assertTrue(prev_ok["data_url"].startswith("data:image/png;base64,"))

            big_png = Path(td) / "big.png"
            big_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * (4 * 1024 * 1024 + 64))
            prev_big = call_tool("app_read_image_preview", {"path": str(big_png)})
            self.assertFalse(prev_big["ok"])
            self.assertIn("4 MB", prev_big["error"])

            # Import, align, update cue, update config, and verify render_video force-refreshes stale .ass
            call_tool("app_import_script", {"project_id": pid, "track_id": "trk_a", "script_text": FORMAT_A_FIXTURE})
            call_tool("app_align_track", {"project_id": pid, "track_id": "trk_a"})
            exp1 = call_tool("app_export_ass", {"project_id": pid, "track_id": "trk_a"})
            ass_path = Path(exp1["ass_path"])
            self.assertIn("圣诞快乐！瑛里华！", ass_path.read_text(encoding="utf-8-sig"))

            # Modify cue text and speaker color, then call app_render_video(dry_run=True) -> .ass MUST refresh!
            call_tool(
                "app_update_cues",
                {"project_id": pid, "track_id": "trk_a", "updates": [{"index": 1, "text_zh": "全新更新译文！"}]},
            )
            call_tool(
                "app_update_config",
                {"project_id": pid, "video_config": {"heading_duration_sec": 5.5}},
            )
            ren = call_tool("app_render_video", {"project_id": pid, "track_id": "trk_a", "dry_run": True})
            self.assertTrue(ren["ok"])
            refreshed_ass = Path(ren["ass_path"]).read_text(encoding="utf-8-sig")
            self.assertIn("全新更新译文！", refreshed_ass)

            # Delete track & delete project
            del_trk = call_tool("app_delete_track", {"project_id": pid, "track_id": "trk_b"})
            self.assertEqual(len(del_trk["project"]["tracks"]), 1)
            sel = call_tool("app_select_project", {"project_id": pid})
            self.assertEqual(sel["active_project_id"], pid)
            del_p = call_tool("app_delete_project", {"project_id": pid})
            self.assertEqual(len(del_p["projects"]), 0)

    def test_video_run_full_pipeline_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            srv = mcp_server.VideoStudioServer(PLUGIN_ROOT, Path(td) / "data")
            out_dir = Path(td) / "proj_out"

            def call_run(args: dict) -> dict:
                r = srv.process_message(
                    {
                        "jsonrpc": "2.0",
                        "id": 10,
                        "method": "tools/call",
                        "params": {"name": "video_run", "arguments": args},
                    }
                )
                self.assertFalse(r["result"].get("isError", False), f"Action failed: {r}")
                return r["result"]["structuredContent"]

            env = call_run({"action": "check_env"})
            self.assertTrue(env["ok"])

            created = call_run({"action": "create_project", "title": "MCP Pipeline Test", "output_dir": str(out_dir)})
            proj_path = created["project_path"]

            t1 = call_run(
                {
                    "action": "add_track",
                    "project_path": proj_path,
                    "track_id": "trk_1",
                    "title": "开场小剧场",
                    "audio_path": str(out_dir / "ep1.mp3"),
                    "cover_image_path": str(out_dir / "ep1.png"),
                    "duration_sec": 45.0,
                }
            )
            self.assertEqual(t1["total_tracks"], 1)

            imp = call_run(
                {
                    "action": "import_script",
                    "project_path": proj_path,
                    "track_id": "trk_1",
                    "script_text": FORMAT_A_FIXTURE,
                }
            )
            self.assertEqual(imp["stats"]["dialogue_count"], 4)

            aligned = call_run(
                {
                    "action": "align_anchors",
                    "project_path": proj_path,
                    "track_id": "trk_1",
                }
            )
            self.assertEqual(aligned["aligned_count"], 4)

            exported = call_run(
                {
                    "action": "export_ass",
                    "project_path": proj_path,
                    "track_id": "trk_1",
                }
            )
            self.assertTrue(Path(exported["ass_path"]).is_file())

            rendered_single = call_run(
                {
                    "action": "render_video",
                    "project_path": proj_path,
                    "track_id": "trk_1",
                    "dry_run": True,
                }
            )
            self.assertEqual(rendered_single["mode"], "single_track")
            self.assertTrue(rendered_single["dry_run"])

            rendered_multi = call_run(
                {
                    "action": "render_video",
                    "project_path": proj_path,
                    "dry_run": True,
                }
            )
            self.assertEqual(rendered_multi["mode"], "multi_track")
            self.assertTrue(rendered_multi["concat"]["dry_run"])

    def test_app_import_audio_paths_natural_sort_and_titles(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            srv = mcp_server.VideoStudioServer(PLUGIN_ROOT, Path(td) / "data")
            audio_dir = Path(td) / "audio"
            audio_dir.mkdir()
            f10 = audio_dir / "ep10_end.mp3"
            f2 = audio_dir / "ep2_talk.wav"
            f1 = audio_dir / "ep1_open.mp3"
            f10.write_bytes(b"ID3" + b"\x00" * 128)
            f1.write_bytes(b"ID3" + b"\x00" * 128)
            with wave.open(str(f2), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(8000)
                wf.writeframes(b"\x00\x00" * 16000)  # 2.0 sec

            def call_tool(name: str, args: dict) -> dict:
                r = srv.process_message(
                    {"jsonrpc": "2.0", "id": 30, "method": "tools/call", "params": {"name": name, "arguments": args}}
                )
                self.assertFalse(r["result"].get("isError", False), f"Tool {name} failed: {r}")
                return r["result"]["structuredContent"]

            st = call_tool("app_create_project", {"title": "Audio Import Test", "output_dir": str(Path(td) / "proj")})
            pid = st["active_project_id"]

            imp = call_tool(
                "app_import_audio_paths",
                {"project_id": pid, "audio_paths": [str(f10), str(f2), str(f1)]},
            )
            self.assertEqual(imp["added_count"], 3)
            tracks = imp["project"]["tracks"]
            self.assertEqual([t["title"] for t in tracks], ["ep1_open", "ep2_talk", "ep10_end"])
            self.assertAlmostEqual(tracks[1]["duration_sec"], 2.0, places=2)
            self.assertEqual(imp["settings"]["last_audio_dir"], str(audio_dir))

    def test_app_save_dropped_asset_image_script_and_limits(self) -> None:
        import base64

        with tempfile.TemporaryDirectory() as td:
            srv = mcp_server.VideoStudioServer(PLUGIN_ROOT, Path(td) / "data")
            out_dir = Path(td) / "proj"

            def call_raw(name: str, args: dict) -> dict:
                return srv.process_message(
                    {"jsonrpc": "2.0", "id": 31, "method": "tools/call", "params": {"name": name, "arguments": args}}
                )["result"]

            st = call_raw("app_create_project", {"title": "Drop Test", "output_dir": str(out_dir)})["structuredContent"]
            pid = st["active_project_id"]
            trk = call_raw("app_upsert_track", {"project_id": pid, "title": "段一"})["structuredContent"]
            tid = trk["track_id"]

            # 1. Valid small PNG
            png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
            png_b64 = "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")
            ok_img = call_raw(
                "app_save_dropped_asset",
                {"project_id": pid, "track_id": tid, "kind": "image", "filename": "cover.png", "content_base64": png_b64},
            )
            self.assertFalse(ok_img.get("isError", False))
            saved_img = Path(ok_img["structuredContent"]["path"])
            self.assertTrue(saved_img.is_file())
            self.assertEqual(ok_img["structuredContent"]["bound_track_id"], tid)

            # 2. Valid small script
            ok_scr = call_raw(
                "app_save_dropped_asset",
                {"project_id": pid, "track_id": tid, "kind": "script", "filename": "ep1.md", "content_text": "# 测试\nA：你好"},
            )
            self.assertFalse(ok_scr.get("isError", False))
            self.assertTrue(Path(ok_scr["structuredContent"]["path"]).is_file())

            # 3. Audio rejected
            err_audio = call_raw(
                "app_save_dropped_asset",
                {"project_id": pid, "kind": "image", "filename": "big.wav", "content_base64": png_b64},
            )
            self.assertTrue(err_audio.get("isError", False))

            # 4. Oversized image (> 8MB) rejected
            big_img_b64 = base64.b64encode(b"\x00" * (8 * 1024 * 1024 + 16)).decode("ascii")
            err_img = call_raw(
                "app_save_dropped_asset",
                {"project_id": pid, "kind": "image", "filename": "huge.png", "content_base64": big_img_b64},
            )
            self.assertTrue(err_img.get("isError", False))
            self.assertIn("8 MB", err_img["content"][0]["text"])

            # 5. Oversized script (> 2MB) rejected
            big_txt = "a" * (2 * 1024 * 1024 + 16)
            err_scr = call_raw(
                "app_save_dropped_asset",
                {"project_id": pid, "kind": "script", "filename": "huge.txt", "content_text": big_txt},
            )
            self.assertTrue(err_scr.get("isError", False))
            self.assertIn("2 MB", err_scr["content"][0]["text"])

    def test_track_subtitle_serialization_and_upsert(self) -> None:
        # Backward compat: missing subtitle defaults to ""
        legacy = models.Track.from_dict({"track_id": "t_old", "order": 0, "title": "旧片段"})
        self.assertEqual(legacy.subtitle, "")
        self.assertEqual(legacy.to_dict()["subtitle"], "")

        with tempfile.TemporaryDirectory() as td:
            srv = mcp_server.VideoStudioServer(PLUGIN_ROOT, Path(td) / "data")
            out_dir = Path(td) / "proj"

            def call_tool(name: str, args: dict) -> dict:
                r = srv.process_message(
                    {"jsonrpc": "2.0", "id": 40, "method": "tools/call", "params": {"name": name, "arguments": args}}
                )
                self.assertFalse(r["result"].get("isError", False), f"Tool {name} failed: {r}")
                return r["result"]["structuredContent"]

            st = call_tool("app_create_project", {"title": "Subtitle Test", "output_dir": str(out_dir)})
            pid = st["active_project_id"]

            created = call_tool("app_upsert_track", {"project_id": pid, "title": "开场", "subtitle": "伊织与瑛里华圣诞回"})
            tid = created["track_id"]
            self.assertEqual(created["project"]["tracks"][0]["subtitle"], "伊织与瑛里华圣诞回")

            updated = call_tool("app_upsert_track", {"project_id": pid, "track_id": tid, "subtitle": "更新后的简介"})
            self.assertEqual(updated["project"]["tracks"][0]["subtitle"], "更新后的简介")

    def test_audio_preview_cache_peaks_and_chunking(self) -> None:
        import base64
        import struct

        # 1. Pure stdlib 20Hz uint8 PCM peak extraction check (1.0s @ 8000Hz -> 20 points, 400 samples/bucket)
        # First 400 samples = 16384 (~128), second 400 = -32768 (255), rest = 0
        samples = [16384] * 400 + [-32768] * 400 + [8192] * 400 + [0] * (8000 - 1200)
        pcm = struct.pack(f"<{len(samples)}h", *samples)
        raw_peaks = mcp_server._compute_peaks_u8_from_pcm_s16le(pcm, sample_rate=8000, peaks_per_sec=20)
        self.assertEqual(len(raw_peaks), 20)
        self.assertAlmostEqual(raw_peaks[0], 128, delta=1)
        self.assertEqual(raw_peaks[1], 255)
        self.assertAlmostEqual(raw_peaks[2], 64, delta=1)
        self.assertEqual(raw_peaks[3], 0)

        # Max points cap guard
        capped = mcp_server._compute_peaks_u8_from_pcm_s16le(pcm, sample_rate=8000, peaks_per_sec=20, max_points=5)
        self.assertEqual(len(capped), 5)

        with tempfile.TemporaryDirectory() as td:
            srv = mcp_server.VideoStudioServer(PLUGIN_ROOT, Path(td) / "data")
            out_dir = Path(td) / "proj"
            wav_path = Path(td) / "drama.wav"
            with wave.open(str(wav_path), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(8000)
                wf.writeframes(b"\x00\x00" * 16000)  # 2.0 sec

            def call_raw(name: str, args: dict) -> dict:
                return srv.process_message(
                    {"jsonrpc": "2.0", "id": 50, "method": "tools/call", "params": {"name": name, "arguments": args}}
                )["result"]

            st = call_raw("app_create_project", {"title": "Preview Cache Test", "output_dir": str(out_dir)})["structuredContent"]
            pid = st["active_project_id"]
            trk = call_raw("app_upsert_track", {"project_id": pid, "title": "预览测试", "audio_path": str(wav_path)})["structuredContent"]
            tid = trk["track_id"]

            # Seed .preview_cache with v2 uint8 base64 peaks (+ stale v1 file that must be ignored)
            cache_id = mcp_server._compute_audio_cache_id(wav_path)
            cache_dir = out_dir / ".preview_cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            fake_mp3 = b"ID3" + (b"ABCDEFGH" * 12000)  # ~96 KB (> 65536 chunk size)
            (cache_dir / f"{cache_id}_v2.mp3").write_bytes(fake_mp3)
            models.atomic_write_json(
                cache_dir / f"{cache_id}.peaks.json",
                {"cache_id": cache_id, "duration_sec": 2.0, "peaks": [0.1, 0.2]},
            )
            seed_u8 = bytes([10, 128, 255, 64] * 10)  # 40 points = 2.0s @ 20Hz
            seed_b64 = base64.b64encode(seed_u8).decode("ascii")
            models.atomic_write_json(
                cache_dir / f"{cache_id}.peaks_v2.json",
                {
                    "version": 2,
                    "cache_id": cache_id,
                    "duration_sec": 2.0,
                    "peaks_per_sec": 20,
                    "peaks_count": len(seed_u8),
                    "peaks_b64": seed_b64,
                },
            )

            prep_res = call_raw("app_prepare_audio_preview", {"project_id": pid, "track_id": tid})
            self.assertFalse(prep_res.get("isError", False), f"prepare failed: {prep_res}")
            prep = prep_res["structuredContent"]
            self.assertTrue(prep["ok"])
            self.assertTrue(prep["cached"])
            self.assertEqual(prep["cache_id"], cache_id)
            self.assertEqual(prep["size_bytes"], len(fake_mp3))
            self.assertEqual(prep["chunk_size"], 1572864)
            self.assertEqual(prep["total_chunks"], 1)
            self.assertEqual(prep["peaks_per_sec"], 20)
            self.assertEqual(prep["peaks_count"], 40)
            self.assertEqual(base64.b64decode(prep["peaks_b64"]), seed_u8)

            # Read across 2 chunks using 65536 byte chunks and reassemble
            c0 = call_raw(
                "app_get_audio_preview_chunk",
                {"project_id": pid, "cache_id": cache_id, "chunk_index": 0, "chunk_size": 65536},
            )["structuredContent"]
            c1 = call_raw(
                "app_get_audio_preview_chunk",
                {"project_id": pid, "cache_id": cache_id, "chunk_index": 1, "chunk_size": 65536},
            )["structuredContent"]
            self.assertEqual(c0["total_chunks"], 2)
            self.assertEqual(c1["total_chunks"], 2)
            reassembled = base64.b64decode(c0["base64"]) + base64.b64decode(c1["base64"])
            self.assertEqual(reassembled, fake_mp3)

            # Out-of-bounds chunk_index & path traversal cache_id must fail
            oob = call_raw(
                "app_get_audio_preview_chunk",
                {"project_id": pid, "cache_id": cache_id, "chunk_index": 5, "chunk_size": 65536},
            )
            self.assertTrue(oob.get("isError", False))
            bad_id = call_raw(
                "app_get_audio_preview_chunk",
                {"project_id": pid, "cache_id": "../secret", "chunk_index": 0},
            )
            self.assertTrue(bad_id.get("isError", False))

    def test_qwen_clean_text_and_long_audio_segmentation(self) -> None:
        # 1. Stage direction cleaning
        raw = "（小声）ちょっと気が早いんじゃない？（笑）  【BGMイン】（SE：ドア）（ジングル）"
        cleaned = adapters.clean_text_for_alignment(raw)
        self.assertEqual(cleaned, "ちょっと気が早いんじゃない？")
        self.assertEqual(adapters.clean_text_for_alignment("（SE：拍手）"), "")

        # 2. Short audio <= 270s -> single segment
        short_cues = [
            (models.SubtitleCue(index=i, text_ja=f"こんにちは{i}", start_sec=float(i * 10)), f"こんにちは{i}")
            for i in range(5)
        ]
        segs_short = adapters.plan_qwen_alignment_segments(short_cues, total_duration_sec=180.0)
        self.assertEqual(len(segs_short), 1)
        self.assertEqual(segs_short[0]["offset_sec"], 0.0)
        self.assertEqual(segs_short[0]["duration_sec"], 180.0)
        self.assertEqual(len(segs_short[0]["cues"]), 5)

        # 3. Long audio > 270s WITH anchors -> chapter + ~110s batches, NO hard-break on >4s gaps, context overlap +-1s
        anchored_cues = [
            (models.SubtitleCue(index=i, text_ja=f"台詞{i}テスト", start_sec=float(i * 30), anchor_sec=float(i * 30)), f"台詞{i}テスト")
            for i in range(20)  # 0s .. 570s (gaps are 30s, grouped ~4 cues per ~110s batch)
        ]
        segs_anc = adapters.plan_qwen_alignment_segments(anchored_cues, total_duration_sec=600.0)
        self.assertGreaterEqual(len(segs_anc), 4)
        self.assertLessEqual(len(segs_anc), 6)
        kept_indices = [c["index"] for seg in segs_anc for c in seg["cues"] if c.get("keep")]
        self.assertEqual(kept_indices, list(range(20)))
        for seg in segs_anc:
            self.assertLessEqual(seg["duration_sec"], 270.0)
            self.assertGreaterEqual(seg["offset_sec"], 0.0)
            self.assertLessEqual(seg["end_sec"], 600.001)
        # First core batch [0..3] (anchors 0,30,60,90) should borrow only 1 right context cue (index=4, dur=30s >= 15s)
        self.assertEqual([c["index"] for c in segs_anc[0]["cues"]], [0, 1, 2, 3, 4])
        self.assertEqual([c["keep"] for c in segs_anc[0]["cues"]], [True, True, True, True, False])
        self.assertAlmostEqual(segs_anc[0]["offset_sec"], 0.0, places=2)
        # window ends at anchor(index=5) + 1.0 = 151.0
        self.assertAlmostEqual(segs_anc[0]["end_sec"], 151.0, places=2)

        # 3b. Adjacent gaps 8s / 15s / 22s stay in the same batch; heading separates chapters without cross-borrowing;
        #     60s long monologue on one side borrows only 1 context cue
        mixed_cues = [
            # Chapter 1 (before heading=10): anchors 0, 8, 23, 45 -> span 45s < 110s -> all 4 in 1 batch
            (models.SubtitleCue(index=0, text_ja="あいう", start_sec=99.0, anchor_sec=0.0), "あいう"),
            (models.SubtitleCue(index=1, text_ja="えおか", start_sec=99.5, anchor_sec=8.0), "えおか"),
            (models.SubtitleCue(index=2, text_ja="きくけ", start_sec=100.0, anchor_sec=23.0), "きくけ"),
            (models.SubtitleCue(index=3, text_ja="さしす", start_sec=101.0, anchor_sec=45.0), "さしす"),
            # Chapter 2 (after heading=10): anchors 100, 160 (60s monologue!), 220, 230, 290
            (models.SubtitleCue(index=11, text_ja="長独白前", start_sec=102.0, anchor_sec=100.0), "長独白前"),
            (models.SubtitleCue(index=12, text_ja="長独白中", start_sec=103.0, anchor_sec=160.0), "長独白中"),
            (models.SubtitleCue(index=13, text_ja="次バッチ", start_sec=104.0, anchor_sec=220.0), "次バッチ"),
            (models.SubtitleCue(index=14, text_ja="短い台詞", start_sec=105.0, anchor_sec=230.0), "短い台詞"),
            (models.SubtitleCue(index=15, text_ja="ラスト", start_sec=106.0, anchor_sec=290.0), "ラスト"),
        ]
        segs_hb = adapters.plan_qwen_alignment_segments(
            mixed_cues, total_duration_sec=320.0, heading_indices=[10]
        )
        # Chapter 1 is strictly [0,1,2,3] with no context borrowed across heading=10
        self.assertEqual([c["index"] for c in segs_hb[0]["cues"]], [0, 1, 2, 3])
        self.assertTrue(all(c["keep"] for c in segs_hb[0]["cues"]))
        # Chapter 2 batch 1 core is [11, 12] (100, 160; next 220 is 120s >= 110s)
        # Borrows 1 right context cue [13] (dur 230-220=10s < 15s -> borrows 2nd [14] too)
        self.assertEqual([c["index"] for c in segs_hb[1]["cues"] if c["keep"]], [11, 12])
        self.assertEqual([c["index"] for c in segs_hb[1]["cues"] if not c["keep"]], [13, 14])
        # Chapter 2 batch 2 core is [13, 14, 15] (220, 230, 290); left neighbor 12 has dur 60s >= 15s -> borrows ONLY 1!
        self.assertEqual([c["index"] for c in segs_hb[2]["cues"] if c["keep"]], [13, 14, 15])
        self.assertEqual([c["index"] for c in segs_hb[2]["cues"] if not c["keep"]], [12])
        # All kept indices across segments equal exact core list with zero duplicates
        self.assertEqual(
            [c["index"] for s in segs_hb for c in s["cues"] if c["keep"]],
            [0, 1, 2, 3, 11, 12, 13, 14, 15],
        )

        # 4. Long audio > 270s WITHOUT anchors -> ~210s char-weight batches with +-15s buffer
        unanchored_cues = [
            (models.SubtitleCue(index=i, text_ja="あいうえおかきくけこ", start_sec=None), "あいうえおかきくけこ")
            for i in range(30)
        ]
        segs_un = adapters.plan_qwen_alignment_segments(unanchored_cues, total_duration_sec=600.0)
        self.assertGreaterEqual(len(segs_un), 3)
        self.assertEqual(sum(len(s["cues"]) for s in segs_un), 30)
        for seg in segs_un:
            self.assertLess(seg["duration_sec"], 300.0)
            self.assertGreaterEqual(seg["offset_sec"], 0.0)
            self.assertLessEqual(seg["end_sec"], 600.001)

    def test_qwen_worker_word_to_cue_aggregation_and_zero_dur_fallback(self) -> None:
        from types import SimpleNamespace

        cues = [
            {"index": 1, "text_clean": "メリークリスマス！瑛里華！"},
            {"index": 2, "text_clean": "ありがとう"},
            {"index": 3, "text_clean": "未命中テスト"},
            {"index": 4, "text_clean": "また明日ね"},
        ]
        items = [
            SimpleNamespace(text="メリー", start_time=1.0, end_time=1.5),
            SimpleNamespace(text="クリスマス", start_time=1.5, end_time=2.2),
            SimpleNamespace(text="瑛里華", start_time=2.3, end_time=2.9),
            # Zero-duration token on cue 2 (end_time == start_time) -> must be smoothed
            SimpleNamespace(text="ありがとう", start_time=4.0, end_time=4.0),
            # Cue 3 intentionally unmatched -> must interpolate between cue 2 and cue 4
            SimpleNamespace(text="また", start_time=8.0, end_time=8.4),
            SimpleNamespace(text="明日ね", start_time=8.5, end_time=9.2),
        ]
        mapped = qwen_align_worker.map_items_to_cues(cues, items, offset_sec=10.0, segment_duration=12.0)
        self.assertEqual(len(mapped), 4)
        # Cue 1: 10 + 1.0 .. 10 + 2.9
        self.assertAlmostEqual(mapped[0]["start_sec"], 11.0, places=2)
        self.assertAlmostEqual(mapped[0]["end_sec"], 12.9, places=2)
        self.assertEqual(mapped[0]["matched_tokens"], 3)
        # Cue 2: zero-duration smoothed so end > start
        self.assertAlmostEqual(mapped[1]["start_sec"], 14.0, places=2)
        self.assertGreater(mapped[1]["end_sec"], mapped[1]["start_sec"])
        # Cue 3: unmatched interpolated smoothly between cue 2 end and cue 4 start (18.0)
        self.assertEqual(mapped[2]["matched_tokens"], 0)
        self.assertGreaterEqual(mapped[2]["start_sec"], mapped[1]["end_sec"])
        self.assertLessEqual(mapped[2]["end_sec"], mapped[3]["start_sec"])
        self.assertGreater(mapped[2]["end_sec"], mapped[2]["start_sec"])
        # Cue 4: 10 + 8.0 .. 10 + 9.2
        self.assertAlmostEqual(mapped[3]["start_sec"], 18.0, places=2)
        self.assertAlmostEqual(mapped[3]["end_sec"], 19.2, places=2)

    def test_app_align_track_qwen_routing_with_mock_worker(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            srv = mcp_server.VideoStudioServer(PLUGIN_ROOT, td_path / "data")
            out_dir = td_path / "proj_qwen"
            out_dir.mkdir(parents=True, exist_ok=True)

            # Create a real 10s silent WAV so probe_audio_duration works without ffprobe
            wav_path = out_dir / "ep_qwen.wav"
            with wave.open(str(wav_path), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(b"\x00\x00" * (16000 * 10))

            # Create a mock worker script + fake model directory
            fake_model_dir = td_path / "Qwen3-ForcedAligner-0.6B"
            fake_model_dir.mkdir()
            mock_worker = td_path / "mock_qwen_worker.py"
            mock_worker.write_text(
                "import argparse, json, sys\n"
                "from pathlib import Path\n"
                "ap = argparse.ArgumentParser()\n"
                "ap.add_argument('--input', required=True)\n"
                "ap.add_argument('--output', required=True)\n"
                "args = ap.parse_args()\n"
                "inp = json.loads(Path(args.input).read_text(encoding='utf-8'))\n"
                "total = len(inp['segments'])\n"
                "sys.stderr.write('@@PROGRESS ' + json.dumps({'stage': 'loading', 'done': 0, 'total': total, 'message': 'loading'}, ensure_ascii=False) + '\\n')\n"
                "sys.stderr.flush()\n"
                "results = []\n"
                "t = 0.5\n"
                "for idx, seg in enumerate(inp['segments'], start=1):\n"
                "    for c in seg['cues']:\n"
                "        results.append({'index': c['index'], 'start_sec': round(t, 3), 'end_sec': round(t + 1.4, 3), 'matched_tokens': 3})\n"
                "        t += 1.8\n"
                "    sys.stderr.write('@@PROGRESS ' + json.dumps({'stage': 'aligning', 'done': idx, 'total': total, 'message': f'{idx}/{total}'}, ensure_ascii=False) + '\\n')\n"
                "    sys.stderr.flush()\n"
                "Path(args.output).write_text(json.dumps({'ok': True, 'device': 'cuda:0', 'elapsed_sec': 0.42, 'results': results}, ensure_ascii=False), encoding='utf-8')\n",
                encoding="utf-8",
            )

            def call_tool(name: str, args: dict) -> dict:
                r = srv.process_message(
                    {"jsonrpc": "2.0", "id": 50, "method": "tools/call", "params": {"name": name, "arguments": args}}
                )
                self.assertFalse(r["result"].get("isError", False), f"Tool {name} failed: {r}")
                return r["result"]["structuredContent"]

            # Save settings with sys.executable + fake_model_dir
            saved = call_tool(
                "app_save_settings",
                {"aligner_python": sys.executable, "aligner_model_path": str(fake_model_dir)},
            )
            self.assertTrue(saved["ok"])
            self.assertTrue(saved["qwen_aligner_ready"])
            self.assertEqual(saved["settings"]["aligner_python"], sys.executable)

            st = call_tool("app_create_project", {"title": "Qwen Test", "output_dir": str(out_dir)})
            pid = st["active_project_id"]
            trk_res = call_tool(
                "app_upsert_track",
                {"project_id": pid, "title": "段一", "audio_path": str(wav_path)},
            )
            tid = trk_res["track_id"]
            call_tool("app_import_script", {"project_id": pid, "track_id": tid, "script_text": FORMAT_A_FIXTURE})

            # Patch ffmpeg slicing and point QwenForcedAligner to mock_worker
            def fake_slice(self_aligner, ffmpeg_bin, audio_path, out_wav, offset_sec, duration_sec):
                Path(out_wav).write_bytes(b"RIFFmockwav")

            orig_init = adapters.QwenForcedAligner.__init__

            def patched_init(self_aligner, *a, **kw):
                kw["worker_script"] = mock_worker
                kw["ffmpeg_path"] = "mock_ffmpeg"
                orig_init(self_aligner, *a, **kw)

            with (
                mock.patch.object(adapters.QwenForcedAligner, "__init__", patched_init),
                mock.patch.object(adapters.QwenForcedAligner, "_slice_audio_segment", fake_slice),
            ):
                start_res = call_tool("app_align_track_qwen", {"project_id": pid, "track_id": tid, "language": "Japanese"})
                self.assertTrue(start_res["ok"])
                self.assertEqual(start_res["status"], "running")
                job_id = start_res["job_id"]
                self.assertTrue(job_id)

                import time as _time
                res = None
                for _ in range(100):
                    st_job = call_tool("app_get_ai_job_status", {"job_id": job_id})
                    if st_job["status"] in ("done", "error"):
                        res = st_job
                        break
                    _time.sleep(0.05)

            self.assertIsNotNone(res, "Async Qwen alignment job did not finish in time")
            self.assertEqual(res["status"], "done", f"Job failed: {res}")
            self.assertEqual(res["percent"], 100)
            self.assertEqual(res["stats"]["device"], "cuda:0")
            self.assertAlmostEqual(res["stats"]["elapsed_sec"], 0.42, places=2)
            self.assertEqual(res["stats"]["aligned_count"], 4)
            proj_cues = [c for c in res["project"]["tracks"][0]["cues"] if c["cue_type"] != "heading"]
            for i, c in enumerate(proj_cues):
                self.assertEqual(c["timestamp_source"], "aligned")
                self.assertGreaterEqual(c["end_sec"] - c["start_sec"], 0.35 - 0.001)
                if i > 0:
                    self.assertGreater(c["start_sec"], proj_cues[i - 1]["start_sec"])
                    self.assertGreaterEqual(c["start_sec"], proj_cues[i - 1]["end_sec"])
            # Original text_ja with stage direction MUST remain untouched
            self.assertIn("（小声）", proj_cues[1]["text_ja"])
            # Original anchor_sec from Format A parse MUST be preserved after alignment
            self.assertIsNotNone(proj_cues[0]["anchor_sec"])
            self.assertEqual(proj_cues[0]["anchor_sec"], 1.0)

    def test_format_b_rejects_numeric_and_numbered_speakers(self) -> None:
        raw = "\n".join(
            [
                "11:20 段落标记",
                "03 よつのはサイドストーリー：第一回",
                "1：纯数字前缀",
                "伊織：おはよう！",
                "早上好！",
            ]
        )
        parsed = parser.parse_script_text(raw)
        self.assertEqual(parsed.format_detected, "format_b_drama_plain")
        self.assertEqual(parsed.speakers, ["伊織"])
        self.assertNotIn("11", parsed.speaker_styles)
        self.assertNotIn("1", parsed.speaker_styles)
        self.assertNotIn("03 よつのはサイドストーリー", parsed.speaker_styles)

    def test_prune_unused_speaker_styles_on_delete_and_import(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            srv = mcp_server.VideoStudioServer(PLUGIN_ROOT, td_path / "data")
            out_dir = td_path / "proj_prune"
            out_dir.mkdir(parents=True, exist_ok=True)

            def call_tool(name: str, args: dict) -> dict:
                r = srv.process_message(
                    {"jsonrpc": "2.0", "id": 60, "method": "tools/call", "params": {"name": name, "arguments": args}}
                )
                self.assertFalse(r["result"].get("isError", False), f"Tool {name} failed: {r}")
                return r["result"]["structuredContent"]

            st = call_tool("app_create_project", {"title": "Prune Test", "output_dir": str(out_dir)})
            pid = st["active_project_id"]
            t1 = call_tool("app_upsert_track", {"project_id": pid, "title": "轨1"})["track_id"]
            t2 = call_tool("app_upsert_track", {"project_id": pid, "title": "轨2"})["track_id"]

            call_tool("app_import_script", {"project_id": pid, "track_id": t1, "script_text": "角色甲：テスト\n测试\n"})
            res2 = call_tool("app_import_script", {"project_id": pid, "track_id": t2, "script_text": "角色乙：ハロー\n你好\n"})
            self.assertIn("角色甲", res2["project"]["speaker_styles"])
            self.assertIn("角色乙", res2["project"]["speaker_styles"])

            # Delete track 1 -> 角色甲 should be pruned
            del_res = call_tool("app_delete_track", {"project_id": pid, "track_id": t1})
            self.assertNotIn("角色甲", del_res["project"]["speaker_styles"])
            self.assertIn("角色乙", del_res["project"]["speaker_styles"])

            # Re-import track 2 with only 角色丙 -> 角色乙 should be pruned
            reimp = call_tool("app_import_script", {"project_id": pid, "track_id": t2, "script_text": "角色丙：やあ\n嗨\n"})
            self.assertNotIn("角色乙", reimp["project"]["speaker_styles"])
            self.assertIn("角色丙", reimp["project"]["speaker_styles"])

    def test_ai_job_mutex_rejects_concurrent_start(self) -> None:
        import threading as _th

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            srv = mcp_server.VideoStudioServer(PLUGIN_ROOT, td_path / "data")
            gate = _th.Event()

            def slow_runner(progress_cb):
                progress_cb({"percent": 30, "indeterminate": False, "message": "working"})
                gate.wait(timeout=3.0)
                return {"message": "done"}

            r1 = srv._try_start_ai_job("align_qwen", "Qwen3 精准打轴", "p1", "t1", slow_runner)
            self.assertFalse(r1.get("isError", False))
            self.assertEqual(r1["structuredContent"]["status"], "running")

            # Second start while running MUST be rejected by mutex
            r2 = srv._try_start_ai_job("split_ai", "AI 拆分", "p1", "t1", slow_runner)
            self.assertTrue(r2.get("isError", False))
            self.assertIn("Qwen3 精准打轴", r2["content"][0]["text"])

            gate.set()
            import time as _time
            for _ in range(50):
                st = srv.tool_app_get_ai_job_status({"job_id": r1["structuredContent"]["job_id"]})["structuredContent"]
                if st["status"] == "done":
                    break
                _time.sleep(0.02)
            self.assertEqual(st["status"], "done")

    def test_qwen_unwrap_custom_result_and_zero_hit_fails(self) -> None:
        from types import SimpleNamespace
        from unittest import mock

        class FakeForcedAlignResultWithItems:
            def __init__(self, items_list):
                self.items = items_list

        class FakeForcedAlignResultIterable:
            def __init__(self, items_list):
                self._data = items_list

            def __iter__(self):
                return iter(self._data)

        toks = [
            SimpleNamespace(text="おはよう", start_time=0.0, end_time=0.8),
            SimpleNamespace(text="みんな", start_time=0.9, end_time=1.5),
        ]
        # 1. [ForcedAlignResult(items=...)]
        u1 = qwen_align_worker._unwrap_align_result([FakeForcedAlignResultWithItems(toks)])
        self.assertEqual(len(u1), 2)
        mapped = qwen_align_worker.map_items_to_cues(
            [{"index": 1, "text_clean": "おはようみんな"}], u1, offset_sec=0.0, segment_duration=5.0
        )
        self.assertEqual(mapped[0]["start_sec"], 0.0)
        self.assertEqual(mapped[0]["end_sec"], 1.5)
        self.assertEqual(mapped[0]["matched_tokens"], 2)

        # 2. [ForcedAlignResult(__iter__)]
        u2 = qwen_align_worker._unwrap_align_result([FakeForcedAlignResultIterable(toks)])
        self.assertEqual(len(u2), 2)

        # 3. Direct ForcedAlignResult(items=...)
        u3 = qwen_align_worker._unwrap_align_result(FakeForcedAlignResultWithItems(toks))
        self.assertEqual(len(u3), 2)

        # 4. Zero-hit run_worker must fail with ok=False and include type diagnostics
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            dummy_wav = td_path / "seg.wav"
            dummy_wav.write_bytes(b"RIFF")
            in_json = td_path / "in.json"
            out_json = td_path / "out.json"
            in_json.write_text(
                json.dumps(
                    {
                        "model_path": "fake_model",
                        "language": "Japanese",
                        "segments": [
                            {
                                "audio_path": str(dummy_wav),
                                "offset_sec": 0.0,
                                "duration_sec": 5.0,
                                "cues": [{"index": 1, "text_clean": "おはよう"}],
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            class FakeModel:
                def align(self, audio, text, language):
                    return [FakeForcedAlignResultWithItems([])]

            class FakeTorch:
                bfloat16 = "bf16"
                float32 = "f32"

                @staticmethod
                def cuda_is_available():
                    return False

            fake_torch = SimpleNamespace(
                bfloat16="bf16",
                float32="f32",
                cuda=SimpleNamespace(is_available=lambda: False),
            )
            fake_qwen_asr = SimpleNamespace(
                Qwen3ForcedAligner=SimpleNamespace(from_pretrained=lambda *a, **kw: FakeModel())
            )
            with mock.patch.dict(sys.modules, {"torch": fake_torch, "qwen_asr": fake_qwen_asr}):
                code = qwen_align_worker.run_worker(in_json, out_json)

            self.assertEqual(code, 1)
            out_data = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertFalse(out_data["ok"])
            self.assertIn("matched_tokens=0", out_data["error"])
            self.assertIn("FakeForcedAlignResultWithItems", out_data["error"])

    def test_qwen_worker_tight_lookahead_prevents_cross_cue_jump(self) -> None:
        from types import SimpleNamespace

        cues = [
            {"index": 1, "text_clean": "今日はいい天気ですね。明日もきっと晴れますよ。"},
            {"index": 2, "text_clean": "第214回の放送を始めます。"},
        ]
        # Token "2" appears in cue 2 (> 20 chars ahead of cursor 0), so a single-char unmatched "2"
        # must NOT jump cursor across cue 1 into cue 2.
        items = [
            SimpleNamespace(text="今日", start_time=0.5, end_time=0.9),
            SimpleNamespace(text="2", start_time=1.0, end_time=1.2),
            SimpleNamespace(text="はいい天気ですね", start_time=1.3, end_time=2.5),
            SimpleNamespace(text="明日もきっと晴れますよ", start_time=2.6, end_time=4.0),
            SimpleNamespace(text="第214回の放送を始めます", start_time=4.5, end_time=6.2),
        ]
        mapped = qwen_align_worker.map_items_to_cues(cues, items, offset_sec=0.0, segment_duration=7.0)
        self.assertEqual(len(mapped), 2)
        self.assertAlmostEqual(mapped[0]["start_sec"], 0.5, places=2)
        self.assertAlmostEqual(mapped[0]["end_sec"], 4.0, places=2)
        self.assertAlmostEqual(mapped[1]["start_sec"], 4.5, places=2)
        self.assertAlmostEqual(mapped[1]["end_sec"], 6.2, places=2)

    def test_qwen_worker_discards_context_overlap_cues(self) -> None:
        from types import SimpleNamespace
        from unittest import mock

        class FakeResult:
            def __init__(self, items_list):
                self.items = items_list

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            dummy_wav = td_path / "seg.wav"
            dummy_wav.write_bytes(b"RIFF")
            in_json = td_path / "in.json"
            out_json = td_path / "out.json"
            in_json.write_text(
                json.dumps(
                    {
                        "model_path": "fake_model",
                        "language": "Japanese",
                        "segments": [
                            {
                                "audio_path": str(dummy_wav),
                                "offset_sec": 10.0,
                                "duration_sec": 12.0,
                                "cues": [
                                    {"index": 1, "text_clean": "前文脉", "keep": False},
                                    {"index": 2, "text_clean": "核心台词", "keep": True},
                                    {"index": 3, "text_clean": "后文脉", "keep": False},
                                ],
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            class FakeModel:
                def align(self, audio, text, language):
                    return [
                        FakeResult(
                            [
                                SimpleNamespace(text="前文脉", start_time=0.5, end_time=1.8),
                                SimpleNamespace(text="核心台词", start_time=2.0, end_time=4.5),
                                SimpleNamespace(text="后文脉", start_time=4.8, end_time=6.2),
                            ]
                        )
                    ]

            fake_torch = SimpleNamespace(
                bfloat16="bf16",
                float32="f32",
                cuda=SimpleNamespace(is_available=lambda: False),
            )
            fake_qwen_asr = SimpleNamespace(
                Qwen3ForcedAligner=SimpleNamespace(from_pretrained=lambda *a, **kw: FakeModel())
            )
            with mock.patch.dict(sys.modules, {"torch": fake_torch, "qwen_asr": fake_qwen_asr}):
                code = qwen_align_worker.run_worker(in_json, out_json)

            self.assertEqual(code, 0)
            out_data = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertTrue(out_data["ok"])
            self.assertEqual([r["index"] for r in out_data["results"]], [2])
            self.assertAlmostEqual(out_data["results"][0]["start_sec"], 12.0, places=2)
            self.assertAlmostEqual(out_data["results"][0]["end_sec"], 14.5, places=2)
            self.assertEqual(out_data["matched_cues"], 1)

    def test_probe_qwen_env_ready_and_missing(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_py = td_path / "python.exe"
            fake_py.write_text("", encoding="utf-8")
            fake_model = td_path / "Qwen3-ForcedAligner-0.6B"
            fake_model.mkdir(parents=True, exist_ok=True)
            (fake_model / "config.json").write_text("{}", encoding="utf-8")

            ok_res = mcp_server.probe_qwen_env(
                aligner_python=str(fake_py),
                aligner_model_path=str(fake_model),
            )
            self.assertTrue(ok_res["ready"])
            self.assertTrue(ok_res["python_found"])
            self.assertTrue(ok_res["model_found"])
            self.assertEqual(ok_res["python_path"], str(fake_py))
            self.assertEqual(ok_res["model_path"], str(fake_model))
            self.assertEqual(ok_res["reason"], "")

            # Missing python
            miss_py = mcp_server.probe_qwen_env(
                aligner_python=str(td_path / "missing_python.exe"),
                aligner_model_path=str(fake_model),
            )
            self.assertFalse(miss_py["ready"])
            self.assertFalse(miss_py["python_found"])
            self.assertTrue(miss_py["model_found"])
            self.assertIn("Python", miss_py["reason"])

            # Empty model dir (missing config.json / weights)
            empty_model = td_path / "empty_model"
            empty_model.mkdir(parents=True, exist_ok=True)
            miss_model = mcp_server.probe_qwen_env(
                aligner_python=str(fake_py),
                aligner_model_path=str(empty_model),
            )
            self.assertFalse(miss_model["ready"])
            self.assertTrue(miss_model["python_found"])
            self.assertFalse(miss_model["model_found"])
            self.assertIn("config.json", miss_model["reason"])

            # Environment variable override
            with mock.patch.dict(
                os.environ,
                {"QWEN_ALIGN_PYTHON": str(fake_py), "QWEN_ALIGN_MODEL_DIR": str(fake_model)},
            ):
                env_res = mcp_server.probe_qwen_env()
                self.assertTrue(env_res["ready"])

            # Mounted on check_env and app_get_state
            srv = mcp_server.VideoStudioServer(PLUGIN_ROOT, td_path / "data")
            chk = srv.process_message(
                {
                    "jsonrpc": "2.0",
                    "id": 91,
                    "method": "tools/call",
                    "params": {"name": "video_run", "arguments": {"action": "check_env"}},
                }
            )["result"]["structuredContent"]
            self.assertIn("qwen", chk)
            for k in ("ready", "python_found", "python_path", "model_found", "model_path", "reason"):
                self.assertIn(k, chk["qwen"])

            st = srv.process_message(
                {
                    "jsonrpc": "2.0",
                    "id": 92,
                    "method": "tools/call",
                    "params": {"name": "app_get_state", "arguments": {}},
                }
            )["result"]["structuredContent"]
            self.assertIn("qwen", st["env"])
            self.assertEqual(st["env"]["qwen"], chk["qwen"])


if __name__ == "__main__":
    unittest.main()

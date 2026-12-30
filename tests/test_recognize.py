import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

import numpy as np
import soundfile as sf

from amc import recognize, vocals


class TranscriptionTests(unittest.TestCase):
    def test_all_search_errors_differ_from_no_match(self):
        async def run():
            with patch.object(recognize, "_search_lrclib_async",
                              AsyncMock(side_effect=RuntimeError("offline"))):
                with self.assertRaisesRegex(RuntimeError, "服务不可用"):
                    await recognize._search_many_async(object(), ["test"], 5, None)
                with patch.object(recognize, "_search_genius_async", AsyncMock(return_value=[])):
                    self.assertEqual(await recognize._search_many_async(object(), ["test"], 5, "token"), [])
        asyncio.run(run())

    def test_chunks_cover_every_sample_without_overlap_or_long_inputs(self):
        sr = 16000
        for duration in (0, 0.01, 15, 30, 30.01, 31, 35, 60, 125.7):
            for amplitude in (0, 0.1):
                audio = np.full(round(duration * sr), amplitude, dtype=np.float32)
                chunks = list(recognize.transcription_chunks(audio, sr))
                cursor = 0
                for start, end in chunks:
                    self.assertEqual(start, cursor)
                    self.assertGreater(end, start)
                    self.assertLessEqual(end - start, 30 * sr)
                    cursor = end
                self.assertEqual(cursor, len(audio))
                if duration > 30:
                    self.assertGreaterEqual(chunks[-1][1] - chunks[-1][0], 14.9 * sr)

    def test_cut_prefers_a_pause_without_dropping_quiet_audio(self):
        sr = 16000
        audio = np.full(65 * sr, 0.1, dtype=np.float32)
        audio[24 * sr:25 * sr] = 0
        chunks = list(recognize.transcription_chunks(audio, sr))
        self.assertGreaterEqual(chunks[0][1], 24 * sr)
        self.assertLessEqual(chunks[0][1], 25 * sr)
        self.assertEqual(sum(end - start for start, end in chunks), len(audio))

    def test_full_segment_uses_vocals_and_bounded_asr_inputs(self):
        def extract_mix(video, start, end, path, **kwargs):
            self.assertEqual((kwargs['samplerate'], kwargs['channels']), (44100, 2))
            sf.write(path, np.zeros((10, 2)), 44100)

        def separate(mix, out, **kwargs):
            sf.write(out, np.full(65 * 16000, 0.125, dtype=np.float32), 16000,
                     subtype='FLOAT')

        seen = []

        def asr(path, lang):
            audio, sr = sf.read(path)
            self.assertEqual(sr, 16000)
            self.assertLessEqual(len(audio), 10 * sr)
            self.assertTrue(np.all(audio == 0.125))
            self.assertEqual(lang, 'ja')
            seen.append(len(audio))
            return 'recognized'

        with tempfile.TemporaryDirectory() as work, \
                patch.object(recognize, 'segment_wav', side_effect=extract_mix), \
                patch.object(vocals, 'extract_vocals', side_effect=separate), \
                patch.object(recognize, 'transcribe', side_effect=asr):
            segments = []
            result = recognize.transcribe_segment('video', 100, 165, lang='ja', work_dir=work,
                                                  segments=segments)
            self.assertEqual(segments[0]["start"], 100)
            self.assertEqual(segments[-1]["end"], 165)
            self.assertTrue(all(a["end"] == b["start"] for a,b in zip(segments, segments[1:])))
            self.assertEqual(result, ['recognized'] * len(seen))
            self.assertEqual(sum(seen), 65 * 16000)
            self.assertFalse(any(
                path.name.startswith('.amc_') for path in Path(work).iterdir()
            ))
            self.assertTrue((Path(work) / 'recognition_cache').is_dir())

    def test_separation_blocks_preserve_duration_and_sample_order(self):
        import torch
        from scipy.signal import resample_poly

        sr = 44100
        samples = round(3.1234 * sr)
        signal = (np.sin(np.arange(samples) * 0.02) * 0.1).astype(np.float32)
        stereo = np.column_stack((signal, signal))
        model = SimpleNamespace(sources=['vocals'])

        def passthrough(model, mix, **kwargs):
            return mix[:, None]

        with tempfile.TemporaryDirectory() as work, \
                patch.object(vocals, 'ensure_separator', return_value=model), \
                patch.object(vocals, 'SEPARATION_BLOCK_SEC', 1), \
                patch('demucs.apply.apply_model', side_effect=passthrough):
            source, output = Path(work) / 'mix.wav', Path(work) / 'vocals.wav'
            sf.write(source, stereo, sr, subtype='FLOAT')
            vocals.extract_vocals(source, output)
            audio, rate = sf.read(output)
            self.assertEqual(rate, 16000)
            self.assertEqual(len(audio), round(samples * 16000 / sr))
            expected = resample_poly(signal, 160, 441)[:len(audio)]
            np.testing.assert_allclose(audio, expected, atol=1e-6)

    def test_separation_failure_is_reported_and_cleans_temporary_files(self):
        with tempfile.TemporaryDirectory() as work, \
                patch.object(recognize, 'segment_wav'), \
                patch.object(vocals, 'extract_vocals', side_effect=RuntimeError('failed')), \
                patch.object(recognize, 'transcribe') as asr:
            with self.assertRaisesRegex(RuntimeError, 'failed'):
                recognize.transcribe_segment('video', 0, 60, work_dir=work)
            asr.assert_not_called()
            self.assertFalse(any(
                path.name.startswith('.amc_') for path in Path(work).iterdir()
            ))
            self.assertFalse(list(Path(work).rglob('*.wav')))

    def test_vocals_and_transcripts_are_reused_from_cache(self):
        calls = {'mix': 0, 'demucs': 0, 'asr': 0}

        def extract_mix(video, start, end, path, **kwargs):
            calls['mix'] += 1
            sf.write(path, np.zeros((10, 2)), 44100)

        def separate(mix, out, **kwargs):
            calls['demucs'] += 1
            sf.write(out, np.full(65 * 16000, 0.125, dtype=np.float32), 16000,
                     subtype='FLOAT')

        def asr(path, lang):
            calls['asr'] += 1
            return 'cached lyrics'

        with tempfile.TemporaryDirectory() as work, \
                patch.object(recognize, 'segment_wav', side_effect=extract_mix), \
                patch.object(vocals, 'extract_vocals', side_effect=separate), \
                patch.object(recognize, 'transcribe', side_effect=asr):
            first = recognize.transcribe_segment(
                'video', 0, 65, lang='en', work_dir=work
            )
            second = recognize.transcribe_segment(
                'video', 0, 65, lang='en', work_dir=work
            )
            self.assertEqual(first, second)
            self.assertEqual(calls['mix'], 1)
            self.assertEqual(calls['demucs'], 1)
            self.assertEqual(calls['asr'], len(first))

    def test_long_recognition_separates_the_full_segment_once(self):
        mix_calls = []

        def extract_mix(video, start, end, path, **kwargs):
            mix_calls.append((start, end))
            sf.write(path, np.zeros((10, 2)), 44100)

        def separate(mix, out, **kwargs):
            sf.write(out, np.full(140 * 16000, 0.1, dtype=np.float32), 16000,
                     subtype='FLOAT')

        with tempfile.TemporaryDirectory() as work, \
                patch.object(recognize, 'segment_wav', side_effect=extract_mix), \
                patch.object(vocals, 'extract_vocals', side_effect=separate), \
                patch.object(recognize, 'transcribe', return_value='歌词内容'), \
                patch.object(recognize, 'search_lyrics_many', return_value=[]):
            result = recognize.recognize_segment(
                'video', 10, 150, work_dir=work
            )
            self.assertEqual(result['candidates'], [])
            self.assertEqual(mix_calls, [(10, 150)])


class SearchAndScoringTests(unittest.TestCase):
    def test_lyric_search_excludes_chat_and_requires_opt_in(self):
        texts = ["欢迎大家来到山谷间的绿色树梢", "清晨微风渐渐吹散林中的白雾"]
        probes = recognize._lyric_terms(texts)
        self.assertTrue(probes)
        self.assertTrue(all(t in texts[1] for t in probes))
        with patch.object(recognize, "_search_netease", return_value=[]) as extra, \
                patch.object(recognize, "search_lyrics_many", return_value=[]) as default:
            recognize.identify_texts(texts, [])
            extra.assert_not_called()
            default.reset_mock()
            recognize.identify_texts(texts, [], use_netease=True)
            extra.assert_called_once()
            self.assertTrue(default.called)

    def test_lyric_search_verifies_snippets_and_keeps_version(self):
        text = "清晨微风渐渐吹散林中的白雾月亮透过竹林"
        song = dict(name="竹林 (Live)", artists=[], lyrics=["<em>" + text + "</em>"])
        with patch.object(recognize, "_netease_next", 0), \
                patch.object(recognize.httpx, "Client") as client, \
                patch.object(recognize, "search_lyrics_many") as default:
            request = client.return_value.__enter__.return_value.get
            request.return_value.json.return_value = dict(code=200, result=dict(songs=[song]))
            result = recognize.identify_texts([text], [], use_netease=True)
            default.assert_not_called()
            best = result["candidates"][0]
            self.assertEqual(best["title"], "竹林")
            self.assertEqual(best["original_title"], "竹林 (Live)")
            self.assertNotIn("plainLyrics", best)
            self.assertEqual(request.call_args.kwargs["params"]["type"], 1006)

    def test_lyric_search_stops_after_service_refusal(self):
        with patch.object(recognize, "_netease_next", 0), \
                patch.object(recognize.httpx, "Client") as client:
            request = client.return_value.__enter__.return_value.get
            request.return_value.json.return_value = dict(code=405)
            with patch.object(recognize, "search_lyrics_many", return_value=[]):
                for _ in range(2):
                    result = recognize.identify_texts(["清晨微风渐渐吹散林中的白雾"], [], use_netease=True)
                    self.assertIn("切换默认来源", result["notice"])
            request.assert_called_once()

    def test_title_search_uses_track_field_instead_of_raw_text(self):
        client = object()
        with patch.object(recognize, "_search_lrclib_async", AsyncMock(return_value=[])) as lookup:
            asyncio.run(recognize._search_many_async(
                client, ["未筛选文本"], 5, None, title_terms=["微风"]))
        lookup.assert_awaited_once_with(client, "微风", 0, 20, field="track_name")

    def test_announcement_windows_only_read_existing_audio(self):
        from amc.detect import audio_cache_path
        with tempfile.TemporaryDirectory() as work, patch.object(
                recognize, "transcribe", return_value="下一首微风") as asr:
            video = Path(work) / "clip.mp4"
            video.touch()
            self.assertEqual(recognize._spoken_context(video, work, 10, 40, "auto"), [])
            sf.write(audio_cache_path(work, video), np.zeros(41 * 16000), 16000)
            blocks = recognize._spoken_context(video, work, 10, 40, "auto")
            self.assertEqual(asr.call_count, 2)
            self.assertEqual(recognize.announced_title(blocks), "微风")
            self.assertEqual(len(list(Path(work).iterdir())), 2)

    def test_title_queries_prefer_repeated_clues_and_limit_requests(self):
        texts = ["在山间等一阵微风", "微风吹过海面", "听见微风的声音"]
        result = recognize.title_queries(texts, limit=5)
        self.assertIn("微风", result)
        self.assertLessEqual(len(result), 5)
        self.assertEqual(len(result), len(set(result)))
        self.assertFalse(any("电话" in s for s in recognize.title_queries(["电话号码"] * 3)))

    def test_title_only_is_not_lyric_evidence(self):
        hit = dict(source="lrclib", title="林间晨光", artist="A", query_index=1,
                   plainLyrics="湖畔的树叶摇曳远山映在水中")
        self.assertEqual(recognize._verify_tracks([hit], ["林间晨光"] * 4), [])
        self.assertEqual(recognize._display_title("林间晨光 (林间晨光)"), "林间晨光")
        self.assertEqual(recognize._display_title("林间晨光 (现场版)"), "林间晨光 (现场版)")

    def test_word_sequence_check_rejects_english_letter_collisions(self):
        texts = ["silver copper amber velvet island mirror jasmine",
                 "copper velvet meadow silver island mountain candle"]
        hit = dict(source="lrclib", title="sample", artist="A", query_index=0,
                   plainLyrics=" ".join(reversed(" ".join(texts).split())))
        self.assertEqual(recognize._verify_tracks([hit], texts), [])
        hit["plainLyrics"] = " ".join(texts)
        self.assertEqual(recognize._verify_tracks([hit], texts)[0]["support"], 2)

    def test_identification_retries_metadata_and_deduplicates_titles(self):
        texts = ["微风掠过山谷间的绿色树梢", "清晨微风渐渐吹散林中的白雾"]
        item = dict(source="lrclib", title="微风 (微风)", artist="A", query_index=0,
                    plainLyrics=" ".join(texts))
        with patch.object(recognize, "search_lyrics_many",
                          side_effect=[[], [item, dict(item, title="微风", artist="B")]]) as lookup:
            result = recognize.identify_texts(texts, [], context=lambda: self.fail("unneeded ASR"))
        self.assertIn("title_terms", lookup.call_args_list[0].kwargs)
        self.assertTrue(lookup.call_args_list[1].kwargs["lrclib_only"])
        self.assertEqual([r["title"] for r in result["candidates"]], ["微风"])

    def test_context_only_sends_clues_also_present_in_singing(self):
        texts = ["微风掠过山谷间的绿色树梢", "清晨微风渐渐吹散林中的白雾"]
        with patch.object(recognize, "search_lyrics_many", return_value=[]) as lookup:
            result = recognize.identify_texts(texts, [], context=lambda: ["下一首星空", "微风"])
        self.assertEqual(lookup.call_args.kwargs["title_terms"], ["微风"])
        self.assertNotIn("星空", str(lookup.call_args_list))
        self.assertEqual(result["candidates"][0]["sources"], ["announcement"])
        self.assertEqual(result["candidates"][0]["title"], "星空")
        self.assertFalse(recognize.announced_title(["下一首唱什么", "来一首好不好啊"]))

    def test_one_short_match_in_long_unrelated_segment_is_rejected(self):
        text = "微风掠过山谷间的绿色树梢"
        item = dict(source="lrclib", title="微风", artist="A", query_index=0, plainLyrics=text)
        unrelated = "".join(map(chr, range(20000, 20100)))
        self.assertFalse(recognize._verify_tracks([item], [text, unrelated]))
        self.assertTrue(recognize._verify_tracks([item], [text, unrelated[:65]]))

    def test_empty_asr_does_not_send_queries(self):
        with patch.object(recognize, "search_lyrics_many") as lookup:
            self.assertEqual(recognize.identify_texts([], [])["reason"], "未识别到歌词")
            lookup.assert_not_called()

    def test_local_f1_penalizes_short_accidental_matches(self):
        exact = '这是用于测试的完整歌词包含很多上下文和更多内容'
        lyrics = exact + '爱情只是其中普通词语'
        short = recognize._text_sim('爱情', lyrics)
        long = recognize._text_sim(exact, lyrics)
        self.assertGreater(long, 0.95)
        self.assertLess(short, 0.4)

    def test_queries_follow_punctuation_and_overlap(self):
        queries = recognize.build_queries(
            '第一段歌词内容很长。第二段歌词内容也很长！', n=4
        )
        self.assertLessEqual(len(queries), 4)
        self.assertTrue(queries[0].startswith('第一'))
        self.assertIn('也', queries[-1])
        self.assertTrue(all(len(query) <= recognize.CJK_QUERY_WINDOW
                            for query in queries))

    def test_candidates_merge_sources_and_boost_repeated_query_hits(self):
        transcript = '这是用于测试的完整歌词包含很多上下文'
        lyrics = transcript + '爱情只是其中普通词语'
        results = [
            {
                'title': 'Song', 'artist': 'Singer', 'plainLyrics': lyrics,
                'source': 'lrclib', 'query_index': 0,
            },
            {
                'title': 'song!', 'artist': 'SINGER',
                'plainLyrics': lyrics, 'source': 'genius', 'query_index': 1,
            },
        ]
        candidates = recognize._rank_candidates(results, [transcript])
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]['sources'], ['genius', 'lrclib'])
        self.assertEqual(candidates[0]['hit_count'], 2)
        self.assertGreater(candidates[0]['score'], candidates[0]['sim'])

    def test_precise_results_hide_relaxed_results(self):
        transcript = '这是用于测试的完整歌词包含很多上下文'
        results = [
            {
                'title': 'Precise', 'artist': 'A',
                'plainLyrics': transcript + '后续歌词',
                'source': 'lrclib', 'query_index': 0,
            },
            {
                'title': 'Weak', 'artist': 'B',
                'plainLyrics': '完全不同的一段歌词内容用于产生一个较低分数',
                'source': 'lrclib', 'query_index': 0,
            },
        ]
        candidates = recognize._rank_candidates(results, [transcript])
        self.assertEqual([candidate['title'] for candidate in candidates],
                         ['Precise'])

    def test_genius_is_skipped_without_token_and_lyrics_are_filled_with_one(self):
        lrclib_hit = {
            'title': 'L', 'artist': 'A', 'plainLyrics': '',
            'source': 'lrclib', 'query_index': 0,
        }
        genius_hit = {
            'title': 'G', 'artist': 'B', 'plainLyrics': '',
            'source': 'genius', 'source_id': 1, 'url': 'https://genius/song',
            'query_index': 0,
        }

        async def no_token():
            with patch.object(
                    recognize, '_search_lrclib_async',
                    AsyncMock(return_value=[lrclib_hit])), \
                    patch.object(recognize, '_search_genius_async') as genius:
                result = await recognize._search_many_async(
                    object(), ['query'], 5, None
                )
                genius.assert_not_called()
                return result

        self.assertEqual(asyncio.run(no_token()), [lrclib_hit])

        async def with_token():
            with patch.object(
                    recognize, '_search_lrclib_async',
                    AsyncMock(return_value=[lrclib_hit])), \
                    patch.object(
                        recognize, '_search_genius_async',
                        AsyncMock(return_value=[genius_hit])), \
                    patch.object(
                        recognize, '_fetch_genius_lyrics_async',
                        AsyncMock(return_value='fetched lyrics')):
                return await recognize._search_many_async(
                    object(), ['query'], 5, 'token'
                )

        result = asyncio.run(with_token())
        self.assertEqual(result[1]['plainLyrics'], 'fetched lyrics')

    def test_genius_html_parser_extracts_only_lyrics_container(self):
        parser = recognize._GeniusLyricsParser()
        parser.feed('''
            <div class="header">noise</div>
            <div data-lyrics-container="true">first<br>second
                <div>nested</div>
            </div>
            <div>footer</div>
        ''')
        self.assertEqual(parser.text(), 'first second nested')


if __name__ == '__main__':
    unittest.main()
